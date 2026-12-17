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

    def test_plain_download_still_retried(self):
        self.assertTrue(bot._mobile_client_retry_useful("HTTP Error 403: Forbidden", None, None))
        self.assertTrue(bot._mobile_client_retry_useful("Requested format is not available", 0, 5))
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


if __name__ == "__main__":
    unittest.main()
