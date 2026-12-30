"""Executed only inside the browser's network namespace, never imported by the host."""

import contextlib
import io
import json
import socket
import sys
import traceback
from urllib.parse import urldefrag

sys.path.insert(0, "/opt/python")
MAX_BYTES = 65536


class OutputTooLarge(Exception):
    pass


class Output(io.StringIO):
    def write(self, s):
        if self.tell() + len(s) > MAX_BYTES:
            raise OutputTooLarge
        return super().write(s)


def main():
    control = socket.socket(fileno=int(sys.argv[1]))
    control.set_inheritable(False)
    web = None
    if len(sys.argv) == 3:
        web = socket.socket(fileno=int(sys.argv[2]))
        web.set_inheritable(False)
        web.settimeout(15)
        reader = web.makefile("rb")

    def forward(route):
        request = route.request
        url = urldefrag(request.url)[0]
        if (
            request.method != "GET"
            or not url.startswith("https://")
            or len(url) > 4096
            or not url.isascii()
            or not url.isprintable()
        ):
            route.abort()
            return
        try:
            web.sendall(url.encode("ascii") + b"\n")
            meta = json.loads(reader.readline(65537))
            if "error" in meta:
                route.abort()
                return
            body = reader.read(meta["length"])
            if len(body) != meta["length"]:
                raise OSError
        except (OSError, ValueError):
            route.abort()
            return
        route.fulfill(status=meta["status"], headers=meta["headers"], body=body)

    def attach_web(context):
        if web is None:
            raise RuntimeError("offline")
        context.route("**/*", forward)
        return context

    pw = instance = context = None

    def new_page():
        nonlocal pw, instance, context
        from playwright.sync_api import sync_playwright

        if pw is None:
            pw = sync_playwright().start()
        if instance is None or not instance.is_connected():
            instance = pw.chromium.launch(headless=True, chromium_sandbox=True)
        if context not in instance.contexts:
            context = instance.new_context(service_workers="block")
            if web is not None:
                attach_web(context)
        return context.new_page()

    namespace = {"__name__": "__main__", "new_page": new_page, "attach_web": attach_web}
    while packet := control.recv(MAX_BYTES + 1):
        output = Output()
        flag = b"O"
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                # Only the guest interpreter inside bwrap executes submitted source.
                exec(compile(packet.decode(), "<browser>", "exec"), namespace)  # noqa: S102
            except OutputTooLarge:
                flag = b"L"
            except BaseException:  # noqa: BLE001 - report even SystemExit to the worker
                flag = b"E"
                try:
                    traceback.print_exc(limit=8)
                except OutputTooLarge:
                    flag = b"L"
        data = output.getvalue().encode("utf-8", errors="replace")
        control.sendall(flag + data if len(data) <= MAX_BYTES else b"L")
    if instance is not None and instance.is_connected():
        instance.close()
    if pw is not None:
        pw.stop()


if __name__ == "__main__":
    main()
