"""Downloads through a proxy channel fail fast: short socket timeout, few retries, small Range requests for
YouTube, and a stalled download (no data for a while after data started) is killed so the next channel runs.
The direct channel and link info keep yt-dlp's defaults. No network."""
import asyncio
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

try:
    import deltachat2  # noqa: F401
except ImportError:
    sys.modules['deltachat2'] = MagicMock()
try:
    import deltabot_cli  # noqa: F401
except ImportError:
    m = MagicMock()
    m.BotCli = type("BotCli", (), {"__init__": lambda s, *a, **k: None, "on": lambda s, *a, **k: (lambda f: f),
                                   "on_init": lambda s, f: f, "on_start": lambda s, f: f, "start": lambda s: None})
    sys.modules['deltabot_cli'] = m

import bot


def _opt(args, name):
    return args[args.index(name) + 1]


class TestArgs(unittest.TestCase):
    def test_direct_channel_keeps_defaults(self):
        self.assertEqual(bot._proxy_download_args("https://youtu.be/abc", None), [])
        self.assertEqual(bot._proxy_download_args("abc", ""), [])

    def test_proxy_channel_youtube(self):
        for url in ("abc", "https://youtu.be/abc", "https://www.youtube.com/watch?v=abc", "https://music.youtube.com/watch?v=abc"):
            a = bot._proxy_download_args(url, "socks5://p.example:1080")
            self.assertEqual(_opt(a, "--socket-timeout"), "15", url)
            self.assertEqual(_opt(a, "--retries"), "3", url)
            self.assertEqual(_opt(a, "--fragment-retries"), "3", url)
            self.assertEqual(_opt(a, "--http-chunk-size"), "4M", url)
            self.assertEqual(_opt(a, "--retry-sleep"), "http:1", url)

    def test_chunking_only_for_youtube(self):
        a = bot._proxy_download_args("https://vk.com/video-1_2", "http://p.example:3128")
        self.assertNotIn("--http-chunk-size", a)
        self.assertEqual(_opt(a, "--retries"), "3")
        self.assertNotIn("--http-chunk-size",
                         bot._proxy_download_args("https://evil.example/?u=youtube.com", "http://p.example:3128"))

    def test_chunk_size_is_valid_for_ytdlp(self):
        from yt_dlp.utils import parse_bytes
        self.assertEqual(parse_bytes(bot.PROXY_CHUNK_SIZE), 4 * 1024 * 1024)

    def test_failing_fast_is_faster_than_the_defaults(self):
        # yt-dlp defaults: 20 s socket timeout, 10 retries (about 220 s of waiting before the next channel)
        worst = (bot.PROXY_RETRIES + 1) * bot.PROXY_SOCKET_TIMEOUT + bot.PROXY_RETRIES
        self.assertLess(worst, 90)
        self.assertLess(bot.PROXY_STALL_SECONDS, bot.YTDLP_DOWNLOAD_TIMEOUT / 2)


class TestRunYtdlp(unittest.TestCase):
    def _run(self, proxy, watch_dir, long_transfer=False):
        seen = {}

        async def fake_run_tool(cmd, timeout, env=None, **kw):
            seen["cmd"], seen["kw"] = cmd, kw
            return 0, b"{}", b""

        kwargs = dict(active_proxy=proxy, use_cookies=False, timeout=5, watch_dir=watch_dir,
                      max_dir_bytes=1000 if watch_dir else None, long_transfer=long_transfer)
        with patch.object(bot, "_run_tool", fake_run_tool), \
                patch.object(bot.netsafe, "local_proxy_url", return_value="http://127.0.0.1:4999"):
            asyncio.run(bot._run_ytdlp(["yt-dlp"], "https://youtu.be/abc", **kwargs))
        return seen

    def test_download_through_proxy(self):
        seen = self._run("http://p.example:3128", "/tmp")
        self.assertIn("--socket-timeout", seen["cmd"])
        self.assertEqual(seen["cmd"][-1], "https://youtu.be/abc")
        self.assertEqual(seen["kw"]["stall_seconds"], bot.PROXY_STALL_SECONDS)

    def test_direct_download_unchanged(self):
        seen = self._run(None, "/tmp")
        self.assertNotIn("--socket-timeout", seen["cmd"])
        self.assertIsNone(seen["kw"]["stall_seconds"])

    def test_info_fetch_unchanged(self):
        seen = self._run("http://p.example:3128", None)  # no watch_dir: link info and metadata
        self.assertNotIn("--socket-timeout", seen["cmd"])
        self.assertIsNone(seen["kw"]["stall_seconds"])

    def test_long_library_transfer_unchanged(self):
        seen = self._run("http://p.example:3128", "/tmp", long_transfer=True)  # /yts: one stream may run for an hour
        self.assertNotIn("--retries", seen["cmd"])
        self.assertIsNone(seen["kw"]["stall_seconds"])


class TestStallWatch(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        p = patch.object(bot, "WATCH_INTERVAL", 0.1)
        p.start()
        self.addCleanup(p.stop)

    def _go(self, script, stall, timeout=15):
        t = time.monotonic()
        try:
            res = asyncio.run(bot._run_tool(["sh", "-c", script], timeout, watch_dir=self.d,
                                            stall_seconds=stall))
            return res, time.monotonic() - t
        except bot.DownloadStalled:
            return "stalled", time.monotonic() - t

    def test_stall_after_data_kills_the_group(self):
        res, took = self._go(f"echo data > {self.d}/f.part; sleep 30", stall=1.0)
        self.assertEqual(res, "stalled")
        self.assertLess(took, 6)

    def test_growing_download_is_not_stalled(self):
        res, _ = self._go(f"for i in 1 2 3 4 5 6 7 8; do echo $i >> {self.d}/f.part; sleep 0.4; done", stall=1.5)
        self.assertEqual(res[0], 0)

    def test_quiet_start_is_not_a_stall(self):
        # extraction before the first byte has its own timeouts; only a stop after data counts
        res, _ = self._go("sleep 2.5", stall=1.0)
        self.assertEqual(res[0], 0)

    def test_old_files_in_the_directory_do_not_arm_it(self):
        with open(os.path.join(self.d, "old"), "w") as f:
            f.write("x" * 100)
        res, _ = self._go("sleep 2.5", stall=1.0)
        self.assertEqual(res[0], 0)

    def test_no_stall_setting_keeps_old_behaviour(self):
        res, _ = self._go(f"echo data > {self.d}/f.part; sleep 2", stall=None)
        self.assertEqual(res[0], 0)


class TestDownloaderResult(unittest.TestCase):
    def _stall(self, fn, *args):
        async def boom(*a, **k):
            raise bot.DownloadStalled()
        with patch.object(bot, "_run_ytdlp", boom):
            return asyncio.run(fn(*args))

    def test_video_and_audio_report_a_stall_so_the_next_channel_runs(self):
        d = tempfile.mkdtemp()
        _, _, err = self._stall(bot._download_video, "abc", d, 360)
        self.assertIn("stalled", err)
        _, _, err = self._stall(bot._download_audio, "abc", d, 100)
        self.assertIn("stalled", err)


if __name__ == "__main__":
    unittest.main()
