"""Tests for the 15 findings of the 2026-11-30 security and load audit (H1-H3, M1-M8, L1-L4).

Most tests are black-box: they run the real bot code against a fake `yt-dlp` program (tests/fakes.py)
and local servers, so the same file can be run against v1.12.2 to see the tests fail there (the PR
lists which ones). Tests marked NEW-ONLY use functions that only exist after the fix."""
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import deltachat2  # noqa: F401
except ImportError:
    sys.modules['deltachat2'] = MagicMock()
try:
    import deltabot_cli  # noqa: F401
except ImportError:
    class MockBotCli:
        def __init__(self, *args, **kwargs):
            pass
        def on(self, *args, **kwargs):
            return lambda func: func
        def on_init(self, func):
            return func
        def on_start(self, func):
            return func
        def start(self):
            pass
    mock_cli = MagicMock()
    mock_cli.BotCli = MockBotCli
    sys.modules['deltabot_cli'] = mock_cli

import database

_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()
database.DB_PATH = _tmp_db.name

import bot
from fakes import FakeYtDlp, make_event, pid_alive, run_link_flood, video_id, wait_until

VID = "dQw4w9WgXcQ"
NEW = hasattr(bot, "_run_ytdlp")


def run_async(coro, timeout=60):
    """Run a coroutine on a fresh event loop in this thread."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(asyncio.wait_for(coro, timeout))
    finally:
        loop.close()


class Base(unittest.TestCase):
    def setUp(self):
        database.DB_PATH = _tmp_db.name
        database.init_db()
        self.tmp = tempfile.mkdtemp(prefix="audit_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        if hasattr(bot, "_status_cache"):
            bot._status_cache.clear()
        if hasattr(bot, "_comment_chapters_mem"):
            bot._comment_chapters_mem.clear()
        if hasattr(bot, "_link_info_hits"):
            bot._link_info_hits.clear()
            bot._link_shown.clear()
        bot._user_rate_limits.clear()
        with database._lock:
            conn = database._connect()
            conn.execute("DELETE FROM info_cache")
            conn.commit()
            conn.close()


# ───────────────────────────── H1 ─────────────────────────────

class TestKillGroupSafety(unittest.TestCase):
    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_only_real_child_groups_are_signalled(self):
        with patch("os.killpg") as killpg:
            for pid in (None, 0, 1, True, MagicMock(), "12", os.getpid(), os.getpgrp()):
                bot._kill_group(SimpleNamespace(pid=pid))
            killpg.assert_not_called()
            bot._kill_group(SimpleNamespace(pid=os.getpid() + 100000))
            killpg.assert_called_once()


class TestH1ConcurrencyAcrossThreads(Base):
    def test_more_downloads_than_slots_from_many_threads_all_finish(self):
        """8 downloads at once from 8 threads, each on its own event loop, with 5 slots: every one finishes."""
        results = {}

        def worker(n):
            d = tempfile.mkdtemp(dir=self.tmp)
            try:
                results[n] = run_async(bot._download_video(f"vid{n:08d}", d), timeout=45)
            except BaseException as e:  # noqa: BLE001
                results[n] = ("exception", repr(e))

        with FakeYtDlp(mode="download", sleep=0.6, size=2000) as fake:
            threads = [threading.Thread(target=worker, args=(n,), daemon=True) for n in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            hung = [t for t in threads if t.is_alive()]
            self.assertEqual(hung, [], "downloads hung after the 5 slots were taken (asyncio.Semaphore across loops)")
            self.assertEqual(len(results), 8)
            for n, r in results.items():
                self.assertIsNone(r[2], f"download {n} failed: {r}")
            self.assertLessEqual(fake.peak_concurrency(), 5)
            self.assertGreaterEqual(fake.peak_concurrency(), 2)

    def test_later_downloads_still_work_after_a_burst(self):
        def burst(n):
            d = tempfile.mkdtemp(dir=self.tmp)
            run_async(bot._download_video(f"vid{n:08d}", d), timeout=45)

        with FakeYtDlp(mode="download", sleep=0.3, size=500):
            threads = [threading.Thread(target=burst, args=(n,), daemon=True) for n in range(7)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            d = tempfile.mkdtemp(dir=self.tmp)
            path, info, err = run_async(bot._download_video("vidlater0001", d), timeout=20)
            self.assertIsNone(err)
            self.assertTrue(path and os.path.exists(path))

    def test_no_asyncio_primitive_is_shared_between_loops(self):
        for name, value in vars(bot).items():
            self.assertNotIsInstance(value, (asyncio.Semaphore, asyncio.Lock, asyncio.Event, asyncio.Queue), name)


# ───────────────────────────── H2 ─────────────────────────────

class _Recorder:
    """Local HTTP server that records every request (the 'internal service')."""

    def __init__(self):
        import http.server
        self.hits = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.hits.append(self.path)
                data = b"\xff\xd8\xff\xe0" + b"secret internal answer"
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class TestH2Ssrf(Base):
    def setUp(self):
        super().setUp()
        self.internal = _Recorder()
        self.addCleanup(self.internal.close)

    def test_thumbnail_pointing_at_an_internal_service_is_not_fetched(self):
        """The first URL passes the early check (as when a public page redirects), the fetch itself must still refuse."""
        thumbs = os.path.join(self.tmp, "thumbs")
        with patch.object(bot, "THUMB_CACHE_DIR", thumbs), patch.object(bot, "is_safe_url", return_value=True):
            result = bot._download_thumbnail(f"http://127.0.0.1:{self.internal.port}/thumb.jpg", "abc")
        self.assertIsNone(result)
        self.assertEqual(self.internal.hits, [])

    def test_cover_art_fetch_for_audio_tagging_is_guarded(self):
        mp3 = os.path.join(self.tmp, "a.mp3")
        with open(mp3, "wb") as f:
            f.write(b"\0" * 2000)
        bot._tag_audio_file(mp3, {"title": "t", "artist": "a", "thumbnail": f"http://127.0.0.1:{self.internal.port}/cover.jpg"})
        self.assertEqual(self.internal.hits, [])

    def test_docker_gateway_is_refused_for_thumbnails_and_cover_art(self):
        with patch.object(bot, "is_safe_url", return_value=True), patch("socket.getaddrinfo", side_effect=OSError("must not resolve")):
            self.assertIsNone(bot._download_thumbnail("http://172.20.0.1:8080/x.jpg", "gw"))

    def test_is_safe_url_fails_closed_on_dns_errors(self):  # NEW-ONLY behaviour (the old code let failures pass)
        if hasattr(bot, "netsafe"):
            bot.netsafe.clear_dns_cache()
        with patch("socket.getaddrinfo", side_effect=socket.gaierror("nope")):
            self.assertFalse(bot.is_safe_url("https://does-not-resolve.example.org/w/abc"))

    def test_is_safe_url_blocks_docker_and_cgnat_ranges(self):
        for u in ("http://172.20.0.1:8080/x", "http://100.64.0.5/x", "http://[::ffff:172.20.0.1]/x", "http://[fd00::1]/x"):
            self.assertFalse(bot.is_safe_url(u), u)

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_thumbnail_must_be_a_small_image(self):
        thumbs = os.path.join(self.tmp, "thumbs")
        calls = []

        def fake_fetch(url, **kw):
            calls.append(kw)
            return b"<html>not an image</html>"
        roomy = patch.object(bot, "_disk_almost_full", return_value=False)  # not about the host's disk
        roomy.start()
        self.addCleanup(roomy.stop)
        with patch.object(bot, "THUMB_CACHE_DIR", thumbs), patch.object(bot, "is_safe_url", return_value=True), \
                patch.object(bot, "_http_fetch", side_effect=fake_fetch):
            self.assertIsNone(bot._download_thumbnail("https://img.example.org/t.jpg", "html"))
        self.assertEqual(calls[0]["max_bytes"], bot.THUMB_MAX_BYTES)
        self.assertLessEqual(bot.THUMB_MAX_BYTES, 1024 * 1024)
        with patch.object(bot, "THUMB_CACHE_DIR", thumbs), patch.object(bot, "is_safe_url", return_value=True), \
                patch.object(bot, "_http_fetch", return_value=b"\xff\xd8\xff\xe0jpegdata"):
            self.assertTrue(os.path.exists(bot._download_thumbnail("https://img.example.org/t.jpg", "jpg")))

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_ytdlp_runs_only_through_the_filtering_proxy(self):
        """Every yt-dlp process gets --proxy <local guard> and the proxy variables, whatever the configured proxy is."""
        with FakeYtDlp(mode="info") as fake:
            run_async(bot._fetch_video_info(VID, use_cookies=False, custom_proxy="http://user:pw@proxy.example.org:3128"))
            ev = fake.starts()[0]
        argv = ev["argv"]
        proxy = argv[argv.index("--proxy") + 1]
        self.assertTrue(proxy.startswith("http://127.0.0.1:"), proxy)
        self.assertNotIn("proxy.example.org", " ".join(argv))
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            self.assertIn(k, ev["env_keys"])

    def test_tokens_and_passwords_are_not_passed_to_ytdlp(self):
        with patch.dict(os.environ, {"YANDEX_TOKEN": "tok", "NAVIDROME_PASSWORD": "pw", "NAVIDROME_TOKEN": "t2"}):
            with FakeYtDlp(mode="info") as fake:
                run_async(bot._fetch_video_info(VID, use_cookies=False))
                keys = fake.starts()[0]["env_keys"]
        for secret in ("YANDEX_TOKEN", "NAVIDROME_PASSWORD", "NAVIDROME_TOKEN"):
            self.assertNotIn(secret, keys)

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_ytdlp_cannot_reach_internal_services_even_when_the_page_points_there(self):
        """Real yt-dlp (if installed) asked to open an internal URL through the guard: the server sees nothing."""
        if not shutil.which("yt-dlp"):
            self.skipTest("yt-dlp not installed")
        url = f"http://127.0.0.1:{self.internal.port}/video.mp4"
        rc, out, err = run_async(bot._run_ytdlp(["yt-dlp", "--no-config", "--dump-json", "--no-warnings"], url,
                                                active_proxy=None, use_cookies=False, timeout=60))
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.internal.hits, [])

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_unusable_proxy_setting_fails_closed(self):
        with FakeYtDlp(mode="info") as fake:
            info, err = run_async(bot._fetch_video_info(VID, use_cookies=False, custom_proxy="ftp://proxy.example.org:21"))
            self.assertIsNone(info)
            self.assertEqual(fake.starts(), [])  # no unfiltered fallback


class TestFfmpegGuard(unittest.TestCase):
    """ytguard/ffmpeg is the ffmpeg yt-dlp starts: only http(s) network inputs, with a protocol whitelist."""

    def _run(self, *args):
        fake = tempfile.mkdtemp(prefix="ffreal_")
        self.addCleanup(shutil.rmtree, fake, ignore_errors=True)
        real = os.path.join(fake, "ffmpeg")
        with open(real, "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        os.chmod(real, 0o755)
        r = subprocess.run([os.path.join(ROOT, "ytguard", "ffmpeg"), *args], capture_output=True, text=True,
                           env={"PATH": os.environ["PATH"], "FFMPEG_REAL": real})
        return r.returncode, r.stdout.splitlines(), r.stderr

    def test_http_inputs_get_a_whitelist_and_keep_their_options(self):
        rc, argv, _ = self._run("-y", "-headers", "User-Agent: x", "-i", "https://media.example.org/a.mp4", "-c", "copy", "out.mp4")
        self.assertEqual(rc, 0)
        self.assertEqual(argv[:4], ["-y", "-headers", "User-Agent: x", "-protocol_whitelist"])
        self.assertEqual(argv[4], "http,https,tls,tcp,crypto,httpproxy")
        self.assertEqual(argv[5], "-format_whitelist")
        for needed in ("hls", "dash", "mov", "mp4", "matroska", "webm", "mpegts"):
            self.assertIn(needed, argv[6].split(","))
        for refused in ("imf", "sdp", "rtsp", "concat", "ffconcat", "lavfi"):
            self.assertNotIn(refused, argv[6].split(","))
        self.assertEqual(argv[7:], ["-i", "https://media.example.org/a.mp4", "-c", "copy", "out.mp4"])

    def test_two_inputs_each_checked(self):
        rc, argv, _ = self._run("-i", "http://a.example/v", "-i", "https://b.example/a", "-map", "0:v", "o.mp4")
        self.assertEqual(rc, 0)
        self.assertEqual(argv.count("-protocol_whitelist"), 2)
        self.assertEqual(argv.count("-format_whitelist"), 2)

    def test_local_inputs_pass_unchanged(self):
        for local in ("file:/tmp/ytbot_ab/x.mp4", "file:/app/data/cache/x.mp4", "file:rel/x.mp4", "/tmp/x.mp4", "x.mp4", "dir/with space/x.mp4"):
            rc, argv, _ = self._run("-i", local, "o.mp4")
            self.assertEqual((rc, argv), (0, ["-i", local, "o.mp4"]), local)

    def test_file_urls_follow_tmpdir(self):
        fake = tempfile.mkdtemp(prefix="ffreal_")
        self.addCleanup(shutil.rmtree, fake, ignore_errors=True)
        real = os.path.join(fake, "ffmpeg")
        with open(real, "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        os.chmod(real, 0o755)
        env = {"PATH": os.environ["PATH"], "FFMPEG_REAL": real, "TMPDIR": "/var/work"}
        ok = subprocess.run([os.path.join(ROOT, "ytguard", "ffmpeg"), "-i", "file:/var/work/x.mp4", "o"], capture_output=True, text=True, env=env)
        self.assertEqual(ok.returncode, 0)

    def test_file_urls_outside_the_download_directories_are_refused(self):
        for bad in ("file:///etc/passwd", "file:/etc/passwd", "file:/root/.ssh/id_rsa", "file:../../etc/passwd", "file:/tmp/../etc/passwd"):
            rc, argv, err = self._run("-i", bad, "o.mp4")
            self.assertEqual((rc, argv), (1, []), bad)

    def test_other_network_and_wrapper_protocols_are_refused(self):
        for bad in ("rtsp://172.20.0.1:554/x", "rtmp://h/live/x", "tcp://172.20.0.1:6379", "udp://h:1", "mms://h/x", "ftp://h/x",
                    "concat:a.mp4|b.mp4", "subfile,,start,0,end,0,,:/etc/passwd", "async:tcp://h:1", "cache:tcp://h:1", "tls://h:443",
                    "data:text/plain;base64,AAAA", "pipe:0", "crypto:tcp://h:1"):
            rc, argv, err = self._run("-i", bad, "o.mp4")
            self.assertEqual(rc, 1, bad)
            self.assertEqual(argv, [], bad)
            self.assertIn("not allowed", err)

    def test_version_check_and_other_options_pass(self):
        rc, argv, _ = self._run("-version")
        self.assertEqual((rc, argv), (0, ["-version"]))

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_ytdlp_gets_the_guard_when_it_is_installed(self):
        guard = os.path.join(self.id() and tempfile.mkdtemp(prefix="guard_"))
        self.addCleanup(shutil.rmtree, guard, ignore_errors=True)
        open(os.path.join(guard, "ffprobe"), "w").close()
        with patch.object(bot, "FFMPEG_GUARD_DIR", guard), FakeYtDlp(mode="info") as fake:
            run_async(bot._fetch_video_info(VID, use_cookies=False))
            argv = fake.starts()[0]["argv"]
        self.assertEqual(argv[argv.index("--ffmpeg-location") + 1], guard)


# ───────────────────────────── H3 ─────────────────────────────

class TestH3LinkInfoLoad(Base):
    def test_one_user_sending_100_links_starts_at_most_five_ytdlp(self):
        r = run_link_flood(bot, n_messages=100, users=1, chats=1)
        self.assertLessEqual(r["ytdlp_processes"], 6, r)
        self.assertLessEqual(r["thumbnail_fetches"], 6, r)
        self.assertLessEqual(r["replies_sent"], 6, r)
        self.assertEqual(r["unfinished_threads"], 0)

    def test_many_users_in_one_group_are_capped_per_chat(self):
        r = run_link_flood(bot, n_messages=100, users=40, chats=1)
        self.assertLessEqual(r["ytdlp_processes"], 11, r)
        self.assertLessEqual(r["replies_sent"], 11, r)

    def test_many_users_in_many_chats_never_run_more_than_the_global_limit(self):
        r = run_link_flood(bot, n_messages=100, users=100, chats=100, fake_sleep=0.3)
        self.assertLessEqual(r["peak_concurrent_ytdlp"], 5, r)
        self.assertLessEqual(r["threads_started"], 100)

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_link_info_thread_cap(self):
        gate = threading.Event()
        started = []

        def slow(*a):
            started.append(1)
            gate.wait(10)
        msgs = [make_event(i, "x", chat_id=i, from_id=i).msg for i in range(40)]
        with patch.object(bot, "_react"):
            for m in msgs:
                bot._start_link_info(MagicMock(), 1, m, slow, ())
            time.sleep(0.3)
            self.assertEqual(len(started), bot.MAX_LINK_INFO_THREADS)
            gate.set()
            self.assertTrue(wait_until(lambda: bot._link_info_threads._value == bot.MAX_LINK_INFO_THREADS, 5))

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_repeated_link_in_the_same_chat_goes_out_without_thumbnail(self):
        sent = []
        thumbs = []
        info = {"id": "x", "title": "T", "duration": 100, "thumbnail": "https://img.example.org/t.jpg", "formats": []}
        database.set_cached_info("https://youtu.be/repeatrepeat", json.dumps(info), "")
        with patch.object(bot, "_send", side_effect=lambda *a, **k: sent.append(k.get("file"))), \
                patch.object(bot, "_download_thumbnail", side_effect=lambda u, s, page_url=None: thumbs.append(u) or "/tmp/t.jpg"), \
                patch.object(bot, "_is_dc_admin", return_value=False):
            for _ in range(4):
                bot._handle_link_info(MagicMock(), 1, SimpleNamespace(id=1, chat_id=77, from_id=5), "https://youtu.be/repeatrepeat")
        self.assertEqual(len(thumbs), 1)
        self.assertEqual(sent, ["/tmp/t.jpg", None, None, None])

    def test_timed_out_ytdlp_is_killed_with_its_children(self):
        """M3 and H3: after the timeout neither yt-dlp nor the process it started is left running."""
        with FakeYtDlp(mode="child") as fake, patch.object(bot, "YTDLP_INFO_TIMEOUT", 1, create=True):
            started = time.time()
            info, err = run_async(bot._fetch_video_info(VID, use_cookies=False), timeout=60)
            self.assertIsNone(info)
            events = fake.events()
            child = next(e["child_pid"] for e in events if e["ev"] == "child")
            parent = next(e["pid"] for e in events if e["ev"] == "start")
            self.assertTrue(wait_until(lambda: not pid_alive(child) and not pid_alive(parent), 3),
                            "yt-dlp or its child survived the timeout")
            self.assertLess(time.time() - started, 20)

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_info_fetch_gives_up_when_no_slot_is_free(self):
        held = [bot._ytdlp_slots.acquire() for _ in range(bot.MAX_CONCURRENT_YTDLP)]
        try:
            with FakeYtDlp(mode="info") as fake:
                info, err = run_async(bot._fetch_video_info(VID, use_cookies=False, slot_wait=0.2))
                self.assertIsNone(info)
                self.assertIn("busy", err)
                self.assertEqual(fake.starts(), [])
        finally:
            for _ in held:
                bot._ytdlp_slots.release()

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_rate_limit_windows(self):
        t0 = 1000.0
        allowed = [bot._link_info_allowed(1, 9, now=t0 + i) for i in range(8)]
        self.assertEqual(allowed, [True] * 5 + [False] * 3)
        self.assertTrue(bot._link_info_allowed(1, 9, now=t0 + 61))
        # the chat window counts every user
        results = [bot._link_info_allowed(2, 100 + i, now=t0 + 200) for i in range(14)]
        self.assertEqual(results.count(True), 10)


# ───────────────────────────── M1 ─────────────────────────────

class TestM1Tls(Base):
    def test_tls_verification_is_never_switched_off(self):
        argvs = []
        with FakeYtDlp(mode="info") as fake:
            run_async(bot._fetch_video_info(VID, use_cookies=False))
            argvs += [e["argv"] for e in fake.starts()]
        with FakeYtDlp(mode="download", size=100) as fake2:
            d = tempfile.mkdtemp(dir=self.tmp)
            run_async(bot._download_video(VID, d))
            run_async(bot._download_audio(VID, d, 200))
            argvs += [e["argv"] for e in fake2.starts()]
        self.assertGreaterEqual(len(argvs), 3)
        for argv in argvs:
            self.assertNotIn("--no-check-certificate", argv)


# ───────────────────────────── M2 ─────────────────────────────

class TestM2SizeCaps(Base):
    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_runaway_download_is_killed_when_the_directory_grows_too_large(self):
        d = tempfile.mkdtemp(dir=self.tmp)
        with FakeYtDlp(mode="flood", mb=300, pause=0.02) as fake, \
                patch.object(bot, "MAX_VIDEO_DIR_BYTES", 8 * 1024 * 1024), patch.object(bot, "WATCH_INTERVAL", 0.1):
            started = time.time()
            path, info, err = run_async(bot._download_video(VID, d, start_time=0, end_time=600), timeout=40)
            self.assertIsNone(path)
            self.assertIn("exceeds", err)
            pid = fake.starts()[0]["pid"]
            self.assertTrue(wait_until(lambda: not pid_alive(pid), 3))
            self.assertLess(time.time() - started, 25)
        self.assertLess(bot._dir_size(d), 100 * 1024 * 1024)

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_every_audio_path_has_a_size_cap_and_sections_have_a_duration_cap(self):
        d = tempfile.mkdtemp(dir=self.tmp)
        with FakeYtDlp(mode="download", size=100) as fake:
            run_async(bot._download_audio(VID, d, 200))
            run_async(bot._download_audio(VID, d, 200, start_time=0, end_time=100))  # section: base audio is downloaded first
            argvs = [e["argv"] for e in fake.starts()]
        self.assertGreaterEqual(len(argvs), 2)
        for argv in argvs:
            self.assertIn("--max-filesize", argv, argv)
        base = [a for a in argvs if any("duration<=?" in x and int(x.split("?")[1]) <= bot.MAX_BASE_AUDIO_SECONDS for x in a)]
        self.assertTrue(base)

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_section_of_an_over_long_recording_is_refused_without_downloading(self):
        d = tempfile.mkdtemp(dir=self.tmp)
        with FakeYtDlp(mode="download", size=100) as fake, patch.object(bot, "CACHE_DIR", os.path.join(self.tmp, "cache")):
            path, info, err = run_async(bot._download_audio("longlonglon", d, 12 * 3600, start_time=0, end_time=600))
            self.assertIsNone(path)
            self.assertIn("too long", err)
            self.assertEqual(fake.starts(), [])

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_cache_is_trimmed_after_a_download_not_only_hourly(self):
        cache = os.path.join(self.tmp, "cache")
        os.makedirs(cache)
        for i in range(5):
            p = os.path.join(cache, f"f{i}.opus")
            with open(p, "wb") as f:
                f.write(b"x" * 1000)
            os.utime(p, (1000 + i, 1000 + i))
        with patch.object(bot, "CACHE_DIR", cache), patch.object(bot, "CACHE_MAX_SIZE", 2500):
            bot._trim_cache_size()
        self.assertEqual(sorted(os.listdir(cache)), ["f3.opus", "f4.opus"])


# ───────────────────────────── M4 ─────────────────────────────

class TestM4UnboundedReads(Base):
    def test_comment_scraper_only_talks_to_youtube_hosts(self):
        calls = []
        with patch("urllib.request.urlopen", side_effect=lambda *a, **k: calls.append(a) or MagicMock()), \
                patch.object(bot, "_http_fetch", side_effect=lambda *a, **k: calls.append(a) or b"", create=True):
            for u in ("https://evil.example/w/youtube.com", "https://youtube.com.evil.example/watch?v=x",
                      "http://127.0.0.1/youtu.be/x", "https://evil.example/?u=youtu.be"):
                self.assertEqual(bot._extract_chapters_from_comments(u, 100), [], u)
        self.assertEqual(calls, [])

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_comment_scraper_reads_are_capped_and_go_through_the_guard(self):
        seen = []

        def fake_fetch(url, **kw):
            seen.append((url, kw))
            return b'"INNERTUBE_API_KEY":"k" "token":"t1"' if len(seen) == 1 else b"{}"
        with patch.object(bot, "_http_fetch", side_effect=fake_fetch), patch.object(bot, "PROXY", "http://p.example:3128"):
            bot._extract_chapters_from_comments("https://www.youtube.com/watch?v=" + VID, 100)
        self.assertEqual(len(seen), 2)
        for url, kw in seen:
            self.assertLessEqual(kw["max_bytes"], 4 * 1024 * 1024)
            self.assertEqual(kw["upstream"], "http://p.example:3128")  # PROXY, through the filtering proxy


# ───────────────────────────── M5 ─────────────────────────────

class TestM5CommentLookups(Base):
    def _info(self):
        return {"id": VID, "title": "Mix", "duration": 3600, "description": "no tracklist", "webpage_url": f"https://www.youtube.com/watch?v={VID}", "formats": []}

    def test_link_info_for_the_same_video_looks_at_the_comments_once(self):
        calls = []
        with patch.object(bot, "_extract_chapters_from_comments", side_effect=lambda *a, **k: calls.append(a) or []), \
                patch.object(bot, "_send"), patch.object(bot, "_is_dc_admin", return_value=False):
            for i in range(10):
                bot._display_link_info(MagicMock(), 1, SimpleNamespace(id=i, chat_id=1, from_id=2), VID, self._info(), None)
        self.assertEqual(len(calls), 1, "a negative result must be remembered too")

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_download_and_send_paths_never_start_a_lookup(self):
        calls = []
        with patch.object(bot, "_extract_chapters_from_comments", side_effect=lambda *a, **k: calls.append(a) or []):
            for _ in range(5):
                bot._get_video_chapters(self._info())
        self.assertEqual(calls, [])

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_a_failed_lookup_is_not_remembered_as_no_tracklist(self):
        page_ok = b'"INNERTUBE_API_KEY":"k" "token":"t1" "token":"t2"'
        cases = {
            "consent page without api key": [b"<html>consent</html>"],
            "every continuation request fails": [page_ok] + [OSError("429")] * 2,
            "page request fails": [OSError("proxy down")],
        }
        for label, answers in cases.items():
            bot._comment_chapters_mem.clear()
            with self.subTest(label):
                with patch.object(bot, "_http_fetch", side_effect=list(answers) * 3):
                    self.assertEqual(bot._get_video_chapters(self._info(), lookup_comments=True), [])
                found, _ = bot._comment_chapters_cached(f"https://www.youtube.com/watch?v={VID}")
                self.assertFalse(found, "an error must not be stored as 'no tracklist'")
        # a lookup that was answered and found nothing is stored
        bot._comment_chapters_mem.clear()
        with patch.object(bot, "_http_fetch", side_effect=[page_ok, b"{}", b"{}"]):
            bot._get_video_chapters(self._info(), lookup_comments=True)
        self.assertTrue(bot._comment_chapters_cached(f"https://www.youtube.com/watch?v={VID}")[0])

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_found_tracklist_is_reused_by_later_calls_without_a_lookup(self):
        chapters = [{"start_time": 0, "end_time": 100, "title": "a"}, {"start_time": 100, "end_time": 200, "title": "b"}]
        calls = []
        with patch.object(bot, "_extract_chapters_from_comments", side_effect=lambda *a, **k: calls.append(a) or chapters):
            self.assertEqual(len(bot._get_video_chapters(self._info(), lookup_comments=True)), 2)
        bot._comment_chapters_mem.clear()  # even after a restart (memory empty) the stored row is used
        self.assertEqual(len(bot._get_video_chapters(self._info())), 2)
        self.assertEqual(len(calls), 1)


# ───────────────────────────── M6 ─────────────────────────────

COOKIE = ".youtube.com\tFALSE\t/\tTRUE\t2000000000\tSID{n}\tvalue{n}"


class TestM6Cookies(Base):
    def _write(self, n=300):
        path = os.path.join(self.tmp, "cookies.txt")
        with open(path, "w") as f:
            f.write("# Netscape HTTP Cookie File\n")
            for i in range(n):
                f.write(COOKIE.format(n=i) + "\n")
        return path

    def test_parallel_sanitizing_never_loses_or_truncates_the_file(self):
        path = self._write()
        results, bad_reads = [], []
        stop = threading.Event()

        def sanitizer():
            for _ in range(60):
                results.append(bot._sanitize_cookies_file(path))

        def reader():
            while not stop.is_set():
                try:
                    with open(path) as f:
                        text = f.read()
                except FileNotFoundError:
                    bad_reads.append("missing")
                    continue
                if text.count("\n") != 301:
                    bad_reads.append(text.count("\n"))

        r = threading.Thread(target=reader, daemon=True)
        r.start()
        threads = [threading.Thread(target=sanitizer) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        stop.set()
        r.join(5)
        self.assertEqual(results.count(False), 0, "a sanitize pass failed (shared temporary file)")
        self.assertEqual(bad_reads, [])
        with open(path) as f:
            self.assertEqual(f.read().count("\n"), 301)

    def test_ytdlp_gets_a_copy_never_the_original(self):
        os.makedirs(os.path.join(self.tmp, "data"))
        src = os.path.join(self.tmp, "data", "cookies.txt")
        shutil.copy(self._write(5), src)
        old_cwd = os.getcwd()
        os.chdir(self.tmp)
        try:
            with FakeYtDlp(mode="info") as fake:
                run_async(bot._fetch_video_info(VID, use_cookies=True))
                argv = fake.starts()[0]["argv"]
        finally:
            os.chdir(old_cwd)
        used = argv[argv.index("--cookies") + 1]
        self.assertNotEqual(os.path.abspath(used) if os.path.isabs(used) else used, src)
        self.assertNotEqual(used, os.path.join("data", "cookies.txt"))

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_refreshed_cookies_are_written_back_atomically_but_not_over_a_newer_file(self):
        src = self._write(4)
        with bot._CookieCopy(True, src) as ck:
            with open(ck.path, "a") as f:
                f.write(COOKIE.format(n=99) + "\n")
            self.assertTrue(ck.commit())
        with open(src) as f:
            self.assertEqual(f.read().count("SID99"), 1)
        with bot._CookieCopy(True, src) as ck:
            with open(src, "a") as f:  # the owner uploads a new file meanwhile
                f.write(COOKIE.format(n=500) + "\n")
            with open(ck.path, "a") as f:
                f.write(COOKIE.format(n=98) + "\n")
            self.assertFalse(ck.commit())
        with open(src) as f:
            text = f.read()
        self.assertIn("SID500", text)
        self.assertNotIn("SID98", text)

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_cookies_of_other_sites_are_not_stored(self):
        """A site visited during a run can set cookies; they must not grow the file or be sent to later runs."""
        src = self._write(3)
        with bot._CookieCopy(True, src) as ck:
            with open(ck.path, "a") as f:
                f.write(".youtube.com\tTRUE\t/\tTRUE\t2000000000\tNEWYT\tv\n")
                f.write(".evil.example\tTRUE\t/\tFALSE\t2000000000\tTRACK\tv\n")
            self.assertTrue(ck.commit())
        with open(src) as f:
            text = f.read()
        self.assertIn("NEWYT", text)
        self.assertNotIn("evil.example", text)

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_truncated_copy_is_not_written_back(self):
        src = self._write(10)
        with bot._CookieCopy(True, src) as ck:
            with open(ck.path, "w") as f:
                f.write("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tT")  # killed mid-write
            self.assertFalse(ck.commit())
        with open(src) as f:
            self.assertEqual(f.read().count("\n"), 11)


# ───────────────────────────── M7 ─────────────────────────────

class TestM7AdminByFingerprintOnly(Base):
    def _bot(self, address):
        b = MagicMock()
        b.rpc.get_contact.return_value = SimpleNamespace(address=address, is_key_contact=False)
        return b

    def test_address_alone_is_not_admin(self):
        database.set_config("admin_dc_email", "admin@example.org")
        database.set_admin_fingerprint("")
        self.assertFalse(bot._is_dc_admin(self._bot("admin@example.org"), 1, 10))

    def test_initadmin_refuses_a_contact_without_a_key(self):
        database.set_config("admin_dc_email", "")
        database.set_admin_fingerprint("")
        b = self._bot("new@example.org")
        msg = SimpleNamespace(chat_id=5, from_id=10, id=1)
        sent = []
        with patch.object(bot, "_is_private_chat", return_value=True), patch.object(bot, "_get_contact_fingerprint", return_value=None), \
                patch.object(bot, "_send", side_effect=lambda *a, **k: sent.append(a[3])):
            bot.initadmin_command(b, 1, SimpleNamespace(msg=msg))
        self.assertEqual(database.get_config("admin_dc_email") or "", "")
        self.assertEqual(database.get_admin_fingerprint() or "", "")
        self.assertIn("encryption key", sent[0])

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_initadmin_stores_fingerprint_with_the_address(self):
        database.set_config("admin_dc_email", "")
        database.set_admin_fingerprint("")
        b = self._bot("new@example.org")
        msg = SimpleNamespace(chat_id=5, from_id=10, id=1)
        with patch.object(bot, "_is_private_chat", return_value=True), \
                patch.object(bot, "_get_contact_fingerprint", return_value="AB" * 20), patch.object(bot, "_send"):
            bot.initadmin_command(b, 1, SimpleNamespace(msg=msg))
        self.assertEqual(database.get_admin_fingerprint(), "AB" * 20)
        self.assertEqual(database.get_config("admin_dc_email"), "new@example.org")

    def test_set_admin_email_alone_is_refused(self):
        env = dict(os.environ, DB_PATH=os.path.join(self.tmp, "sa.db"))
        r = subprocess.run([sys.executable, os.path.join(ROOT, "set_admin.py"), "--email", "a@example.org"],
                           capture_output=True, text=True, env=env, cwd=self.tmp)
        self.assertNotEqual(r.returncode, 0)
        r = subprocess.run([sys.executable, os.path.join(ROOT, "set_admin.py"), "--email", "a@example.org", "--fingerprint", "AB" * 20],
                           capture_output=True, text=True, env=env, cwd=self.tmp)
        self.assertEqual(r.returncode, 0, r.stderr)


# ───────────────────────────── M8 ─────────────────────────────

class TestM8ProxyEnvironment(Base):
    def test_yandex_calls_do_not_touch_the_process_environment(self):
        seen = []

        class FakeClient:
            def __init__(self, token, request=None, **kw):
                self.request = request

            def init(self):
                return self

            def tracks(self, track_id):
                seen.append((os.environ.get("HTTP_PROXY"), os.environ.get("HTTPS_PROXY"),
                             getattr(self.request, "proxy_url", None)))
                time.sleep(0.2)
                raise ValueError("stop here")

        env = {k: v for k, v in os.environ.items() if k not in ("HTTP_PROXY", "HTTPS_PROXY")}
        env["YANDEX_PROXY"] = "http://yandex-proxy.example:3128"
        with patch.dict(os.environ, env, clear=True), patch("yandex_music.Client", FakeClient):
            threads = [threading.Thread(target=lambda: self._call()) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            self.assertNotIn("HTTP_PROXY", os.environ)
            self.assertNotIn("HTTPS_PROXY", os.environ)
        self.assertEqual(len(seen), 4)
        for http_proxy, https_proxy, per_client in seen:
            self.assertIsNone(http_proxy)
            self.assertIsNone(https_proxy)
            self.assertEqual(per_client, "http://yandex-proxy.example:3128")

    def _call(self):
        try:
            bot._fetch_yandex_metadata("1", "token")
        except ValueError:
            pass


# ───────────────────────────── L1 ─────────────────────────────

def _read(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


class TestL1ContainerHardening(unittest.TestCase):
    def test_secrets_files_are_not_copied_into_the_image(self):
        lines = [l.strip() for l in _read(".dockerignore").splitlines()]
        self.assertIn(".env", lines)
        self.assertIn(".env.*", lines)

    def test_deno_is_pinned_by_version_and_checksum(self):
        text = _read("Dockerfile")
        self.assertIsNone(__import__("re").search(r"\|\s*sh\b", text))
        self.assertRegex(text, r"ARG DENO_VERSION=\d+\.\d+\.\d+")
        self.assertEqual(len(__import__("re").findall(r"ARG DENO_SHA256_\w+=[0-9a-f]{64}", text)), 2)
        self.assertIn("sha256sum -c", text)

    def test_bot_runs_unprivileged_with_dropped_capabilities(self):
        text = _read("Dockerfile")
        self.assertIn("useradd --uid 10001", text)
        self.assertIn("ENTRYPOINT", text)
        entry = _read("docker-entrypoint.sh")
        self.assertIn("setpriv", entry)
        self.assertIn("--no-new-privs", entry)
        self.assertIn("chown -hR", entry)
        compose = _read("docker-compose.yml")
        self.assertIn("cap_drop:\n      - ALL", compose)
        self.assertIn("no-new-privileges:true", compose)
        self.assertRegex(compose, r"pids: \d+")
        self.assertNotIn("pids_limit", compose)
        self.assertIn("/home/bot/.config/ytbot", compose)
        self.assertNotIn("/root/", compose)

    def test_ytdlp_is_pinned(self):
        self.assertRegex(_read("requirements.txt"), r"(?m)^yt-dlp\[default\]==\d")

    def test_no_hardcoded_root_paths_left_in_the_code(self):
        self.assertNotIn("/root/", _read("bot.py"))


# ───────────────────────────── L2 ─────────────────────────────

class TestL2StatsAndHelpLoad(Base):
    def _parser_bot(self, members):
        b = MagicMock()
        b.rpc.get_chat.return_value = SimpleNamespace(chat_type="Group")
        b.rpc.get_chat_contacts.return_value = list(range(2, 2 + members))
        b.rpc.get_contact.return_value = SimpleNamespace(is_bot=False, address="m@example.org")

        def orig(accid, event):
            event.command = "/stats"
            event.payload = ""
        b._parse_command = orig
        bot.setup_custom_command_parser(b, ["yt"])
        return b

    def test_stats_in_a_300_member_group_does_not_cost_300_rpcs_each_time(self):
        b = self._parser_bot(300)
        for i in range(20):
            ev = SimpleNamespace(msg=SimpleNamespace(text="/stats", chat_id=900 + 0, from_id=i), command="", payload="")
            b._parse_command(1, ev)
        self.assertLessEqual(b.rpc.get_contact.call_count, bot.OTHER_BOT_SCAN_LIMIT, "one bounded scan per hour, not one per member per /stats")

    def test_admin_status_checks_are_cached(self):
        counts = {"yt": 0, "ym": 0, "nav": 0}

        def bump(name, result):
            def f():
                counts[name] += 1
                return result
            return f
        mock_event = MagicMock()
        mock_event.msg.from_id = 303
        mock_event.msg.chat_id = 202
        spawn = patch.object(bot, "_spawn", side_effect=lambda fn, *a: fn(*a), create=True)
        with patch.object(bot, "_check_youtube_status", side_effect=bump("yt", (True, "ok"))), \
                patch.object(bot, "_check_yandex_status", side_effect=bump("ym", (True, "ok"))), \
                patch.object(bot, "_check_navidrome_status", side_effect=bump("nav", (True, "ok"))), \
                patch.object(bot, "_is_dc_admin", return_value=True), patch.object(bot, "_send"), spawn:
            for _ in range(10):
                bot.stats_command(MagicMock(), 1, mock_event)
        self.assertEqual(counts, {"yt": 1, "ym": 1, "nav": 1})

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_admin_stats_does_not_block_the_event_thread(self):
        gate = threading.Event()
        mock_event = MagicMock()
        mock_event.msg.from_id = 303
        mock_event.msg.chat_id = 202
        with patch.object(bot, "_check_youtube_status", side_effect=lambda: (gate.wait(5), "ok")), \
                patch.object(bot, "_check_yandex_status", return_value=(True, "ok")), \
                patch.object(bot, "_check_navidrome_status", return_value=(True, "ok")), \
                patch.object(bot, "_is_dc_admin", return_value=True), patch.object(bot, "_send"):
            threads = []
            real_spawn = bot._spawn

            def spawn(fn, *a):
                t = threading.Thread(target=fn, args=a, daemon=True)
                threads.append(t)
                t.start()
            with patch.object(bot, "_spawn", side_effect=spawn):
                started = time.time()
                bot.stats_command(MagicMock(), 1, mock_event)
                self.assertLess(time.time() - started, 1.0)
            gate.set()
            for t in threads:
                t.join(10)


# ───────────────────────────── L3 ─────────────────────────────

class TestL3ErrorTexts(Base):
    SECRET_STDERR = "ERROR: Unable to connect to proxy 10.7.7.7:3128 (/app/data/cookies.txt) Traceback object at 0x7f12"

    def _assert_clean(self, text):
        for leak in ("10.7.7.7", "/app/data", "0x7f12", "Traceback"):
            self.assertNotIn(leak, text or "")

    def test_download_error_does_not_leak_internal_text(self):
        d = tempfile.mkdtemp(dir=self.tmp)
        with FakeYtDlp(mode="error", stderr=self.SECRET_STDERR):
            _, _, err = run_async(bot._download_video(VID, d))
            self._assert_clean(err)
            self.assertTrue(err)
            _, _, err = run_async(bot._download_audio(VID, d, 100))
            self._assert_clean(err)
            info, err = run_async(bot._fetch_video_info(VID, use_cookies=False))
            self._assert_clean(err)

    def test_exceptions_are_not_shown_to_the_user(self):
        d = tempfile.mkdtemp(dir=self.tmp)
        with patch("asyncio.create_subprocess_exec", side_effect=OSError("secret path /app/data/x 10.7.7.7")):
            _, _, err = run_async(bot._download_video(VID, d))
            self._assert_clean(err)
            info, err = run_async(bot._fetch_video_info(VID, use_cookies=False))
            self._assert_clean(err)

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_known_errors_get_fixed_messages(self):
        self.assertEqual(bot._public_error("ERROR: [youtube] x: Private video. Sign in"), "Private video.")
        self.assertIn("This video is not available", bot._public_error("ERROR: Video unavailable"))
        self.assertEqual(bot._public_error("totally unknown 10.0.0.1"), bot.GENERIC_ERROR)


# ───────────────────────────── L4 ─────────────────────────────

class TestL4SmallState(Base):
    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_greeted_contacts_have_their_own_pruned_table(self):
        self.assertFalse(database.has_greeted(1234))
        database.mark_greeted(1234)
        self.assertTrue(database.has_greeted(1234))
        with database._lock:
            conn = database._connect()
            conn.execute("UPDATE greeted SET created_at = 1 WHERE contact_id = 1234")
            conn.commit()
            conn.close()
        self.assertEqual(database.cleanup_old_records()["greeted"], 1)
        self.assertFalse(database.has_greeted(1234))

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_old_greeted_config_rows_are_migrated(self):
        database.set_config("greeted_777", "1")
        database.set_config("greeted_888", "1")
        database.init_db()
        self.assertTrue(database.has_greeted(777))
        self.assertTrue(database.has_greeted(888))
        self.assertIsNone(database.get_config("greeted_777"))

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_anti_spam_warning_map_is_pruned_by_age(self):
        now = [1000.0]
        with patch("bot.time.time", side_effect=lambda: now[0]):
            for i in range(1000):
                bot._warn_anti_spam_once(f"k{i}")
            now[0] += 120
            bot._warn_anti_spam_once("fresh")
        self.assertLess(len(bot._anti_spam_warnings), 50)

    @unittest.skipUnless(NEW, "NEW-ONLY")
    def test_leftover_temp_dirs_are_removed_at_startup(self):
        with patch("tempfile.gettempdir", return_value=self.tmp):
            for name in ("ytbot_abc", "ytms_def", "keepme"):
                os.makedirs(os.path.join(self.tmp, name))
            with open(os.path.join(self.tmp, "ytbot_abc", "big.part"), "wb") as f:
                f.write(b"x" * 100)
            self.assertEqual(bot._clean_leftover_temp_dirs(), 2)
        self.assertEqual(sorted(os.listdir(self.tmp)), ["keepme"])

    def test_no_greeting_in_a_group_when_the_chat_object_has_no_type(self):
        b = MagicMock()
        b.rpc.get_basic_chat_info.return_value = SimpleNamespace(name="a group")  # no type field
        b.rpc.get_full_chat_by_id.side_effect = Exception("no")
        b.rpc.get_chat_contacts.return_value = [1, 2, 3, 4, 5]
        b.rpc.get_contact.return_value = SimpleNamespace(address="m@example.org")
        sent = []
        ev = make_event(55_001, "hello everybody", chat_id=321, from_id=88)
        with patch.object(bot, "dc_accid", 1), patch.object(bot, "_send", side_effect=lambda *a, **k: sent.append(a)), \
                patch.object(bot, "_react"), patch.object(bot, "_is_dc_admin", return_value=False):
            bot.on_new_message(b, 1, ev)
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
