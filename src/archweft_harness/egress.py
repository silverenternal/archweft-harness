"""Read-only HTTPS gateway. No browser credentials, user-selected headers or redirects."""

import http.client
import ipaddress
import json
import os
import re
import signal
import socket
import ssl
import sys
from urllib.parse import urlsplit

MAX_URL = 4096
MAX_BODY = 2 * 1024 * 1024
MAX_TOTAL = 16 * 1024 * 1024
MAX_REQUESTS = 96
TIMEOUT = 12


def hostname(name):
    return (
        type(name) is str
        and len(name) <= 253
        and re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", name)
        and not name.endswith((".localhost", ".local", ".internal", ".invalid"))
    )


def target(raw, allowed):
    if (
        len(raw) > MAX_URL
        or not raw.isascii()
        or not raw.isprintable()
        or any(c in raw for c in " \\#")
    ):
        raise ValueError
    parsed = urlsplit(raw)
    name = parsed.hostname
    if (
        parsed.scheme != "https"
        or name not in allowed
        or not hostname(name)
        or parsed.netloc not in (name, name + ":443")
    ):
        raise ValueError
    return name, (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")


def public_ip(host):
    answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not answers:
        raise ValueError
    addrs = [ipaddress.ip_address(info[4][0]) for info in answers]
    for addr in addrs:
        if (
            not addr.is_global
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_unspecified
        ):
            raise ValueError
        if addr.version == 6 and (
            addr.ipv4_mapped
            or addr.sixtofour
            or addr.teredo
            or addr in ipaddress.ip_network("64:ff9b::/96")
        ):
            raise ValueError
    return str(next((ip for ip in addrs if ip.version == 4), addrs[0]))


def connection(host, address, proxy):
    context = ssl.create_default_context()
    if proxy:
        # This upstream must itself enforce public destinations. Never honor NO_PROXY
        # or browser-supplied proxy settings. Only the host selects this endpoint.
        upstream = urlsplit(proxy)
        if (
            upstream.scheme != "http"
            or not upstream.hostname
            or upstream.username is not None
            or upstream.path not in ("", "/")
            or upstream.query
            or upstream.fragment
        ):
            raise ValueError
        conn = http.client.HTTPSConnection(
            upstream.hostname, upstream.port or 80, timeout=TIMEOUT, context=context
        )
        conn.set_tunnel(host, 443)
    else:
        # Keep the original TLS hostname, pin the socket to the checked numeric address.
        conn = http.client.HTTPSConnection(host, timeout=TIMEOUT, context=context)
        conn._create_connection = lambda _dest, *a, **kw: socket.create_connection(
            (address, 443), *a, **kw
        )
    return conn


def fetch(host, path, remaining, proxy):
    conn = connection(host, public_ip(host), proxy)
    try:
        conn.request(
            "GET",
            path,
            headers={
                "Host": host,
                "User-Agent": "ArchWeft/1.0",
                "Accept-Encoding": "identity",
                "Connection": "close",
            },
        )
        response = conn.getresponse()
        if 300 <= response.status < 400 or response.status < 200:
            raise ValueError
        if response.getheader("Content-Encoding", "identity").lower() != "identity":
            raise ValueError
        limit = min(remaining, MAX_BODY)
        if response.length is not None and response.length > limit:
            raise ValueError
        expected = response.length
        body = response.read(limit + 1)
        if len(body) > limit or (expected is not None and len(body) != expected):
            raise ValueError
        headers = {}
        for key in (
            "content-type",
            "content-security-policy",
            "x-content-type-options",
            "access-control-allow-origin",
            "referrer-policy",
            "x-frame-options",
        ):
            value = response.getheader(key)
            if value:
                if not value.isprintable() or len(value) > 8192:
                    raise ValueError
                headers[key] = value
        return {"status": response.status, "headers": headers}, body
    finally:
        conn.close()


def _expire(*_):
    raise TimeoutError


def serve(stream, allowed, proxy):
    report = {"requests": 0, "responses": 0, "bytes": 0, "failures": 0}
    with stream.makefile("rb") as reader:
        for _ in range(MAX_REQUESTS):
            raw = reader.readline(MAX_URL + 2)
            if not raw:
                break
            report["requests"] += 1
            if not raw.endswith(b"\n") or len(raw) > MAX_URL + 1:
                report["failures"] += 1
                break
            try:
                signal.alarm(TIMEOUT)
                host, path = target(raw[:-1].decode("ascii"), allowed)
                remaining = MAX_TOTAL - report["bytes"]
                if remaining <= 0:
                    raise ValueError
                meta, data = fetch(host, path, remaining, proxy)
                report["responses"] += 1
                report["bytes"] += len(data)
            except (OSError, ValueError, http.client.HTTPException):
                report["failures"] += 1
                meta, data = {"error": "unavailable"}, b""
            finally:
                signal.alarm(0)
            meta["length"] = len(data)
            try:
                stream.sendall(json.dumps(meta).encode() + b"\n" + data)
            except OSError:
                break
    return report


if __name__ == "__main__":
    signal.signal(signal.SIGALRM, _expire)
    with socket.socket(fileno=0) as channel:
        result = serve(channel, sys.argv[1:], os.environ.get("HTTPS_PROXY"))
    print(json.dumps(result))
