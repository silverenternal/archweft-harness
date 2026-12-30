"""Green route: one isolated Playwright environment per learning phase."""

import json
import os
import socket
import subprocess
import time
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path

from archweft_tools import browser as adapter

from . import egress, resources, runtime
from .records import MIB, Hold, require

MAX_BYTES = 65536
RUNTIME = "ARCHWEFT_BROWSER_RUNTIME"
# Only fixed fixtures are eligible for device-free, non-delegated selftests.
PROBE = b"""import json, os, socket
from pathlib import Path

assert not any(Path(p).exists() for p in (
    '/home', '/root', '/mnt', '/data', '/sys', '/worker.py', '/dev/dri', '/dev/kfd', '/sdk'
))
assert not any(k in os.environ for k in ('ARCHWEFT_BROWSER_FD', 'ARCHWEFT_SEARCH_FD', 'HOME_TOKEN'))
assert all(name == 'lo' for _, name in socket.if_nameindex())
assert not Path('/tmp/session-marker').exists()
Path('/tmp/session-marker').touch()
page = new_page()
page.set_default_timeout(3000)
page.set_content('''<input id="q"><button id="go">Search</button><output></output>
<script>document.querySelector('#go').onclick = () => {
    document.querySelector('output').textContent = document.querySelector('#q').value + ':42'
}</script>''')
page.fill('#q', 'ArchWeft')
print(json.dumps({'chromium': page.context.browser.version}))
"""

FOLLOWUP = b"""assert Path('/tmp/session-marker').exists()
page.click('#go')
print(json.dumps({'result': page.locator('output').inner_text()}))
"""

ONLINE_PROBE = b"""import json, socket
assert all(name == 'lo' for _, name in socket.if_nameindex())
page = new_page()
page.route("**/*", lambda r: r.fallback() if r.request.resource_type == "document" else r.abort())
response = page.goto('https://www.python.org/search/?q=asyncio', wait_until='domcontentloaded')
results = page.locator('ul.list-recent-events h3 a[href^="/downloads/release/"]')
first = results.first
print(json.dumps({'chromium': page.context.browser.version, 'search': page.url,
                  'status': response.status, 'release_links': results.count()}))
"""

ONLINE_FOLLOWUP = b"""with page.expect_response(lambda r: r.request.is_navigation_request()) as load:
    first.click()
page.wait_for_url('https://www.python.org/downloads/release/**', wait_until='domcontentloaded')
print(json.dumps({'url': page.url, 'title': page.title(), 'detail_status': load.value.status}))
"""


@dataclass(frozen=True)
class Limits:
    max_runs: int = 4
    timeout_ms: int = 20000
    allowed_hosts: tuple[str, ...] = ()

    @property
    def mode(self):
        return "https" if self.allowed_hosts else "offline"


def parse(policy):
    if "browser" not in policy:
        return None
    spec = policy["browser"]
    require("search" not in policy, "select exactly one tool route")
    require(type(spec) is dict and spec.get("mode") in ("offline", "https"), "browser mode")
    require(
        spec.keys() <= {"mode", "max_runs", "timeout_ms", "allowed_hosts"},
        "unknown browser option",
    )
    hosts = spec.get("allowed_hosts")
    if spec["mode"] == "https":
        require(
            type(hosts) is list
            and 1 <= len(hosts) <= 32
            and all(egress.hostname(name) for name in hosts)
            and len(set(hosts)) == len(hosts),
            "browser hosts",
        )
    else:
        require("allowed_hosts" not in spec, "offline browser hosts")
    runs = spec.get("max_runs", 4)
    timeout = spec.get("timeout_ms", 20000)
    require(type(runs) is int and 1 <= runs <= 16, "browser runs")
    require(type(timeout) is int and 1 <= timeout <= 60000, "browser timeout")
    return Limits(runs, timeout, tuple(hosts or ()))


def sdk_args(fd):
    root = Path(adapter.__file__).parent
    args = ["--setenv", "ARCHWEFT_BROWSER_FD", str(fd)]
    for name in ("__init__.py", "browser.py"):
        args.extend(("--ro-bind", str(root / name), "/sdk/archweft_tools/" + name))
    return args


def command(fd, mounts):
    # Chromium's own Linux sandbox needs nested user namespaces. This environment
    # has no host network, GPU, browser profile, training data or worker socket.
    return [
        "/usr/bin/prlimit",
        "--core=0",
        "--fsize=" + str(16 * MIB),
        "--nofile=1024",
        "--",
        "/usr/bin/bwrap",
        "--die-with-parent",
        "--unshare-all",
        "--unshare-user",
        "--new-session",
        "--clearenv",
        "--cap-drop",
        "ALL",
        *mounts,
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
        "/program.py",
        "--setenv",
        "HOME",
        "/tmp",
        "--setenv",
        "PATH",
        "/usr/bin",
        "--setenv",
        "PLAYWRIGHT_BROWSERS_PATH",
        "/opt/browsers",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--remount-ro",
        "/dev",
        "--remount-ro",
        "/",
        "--chdir",
        "/tmp",
        "--",
        "/usr/bin/python3",
        "-ISB",
        "/program.py",
    ]


class Session:
    """Nonblocking host pump. GPU monitoring continues while the browser is busy."""

    def __init__(self, server, limits, mounts, leaf):
        self.server = server
        self.limits = limits
        self.mounts = mounts
        self.leaf = leaf
        self.proc = None
        self.control = None
        self.gateway = None
        self.pending = False
        self.closed = False
        self.deadline = 0
        self.audit = {
            "mode": limits.mode,
            "runtime_sha256": os.environ[RUNTIME + "_SHA256"],
            "requests": 0,
            "started": 0,
            "completed": 0,
            "errors": 0,
        }

    def _reply(self, **response):
        data = json.dumps(response, ensure_ascii=False).encode()
        if len(data) > MAX_BYTES:
            response = {"error": "output_too_large"}
            data = json.dumps(response).encode()
        if "error" in response:
            self.audit["errors"] += 1
        else:
            self.audit["completed"] += 1
        try:
            self.server.send(data)
        except (BrokenPipeError, ConnectionResetError, BlockingIOError) as exc:
            raise Hold("browser channel unavailable") from exc

    def _start(self):
        env = {"PATH": "/usr/bin", "LANG": "C.UTF-8"}
        with ExitStack() as stack:
            code = stack.enter_context(Path(__file__).with_name("browser_guest.py").open("rb"))
            self.control, guest = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            stack.enter_context(guest)
            self.control.setblocking(False)
            fds = [guest.fileno()]
            if self.limits.allowed_hosts:
                relay, web = socket.socketpair()
                stack.enter_context(relay)
                stack.enter_context(web)
                proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy", "")
                self.gateway = subprocess.Popen(
                    [
                        "/usr/bin/python3",
                        "-ISB",
                        str(Path(egress.__file__).resolve()),
                        *self.limits.allowed_hosts,
                    ],
                    stdin=relay,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    env={**env, "HTTPS_PROXY": proxy},
                )
                fds.append(web.fileno())
            args = command(code.fileno(), self.mounts) + list(map(str, fds))
            if self.leaf is not None:
                args = resources.launch_args(self.leaf, args)
            self.proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                pass_fds=(code.fileno(), *fds),
                start_new_session=True,
                env=env,
            )
            self.audit["started"] += 1

    def _launch(self, source):
        if self.leaf is None:
            fixtures = (
                (ONLINE_PROBE, ONLINE_FOLLOWUP) if self.limits.allowed_hosts else (PROBE, FOLLOWUP)
            )
            require(source in fixtures, "browser programs require a delegated cgroup")
        self.deadline = time.monotonic() + self.limits.timeout_ms / 1000
        if self.proc is None:
            self._start()
        try:
            self.control.send(source)
            self.pending = True
        except OSError:
            self.stop()
            self._reply(error="unavailable")

    def stop(self):
        self.closed = True
        graceful = not self.pending
        self.pending = False
        if self.control is not None:
            self.control.close()
            self.control = None
        try:
            if self.proc is not None:
                if graceful:
                    # EOF tells the idle guest to close Chromium and reap its driver.
                    try:
                        self.proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        pass
                if self.proc.poll() is None:
                    self.proc.kill()
                self.proc.wait(timeout=resources.CLEANUP_SECONDS)
                self.proc = None
                if self.leaf is not None:
                    resources.drain(self.leaf)
                    self.audit["resources"] = resources.sample(self.leaf)
        finally:
            if self.gateway is not None:
                gateway, self.gateway = self.gateway, None
                try:
                    report, _ = gateway.communicate(timeout=1)
                except subprocess.TimeoutExpired:
                    gateway.kill()
                    gateway.communicate(timeout=resources.CLEANUP_SECONDS)
                    report = None
                self.audit["egress"] = (
                    json.loads(report)
                    if report and not gateway.returncode
                    else {"interrupted": True}
                )

    def poll(self):
        if self.pending:
            if time.monotonic() >= self.deadline:
                self.stop()
                self._reply(error="timeout")
                return
            try:
                data = self.control.recv(MAX_BYTES + 2)
            except BlockingIOError:
                if self.proc.poll() is None:
                    return
                data = b""
            except OSError:
                data = b""
            self.pending = False
            if not data or len(data) > MAX_BYTES + 1 or data[:1] not in (b"O", b"E", b"L"):
                self.stop()
                self._reply(error="unavailable")
            elif data[:1] == b"L":
                self._reply(error="output_too_large")
            elif data[:1] == b"E":
                self._reply(error="script_failed", output=data[1:].decode(errors="replace"))
            else:
                self._reply(output=data[1:].decode(errors="replace"))
            return
        try:
            source = self.server.recv(MAX_BYTES + 1)
        except BlockingIOError:
            return
        if not source:
            return
        self.audit["requests"] += 1
        if self.audit["requests"] > self.limits.max_runs:
            self._reply(error="budget_exhausted")
            return
        try:
            source.decode()
        except UnicodeDecodeError:
            self._reply(error="invalid_script")
            return
        if len(source) > MAX_BYTES:
            self._reply(error="invalid_script")
            return
        if self.closed:
            self._reply(error="unavailable")
            return
        self._launch(source)


@contextmanager
def session(limits, render):
    if limits is None:
        yield None, None
        return
    mounts = runtime.approved_mounts(RUNTIME)
    client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with (
        client,
        server,
        resources.group(render, browser=True) if render is not None else nullcontext() as leaf,
    ):
        server.setblocking(False)
        runner = Session(server, limits, mounts, leaf)
        try:
            yield client, runner
        finally:
            runner.stop()
