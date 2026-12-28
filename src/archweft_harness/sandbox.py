"""Linux single-GPU host guard. The worker only sees one JSON request."""

import json
import os
import re
import socket
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from .records import CAP, MIB, Hold, dump, require, sha

KFD = Path("/sys/class/kfd/kfd/proc")


def device(policy):
    pci = policy["pci"]
    render = policy["render"]
    require(
        re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", pci)
        and re.fullmatch(r"renderD[0-9]+", render),
        "device policy",
    )
    gpu = Path("/sys/bus/pci/devices") / pci
    require(
        (Path("/sys/class/drm") / render / "device").resolve(strict=True)
        == gpu.resolve(strict=True),
        "render device",
    )
    return gpu


def thermals(gpu):
    data = {}
    for p in gpu.glob("hwmon/hwmon*/temp*_label"):
        key = p.read_text().strip()
        data[key] = int(p.with_name(p.name.replace("label", "input")).read_text()) / 1000
    require({"edge", "junction", "mem"} <= data.keys(), "temperature sensors")
    return data


def descendant(pid, ancestor):
    for _ in range(12):
        if pid == ancestor:
            return True
        if pid <= 1:
            return False
        try:
            pid = int(Path(f"/proc/{pid}/status").read_text().split("PPid:")[1].split()[0])
        except (FileNotFoundError, ProcessLookupError):
            return False
    return False


def check_gpu(gpu, worker=None):
    active = worker is not None
    for p in KFD.iterdir():
        if p.name.isdecimal() and (not active or not descendant(int(p.name), worker)):
            raise Hold("other GPU client")
    temps = thermals(gpu)
    if int((gpu / "current_link_width").read_text()) != 16:
        raise Hold("PCIe width")
    if any(
        temps[k] >= v
        for k, v in zip(
            ("edge", "junction", "mem"), (84, 96, 94) if active else (70, 80, 80), strict=True
        )
    ):
        raise Hold("thermal")
    if int((gpu / "mem_info_vram_used").read_text()) > (5500 if active else 3600) * MIB:
        raise Hold("VRAM")
    if not active:
        if int((gpu / "gpu_busy_percent").read_text()) > 45:
            raise Hold("busy")
        f = subprocess.run(["/usr/bin/fuser", "/dev/kfd"], capture_output=True, timeout=5)
        if f.returncode != 1 or f.stdout.strip():
            raise Hold("KFD in use")
    return temps


@contextmanager
def gpu_lease(gpu):
    # An abstract datagram address reserves one accelerator across all host branches.
    # The kernel releases it even after a crash. No traffic or on-disk lock file.
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as gate:
        try:
            gate.bind("\0archweft." + gpu.name)
        except OSError as exc:
            raise Hold("GPU lease") from exc
        yield


def worker_rss(worker):
    """Sample resident pages of the GPU clients in this worker tree only."""
    pages = 0
    for p in KFD.iterdir():
        if p.name.isdecimal() and descendant(int(p.name), worker):
            try:
                status = Path("/proc", p.name, "statm").read_text()
            except (FileNotFoundError, ProcessLookupError):
                continue
            pages += int(status.split()[1])
    return pages * os.sysconf("SC_PAGE_SIZE")


def command(fd, render=None):
    args = [
        "/usr/bin/prlimit",
        "--core=0",
        "--fsize=" + str(CAP * 2),
        "--",
        "/usr/bin/bwrap",
        "--die-with-parent",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--new-session",
        "--clearenv",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib",
        "/lib64",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--size",
        str(256 * MIB),
        "--tmpfs",
        "/tmp",
        "--size",
        str(64 * MIB),
        "--tmpfs",
        "/dev/shm",
        "--ro-bind-data",
        str(fd),
        "/worker.py",
    ]
    if render is not None:
        require(re.fullmatch("renderD[0-9]+", render), "render node")
        for path in ("/opt/rocm", "/sys", "/etc/ld.so.cache"):
            if Path(path).exists():
                args += ["--ro-bind", path, path]
        for path in ("/dev/kfd", "/dev/dri/" + render):
            args += ["--dev-bind", path, path]
        args += ["--setenv", "ROCR_VISIBLE_DEVICES", "0"]
    for key, value in dict(
        PATH="/usr/bin", HOME="/tmp", TMPDIR="/tmp", LANG="C.UTF-8", OMP_NUM_THREADS="2"
    ).items():
        args += ["--setenv", key, value]
    return args + [
        "--remount-ro",
        "/dev",
        "--remount-ro",
        "/",
        "--chdir",
        "/tmp",
        "--",
        "/usr/bin/python3",
        "-IB" if render else "-ISB",
        "/worker.py",
    ]


def _invoke(script, request, timeout, policy=None):
    require(0 < timeout <= 600, "timeout")
    raw = dump(request)
    require(len(raw) <= 2 * CAP and 0 < len(script) <= MIB, "protocol cap")
    gpu = device(policy) if policy else None
    start = time.monotonic()
    peak = rss = samples = 0
    with (
        os.fdopen(os.memfd_create("script"), "w+b") as code,
        os.fdopen(os.memfd_create("request"), "w+b") as inp,
        os.fdopen(os.memfd_create("reply"), "w+b") as out,
    ):
        code.write(script)
        code.seek(0)
        inp.write(raw)
        inp.seek(0)
        fd = code.fileno()
        args = command(fd, policy["render"] if gpu else None)
        proc = subprocess.Popen(
            args,
            stdin=inp,
            stdout=out,
            stderr=subprocess.DEVNULL,
            pass_fds=(fd,),
            start_new_session=True,
        )
        try:
            while proc.poll() is None:
                if time.monotonic() - start >= timeout:
                    raise Hold("worker timeout")
                if gpu:
                    check_gpu(gpu, proc.pid)
                    peak = max(peak, int((gpu / "mem_info_vram_used").read_text()))
                    rss = max(rss, worker_rss(proc.pid))
                    samples += 1
                time.sleep(0.1)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        seconds = time.monotonic() - start
        require(proc.returncode == 0 and seconds <= timeout, "worker failed or expired")
        out.seek(0)
        result = json.loads(out.read(2 * CAP + 1))
        return result, dict(
            seconds=seconds, samples=samples, device_peak_used=peak, kfd_peak_rss=rss
        )


def verify_device(result, guard):
    stats = result["ring"]
    require(
        result["hip"]
        and result["device"]
        and result["backend"] == "cuda"
        and type(stats["matrices"]) is int
        and stats["matrices"] > 0
        and all(type(v) is int and v > 0 for v in stats["bonds"].values())
        and stats["matrices"] == sum(stats["bonds"].values())
        and 0 < stats["bytes"] < stats["fp16"]
        and stats["correction_bytes"] == 0
        and result["dense_masters"] == 0
        and 0 < result["peak"] <= result["device_total"] * 0.12
        and guard["samples"] > 0
        and 0 < guard["device_peak_used"] <= 5500 * MIB
        and guard["kfd_peak_rss"] > 0,
        "invalid GPU or ring receipt",
    )


def run(script, request, timeout, policy):
    deadline = time.monotonic() + timeout
    require(sha(script) == policy["worker_sha256"], "worker drift")
    gpu = device(policy)
    with gpu_lease(gpu):
        check_gpu(gpu)
        response, guard = _invoke(script, request, deadline - time.monotonic(), policy)
        require(set(response) == {"payload", "receipt"}, "worker envelope")
        verify_device(response["receipt"], guard)
        return response["payload"], dict(guard=guard, worker=response["receipt"])


def selftest():
    """Fixed engineering fixture only. No device or arbitrary worker path."""
    script = b"""import json,os,sys
assert json.load(sys.stdin)=={'probe':1}
assert not any(os.path.exists(p) for p in ['/home','/root','/data','/dev/kfd','/dev/dri','/sys'])
assert not any(k in os.environ for k in ['GH_TOKEN','GITHUB_TOKEN','SSH_AUTH_SOCK'])
print(json.dumps({'isolation':'passed','model_run':False}))
"""
    return _invoke(script, {"probe": 1}, 10)[0]
