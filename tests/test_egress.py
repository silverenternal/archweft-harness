"""Offline fixtures for the host boundary. Never resolve or fetch an external site."""

import json
import socket
import unittest
from unittest.mock import Mock, patch

from archweft_harness import egress

SITE = "www.python.org"
URL = "https://www.python.org"


class GatewayTests(unittest.TestCase):
    def test_exact_authority_and_url(self):
        self.assertEqual(
            egress.target(URL + ":443/search/?q=C%2B%2B", [SITE]), (SITE, "/search/?q=C%2B%2B")
        )
        for raw in (
            "http://www.python.org",
            "file:///tmp/example",
            "https://other.org/",
            "https://www.python.org.example.org/",
            "https://user@www.python.org",
            "https://127.0.0.1",
            "https://[::1]",
            URL + ":8443/",
            URL + "#test",
            URL + "\\path",
            URL + "/?\n",
            URL + "/" * egress.MAX_URL,
        ):
            with self.subTest(raw=raw[:50]), self.assertRaises(ValueError):
                egress.target(raw, [SITE])

    @patch.object(egress.socket, "getaddrinfo")
    def test_any_nonpublic_result_stops_resolution(self, resolve):
        def addr(ip):
            return (None, None, None, None, (ip, 443))

        resolve.return_value = [addr("151.101.64.223")]
        self.assertEqual(egress.public_ip(SITE), "151.101.64.223")
        for ip in (
            "127.0.0.1",
            "192.168.0.1",
            "169.254.169.254",
            "100.64.0.1",
            "::1",
            "::ffff:127.0.0.1",
            "fd00::1",
            "224.0.0.1",
            "0.0.0.0",
        ):
            resolve.return_value = [addr("151.101.64.223"), addr(ip)]
            with self.subTest(ip=ip), self.assertRaises(ValueError):
                egress.public_ip(SITE)

    @patch.object(egress.socket, "create_connection")
    def test_direct_connection_uses_checked_ip_and_original_tls_name(self, connect):
        conn = egress.connection(SITE, "151.101.64.223", None)
        with patch.object(conn, "_context") as context:
            conn.connect()
            self.assertEqual(connect.call_args.args[0], ("151.101.64.223", 443))
            self.assertEqual(context.wrap_socket.call_args.kwargs["server_hostname"], SITE)
            conn.close()

    @patch.object(egress, "public_ip", return_value="151.101.64.223")
    @patch.object(egress, "connection")
    def test_no_redirect_cookie_or_oversized_response(self, connect, resolve):
        response = connect.return_value.getresponse.return_value
        response.getheader.side_effect = lambda key, default=None: {
            "content-type": "text/html",
            "set-cookie": "session=secret",
        }.get(key.lower(), default)
        response.status, response.length = 200, 2
        response.read.return_value = b"ok"
        meta, data = egress.fetch(SITE, "/", 2, None)
        self.assertEqual(meta["headers"], {"content-type": "text/html"})
        self.assertEqual(data, b"ok")
        self.assertEqual(connect.return_value.request.call_args.args, ("GET", "/"))
        for status, length, body in (
            (302, 2, b"ok"),
            (200, 4, b"long"),
            (200, None, b"long"),
            (200, 2, b"x"),
        ):
            response.status, response.length, response.read.return_value = status, length, body
            with self.subTest(status=status, length=length), self.assertRaises(ValueError):
                egress.fetch(SITE, "/", 2, None)
        self.assertEqual(connect.return_value.close.call_count, 5)

    @unittest.skipUnless(hasattr(egress.signal, "alarm"), "Linux relay")
    def test_session_budgets_and_failures(self):
        client, server = socket.socketpair()
        fetch = Mock(side_effect=[TimeoutError, ({"status": 200}, b"ok")])
        with (
            client,
            server,
            patch.object(egress, "fetch", fetch),
            patch.object(egress, "MAX_TOTAL", 2),
            patch.object(egress, "MAX_REQUESTS", 4),
        ):
            client.sendall(("https://other.org/\n" + (URL + "/\n") * 4).encode())
            client.shutdown(socket.SHUT_WR)
            audit = egress.serve(server, [SITE], None)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(audit, {"requests": 4, "responses": 1, "bytes": 2, "failures": 3})
            self.assertNotIn(SITE, json.dumps(audit))
            with client.makefile("rb") as reader:
                for expected in (0, 0, 2, 0):
                    self.assertEqual(json.loads(reader.readline())["length"], expected)
                    reader.read(expected)
