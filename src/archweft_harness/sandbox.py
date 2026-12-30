"""Linux single-GPU host guard. The worker only sees one JSON request."""

import os
import re
import socket
import subprocess
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

from . import browser, resources, runtime
from .network import channel
from .network import policy as search_policy
from .records import CAP, MIB, Hold, decode, dump, require, sha, valid_target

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
        check_idle_clients()
    return temps


def check_idle_clients():
    if any(p.name.isdecimal() for p in KFD.iterdir()):
        raise Hold("unreleased GPU client")
    f = subprocess.run(["/usr/bin/fuser", "/dev/kfd"], check=False, capture_output=True, timeout=5)
    if f.returncode != 1 or f.stdout.strip() or f.stderr.strip():
        raise Hold("KFD in use or unavailable")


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


def command(fd, render=None, *, staged=False, sdk=None):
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
        *(runtime.approved_mounts() if staged or render else runtime.smoke_mounts()),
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
        args += ["--ro-bind", "/sys", "/sys"]
        for path in ("/dev/kfd", "/dev/dri/" + render):
            args += ["--dev-bind", path, path]
        args += ["--setenv", "ROCR_VISIBLE_DEVICES", "0"]
    for key, value in {
        "PATH": "/usr/bin",
        "HOME": "/tmp",
        "TMPDIR": "/tmp",
        "LANG": "C.UTF-8",
        "OMP_NUM_THREADS": "2",
    }.items():
        args += ["--setenv", key, value]
    entry = ["/worker.py"]
    if sdk:
        args.extend(sdk)
        entry = [
            "-c",
            (
                "import runpy,sys; sys.path.insert(0,'/sdk'); "
                "runpy.run_path('/worker.py',run_name='__main__')"
            ),
        ]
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
        *entry,
    ]


def _invoke(
    script, request, timeout, policy=None, *, probe=False, search=None, browser_limits=None
):
    require(0 < timeout <= 600, "timeout")
    raw = dump(request)
    require(len(raw) <= 2 * CAP and 0 < len(script) <= MIB, "protocol cap")
    render = policy["render"] if policy is not None else None
    gpu = device(policy) if policy is not None and not probe else None
    start = time.monotonic()
    peak = rss = samples = 0
    if search is not None:
        require(request.get("phase") == "learn", "search outside learning")
    if browser_limits is not None:
        require(search is None and request.get("phase") == "learn", "browser outside learning")
        require(policy is not None or probe, "browser requires a delegated cgroup")
    with (
        os.fdopen(os.memfd_create("script"), "w+b") as code,
        os.fdopen(os.memfd_create("request"), "w+b") as inp,
        os.fdopen(os.memfd_create("reply"), "w+b") as out,
        channel.session(search) as (client, broker),
        browser.session(browser_limits, render) as (browser_client, runner),
    ):
        code.write(script)
        code.seek(0)
        inp.write(raw)
        inp.seek(0)
        fd = code.fileno()
        sdk = None
        if browser_client is not None:
            client = browser_client
            sdk = browser.sdk_args(client.fileno())
        elif client is not None:
            sdk = channel.sdk_args(client.fileno(), search.max_results)
        args = command(fd, render if gpu else None, staged=policy is not None, sdk=sdk)
        limits = {}
        with resources.group(render) if policy is not None else nullcontext() as leaf:
            if leaf is not None:
                args = resources.launch_args(leaf, args)
            if time.monotonic() - start >= timeout:
                raise Hold("worker startup timeout")
            proc = subprocess.Popen(
                args,
                stdin=inp,
                stdout=out,
                stderr=subprocess.DEVNULL,
                env={"PATH": "/usr/bin", "LANG": "C.UTF-8"},
                pass_fds=(fd,) if client is None else (fd, client.fileno()),
                start_new_session=True,
            )
            try:
                if client is not None:
                    client.close()
                while proc.poll() is None:
                    if time.monotonic() - start >= timeout:
                        raise Hold("worker timeout")
                    if runner is not None:
                        runner.poll()
                    if gpu:
                        check_gpu(gpu, proc.pid)
                        peak = max(peak, int((gpu / "mem_info_vram_used").read_text()))
                        rss = max(rss, worker_rss(proc.pid))
                        samples += 1
                    time.sleep(0.05)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=resources.CLEANUP_SECONDS)
            if leaf is not None:
                resources.drain(leaf)
                limits = resources.sample(leaf)
        if broker is not None:
            limits["search"] = channel.finish(broker)
        if runner is not None:
            require(not runner.pending, "unfinished browser request")
            runner.stop()
            limits["browser"] = runner.audit
        seconds = time.monotonic() - start
        require(proc.returncode == 0 and seconds <= timeout, "worker failed or expired")
        out.seek(0)
        data = out.read(2 * CAP + 1)
        require(0 < len(data) <= 2 * CAP, "reply size")
        result = decode(data)
        return result, dict(
            seconds=seconds, samples=samples, device_peak_used=peak, kfd_peak_rss=rss, **limits
        )


def verify_device(result, guard):
    fields = {"hip", "device", "backend", "device_total", "peak", "dense_masters", "ring"}
    require(type(result) is dict and set(result) == fields, "receipt fields")
    require(len(dump(result)) <= 64 * 1024, "receipt size")
    stats = result["ring"]
    require(
        type(stats) is dict
        and set(stats) == {"matrices", "bonds", "bytes", "fp16", "correction_bytes"}
        and type(stats["bonds"]) is dict
        and all(type(k) is str and k.strip() for k in stats["bonds"])
        and all(type(stats[k]) is int for k in stats if k != "bonds")
        and all(type(result[k]) is int for k in ("device_total", "peak", "dense_masters")),
        "receipt types",
    )
    require(
        all(type(result[k]) is str and result[k].strip() for k in ("hip", "device"))
        and result["backend"] == "cuda"
        and stats["matrices"] > 0
        and all(type(v) is int and v > 0 for v in stats["bonds"].values())
        and stats["matrices"] == sum(stats["bonds"].values())
        and 0 < stats["bytes"] < stats["fp16"]
        and stats["correction_bytes"] == 0
        and result["dense_masters"] == 0
        and 0 < result["peak"] * 100 <= result["device_total"] * 12
        and guard["samples"] > 0
        and 0 < guard["device_peak_used"] <= 5500 * MIB
        and guard["kfd_peak_rss"] > 0,
        "invalid GPU or ring receipt",
    )


def validate_request(request):
    require(type(request) is dict, "request")
    phase = request.get("phase")
    fields = {"phase", "domain", "state", "prompts"}
    if phase == "learn":
        fields.update(("blind", "targets"))
    require(phase in ("blind", "learn", "probe") and set(request) == fields, "request fields")
    prompts = request["prompts"]
    require(
        request["domain"] in ("code", "qa", "tensor")
        and type(prompts) is list
        and prompts
        and all(type(p) is str and p.strip() for p in prompts)
        and len(dump(request["state"])) <= CAP,
        "request data",
    )
    if phase == "learn":
        for k in ("blind", "targets"):
            require(
                type(request[k]) is list
                and len(request[k]) == len(prompts)
                and all(valid_target(request["domain"], item) for item in request[k]),
                "learn rows",
            )
    require(len(dump(request)) <= 2 * CAP, "request size")


def run(script, request, timeout, policy):
    deadline = time.monotonic() + timeout
    validate_request(request)
    require(sha(script) == policy["worker_sha256"], "worker drift")
    gpu = device(policy)
    with gpu_lease(gpu):
        check_gpu(gpu)
        try:
            response, guard = _invoke(
                script,
                request,
                deadline - time.monotonic(),
                policy,
                search=search_policy.grant(policy, request["phase"]),
                browser_limits=browser.parse(policy) if request["phase"] == "learn" else None,
            )
        finally:
            check_idle_clients()
        require(
            type(response) is dict and set(response) == {"payload", "receipt"}, "worker envelope"
        )
        verify_device(response["receipt"], guard)
        guard["runtime_sha256"] = os.environ["ARCHWEFT_RUNTIME_SHA256"]
        return response["payload"], {"guard": guard, "worker": response["receipt"]}


def selftest(policy=None):
    """Fixed engineering fixture only. No device or arbitrary worker path."""
    script = b"""import json,os,sys
assert json.load(sys.stdin)=={'probe':1}
assert not any(os.path.exists(p) for p in ['/home','/root','/data','/dev/kfd','/dev/dri','/sys'])
assert not any(k in os.environ for k in ['GH_TOKEN','GITHUB_TOKEN','SSH_AUTH_SOCK'])
assert os.getcwd()=='/tmp'
assert os.statvfs('/worker.py').f_flag & os.ST_RDONLY
assert os.statvfs('/usr/bin/python3').f_flag & os.ST_RDONLY
with open('/tmp/probe','xb') as f: f.write(b'ok')
print(json.dumps({'isolation':'passed','model_run':False}))
"""
    result, _ = _invoke(script, {"probe": 1}, 60 if policy else 10, policy, probe=True)
    require(result == {"isolation": "passed", "model_run": False}, "isolation probe")
    return result


def search_selftest(policy=None):
    """Fixed, device-free end-to-end exercise. Never substitute a model score."""
    script = b"""import json,sys
from archweft_tools import web
assert json.load(sys.stdin)['phase']=='learn'
rows=web.search('Python', 2)
assert len(rows)==2 and rows==web.search('Python', 2)
assert all(r.source=='mock.invalid' for r in rows)
print(json.dumps([r._asdict() for r in rows]))
"""
    rows, guard = _invoke(
        script,
        {"phase": "learn"},
        60 if policy else 10,
        policy,
        probe=True,
        search=search_policy.Limits(),
    )
    require(guard["search"]["counts"].get("cache_hits") == 1, "mock search probe")
    return {"model_run": False, "search": guard["search"], "results": rows}


def practice_selftest(seed, policy=None):
    """A fixed client demonstrates discovery. Never evaluate model-generated Python."""
    limits = search_policy.parse({"search": {"mode": "mock", "practice_seed": seed}})
    script = b"""import json
from archweft_tools import web
trace = []
def observe(expr):
    reply = web.practice(expr)
    trace.append({'expr': expr, 'reply': reply})
    return reply

module, = observe('dir()')['names']
method, = observe('dir(' + module + ')')['names']
name = module + '.' + method
wrong = observe(name + '(q="Python")')
assert wrong == {'error':'wrong_arguments'}
reply = observe(name + '("Python")')
assert len(reply['results']) == 1 and reply['results'][0]['source'] == 'mock.invalid'
print(json.dumps({'discovered':name, 'first_error':wrong['error'], 'trace':trace}))
"""
    result, guard = _invoke(
        script, {"phase": "learn"}, 60 if policy else 10, policy, probe=True, search=limits
    )
    require(guard["search"]["counts"].get("first_success_at") == 2, "practice probe")
    return {"model_run": False, "search": guard["search"], **result}


def web_selftest(seed=None, policy=None):
    """Offline V2 smoke test. Known bindings are for the test client only."""
    spec = {"mode": "mock", "api_version": 2}
    if seed is not None:
        spec["practice_seed"] = seed
    limits = search_policy.parse({"search": spec})
    request = {"phase": "learn"}
    if seed is not None:
        variants = search_policy.INTERFACES
        fixture = variants[seed % len(variants)]
        request["fixture"] = fixture.tools(2)
    script = rb"""import json, sys
from archweft_tools import web
fixture = json.load(sys.stdin).get("fixture")
if fixture:
    module, = web.practice("dir()")["names"]
    methods = web.practice("dir(" + module + ")")["names"]
    assert sorted(fixture) == methods
    names = {fixture[k]: module + "." + k for k in methods}
    def call(op, *args):
        expr = names[op] + "(" + ",".join(map(repr, args)) + ")"
        return web.practice(expr)
    hits = call("search", "Python", 2)["results"]
    refs = [r["ref"] for r in hits]
    page = call("open", refs[0])["page"]
    matches = call("find", refs[0], "3")["matches"]
    other = call("click", refs[0], page["links"][0]["link_id"])["page"]
    batch = call("batch_open", refs)["pages"]
else:
    hits = [r._asdict() for r in web.search("Python", 2)]
    refs = [r["ref"] for r in hits]
    item = web.open(refs[0])
    page = item._asdict()
    matches = [m._asdict() for m in web.find(refs[0], "3")]
    other = web.click(refs[0], item.links[0].link_id)._asdict()
    batch = [p._asdict() for p in web.batch_open(refs)]
assert len(hits) == 2 and [p["ref"] for p in batch] == refs
assert page["text"] == batch[0]["text"] and matches[0]["line"] == 3
assert other["url"] == hits[1]["url"] and other["text"] == batch[1]["text"]
print(json.dumps({"titles":[r["title"] for r in hits], "text":page["text"],
                  "matches":matches,"followed":other["title"],"batch_size":len(batch)}))
"""
    result, guard = _invoke(
        script, request, 60 if policy else 10, policy, probe=True, search=limits
    )
    require(guard["search"]["counts"]["page_calls"] == 5, "web probe")
    return {"model_run": False, "search": guard["search"], **result}


def browser_selftest(policy=None, *, online=False):
    """Exercise a persistent page across two independent SDK submissions."""
    fixtures = (
        (browser.ONLINE_PROBE, browser.ONLINE_FOLLOWUP)
        if online
        else (browser.PROBE, browser.FOLLOWUP)
    )
    script = b"""import json, os, sys
from archweft_tools import browser
assert 'ARCHWEFT_SEARCH_FD' not in os.environ
assert not os.path.exists('/sdk/archweft_tools/web.py')
sources = json.load(sys.stdin)['fixtures']
replies = [browser.run(source) for source in sources]
assert browser.run(sources[0]) == {'error': 'budget_exhausted'}
print(json.dumps(replies))
"""
    result, guard = _invoke(
        script,
        {"phase": "learn", "fixtures": [s.decode() for s in fixtures]},
        90,
        policy,
        probe=True,
        browser_limits=browser.Limits(
            max_runs=2, timeout_ms=40000, allowed_hosts=("www.python.org",) if online else ()
        ),
    )
    require(all("output" in r and "error" not in r for r in result), "browser selftest failed")
    rows = [decode(r["output"].encode()) for r in result]
    audit = guard["browser"]
    require(audit["started"] == 1 and audit["completed"] == 2, "browser session")
    if online:
        require(
            rows[0]["status"] == rows[1]["detail_status"] == 200
            and rows[0]["release_links"] > 0
            and rows[1]["title"]
            and audit["egress"].get("responses", 0) >= 2,
            "browser online probe",
        )
    else:
        require(rows[1]["result"] == "ArchWeft:42", "browser isolation probe")
    return {
        "model_run": False,
        "browser": audit,
        "seconds": guard["seconds"],
        **rows[0],
        **rows[1],
    }


def preflight(script, policy):
    require(0 < len(script) <= MIB and sha(script) == policy["worker_sha256"], "worker input")
    selftest(policy)
    limits = search_policy.parse(policy)
    if browser.parse(policy) is not None:
        browser_selftest(policy)
    elif limits is not None and limits.api_version == 2:
        web_selftest(limits.practice_seed, policy)
    elif limits is not None and limits.practice_seed is not None:
        practice_selftest(limits.practice_seed, policy)
    elif limits is not None:
        search_selftest(policy)
    gpu = device(policy)
    with gpu_lease(gpu):
        check_gpu(gpu)
    return os.environ["ARCHWEFT_RUNTIME_SHA256"]
