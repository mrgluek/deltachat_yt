"""A section download refused by ffmpeg (403 / exit code through a proxy) falls back to the full download
plus a local cut with the player clients unchanged, and is not retried with the mobile clients."""
import asyncio
import os
import sys
import tempfile
import shutil
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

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

FFMPEG_ERR = b"ERROR: ffmpeg exited with code 251"


class TestRetryPolicy(unittest.TestCase):
    def test_section_ffmpeg_failure_not_retried(self):
        self.assertFalse(bot._mobile_client_retry_useful("ffmpeg exited with code 251", 0, 5))
        self.assertFalse(bot._mobile_client_retry_useful("HTTP Error 403: Forbidden", 0, None))
        self.assertFalse(bot._mobile_client_retry_useful("Requested format is not available", 0, 5))

    def test_plain_download_still_retried(self):
        self.assertTrue(bot._mobile_client_retry_useful("HTTP Error 403: Forbidden", None, None))
        self.assertTrue(bot._mobile_client_retry_useful("Requested format is not available", None, None))
        self.assertFalse(bot._mobile_client_retry_useful("some other error", None, None))


class TestVideoSectionFallback(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, section_ok_clients=()):
        calls = []

        async def fake_ytdlp(cmd, url, **kw):
            calls.append(cmd)
            clients = [c for c in cmd if c.startswith("youtube:player_client=")]
            if "--download-sections" in cmd:
                return 1, b"", FFMPEG_ERR
            if clients and "ios" in clients[0]:
                return 1, b"", b"ERROR: Requested format is not available"
            base = os.path.join(self.dir, f"{bot._get_cache_id('WpKMlyykI-w')}.mp4")
            open(base, "wb").write(b"x")
            return 0, ('{"_filename": %r, "title": "t"}' % base).replace("'", '"').encode(), b""

        async def fake_ffmpeg(cmd, *a, **k):
            open(cmd[-1], "wb").write(b"y")
            return 0, b"", b""

        with patch.object(bot, "_run_ytdlp", side_effect=fake_ytdlp), \
             patch.object(bot, "_run_ffmpeg", side_effect=fake_ffmpeg), \
             patch.object(bot, "_find_cached_file", return_value=None):
            res = asyncio.run(bot._download_video("WpKMlyykI-w_0_5", self.dir, 360, start_time=0, end_time=5,
                                                  use_cookies=False, custom_proxy="http://proxy.invalid:1"))
        return res, calls

    def test_falls_back_to_full_download_with_default_clients(self):
        (path, info, err), calls = self._run()
        self.assertIsNone(err)
        self.assertTrue(path and os.path.exists(path))
        self.assertEqual(len(calls), 2)  # section attempt, one full download; no mobile retry
        full = calls[1]
        self.assertNotIn("--download-sections", full)
        self.assertFalse(any("ios" in a for a in full))


FORMAT_ERR = b"ERROR: [youtube] WpKMlyykI-w: Requested format is not available"


class TestSectionDefaultClients(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_fallback_error_matcher(self):
        self.assertTrue(bot._section_fallback_error("ERROR: Requested format is not available"))
        self.assertTrue(bot._section_fallback_error("ffmpeg exited with code 251"))
        self.assertFalse(bot._section_fallback_error("Private video"))

    def test_log_redacts_credentials_and_truncates(self):
        with self.assertLogs(bot.logger, "WARNING") as cm:
            bot._log_attempt_failure("video", "abc", "boom http://user:secret@proxy.example:8080/ " + "x" * 500)
        out = cm.output[0]
        self.assertNotIn("secret", out)
        self.assertLessEqual(len(out), 400)

    def test_video_section_no_forced_client_and_format_error_falls_back(self):
        calls = []

        async def fake_ytdlp(cmd, url, **kw):
            calls.append(cmd)
            if "--download-sections" in cmd:
                return 1, b"", FORMAT_ERR
            base = os.path.join(self.dir, f"{bot._get_cache_id('WpKMlyykI-w')}.mp4")
            with open(base, "wb") as f:
                f.write(b"x")
            return 0, ('{"_filename": "%s", "title": "t"}' % base).encode(), b""

        async def fake_ffmpeg(cmd, *a, **k):
            with open(cmd[-1], "wb") as f:
                f.write(b"y")
            return 0, b"", b""

        with patch.object(bot, "_run_ytdlp", side_effect=fake_ytdlp), \
             patch.object(bot, "_run_ffmpeg", side_effect=fake_ffmpeg), \
             patch.object(bot, "_find_cached_file", return_value=None):
            path, info, err = asyncio.run(bot._download_video(
                "WpKMlyykI-w_0_263", self.dir, 360, start_time=0, end_time=263, use_cookies=False))
        self.assertIsNone(err)
        self.assertTrue(path and os.path.exists(path))
        self.assertEqual(len(calls), 2)
        for c in calls:
            self.assertFalse(any("player_client" in a for a in c), c)

    def test_audio_download_no_forced_client(self):
        # audio sections are cut from a base download; its yt-dlp call must not force mobile clients either
        calls = []

        async def fake_ytdlp(cmd, url, **kw):
            calls.append(cmd)
            return 1, b"", FORMAT_ERR

        with patch.object(bot, "_run_ytdlp", side_effect=fake_ytdlp), \
             patch.object(bot, "_find_cached_file", return_value=None):
            asyncio.run(bot._download_audio("WpKMlyykI-w", self.dir, 300, start_time=0, end_time=263,
                                            use_cookies=False))
        self.assertTrue(calls)
        # the first call; the mobile clients are only the retry of a failed plain download
        self.assertFalse(any("player_client" in a for a in calls[0]), calls[0])


if __name__ == "__main__":
    unittest.main()
