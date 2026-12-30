"""Trusted adapter transport. Python executes only inside the separate browser sandbox."""

import json
import os
import socket
from threading import Lock

_lock = Lock()
_channel = None
_closed = False


def run(source: str) -> dict:
    """Run a Python fragment in this learning phase’s persistent browser sandbox."""
    global _channel, _closed
    if "ARCHWEFT_BROWSER_FD" not in os.environ:
        return {"error": "disabled"}
    if type(source) is not str or not 0 < len(source) <= 65536:
        return {"error": "invalid_script"}
    try:
        packet = source.encode()
    except UnicodeError:
        return {"error": "invalid_script"}
    if len(packet) > 65536:
        return {"error": "invalid_script"}
    with _lock:
        if _closed:
            return {"error": "unavailable"}
        try:
            if _channel is None:
                _channel = socket.socket(fileno=int(os.environ["ARCHWEFT_BROWSER_FD"]))
                _channel.set_inheritable(False)
                _channel.settimeout(70)
            _channel.sendall(packet)
            data = _channel.recv(65537)
            if not data or len(data) > 65536:
                raise ValueError
            return json.loads(data)
        except (OSError, ValueError):
            _closed = True
            if _channel is not None:
                _channel.close()
            return {"error": "unavailable"}
