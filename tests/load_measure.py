"""Before/after load numbers on a generated workload. Run it from any checkout:

    python tests/load_measure.py            # measures the bot.py of the checkout it lives in
    python tests/load_measure.py /path/to/other/checkout

It uses the fake yt-dlp of tests/fakes.py, so the process counts are exact and no network is needed.
Printed as JSON; the numbers in CHANGELOG.md and the pull request come from this script.
"""
import json
import os
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(1, HERE)
os.chdir(ROOT)

try:
    import deltachat2  # noqa: F401
except ImportError:
    sys.modules['deltachat2'] = MagicMock()
try:
    import deltabot_cli  # noqa: F401
except ImportError:
    mock_cli = MagicMock()

    class MockBotCli:
        def __init__(self, *a, **k):
            pass
        def on(self, *a, **k):
            return lambda f: f
        def on_init(self, f):
            return f
        def on_start(self, f):
            return f
        def start(self):
            pass
    mock_cli.BotCli = MockBotCli
    sys.modules['deltabot_cli'] = mock_cli

import database
_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_db.close()
database.DB_PATH = _db.name
import bot
from fakes import FakeYtDlp, pid_alive, run_link_flood, wait_until


def reset():
    database.init_db()
    with database._lock:
        c = database._connect()
        c.execute("DELETE FROM info_cache")
        c.commit()
        c.close()
    for name in ("_link_info_hits", "_link_shown", "_status_cache", "_comment_chapters_mem", "_other_bot_cache"):
        d = getattr(bot, name, None)
        if d is not None:
            d.clear()
    bot._user_rate_limits.clear()


def flood(label, **kw):
    reset()
    r = run_link_flood(bot, **kw)
    r["scenario"] = label
    return r


def group_stats(members=300, times=20):
    reset()
    b = MagicMock()
    b.rpc.get_chat.return_value = SimpleNamespace(chat_type="Group")
    b.rpc.get_chat_contacts.return_value = list(range(2, 2 + members))
    b.rpc.get_contact.return_value = SimpleNamespace(is_bot=False, address="m@example.org")

    def orig(accid, event):
        event.command = "/stats"
    b._parse_command = orig
    bot.setup_custom_command_parser(b, ["yt"])
    for i in range(times):
        b._parse_command(1, SimpleNamespace(msg=SimpleNamespace(text="/stats", chat_id=900, from_id=i), command="", payload=""))
    return {"scenario": f"{times} /stats in a {members}-member group", "get_contact_rpcs": b.rpc.get_contact.call_count}


def admin_stats(times=10):
    reset()
    counts = {"checks": 0}

    def chk():
        counts["checks"] += 1
        return True, "ok"
    ev = MagicMock()
    ev.msg.from_id = 3
    ev.msg.chat_id = 4
    cpu0 = time.process_time()
    with patch.object(bot, "_check_youtube_status", chk), patch.object(bot, "_check_yandex_status", chk), \
            patch.object(bot, "_check_navidrome_status", chk), patch.object(bot, "_is_dc_admin", return_value=True), \
            patch.object(bot, "_send"), patch.object(bot, "_spawn", side_effect=lambda fn, *a: fn(*a), create=True):
        for _ in range(times):
            bot.stats_command(MagicMock(), 1, ev)
    return {"scenario": f"{times} admin /stats", "service_checks_made": counts["checks"], "cpu_s": round(time.process_time() - cpu0, 4)}


def timeout_cleanup():
    reset()
    import asyncio
    with FakeYtDlp(mode="child") as fake, patch.object(bot, "YTDLP_INFO_TIMEOUT", 1, create=True):
        loop = asyncio.new_event_loop()
        started = time.time()
        loop.run_until_complete(bot._fetch_video_info("dQw4w9WgXcQ", use_cookies=False))
        loop.close()
        took = time.time() - started
        time.sleep(1.0)
        ev = fake.events()
        pids = [e["pid"] for e in ev if e["ev"] == "start"] + [e["child_pid"] for e in ev if e["ev"] == "child"]
        alive = sum(1 for p in pids if pid_alive(p))
        for p in pids:
            try:
                os.kill(p, 9)
            except OSError:
                pass
    return {"scenario": "one yt-dlp that times out (with an ffmpeg-like child)", "seconds_until_return": round(took, 1), "processes_left_running": alive}


def proxy_overhead(mb=256):
    """CPU and wall time to move `mb` MB through the filtering proxy, compared with reading it directly."""
    if not hasattr(bot, "netsafe"):
        return None
    import http.server
    import socketserver
    import urllib.request
    netsafe = bot.netsafe
    block = b"x" * (1024 * 1024)

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(mb * 1024 * 1024))
            self.end_headers()
            for _ in range(mb):
                self.wfile.write(block)

    class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
    srv = S(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    url = f"http://127.0.0.1:{port}/big"

    def read_all(opener):
        total = 0
        with opener.open(url, timeout=60) as r:
            while True:
                d = r.read(65536)
                if not d:
                    break
                total += len(d)
        assert total == mb * 1024 * 1024, total
        return total

    t = time.time(); c = time.process_time()
    read_all(urllib.request.build_opener(urllib.request.ProxyHandler({})))
    direct = (time.time() - t, time.process_time() - c)
    real = netsafe.ip_is_blocked
    with patch.object(netsafe, "ip_is_blocked", side_effect=lambda ip: False if str(ip) == "127.0.0.1" else real(ip)):
        with netsafe.SafeProxy() as proxy:
            t = time.time(); c = time.process_time()
            read_all(urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy.url})))
            via = (time.time() - t, time.process_time() - c)
    srv.shutdown()
    return {"scenario": f"{mb} MB through the filtering proxy (loopback)", "direct_wall_s": round(direct[0], 2), "direct_cpu_s": round(direct[1], 2),
            "via_proxy_wall_s": round(via[0], 2), "via_proxy_cpu_s": round(via[1], 2)}


if __name__ == "__main__":
    import logging
    logging.disable(logging.CRITICAL)
    out = {"checkout": ROOT, "version": bot.VERSION}
    out["results"] = [
        flood("1 user sends 100 different links in one chat", n_messages=100, users=1, chats=1),
        flood("40 users send 100 links in one group", n_messages=100, users=40, chats=1),
        flood("100 users in 100 chats send 1 link each (yt-dlp takes 0.3 s)", n_messages=100, users=100, chats=100, fake_sleep=0.3),
        flood("50 users paste the same link in one group", n_messages=50, users=50, chats=1, same_link=True),
        group_stats(),
        admin_stats(),
        timeout_cleanup(),
    ]
    po = proxy_overhead()
    if po:
        out["results"].append(po)
    print(json.dumps(out, indent=1))
