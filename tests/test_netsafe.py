"""Finding H2 and M4: destination filtering, pinned connections, redirects, capped and time-limited reads,
and the local filtering proxy that yt-dlp and ffmpeg are pointed at."""
import http.server
import os
import socket
import socketserver
import sys
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import netsafe

PUBLIC_IP = "93.184.216.34"


def _info(ip, family=socket.AF_INET):
    return [(family, socket.SOCK_STREAM, 6, "", (ip, 0))]


class IpRules(unittest.TestCase):
    BLOCKED = [
        "127.0.0.1", "10.1.2.3", "172.16.0.1", "172.20.0.1", "172.17.0.1", "192.168.1.1", "169.254.169.254", "0.0.0.0",
        "100.64.0.1", "100.127.255.254",  # CGNAT
        "198.18.0.1", "224.0.0.1", "255.255.255.255", "192.0.0.8",
        "::1", "::", "fe80::1", "fc00::1", "fd12:3456::1", "ff02::1", "2001:db8::1", "2002:7f00:1::1",
        "::7f00:1", "::a9fe:a9fe", "::ffff:0:7f00:1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:172.20.0.1",
        "::ffff:100.64.0.1", "64:ff9b::7f00:1", "64:ff9b::a00:1",
    ]
    ALLOWED = ["93.184.216.34", "8.8.8.8", "1.1.1.1", "100.63.255.255", "100.128.0.1", "2606:4700:4700::1111", "::ffff:8.8.8.8"]

    def test_blocked(self):
        for ip in self.BLOCKED:
            self.assertTrue(netsafe.ip_is_blocked(ip), ip)

    def test_allowed(self):
        for ip in self.ALLOWED:
            self.assertFalse(netsafe.ip_is_blocked(ip), ip)

    def test_static_host_rules(self):
        for h in ("localhost", "foo.local", "a.internal", "nas", "2130706433", "0x7f.1", "127.1.2.3", "[::1]", "100.64.0.9",
                  "172.20.0.1", "foo.localhost"):
            self.assertTrue(netsafe.static_host_blocked(h, block_example=False), h)
        for h in ("example.org", "sub.domain.co.uk", "93.184.216.34"):
            self.assertFalse(netsafe.static_host_blocked(h, block_example=False), h)


class Ports(unittest.TestCase):
    def setUp(self):
        netsafe.clear_dns_cache()
        self.addCleanup(netsafe.clear_dns_cache)

    def test_service_ports_below_1024_are_refused_for_public_hosts(self):
        with patch("socket.getaddrinfo", return_value=_info(PUBLIC_IP)):
            for port in (22, 25, 110, 143, 587, 993):
                with self.assertRaises(netsafe.BlockedAddressError):
                    netsafe.resolve_public("mail.example.org", port)
            for port in (80, 443, 1024, 8080, 8443, 65535):
                self.assertEqual(netsafe.resolve_public("web.example.org", port)[0][1], PUBLIC_IP)


class ExtraBlockedNets(unittest.TestCase):
    def test_operator_defined_networks_are_blocked(self):
        nets = netsafe._parse_extra_blocked("203.0.113.7, 198.51.100.0/24;2001:db8:1::/48, garbage")
        self.assertEqual(len(nets), 3)
        with patch.object(netsafe, "EXTRA_BLOCKED_NETS", nets):
            self.assertTrue(netsafe.ip_is_blocked("203.0.113.7"))
            self.assertFalse(netsafe.ip_is_blocked("93.184.216.34"))


class Resolve(unittest.TestCase):
    def setUp(self):
        netsafe.clear_dns_cache()
        self.addCleanup(netsafe.clear_dns_cache)

    def test_dns_error_fails_closed(self):
        with patch("socket.getaddrinfo", side_effect=socket.gaierror("nope")):
            with self.assertRaises(netsafe.BlockedAddressError):
                netsafe.resolve_public("dead.example.org", 80)

    def test_dns_timeout_fails_closed(self):
        def slow(*a, **k):
            time.sleep(1.0)
            return _info(PUBLIC_IP)
        with patch("socket.getaddrinfo", side_effect=slow):
            with self.assertRaises(netsafe.BlockedAddressError):
                netsafe.resolve_public("slow.example.org", 80, timeout=0.1)

    def test_mixed_answer_is_blocked(self):
        with patch("socket.getaddrinfo", return_value=_info(PUBLIC_IP) + _info("10.0.0.5")):
            with self.assertRaises(netsafe.BlockedAddressError):
                netsafe.resolve_public("mixed.example.org", 80)

    def test_name_resolving_to_the_docker_gateway_is_blocked(self):
        with patch("socket.getaddrinfo", return_value=_info("172.20.0.1")):
            with self.assertRaises(netsafe.BlockedAddressError):
                netsafe.resolve_public("gateway.example.org", 443)

    def test_ipv4_mapped_ipv6_answer_is_blocked(self):
        with patch("socket.getaddrinfo", return_value=_info("::ffff:172.20.0.1", socket.AF_INET6)):
            with self.assertRaises(netsafe.BlockedAddressError):
                netsafe.resolve_public("mapped.example.org", 443)

    def test_busy_dns_slots_are_not_remembered_as_a_failure(self):
        from unittest.mock import MagicMock
        slots = MagicMock()
        slots.acquire.side_effect = [False, True]
        with patch.object(netsafe, "_dns_slots", slots), patch("socket.getaddrinfo", return_value=_info(PUBLIC_IP)):
            with self.assertRaises(netsafe.DnsBusy):
                netsafe.resolve_public("busy.example.org", 443)
            # the very next try, with a free slot, works: nothing was cached against the name
            self.assertEqual(netsafe.resolve_public("busy.example.org", 443)[0][1], PUBLIC_IP)

    def test_one_lookup_is_cached_for_the_next_connection(self):
        with patch("socket.getaddrinfo", return_value=_info(PUBLIC_IP)) as m:
            for _ in range(5):
                netsafe.resolve_public("cached.example.org", 443)
            self.assertEqual(m.call_count, 1)


class _Handler(http.server.BaseHTTPRequestHandler):
    hits = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        type(self).hits.append(self.path)
        if self.path.startswith("/redirect-to-blocked"):
            self.send_response(302)
            self.send_header("Location", f"http://blocked.example.org:{self.server.server_address[1]}/secret")
            self.end_headers()
        elif self.path.startswith("/redirect-to-file"):
            self.send_response(302)
            self.send_header("Location", "file:///etc/passwd")
            self.end_headers()
        elif self.path.startswith("/big"):
            self.send_response(200)
            self.send_header("Content-Length", str(10 * 1024 * 1024))
            self.end_headers()
            try:
                self.wfile.write(b"x" * (10 * 1024 * 1024))
            except OSError:
                pass
        elif self.path.startswith("/endless"):
            self.send_response(200)
            self.end_headers()
            try:
                while True:
                    self.wfile.write(b"x" * 4096)
                    time.sleep(0.01)
            except OSError:
                pass
        elif self.path.startswith("/trickle"):
            self.send_response(200)
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.2)
            except OSError:
                pass
        else:
            body = b"hello " + self.path.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        data = self.rfile.read(n)
        type(self).hits.append("POST " + self.path)
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _KeepAliveOrigin(socketserver.ThreadingTCPServer):
    """An origin that ignores `Connection: close`: it answers with Content-Length and keeps the socket open
    (and records every request it gets on that socket)."""
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self):
        outer = self
        self.requests = []

        class H(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(3)
                buf = b""
                try:
                    while True:
                        d = self.request.recv(4096)
                        if not d:
                            return
                        buf += d
                        while b"\r\n\r\n" in buf:
                            head, _, buf = buf.partition(b"\r\n\r\n")
                            outer.requests.append(head.split(b"\r\n")[0].decode())
                            self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                except OSError:
                    return

        super().__init__(("127.0.0.1", 0), H)
        threading.Thread(target=self.serve_forever, daemon=True).start()


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def start_server():
    _Handler.hits = []
    srv = _Server(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class LocalNetwork(unittest.TestCase):
    """A real server on 127.0.0.1 that the test makes reachable under pub.example.org, while blocked.example.org
    resolves to a private address. Everything else is blocked as in production."""

    def setUp(self):
        netsafe.clear_dns_cache()
        self.srv = start_server()
        self.port = self.srv.server_address[1]
        real_blocked = netsafe.ip_is_blocked
        self._p = [
            patch.object(netsafe, "ip_is_blocked", side_effect=lambda ip: False if str(ip) == "127.0.0.1" else real_blocked(ip)),
            patch("socket.getaddrinfo", side_effect=self._gai),
        ]
        for p in self._p:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(netsafe.clear_dns_cache)

    _real_gai = staticmethod(socket.getaddrinfo)

    @classmethod
    def _gai(cls, host, port, *a, **k):
        if host == "pub.example.org":
            return _info("127.0.0.1")
        if host == "blocked.example.org":
            return _info("10.0.0.5")
        if host.replace(".", "").isdigit() or host == "localhost":
            return cls._real_gai(host, port, *a, **k)  # the test's own client talking to the local proxy
        raise socket.gaierror("unknown " + host)

    def url(self, path):
        return f"http://pub.example.org:{self.port}{path}"


class Fetch(LocalNetwork):
    def test_plain_fetch(self):
        self.assertEqual(netsafe.fetch(self.url("/a"), max_bytes=1000), b"hello /a")

    def test_redirect_to_a_private_address_is_not_followed(self):
        with self.assertRaises(urllib.error.URLError):
            netsafe.fetch(self.url("/redirect-to-blocked"), max_bytes=1000)
        self.assertEqual(_Handler.hits, ["/redirect-to-blocked"])  # nothing was requested from the second hop

    def test_redirect_to_a_non_http_url_is_refused(self):
        with self.assertRaises(urllib.error.HTTPError):
            netsafe.fetch(self.url("/redirect-to-file"), max_bytes=1000)

    def test_literal_private_addresses_are_blocked_without_a_request(self):
        for u in ("http://127.0.0.1/x", "http://172.20.0.1:8080/x", "http://[::1]/x", "http://[::ffff:10.0.0.1]/x",
                  "http://169.254.169.254/latest/meta-data/"):
            with self.assertRaises(urllib.error.URLError):
                netsafe.fetch(u, max_bytes=1000)

    def test_declared_size_over_the_cap_is_refused(self):
        with self.assertRaises(netsafe.ResponseTooLarge):
            netsafe.fetch(self.url("/big"), max_bytes=1024 * 1024)

    def test_endless_body_is_cut_at_the_cap(self):
        with self.assertRaises(netsafe.ResponseTooLarge):
            netsafe.fetch(self.url("/endless"), max_bytes=100_000, total_timeout=10)
        self.assertEqual(len(netsafe.fetch(self.url("/endless"), max_bytes=100_000, total_timeout=10, strict=False)), 100_000)

    def test_trickling_server_hits_the_total_deadline(self):
        started = time.monotonic()
        with self.assertRaises(netsafe.DeadlineExceeded):
            netsafe.fetch(self.url("/trickle"), max_bytes=1_000_000, total_timeout=1.5)
        self.assertLess(time.monotonic() - started, 5)

    def test_connection_goes_to_the_address_that_was_checked(self):
        """DNS rebinding: the first answer is public, any later one would be private. The fetch must use
        exactly one lookup and connect to that answer."""
        answers = [_info("127.0.0.1"), _info("10.0.0.5")]
        calls = []

        def gai(host, port, *a, **k):
            calls.append(host)
            return answers[min(len(calls) - 1, 1)]
        with patch("socket.getaddrinfo", side_effect=gai):
            self.assertEqual(netsafe.fetch(self.url("/a"), max_bytes=1000), b"hello /a")
        self.assertEqual(calls, ["pub.example.org"])


class ProxyTests(LocalNetwork):
    def _get_via(self, proxy_url, url):
        import urllib.request
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        return opener.open(url, timeout=10)

    def test_connect_and_get_to_a_public_host_work(self):
        with netsafe.SafeProxy() as proxy:
            with self._get_via(proxy.url, self.url("/viaproxy")) as r:
                self.assertEqual(r.read(), b"hello /viaproxy")

    def test_post_over_plain_http_works(self):
        import urllib.request
        with netsafe.SafeProxy() as proxy:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy.url}))
            with opener.open(urllib.request.Request(self.url("/p"), data=b"payload"), timeout=10) as r:
                self.assertEqual(r.read(), b"payload")

    def test_blocked_destinations_get_403_and_no_connection(self):
        with netsafe.SafeProxy() as proxy:
            for u in (f"http://blocked.example.org:{self.port}/x", "http://10.0.0.1:1/x", "http://172.20.0.1:8080/x",
                      "http://169.254.169.254/x"):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    self._get_via(proxy.url, u)
                self.assertEqual(cm.exception.code, 403, u)
            self.assertEqual(proxy.blocked, 4)
        self.assertEqual(_Handler.hits, [])

    def test_connect_to_a_blocked_destination_is_refused(self):
        with netsafe.SafeProxy() as proxy:
            s = socket.create_connection(("127.0.0.1", proxy.server_address[1]), timeout=5)
            s.sendall(b"CONNECT 172.20.0.1:8080 HTTP/1.1\r\nHost: 172.20.0.1:8080\r\n\r\n")
            self.assertIn(b"403", s.recv(100))
            s.close()

    def test_dns_failure_fails_closed(self):
        with netsafe.SafeProxy() as proxy:
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self._get_via(proxy.url, "http://nonexistent.example.org/x")
            self.assertEqual(cm.exception.code, 403)

    def test_redirect_inside_a_proxied_request_is_checked_again(self):
        with netsafe.SafeProxy() as proxy:
            # urllib follows the redirect through the same proxy, which refuses the second hop
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self._get_via(proxy.url, self.url("/redirect-to-blocked"))
            self.assertEqual(cm.exception.code, 403)

    def test_fetch_through_the_guard_proxy(self):
        self.assertEqual(netsafe.fetch(self.url("/g"), max_bytes=1000, upstream=""), b"hello /g")
        with self.assertRaises(urllib.error.URLError):
            netsafe.fetch(f"http://blocked.example.org:{self.port}/g", max_bytes=1000, upstream="")

    def test_one_request_per_plain_http_connection(self):
        """A client that reuses its connection (as urllib3 pools do) must not get a second request through to the
        first host, and must be told the connection is closing."""
        origin = _KeepAliveOrigin()
        self.addCleanup(origin.shutdown)
        self.addCleanup(origin.server_close)
        port = origin.server_address[1]
        with netsafe.SafeProxy() as proxy:
            s = socket.create_connection(("127.0.0.1", proxy.server_address[1]), timeout=5)
            s.sendall(f"GET http://pub.example.org:{port}/one HTTP/1.1\r\nHost: pub.example.org:{port}\r\nCookie: SID=secret\r\n\r\n".encode())
            data = b""
            while b"ok" not in data:
                data += s.recv(4096)
            self.assertIn(b"Connection: close", data)
            self.assertNotIn(b"keep-alive", data.lower())
            # the same socket, a second request for another host, carrying a cookie meant for it
            s.sendall(b"GET http://www.youtube.com/watch?v=x HTTP/1.1\r\nHost: www.youtube.com\r\nCookie: SID=secret\r\n\r\n")
            s.settimeout(1.0)
            try:
                tail = s.recv(4096)
            except OSError:
                tail = b""
            self.assertEqual(tail, b"", "the second request was answered or forwarded")
            s.close()
        self.assertEqual(origin.requests, [f"GET /one HTTP/1.1"])

    def test_request_body_is_forwarded_up_to_content_length_only(self):
        origin = _KeepAliveOrigin()
        self.addCleanup(origin.shutdown)
        self.addCleanup(origin.server_close)
        port = origin.server_address[1]
        with netsafe.SafeProxy() as proxy:
            s = socket.create_connection(("127.0.0.1", proxy.server_address[1]), timeout=5)
            s.sendall(f"POST http://pub.example.org:{port}/p HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\n\r\nhelloGET http://evil/ HTTP/1.1\r\n\r\n".encode())
            data = b""
            while b"ok" not in data:
                data += s.recv(4096)
            s.close()
        self.assertEqual(origin.requests, ["POST /p HTTP/1.1"])

    def test_malformed_request_lines_are_refused(self):
        with netsafe.SafeProxy() as proxy:
            for line in (b"GE\nX-Injected: 1 http://pub.example.org:81/ HTTP/1.1\r\n\r\n", b"get http://pub.example.org:81/ HTTP/1.1\r\n\r\n",
                         b"GET http://pub.example.org:81/ HTTP/2\r\n\r\n", b"GET http://pub.example.org:81/\x00 HTTP/1.1\r\n\r\n"):
                self.assertIn(b"400", self._raw(proxy, line), line)

    def test_chunked_request_bodies_are_refused(self):
        with netsafe.SafeProxy() as proxy:
            s = socket.create_connection(("127.0.0.1", proxy.server_address[1]), timeout=5)
            s.sendall(b"POST http://pub.example.org:1234/p HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n")
            self.assertIn(b"400", s.recv(100))
            s.close()

    def _raw(self, proxy, data, read=True, timeout=5):
        c = socket.create_connection(("127.0.0.1", proxy.server_address[1]), timeout=timeout)
        c.sendall(data)
        out = c.recv(4096) if read else b""
        c.close()
        return out

    def test_ambiguous_requests_are_refused(self):
        """Anything another parser could read differently is refused instead of forwarded."""
        origin = _KeepAliveOrigin()
        self.addCleanup(origin.shutdown)
        self.addCleanup(origin.server_close)
        port = origin.server_address[1]
        base = f"POST http://pub.example.org:{port}/p HTTP/1.1\r\n"
        bad = [
            base + "Content-Length: 0\r\nContent-Length: 20\r\n\r\n",
            base + "Content-Length: +5\r\n\r\nhello",
            base + "Content-Length: 5_0\r\n\r\n",
            base + "Content-Length: -1\r\n\r\n",
            base + "X-A: a\nTransfer-Encoding: chunked\r\n\r\n",
            base + "Content-Length: 5\r\n folded: value\r\n\r\nhello",
            base + "Content-Length : 5\r\n\r\nhello",
            base + "no colon here\r\n\r\n",
            base + "Transfer-Encoding : chunked\r\n\r\n",
        ]
        with netsafe.SafeProxy() as proxy:
            for req in bad:
                self.assertIn(b"400", self._raw(proxy, req.encode("latin-1")), req)
        self.assertEqual(origin.requests, [])

    def test_host_header_is_the_validated_host(self):
        seen = []

        class H(socketserver.BaseRequestHandler):
            def handle(self):
                data = self.request.recv(4096)
                seen.append(data.decode("latin-1"))
                self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        port = srv.server_address[1]
        with netsafe.SafeProxy() as proxy:
            self._raw(proxy, f"GET http://pub.example.org:{port}/x HTTP/1.1\r\nHost: internal.corp\r\nX-Keep: 1\r\n\r\n".encode())
        self.assertIn(f"Host: pub.example.org:{port}", seen[0])
        self.assertNotIn("internal.corp", seen[0])
        self.assertIn("X-Keep: 1", seen[0])

    def test_slow_drip_response_head_does_not_hold_the_slot(self):
        class H(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.recv(4096)
                try:
                    for _ in range(50):
                        self.request.sendall(b"X")
                        time.sleep(0.3)
                except OSError:
                    pass
        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        port = srv.server_address[1]
        with patch.object(netsafe, "RESPONSE_HEAD_DEADLINE", 1.0), netsafe.SafeProxy(max_conns=1) as proxy:
            started = time.monotonic()
            out = self._raw(proxy, f"GET http://pub.example.org:{port}/x HTTP/1.1\r\n\r\n".encode(), timeout=10)
            self.assertIn(b"502", out)
            self.assertLess(time.monotonic() - started, 4)
            # the single slot is free again
            self.assertIn(b"502", self._raw(proxy, f"GET http://pub.example.org:{port}/x HTTP/1.1\r\n\r\n".encode(), timeout=10))

    def test_interim_response_and_final_answer_in_one_packet(self):
        class H(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.recv(4096)
                self.request.sendall(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\nConnection: keep-alive\r\nContent-Length: 2\r\n\r\nok")
                time.sleep(0.3)
        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        port = srv.server_address[1]
        with netsafe.SafeProxy() as proxy:
            c = socket.create_connection(("127.0.0.1", proxy.server_address[1]), timeout=5)
            c.sendall(f"GET http://pub.example.org:{port}/x HTTP/1.1\r\n\r\n".encode())
            data = b""
            while data.count(b"ok") < 1:
                chunk = c.recv(4096)
                if not chunk:
                    break
                data += chunk
            c.close()
        self.assertEqual(data.count(b"HTTP/1.1"), 1, "interim answers are not passed on")
        self.assertNotIn(b"100 Continue", data)
        self.assertEqual(data.count(b"Connection: close"), 1)
        self.assertNotIn(b"keep-alive", data)
        self.assertTrue(data.endswith(b"\r\n\r\nok"))

    def test_protocol_switch_is_only_relayed_when_the_client_asked(self):
        class H(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.recv(4096)
                self.request.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: x\r\n\r\n")
                time.sleep(0.3)
        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        port = srv.server_address[1]
        with netsafe.SafeProxy() as proxy:
            self.assertIn(b"502", self._raw(proxy, f"GET http://pub.example.org:{port}/x HTTP/1.1\r\n\r\n".encode()))
            self.assertIn(b"101", self._raw(proxy, f"GET http://pub.example.org:{port}/x HTTP/1.1\r\nUpgrade: x\r\n\r\n".encode()))

    def test_busy_dns_is_a_503_not_a_block(self):
        with netsafe.SafeProxy() as proxy:
            with patch.object(netsafe, "resolve_public", side_effect=netsafe.DnsBusy("DNS busy")):
                self.assertIn(b"503", self._raw(proxy, b"CONNECT media.example.org:443 HTTP/1.1\r\n\r\n"))
            self.assertEqual(proxy.blocked, 0)

    def test_bad_ports_do_not_crash_the_handler(self):
        with netsafe.SafeProxy() as proxy:
            for target in (b"CONNECT pub.example.org:99999 HTTP/1.1\r\n\r\n", b"CONNECT pub.example.org:abc HTTP/1.1\r\n\r\n",
                           b"GET http://pub.example.org:99999/ HTTP/1.1\r\n\r\n"):
                s = socket.create_connection(("127.0.0.1", proxy.server_address[1]), timeout=5)
                s.sendall(target)
                self.assertIn(b"502", s.recv(100))
                s.close()

    def test_slots_limit_concurrent_connections(self):
        with netsafe.SafeProxy(max_conns=1) as proxy:
            first = socket.create_connection(("127.0.0.1", proxy.server_address[1]), timeout=5)
            first.sendall(b"CONNECT pub.example.org:%d HTTP/1.1\r\n\r\n" % self.port)
            self.assertIn(b"200", first.recv(100))
            second = socket.create_connection(("127.0.0.1", proxy.server_address[1]), timeout=5)
            self.assertIn(b"503", second.recv(100))
            first.close()
            second.close()

    def test_unsupported_upstream_scheme_raises_and_leaves_no_socket(self):
        with self.assertRaises(ValueError):
            netsafe.local_proxy_url("ftp://proxy.example:21")
        with self.assertRaises(ValueError):
            netsafe.SafeProxy("https://proxy.example:443")


class LoopbackIsBlocked(unittest.TestCase):
    def test_proxy_refuses_loopback_with_the_real_rules(self):
        srv = start_server()
        self.addCleanup(srv.shutdown)
        import urllib.request
        with netsafe.SafeProxy() as proxy:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy.url}))
            with self.assertRaises(urllib.error.HTTPError) as cm:
                opener.open(f"http://127.0.0.1:{srv.server_address[1]}/secret", timeout=5)
            self.assertEqual(cm.exception.code, 403)
        self.assertEqual(_Handler.hits, [])

    def test_fetch_refuses_loopback_with_the_real_rules(self):
        srv = start_server()
        self.addCleanup(srv.shutdown)
        with self.assertRaises(urllib.error.URLError):
            netsafe.fetch(f"http://127.0.0.1:{srv.server_address[1]}/secret", max_bytes=100)
        self.assertEqual(_Handler.hits, [])


class FakeUpstreamHttpProxy(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self):
        outer = self

        class H(socketserver.BaseRequestHandler):
            def handle(self):
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = self.request.recv(4096)
                    if not chunk:
                        return
                    data += chunk
                outer.requests.append(data.split(b"\r\n\r\n")[0].decode("latin-1"))
                first = data.split(b"\r\n")[0].decode()
                if first.startswith("CONNECT"):
                    self.request.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                    # then behave like an echo of a tiny HTTP answer after the client's request
                    got = b""
                    self.request.settimeout(5)
                    try:
                        while b"\r\n\r\n" not in got:
                            got += self.request.recv(4096)
                    except OSError:
                        return
                    body = b"upstream-connect"
                    self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(body), body))
                else:
                    body = b"upstream-plain"
                    self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(body), body))

        self.requests = []
        super().__init__(("127.0.0.1", 0), H)
        threading.Thread(target=self.serve_forever, daemon=True).start()


class UpstreamChaining(unittest.TestCase):
    def setUp(self):
        netsafe.clear_dns_cache()
        self.addCleanup(netsafe.clear_dns_cache)
        real = socket.getaddrinfo
        p = patch("socket.getaddrinfo", side_effect=lambda host, *a, **k: real(host, *a, **k) if host.replace(".", "").isdigit() else _info(PUBLIC_IP))
        p.start()
        self.addCleanup(p.stop)

    def test_http_upstream_is_told_the_validated_ip_not_the_name(self):
        up = FakeUpstreamHttpProxy()
        self.addCleanup(up.shutdown)
        url = f"http://user:pa%24s@127.0.0.1:{up.server_address[1]}"
        with netsafe.SafeProxy(url) as proxy:
            import urllib.request
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy.url}))
            with opener.open("http://media.example.org/x", timeout=10) as r:
                self.assertEqual(r.read(), b"upstream-plain")
        head = up.requests[0]
        self.assertTrue(head.startswith(f"GET http://{PUBLIC_IP}:80/x HTTP/1.1"), head)
        self.assertIn("Proxy-Authorization: Basic ", head)
        self.assertIn("Host: media.example.org", head)

    def test_http_upstream_connect_uses_the_ip(self):
        up = FakeUpstreamHttpProxy()
        self.addCleanup(up.shutdown)
        with netsafe.SafeProxy(f"http://127.0.0.1:{up.server_address[1]}") as proxy:
            s = socket.create_connection(("127.0.0.1", proxy.server_address[1]), timeout=5)
            s.sendall(b"CONNECT media.example.org:443 HTTP/1.1\r\n\r\n")
            self.assertIn(b"200", s.recv(100))
            s.sendall(b"GET / HTTP/1.1\r\nHost: media.example.org\r\n\r\n")
            self.assertIn(b"upstream-connect", s.recv(1000))
            s.close()
        self.assertTrue(up.requests[0].startswith(f"CONNECT {PUBLIC_IP}:443 HTTP/1.1"), up.requests[0])

    def test_upstream_tunnel_tries_the_next_address_when_one_fails(self):
        """Names are resolved by the bot now: an unreachable first address (often IPv6) must not fail the request."""
        up = FakeUpstreamHttpProxy()
        self.addCleanup(up.shutdown)
        answers = _info("2606:4700:4700::1111", socket.AF_INET6) + _info(PUBLIC_IP)
        real = socket.getaddrinfo
        with patch("socket.getaddrinfo", side_effect=lambda host, *a, **k: real(host, *a, **k) if host.replace(".", "").isdigit() else answers):
            with netsafe.SafeProxy(f"http://127.0.0.1:{up.server_address[1]}") as proxy:
                s = socket.create_connection(("127.0.0.1", proxy.server_address[1]), timeout=5)
                s.sendall(b"CONNECT media.example.org:443 HTTP/1.1\r\n\r\n")
                self.assertIn(b"200", s.recv(100))
                s.close()
        self.assertTrue(up.requests[0].startswith(f"CONNECT {PUBLIC_IP}:443"), up.requests)  # IPv4 first

    def test_socks5_upstream(self):
        seen = {}

        class Socks(socketserver.BaseRequestHandler):
            def handle(self):
                r = self.request
                r.recv(3)  # version, nmethods, methods (no auth)
                r.sendall(b"\x05\x00")
                hdr = r.recv(4)
                seen["atyp"] = hdr[3]
                addr = r.recv(4)
                port = int.from_bytes(r.recv(2), "big")
                seen["dest"] = (socket.inet_ntoa(addr), port)
                r.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
                got = r.recv(4096)
                seen["request"] = got.split(b"\r\n")[0]
                body = b"via-socks"
                r.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(body), body))

        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Socks)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        with netsafe.SafeProxy(f"socks5://127.0.0.1:{srv.server_address[1]}") as proxy:
            import urllib.request
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy.url}))
            with opener.open("http://media.example.org/y", timeout=10) as r:
                self.assertEqual(r.read(), b"via-socks")
        self.assertEqual(seen["dest"], (PUBLIC_IP, 80))
        self.assertEqual(seen["atyp"], 1)  # an IPv4 address, not a host name
        self.assertEqual(seen["request"], b"GET /y HTTP/1.1")


if __name__ == "__main__":
    unittest.main()
