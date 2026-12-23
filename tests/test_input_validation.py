"""Validation of video links and IDs, preview link resolution and downloaded file names. Offline."""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bot

PREVIEW = "https://yandex.ru/video/preview/1234567890"
GOOD = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
ID = "dQw4w9WgXcQ"
# not links and not IDs, although a supported link pattern is found in them
NOT_LINKS = ("youtu.be/AAAAAAAAAAA", "x/youtu.be/AAAAAAAAAAA/../../y", "../youtu.be/AAAAAAAAAAA")
REFUSAL = "❌ That is not a video link or ID."


def _msg():
    msg = MagicMock()
    msg.id, msg.chat_id, msg.from_id = 1, 2, 3
    return msg


def _page(*values) -> bytes:
    return "".join('{"videoUrl": %s}' % json.dumps(v) for v in values).encode()


def _resolve(*values, resolver=None, url=PREVIEW):
    with patch.object(bot, "_http_fetch", return_value=_page(*values)), \
         patch.object(bot.netsafe, "resolve_public", side_effect=resolver):
        return bot._resolve_yandex_preview(url)


class PreviewResolution(unittest.TestCase):
    def test_a_value_that_is_not_a_link_is_not_returned(self):
        for value in NOT_LINKS:
            with self.subTest(value=value):
                self.assertIsNone(_resolve(value))

    def test_the_next_proper_link_is_taken(self):
        self.assertEqual(_resolve(NOT_LINKS[0], GOOD), GOOD)

    def test_a_link_to_a_blocked_address_is_skipped(self):
        def resolver(host, port):
            if host == "internal.example.com":
                raise bot.netsafe.BlockedAddressError("blocked")
        self.assertEqual(_resolve("https://internal.example.com/w/abc", GOOD, resolver=resolver), GOOD)

    def test_the_start_time_is_still_carried_over(self):
        self.assertEqual(_resolve(GOOD, url=PREVIEW + "?t=51"), GOOD + "&t=51")

    def test_lookups_are_bounded_on_a_page_with_thousands_of_links(self):
        calls = []

        def resolver(host, port):
            calls.append(host)
            raise bot.netsafe.BlockedAddressError("blocked")
        self.assertIsNone(_resolve(*[f"https://h{i}.example.com/w/abc" for i in range(3000)], resolver=resolver))
        self.assertLessEqual(len(calls), 5)

    def test_a_link_that_only_contains_a_preview_link_is_not_a_preview(self):
        with patch.object(bot, "_resolve_yandex_preview", return_value=None) as resolve, \
             patch.object(bot, "is_safe_url", return_value=False), \
             patch.object(bot, "_send"), patch.object(bot, "_react"):
            asyncio.run(bot._do_download(MagicMock(), 1, _msg(), "https://example.com/" + PREVIEW, "video"))
        resolve.assert_not_called()


class FileNames(unittest.TestCase):
    def test_ids_are_kept_and_everything_else_is_hashed(self):
        for value in (ID, "0123456789abcdef", "dummy_vid_123"):
            self.assertEqual(bot._get_cache_id(value), value)
        for value in NOT_LINKS + (GOOD, "..", "/etc/passwd", "a/b", ID + "\n", "x" * 300):
            with self.subTest(value=value):
                self.assertRegex(bot._get_cache_id(value), r"\A[0-9a-f]{16}\Z")

    def test_the_cache_lookup_stays_in_the_cache_directory(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        cache = os.path.join(root, "cache")
        os.mkdir(cache)
        full, empty = os.path.join(root, "full.mp4"), os.path.join(root, "empty.mp4")
        with open(full, "wb") as f:
            f.write(b"x")
        open(empty, "wb").close()
        with patch.object(bot, "CACHE_DIR", cache):
            self.assertIsNone(bot._find_cached_file("../full", "video"))
            self.assertIsNone(bot._find_cached_file("../empty", "video"))
        self.assertTrue(os.path.exists(empty))


class Entrances(unittest.TestCase):
    """A value that is neither a link nor an ID is refused before any file or network work."""

    def _refused(self, run):
        with patch.object(bot, "_send") as send, patch.object(bot, "_react"), \
             patch.object(bot, "_check_disk_space", return_value=True), \
             patch.object(bot, "_find_cached_file", return_value=None) as cached, \
             patch.object(bot, "_fetch_video_info_with_fallback",
                          new=AsyncMock(return_value=(None, "no info", 0))) as fetch:
            run()
        fetch.assert_not_called()
        cached.assert_not_called()
        self.assertEqual(send.call_args.args[3], REFUSAL)

    def test_download(self):
        for kind in ("video", "audio"):
            for value in NOT_LINKS:
                with self.subTest(kind=kind, value=value):
                    self._refused(lambda: asyncio.run(bot._do_download(MagicMock(), 1, _msg(), value, kind)))

    def test_save_to_navidrome(self):
        config = ("http://nav", "user", "password", None, None, "music")
        with patch.object(bot, "_get_navidrome_config", return_value=config):
            self._refused(lambda: asyncio.run(bot._do_ytms(MagicMock(), 1, _msg(), NOT_LINKS[1])))

    def test_save_to_jellyfin(self):
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media)
        with patch.object(bot, "_get_jellyfin_config", return_value=(None, None, media)), \
             patch.object(bot, "_yts_free_space_error", return_value=None):
            self._refused(lambda: asyncio.run(bot._do_yts(MagicMock(), 1, _msg(), NOT_LINKS[1])))

    def test_links_and_ids_are_accepted(self):
        for value in (ID, GOOD, "0123456789abcdef"):
            self.assertTrue(bot._is_video_ref(value))


class ReportedFileName(unittest.TestCase):
    """A file name reported by yt-dlp outside the run's directory is neither used nor removed."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.out = os.path.join(self.root, "out")
        os.mkdir(self.out)

    def _run(self, name, download):
        outside = os.path.join(self.root, name)
        with open(outside, "wb") as f:
            f.write(b"x" * 100)
        stdout = json.dumps({"_filename": outside, "duration": 10}).encode()
        with patch.object(bot, "_run_ytdlp", new=AsyncMock(return_value=(0, stdout, b""))), \
             patch.object(bot, "MAX_FILESIZE_BYTES", 10), patch.object(bot, "_tag_audio_file"), \
             patch.object(bot, "_process_subtitles_and_lyrics"):
            path, _, error = asyncio.run(download())
        self.assertIsNone(path)
        self.assertEqual(error, "Download completed but file not found")
        self.assertTrue(os.path.exists(outside))

    def test_video(self):
        self._run("other.mp4", lambda: bot._download_video(ID, self.out))

    def test_audio(self):
        self._run("other.mp3", lambda: bot._download_audio(ID, self.out, 10))


if __name__ == "__main__":
    unittest.main()
