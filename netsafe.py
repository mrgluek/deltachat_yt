"""Network safety helpers (modelled on the netsafe module of deltachat_webpreview 2.33.0).

Everything that fetches an address chosen by a chat user goes through here:

* ``ip_is_blocked`` / ``static_host_blocked``: which destinations are never allowed
  (private, loopback, link-local, CGNAT 100.64.0.0/10, Docker and every other non-global range,
  IPv4-mapped / NAT64 / 6to4 forms of those).
* ``safe_create_connection`` and ``SafeHTTPHandler`` / ``SafeHTTPSHandler``: resolve the host
  once, validate every address and connect to the validated IP (no second lookup, so DNS
  rebinding cannot swap the address). A DNS error blocks the request (fail closed). TLS still
  uses the original host name for SNI and certificate checks. Redirects are followed by urllib
  through the same handlers, so every hop is validated.
* ``fetch`` / ``read_limited``: read a response body with a byte cap and a wall-clock deadline.
* ``SafeProxy`` / ``local_proxy_url``: a small local forward proxy (CONNECT and plain HTTP, any
  method) that applies the same rules and can chain to a configured upstream proxy (http or
  socks5). yt-dlp, ffmpeg and urllib-with-proxy are pointed at it, so every request they make,
  including redirects and later hops, is resolved, validated and pinned here.
"""
import base64
import http.client
import ipaddress
import logging
import os
import re
import selectors
import socket
import socketserver
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import weakref

logger = logging.getLogger("yt_bot")


class BlockedAddressError(OSError):
    """The destination is not a public internet address (or could not be verified)."""


class ResponseTooLarge(OSError):
    """A response body went over the byte cap."""


class DnsBusy(BlockedAddressError):
    """All DNS lookup slots are in use: refused now, but not remembered as a failure of the name."""


class DeadlineExceeded(OSError):
    """A response was not finished before the total deadline."""


_BLOCKED_NETS = [ipaddress.ip_network(n) for n in (
    # IPv4
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16",
    "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
    # IPv6
    "::/96", "::ffff:0:0:0/96", "::1/128", "64:ff9b:1::/48", "100::/64", "2001::/23", "2001:db8::/32",
    "2002::/16", "3fff::/20", "fc00::/7", "fe80::/10", "fec0::/10", "ff00::/8",
)]


def _embedded_v4(ip):
    """IPv4 address hidden inside an IPv6 one (mapped, NAT64), or None."""
    if ip.version != 6:
        return None
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip in ipaddress.ip_network("64:ff9b::/96"):
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def _parse_extra_blocked(value: str) -> list:
    nets = []
    for part in (value or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            logger.error(f"BLOCKED_NETS: ignoring {part!r} (not an address or network)")
    return nets


# Addresses the code cannot know but the operator does: the host's own public IPs, other services on
# the provider network. From the environment (BLOCKED_NETS="203.0.113.7,2001:db8::/32").
EXTRA_BLOCKED_NETS = _parse_extra_blocked(os.environ.get("BLOCKED_NETS", ""))


def ip_is_blocked(ip) -> bool:
    """True for every address that is not a normal public internet address."""
    if isinstance(ip, str):
        try:
            ip = ipaddress.ip_address(ip.strip("[]").split("%", 1)[0])
        except ValueError:
            return True
    inner = _embedded_v4(ip)
    if inner is not None:
        return ip_is_blocked(inner)
    if not ip.is_global:
        return True
    if any(ip in net for net in EXTRA_BLOCKED_NETS if net.version == ip.version):
        return True
    return any(ip in net for net in _BLOCKED_NETS if net.version == ip.version)


def port_is_allowed(port: int) -> bool:
    """HTTP and HTTPS ports, and unprivileged ports. Refuses the well-known service ports below 1024
    (SMTP, SSH, ...) so a media URL cannot be used to talk another protocol to a public host."""
    return port in (80, 443) or 1024 <= port <= 65535


def is_exempt(host: str) -> bool:  # no exemptions in this bot; kept so the rules read like the original
    return False


_STATIC_BAD_HOSTS = ("localhost", "example", "example.com", "example.org", "example.net", "example.edu")
_LOCAL_SUFFIXES = (".local", ".lan", ".home", ".internal", ".onion", ".test", ".invalid", ".localhost",
                   ".localdomain", ".corp", ".intranet", ".private", ".home.arpa")


def static_host_blocked(host: str | None, block_example: bool = True) -> bool:
    """Checks that need no DNS: literal IPs, local-looking names, single-label names."""
    if not host:
        return True
    host = host.lower().rstrip(".")
    if is_exempt(host):
        return False
    if (block_example and host in _STATIC_BAD_HOSTS) or host in ("localhost",) or host.endswith(_LOCAL_SUFFIXES):
        return True
    bare = host.strip("[]")
    try:
        ip = ipaddress.ip_address(bare.split("%", 1)[0])
    except ValueError:
        # Names that look like numbers ("2130706433", "0x7f.1") are parsed by some resolvers
        # as IP addresses: refuse anything with no letters besides hex prefixes.
        if "." not in host:
            return True
        labels = host.split(".")
        if all(l.isdigit() or l.lower().startswith("0x") for l in labels):
            return True
        return False
    return ip_is_blocked(ip)


# DNS ---------------------------------------------------------------------------------------

DNS_TIMEOUT = 5.0
_DNS_CACHE_TTL = 60.0
_DNS_NEG_TTL = 30.0
_dns_cache: dict[tuple[str, int], tuple[float, list]] = {}
_dns_neg: dict[tuple[str, int], float] = {}
_dns_cache_lock = threading.Lock()
_dns_slots = threading.BoundedSemaphore(32)  # lookups in flight (a stuck lookup keeps its slot until it ends)
dns_lookups = 0  # counter used by the load tests


def _getaddrinfo(host, port):
    return socket.getaddrinfo(host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM)


def _lookup_with_timeout(host, port, timeout):
    if not _dns_slots.acquire(timeout=2.0):
        raise DnsBusy("DNS busy")
    box = {}
    done = threading.Event()

    def run():
        try:
            box["r"] = _getaddrinfo(host, port)
        except BaseException as e:  # noqa: BLE001
            box["e"] = e
        finally:
            _dns_slots.release()
            done.set()
    threading.Thread(target=run, name="dns", daemon=True).start()
    if not done.wait(timeout):
        raise BlockedAddressError(f"DNS timeout for {host}")
    if "e" in box:
        raise BlockedAddressError(f"DNS error for {host}: {box['e']}")
    return box["r"]


def resolve_public(host: str, port: int, timeout: float = DNS_TIMEOUT) -> list[tuple]:
    """Resolve host once and return [(family, ip_str)] with every address validated.

    Raises BlockedAddressError if the name is blocked, does not resolve, resolves to nothing
    allowed, or resolves to even one blocked address (a mixed answer is a rebinding signal).
    """
    global dns_lookups
    if not port_is_allowed(port):
        raise BlockedAddressError(f"port {port} is not allowed")
    host = host.strip("[]").rstrip(".")
    exempt = is_exempt(host)
    try:
        literal = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        literal = None
    if literal is not None:
        if not exempt and ip_is_blocked(literal):
            raise BlockedAddressError(f"blocked address {literal}")
        return [(socket.AF_INET6 if literal.version == 6 else socket.AF_INET, str(literal))]
    if static_host_blocked(host, block_example=False):  # example.* is only a heuristic of the early URL check
        raise BlockedAddressError(f"blocked host {host}")
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError as e:
        raise BlockedAddressError(f"invalid host name: {e}")
    key = (ascii_host, port)
    now = time.monotonic()
    with _dns_cache_lock:
        hit = _dns_cache.get(key)
        if hit and now - hit[0] < _DNS_CACHE_TTL:
            return list(hit[1])
        if now - _dns_neg.get(key, -1e9) < _DNS_NEG_TTL:
            raise BlockedAddressError(f"DNS failed recently for {ascii_host}")
    dns_lookups += 1
    try:
        infos = _lookup_with_timeout(ascii_host, port, timeout)
    except DnsBusy:
        raise
    except BlockedAddressError:
        with _dns_cache_lock:
            if len(_dns_neg) > 512:
                _dns_neg.clear()
            _dns_neg[key] = now
        raise
    out = []
    for family, _t, _p, _c, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0].split("%", 1)[0])
        if not exempt and ip_is_blocked(ip):
            raise BlockedAddressError(f"{ascii_host} resolves to a blocked address")
        out.append((family, sockaddr[0]))
    if not out:
        raise BlockedAddressError(f"no address for {ascii_host}")
    with _dns_cache_lock:
        if len(_dns_cache) > 512:
            _dns_cache.clear()
        _dns_cache[key] = (now, out)
    return list(out)


def clear_dns_cache():
    with _dns_cache_lock:
        _dns_cache.clear()
        _dns_neg.clear()


def connect_validated(host: str, port: int, timeout=None, source_address=None) -> socket.socket:
    """Open a TCP connection to a validated address of host (no second lookup)."""
    addrs = resolve_public(host, port)
    last_err = None
    for family, ip in addrs:
        sock = None
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
            if timeout is not None and timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect((ip, port))
            return sock
        except OSError as e:
            last_err = e
            if sock is not None:
                sock.close()
    raise last_err or BlockedAddressError(f"cannot connect to {host}")


def safe_create_connection(address, timeout=None, source_address=None):
    """Drop-in for socket.create_connection used by the HTTP(S) connection classes."""
    host, port = address
    return connect_validated(host, port, timeout, source_address)


# Wall-clock limits on sockets ----------------------------------------------------------------
# urllib's timeout is per socket read, so a server that sends one byte at a time can hold a
# request in connect, TLS or the header phase forever. Every socket opened here is registered with
# a deadline and a reaper thread shuts it down when the deadline passes.
HEADER_DEADLINE = 20.0   # seconds from connect start until the response headers are complete
TOTAL_DEADLINE = 90.0    # seconds from connect start until the socket is closed, whatever happens
_limits = threading.local()
_registry: dict[int, tuple] = {}
_registry_lock = threading.Lock()
_reaper_started = False
reaped = 0  # counter used by the tests


class limits:
    """with netsafe.limits(header=10, total=200): ... sets the deadlines for sockets opened by this thread."""
    def __init__(self, header=None, total=None):
        self.header, self.total = header, total

    def __enter__(self):
        self._old = (getattr(_limits, "header", None), getattr(_limits, "total", None))
        _limits.header, _limits.total = self.header, self.total

    def __exit__(self, *exc):
        _limits.header, _limits.total = self._old


def _register(sock, deadline):
    global _reaper_started
    with _registry_lock:
        _registry[id(sock)] = (weakref.ref(sock), deadline)
        if not _reaper_started:
            _reaper_started = True
            threading.Thread(target=_reaper, name="socket-reaper", daemon=True).start()


def _unregister(sock):
    with _registry_lock:
        _registry.pop(id(sock), None)


def _reaper():
    global reaped
    while True:
        time.sleep(0.5)
        now = time.monotonic()
        victims = []
        with _registry_lock:
            for key, (ref, deadline) in list(_registry.items()):
                sock = ref()
                if sock is None:
                    del _registry[key]
                elif deadline <= now:
                    del _registry[key]
                    victims.append(sock)
        for sock in victims:
            reaped += 1
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _deadlines():
    start = time.monotonic()
    header = getattr(_limits, "header", None) or HEADER_DEADLINE
    total = getattr(_limits, "total", None) or TOTAL_DEADLINE
    return start, start + header, start + max(total, header)


def deadline_create_connection(address, timeout=None, source_address=None):
    """socket.create_connection that also registers the wall-clock deadlines (no address check:
    used for the configured upstream proxies)."""
    kw = {} if timeout is None else {"timeout": timeout}
    sock = socket.create_connection(address, source_address=source_address, **kw)
    _register(sock, _deadlines()[1])
    return sock


def _make_connection_classes(create):
    class Conn(http.client.HTTPConnection):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._create_connection = create
            self._total_deadline = None

        def connect(self):
            start, header_dl, total_dl = _deadlines()
            self._total_deadline = total_dl
            super().connect()
            if self.sock is not None:
                _register(self.sock, header_dl)

        def getresponse(self):
            resp = super().getresponse()
            if self.sock is not None and self._total_deadline is not None:
                _register(self.sock, self._total_deadline)  # headers are in: the body gets the total limit
            return resp

        def close(self):
            if self.sock is not None:
                _unregister(self.sock)
            super().close()

    class SConn(http.client.HTTPSConnection):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._create_connection = create
            self._total_deadline = None

        def connect(self):
            start, header_dl, total_dl = _deadlines()
            self._total_deadline = total_dl
            http.client.HTTPConnection.connect(self)  # TCP (validated) and, for proxies, CONNECT
            raw = self.sock
            server_hostname = self._tunnel_host or self.host
            # Handshake after registering the wrapped socket, so a stalled handshake is covered too
            self.sock = self._context.wrap_socket(raw, server_hostname=server_hostname, do_handshake_on_connect=False)
            _register(self.sock, header_dl)
            self.sock.do_handshake()

        def getresponse(self):
            resp = http.client.HTTPSConnection.getresponse(self)
            if self.sock is not None and self._total_deadline is not None:
                _register(self.sock, self._total_deadline)
            return resp

        def close(self):
            if self.sock is not None:
                _unregister(self.sock)
            super().close()
    return Conn, SConn


SafeHTTPConnection, SafeHTTPSConnection = _make_connection_classes(safe_create_connection)
DeadlineHTTPConnection, DeadlineHTTPSConnection = _make_connection_classes(deadline_create_connection)


class SafeHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(SafeHTTPConnection, req)


class SafeHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(SafeHTTPSConnection, req, context=self._context)


class DeadlineHTTPHandler(urllib.request.HTTPHandler):
    """For requests that go to a configured proxy: no address check on the proxy, deadlines only."""
    def http_open(self, req):
        return self.do_open(DeadlineHTTPConnection, req)


class DeadlineHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(DeadlineHTTPSConnection, req, context=self._context)


# Bodies ------------------------------------------------------------------------------------

def read_limited(response, max_bytes: int, deadline: float | None = None, chunk: int = 64 * 1024,
                 strict: bool = True) -> bytes:
    """Read at most max_bytes from a response, giving up at the monotonic time `deadline`.

    strict=True raises ResponseTooLarge when the body is longer than max_bytes (or the
    declared Content-Length is); strict=False returns the first max_bytes (for previews that
    only need the head of a page). A passed deadline always raises DeadlineExceeded.
    """
    try:
        declared = int(response.headers.get("Content-Length", "") or -1)
    except (ValueError, AttributeError):
        declared = -1
    if strict and declared > max_bytes:
        raise ResponseTooLarge(f"body of {declared} bytes exceeds the {max_bytes} byte limit")
    buf = bytearray()
    real = isinstance(response, http.client.HTTPResponse)
    # read1 returns after one socket read, so the deadline is checked every few KB even when a
    # server trickles bytes; read(n) on a buffered stream would wait for n bytes first.
    reader = response.read1 if real else response.read
    while len(buf) <= max_bytes:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DeadlineExceeded("download took too long")
            _shrink_socket_timeout(response, remaining)
        want = min(chunk, max_bytes + 1 - len(buf))
        part = reader(want)
        if not part:
            break
        buf += part
        if not real and len(part) < want:
            break  # file-like objects (and test doubles) give a short read only at the end
    if len(buf) > max_bytes:
        if strict:
            raise ResponseTooLarge(f"body exceeds the {max_bytes} byte limit")
        del buf[max_bytes:]
    return bytes(buf)


def _shrink_socket_timeout(response, remaining: float):
    """Best effort: make the next blocking read wait no longer than the time left."""
    try:
        sock = response.fp.raw._sock
        cur = sock.gettimeout()
        want = max(0.5, remaining)
        if cur is None or cur > want:
            sock.settimeout(want)
    except Exception:
        pass




# Fetching -----------------------------------------------------------------------------------

MAX_REDIRECTS = 5


class _LimitedRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme.lower() not in ("http", "https"):
            raise urllib.error.HTTPError(req.full_url, code, "redirect to a non-http URL", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_opener(upstream: str | None = None) -> urllib.request.OpenerDirector:
    """An opener whose every connection (and every redirect hop) is validated and pinned.

    ``upstream=None`` connects directly. ``upstream=""`` or a proxy URL (http or socks5) sends the
    requests to the local filtering proxy for that upstream instead; the proxy validates.
    """
    opener = urllib.request.OpenerDirector()
    if upstream is not None:
        local = local_proxy_url(upstream or None)
        opener.add_handler(urllib.request.ProxyHandler({"http": local, "https": local}))
        opener.add_handler(DeadlineHTTPHandler())
        opener.add_handler(DeadlineHTTPSHandler())
    else:
        opener.add_handler(SafeHTTPHandler())
        opener.add_handler(SafeHTTPSHandler())
    for h in (_LimitedRedirectHandler(), urllib.request.HTTPDefaultErrorHandler(),
              urllib.request.HTTPErrorProcessor(), urllib.request.UnknownHandler()):
        opener.add_handler(h)
    return opener


def fetch(url: str, *, max_bytes: int, total_timeout: float = 20.0, headers: dict | None = None,
          data: bytes | None = None, upstream: str | None = None, strict: bool = True) -> bytes:
    """GET (or POST with data) a URL chosen by someone else: validated, pinned, capped, time-limited.

    Raises BlockedAddressError, ResponseTooLarge, DeadlineExceeded or urllib errors.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise BlockedAddressError("only http(s) URLs are fetched")
    deadline = time.monotonic() + total_timeout
    req = urllib.request.Request(url, data=data, headers=headers or {})
    opener = build_opener(upstream)
    with limits(header=min(total_timeout, HEADER_DEADLINE), total=total_timeout + 5):
        with opener.open(req, timeout=min(10.0, total_timeout)) as resp:
            return read_limited(resp, max_bytes, deadline=deadline, strict=strict)


# Local filtering forward proxy ----------------------------------------------------------------

def _split_hostport(target: str, default_port: int):
    if target.startswith("["):
        host, _, rest = target[1:].partition("]")
        port = int(rest[1:]) if rest.startswith(":") and rest[1:] else default_port
        return host, port
    if target.count(":") == 1:
        host, port = target.split(":")
        return host, int(port) if port else default_port
    return target, default_port


def _recvn(sock, n):
    buf = b""
    while len(buf) < n:
        d = sock.recv(n - len(buf))
        if not d:
            raise OSError("upstream closed the connection")
        buf += d
    return buf


def _socks5_connect(sock, ip: str, port: int, user: str | None, password: str | None):
    """SOCKS5 CONNECT to a validated IP through an already connected socket."""
    methods = b"\x00\x02" if user is not None else b"\x00"
    sock.sendall(b"\x05" + bytes([len(methods)]) + methods)
    ver, method = _recvn(sock, 2)
    if ver != 5:
        raise OSError("not a SOCKS5 proxy")
    if method == 2:
        u, p = (user or "").encode(), (password or "").encode()
        if len(u) > 255 or len(p) > 255:
            raise OSError("SOCKS5 credentials too long")
        sock.sendall(b"\x01" + bytes([len(u)]) + u + bytes([len(p)]) + p)
        if _recvn(sock, 2)[1] != 0:
            raise OSError("SOCKS5 login refused")
    elif method != 0:
        raise OSError("SOCKS5 method refused")
    addr = ipaddress.ip_address(ip)
    atyp = b"\x01" if addr.version == 4 else b"\x04"
    sock.sendall(b"\x05\x01\x00" + atyp + addr.packed + port.to_bytes(2, "big"))
    head = _recvn(sock, 4)
    if head[1] != 0:
        raise OSError(f"SOCKS5 connect refused (code {head[1]})")
    if head[3] == 1:
        _recvn(sock, 4 + 2)
    elif head[3] == 4:
        _recvn(sock, 16 + 2)
    elif head[3] == 3:
        _recvn(sock, _recvn(sock, 1)[0] + 2)


def parse_upstream(upstream: str | None):
    """(kind, host, port, user, password) for a configured proxy URL; ValueError if unsupported."""
    if not upstream:
        return None
    u = urllib.parse.urlsplit(upstream)
    scheme = (u.scheme or "").lower()
    if scheme == "http":
        kind, default_port = "http", 8080
    elif scheme in ("socks5", "socks5h", "socks"):
        kind, default_port = "socks5", 1080
    else:
        raise ValueError(f"unsupported proxy scheme {scheme!r} (use http:// or socks5://)")
    if not u.hostname:
        raise ValueError("proxy URL has no host")
    user = urllib.parse.unquote(u.username) if u.username is not None else None
    pw = urllib.parse.unquote(u.password or "") if u.username is not None else None
    return kind, u.hostname, u.port or default_port, user, pw


def _check_port(port: int) -> int:
    if not 0 < port < 65536:
        raise ValueError(f"bad port {port}")
    return port


MAX_PROXY_REQUEST_BODY = 8 * 1024 * 1024
RESPONSE_HEAD_DEADLINE = 30.0
_HOP_HEADERS = ("proxy-connection", "connection", "proxy-authorization", "keep-alive")


class _ProxyHandler(socketserver.BaseRequestHandler):
    def handle(self):
        srv = self.server
        client = self.request
        remote = None
        if not srv.slots.acquire(blocking=False):
            try:
                client.sendall(b"HTTP/1.1 503 Busy\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            return
        try:
            client.settimeout(10)
            head = b""
            while b"\r\n\r\n" not in head:
                data = client.recv(8192)
                if not data:
                    return
                head += data
                if len(head) > 65536:
                    client.sendall(b"HTTP/1.1 431 Too Large\r\nConnection: close\r\n\r\n")
                    return
            header_block, _, leftover = head.partition(b"\r\n\r\n")
            lines = header_block.decode("latin-1").split("\r\n")
            parts = lines[0].split(" ")
            if len(parts) != 3:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                return
            method, target, version = parts
            if not re.fullmatch(r"[A-Z]{3,10}", method) or version not in ("HTTP/1.1", "HTTP/1.0") or any(c in target for c in "\r\n\0 "):
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                return
            try:
                if method == "CONNECT":
                    host, port = _split_hostport(target, 443)
                    remote = self._tunnel(host, _check_port(port))
                    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    if leftover:
                        remote.sendall(leftover)
                    self._pump(client, remote)
                else:
                    u = urllib.parse.urlsplit(target)
                    if u.scheme != "http" or not u.hostname:
                        raise BlockedAddressError("only absolute http:// URLs are proxied")
                    host, port = u.hostname, _check_port(u.port or 80)
                    path = (u.path or "/") + (("?" + u.query) if u.query else "")
                    remote = self._forward_plain(client, method, host, port, path, lines[1:], leftover)
                    if remote is not None:
                        self._relay_one_response(client, remote)
            except DnsBusy as e:
                logger.warning(f"Proxy: DNS busy for {target[:200]}")
                client.sendall(b"HTTP/1.1 503 Busy\r\nConnection: close\r\n\r\n")
            except BlockedAddressError as e:
                srv.blocked += 1
                logger.warning(f"Proxy blocked {target[:200]}: {e}")
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
            except (OSError, ValueError) as e:
                logger.debug(f"Proxy could not reach {target[:200]}: {e}")
                try:
                    client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                except OSError:
                    pass
        except OSError:
            pass
        finally:
            srv.slots.release()
            if remote is not None:
                try:
                    remote.close()
                except OSError:
                    pass

    def _connect_upstream(self):
        _kind, host, port, _u, _p = self.server.upstream
        return socket.create_connection((host, port), timeout=10)

    def _tunnel(self, host, port):
        """Connected socket to the validated address of host:port, directly or through the upstream."""
        srv = self.server
        srv.connections += 1
        addrs = resolve_public(host, port)  # validates every address; raises BlockedAddressError
        addrs = sorted(addrs, key=lambda a: a[0] == socket.AF_INET6)  # IPv4 first
        last = None
        for family, ip in addrs:
            try:
                if srv.upstream is None:
                    s = socket.socket(family, socket.SOCK_STREAM)
                    try:
                        s.settimeout(10)
                        s.connect((ip, port))
                    except OSError:
                        s.close()
                        raise
                    return s
                return self._tunnel_via_upstream(ip, port)  # the upstream is told the validated address, not the name
            except OSError as e:
                last = e
        raise last or OSError("connect failed")

    def _tunnel_via_upstream(self, ip, port):
        srv = self.server
        kind, _h, _p, user, pw = srv.upstream
        s = self._connect_upstream()
        try:
            s.settimeout(15)
            if kind == "socks5":
                _socks5_connect(s, ip, port, user, pw)
            else:
                hp = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
                s.sendall(f"CONNECT {hp} HTTP/1.1\r\nHost: {hp}\r\n{srv.upstream_auth_header()}\r\n".encode("latin-1"))
                resp = b""
                while b"\r\n\r\n" not in resp:
                    d = s.recv(4096)
                    if not d:
                        raise OSError("upstream closed")
                    resp += d
                    if len(resp) > 65536:
                        raise OSError("upstream response too large")
                status = resp.split(b"\r\n", 1)[0].split(b" ")
                if len(status) < 2 or status[1] != b"200":
                    raise OSError("upstream refused CONNECT")
            return s
        except BaseException:
            s.close()
            raise

    def _forward_plain(self, client, method, host, port, path, header_lines, leftover):
        """Send exactly one request (head and Content-Length body) to the validated destination.

        One client connection serves one request: whatever else the client sends afterwards is dropped,
        so a connection that the origin keeps open cannot be reused to reach another host through this
        proxy (the destination of a request is validated only once, when it is opened)."""
        srv = self.server
        body_len = 0
        seen_length = False
        self._upgrade = False

        def reject(code=b"400 Bad Request"):
            client.sendall(b"HTTP/1.1 " + code + b"\r\nConnection: close\r\n\r\n")
            return None
        # Strict parsing: the request is forwarded as we understood it, so anything another parser could
        # read differently (folded or malformed lines, duplicate or odd lengths, chunked bodies) is refused.
        for ln in header_lines:
            if not ln or ln[0] in " \t" or any(c in ln for c in "\r\n\0") or ":" not in ln:
                return reject()
            raw_name, _, value = ln.partition(":")
            if raw_name != raw_name.strip() or not raw_name:
                return reject()
            name = raw_name.lower()
            if name in ("transfer-encoding", "expect"):
                return reject()
            if name == "upgrade":
                self._upgrade = True
            if name == "content-length":
                if seen_length or not re.fullmatch(r"[0-9]{1,10}", value.strip()):
                    return reject()
                seen_length = True
                body_len = int(value.strip())
                if body_len > MAX_PROXY_REQUEST_BODY:
                    return reject(b"413 Payload Too Large")
        addrs = resolve_public(host, port)
        host_header = (f"[{host}]" if ":" in host else host) + ("" if port == 80 else f":{port}")
        if srv.upstream is not None and srv.upstream[0] == "http":
            srv.connections += 1
            ip = sorted(addrs, key=lambda a: a[0] == socket.AF_INET6)[0][1]
            ip_host = f"[{ip}]" if ":" in ip else ip
            remote = self._connect_upstream()
            req_target = f"http://{ip_host}:{port}{path}"  # absolute form to an http upstream
            extra = srv.upstream_auth_header().strip()
        else:
            remote = self._tunnel(host, port)  # direct, or SOCKS5 (origin form after the tunnel)
            req_target = path
            extra = ""
        try:
            out = [f"{method} {req_target} HTTP/1.1", f"Host: {host_header}"]  # the validated host, not the client's claim
            for ln in header_lines:
                if ln.split(":", 1)[0].lower() in _HOP_HEADERS + ("host",):
                    continue
                out.append(ln)
            out.append("Connection: close")
            if extra:
                out.append(extra)
            remote.settimeout(15)
            body = leftover[:body_len]
            remote.sendall(("\r\n".join(x for x in out if x) + "\r\n\r\n").encode("latin-1") + body)
            sent = len(body)
            client.settimeout(15)
            while sent < body_len:
                chunk = client.recv(min(65536, body_len - sent))
                if not chunk:
                    raise OSError("client closed in the middle of a request body")
                remote.sendall(chunk)
                sent += len(chunk)
            return remote
        except BaseException:
            remote.close()
            raise

    def _relay_one_response(self, client, remote):
        """Relay the origin's answer, marked `Connection: close`, then end: one request per connection.

        The whole head phase (interim answers included) has one deadline, so an origin that drips a byte
        every few seconds cannot hold the handler and its slot."""
        deadline = time.monotonic() + RESPONSE_HEAD_DEADLINE
        buf = b""
        interim = 0
        while True:
            while b"\r\n\r\n" not in buf:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise OSError("origin took too long to send its response head")
                remote.settimeout(left)
                d = remote.recv(8192)
                if not d:
                    raise OSError("origin closed before answering")
                buf += d
                if len(buf) > 65536:
                    raise OSError("response head too large")
            head, _, buf = buf.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            status = lines[0].split(" ")
            code = int(status[1]) if len(status) > 1 and status[1].isdigit() else 0
            if code == 101:
                if not self._upgrade or (self.server.upstream is not None and self.server.upstream[0] == "http"):
                    raise OSError("unexpected protocol switch")
                client.sendall("\r\n".join(lines).encode("latin-1") + b"\r\n\r\n" + buf)
                return self._pump(client, remote)  # a protocol switch the client asked for: plain relay
            if 100 <= code < 200:
                # interim answers (100, 103, ...) are not passed on: the client sent no Expect, and a client
                # that takes a 103 for the final answer would be confused. The real answer follows.
                interim += 1
                if interim > 5:
                    raise OSError("too many interim responses")
                continue
            kept = [ln for ln in lines[1:] if ln.split(":", 1)[0].strip().lower() not in _HOP_HEADERS]
            kept.append("Connection: close")
            client.sendall("\r\n".join([lines[0]] + kept).encode("latin-1") + b"\r\n\r\n")
            break
        if buf:
            client.sendall(buf)
        self._pump(client, remote, discard_client_data=True)

    def _pump(self, a, b, discard_client_data=False):
        """Copy bytes both ways until either side closes, it goes idle, or a limit is reached. With
        discard_client_data, bytes from the client (a) are dropped: only its closing is noticed."""
        srv = self.server
        a.settimeout(srv.idle_timeout)  # a peer that stops reading cannot block sendall past the idle limit
        b.settimeout(srv.idle_timeout)
        started = time.monotonic()
        moved = 0
        sel = selectors.DefaultSelector()  # no fd-number limit, unlike select.select
        try:
            sel.register(a, selectors.EVENT_READ)
            sel.register(b, selectors.EVENT_READ)
            while True:
                left = srv.max_lifetime - (time.monotonic() - started)
                if left <= 0:
                    return
                events = sel.select(min(srv.idle_timeout, left))
                if not events:
                    return
                for key, _ in events:
                    s = key.fileobj
                    try:
                        data = s.recv(65536)
                    except OSError:
                        return
                    if not data:
                        return
                    if s is a and discard_client_data:
                        continue
                    moved += len(data)
                    if moved > srv.max_conn_bytes:
                        return
                    try:
                        (b if s is a else a).sendall(data)
                    except OSError:
                        return
        finally:
            sel.close()


class SafeProxy(socketserver.ThreadingTCPServer):
    """Local proxy bound to 127.0.0.1 on a free port. Every destination is validated and pinned."""
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, upstream: str | None = None, max_conns: int = 64, idle_timeout: float = 120.0,
                 max_lifetime: float = 900.0, max_conn_bytes: int = 2 * 1024 ** 3):
        parsed = parse_upstream(upstream)  # first: an unsupported scheme must not leave a bound socket behind
        super().__init__(("127.0.0.1", 0), _ProxyHandler)
        self.upstream_url = upstream or None
        self.upstream = parsed
        self.slots = threading.BoundedSemaphore(max_conns)
        self.idle_timeout = idle_timeout
        self.max_lifetime = max_lifetime
        self.max_conn_bytes = max_conn_bytes
        self.connections = 0  # counters used by the tests and the load measurement
        self.blocked = 0
        self._thread = None

    def upstream_auth_header(self) -> str:
        if not self.upstream or self.upstream[3] is None:
            return ""
        cred = f"{self.upstream[3]}:{self.upstream[4] or ''}"
        return "Proxy-Authorization: Basic " + base64.b64encode(cred.encode()).decode() + "\r\n"

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def start(self):
        self._thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.2},
                                        name="safe-proxy", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self.shutdown()
        self.server_close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
        return False


_proxies: dict[str, SafeProxy] = {}
_proxies_lock = threading.Lock()


def local_proxy_url(upstream: str | None, max_lifetime: float | None = None, max_conn_bytes: int | None = None) -> str:
    """URL of the process-wide filtering proxy for this upstream (started on first use).

    max_lifetime / max_conn_bytes select a separate proxy with larger per-connection caps for long
    transfers (the defaults are sized for chat downloads: 15 min, 2 GiB).

    Raises ValueError for an upstream scheme that cannot be chained: the caller must fail
    closed and never fall back to a direct, unfiltered connection.
    """
    key = upstream or ""
    if max_lifetime is not None or max_conn_bytes is not None:
        key += f"|caps:{max_lifetime}:{max_conn_bytes}"
    with _proxies_lock:
        proxy = _proxies.get(key)
        if proxy is None:
            extra = {}
            if max_lifetime is not None:
                extra["max_lifetime"] = max_lifetime
            if max_conn_bytes is not None:
                extra["max_conn_bytes"] = max_conn_bytes
            proxy = SafeProxy(upstream or None, **extra).start()
            _proxies[key] = proxy
        return proxy.url


def proxy_stats() -> dict:
    with _proxies_lock:
        return {k or "(direct)": {"connections": p.connections, "blocked": p.blocked} for k, p in _proxies.items()}
