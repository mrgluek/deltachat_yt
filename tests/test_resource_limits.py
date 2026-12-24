"""Limits on stored data, tool output, time ranges, downloads and replies; library saves; proxy choice.
SQLite in a temp file; no network."""
import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bot
import database

JPEG = b"\xff\xd8\xff\xe0" + b"j" * 96
VID = "dQw4w9WgXcQ"


def _msg(mid=1, chat=2, sender=3, text="x", forwarded=False):
    msg = MagicMock()
    msg.id, msg.chat_id, msg.from_id, msg.text = mid, chat, sender, text
    msg.is_forwarded, msg.is_bot, msg.quote = forwarded, False, None
    return msg


def _event(*args, **kwargs):
    event = MagicMock()
    event.msg = _msg(*args, **kwargs)
    return event


class Case(unittest.TestCase):
    """Temp directory and database, a disk with free space, empty rate-limit state."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="limits_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.db = os.path.join(self.dir, "t.db")
        self.thumbs = os.path.join(self.dir, "thumbs")
        os.mkdir(self.thumbs)
        self.disk = MagicMock(total=100, used=50, free=50)
        self.use(patch.object(database, "DB_PATH", self.db))
        self.use(patch.object(bot, "THUMB_CACHE_DIR", self.thumbs))
        self.use(patch.object(bot, "_thumb_usage", None, create=True))
        self.use(patch("bot.shutil.disk_usage", side_effect=lambda path: self.disk))
        self.use(patch.object(bot, "_link_info_hits", {}))
        self.use(patch.object(bot, "_user_rate_limits", {}))
        self.use(patch.object(bot, "dc_accid", 1))
        database.init_db()

    def use(self, patcher):
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def sql(self, query, args=()):
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute(query, args).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()


class Thumbnails(Case):
    def setUp(self):
        super().setUp()
        self.use(patch.object(bot, "is_safe_url", return_value=True))
        self.fetch = self.use(patch.object(bot, "_http_fetch", return_value=JPEG))

    def _files(self):
        names = os.listdir(self.thumbs)
        return len(names), sum(os.path.getsize(os.path.join(self.thumbs, n)) for n in names)

    def _fill(self, count):
        for i in range(count):
            path = os.path.join(self.thumbs, f"old{i:05d}.jpg")
            with open(path, "wb") as f:
                f.write(JPEG)
            os.utime(path, (1000 + i, 1000 + i))

    def test_the_directory_stays_within_its_limits_with_few_scans(self):
        self._fill(3000)
        scans = []
        real_scandir = os.scandir

        def counting(path="."):
            if path == self.thumbs:
                scans.append(1)
            return real_scandir(path)
        with patch("bot.os.scandir", side_effect=counting):
            for i in range(1000):
                self.assertTrue(bot._download_thumbnail("https://img.example.org/t.jpg", f"new{i:05d}"))
        count, _ = self._files()
        self.assertLessEqual(count, 2000)
        self.assertLessEqual(len(scans), 5)
        self.assertTrue(os.path.exists(os.path.join(self.thumbs, "new00999.jpg")))
        self.assertFalse(os.path.exists(os.path.join(self.thumbs, "old00000.jpg")))

    def test_the_total_size_is_limited(self):
        self.use(patch.object(bot, "THUMB_CACHE_MAX_BYTES", 5000, create=True))
        for i in range(200):
            bot._download_thumbnail("https://img.example.org/t.jpg", f"t{i}")
        self.assertLessEqual(self._files()[1], 5000)

    def test_nothing_is_fetched_when_the_disk_is_almost_full(self):
        self.disk = MagicMock(total=100, used=95, free=5)
        self.assertIsNone(bot._download_thumbnail("https://img.example.org/t.jpg", "x"))
        self.fetch.assert_not_called()


class StoredMetadata(Case):
    INFO = {"id": VID, "title": "Title", "duration": 100, "description": "d",
            "formats": [{"format_id": "1", "vcodec": "none", "acodec": "opus", "abr": 128, "filesize": 1000,
                         "http_headers": {"User-Agent": "u" * 500}, "url": "https://example.org/" + "u" * 2000}] * 50,
            "automatic_captions": {f"l{i}": [{"url": "u" * 1000}] for i in range(150)}}

    def setUp(self):
        super().setUp()
        self.use(patch.object(bot, "_extract_chapters_from_comments", return_value=[]))  # no network

    def _show(self, info, video_id=VID):
        sent = []
        with patch.object(bot, "_fetch_video_info_with_fallback", new=AsyncMock(return_value=(info, None, 0))), \
             patch.object(bot, "_is_dc_admin", return_value=False), patch.object(bot, "_react"), \
             patch.object(bot, "_send", side_effect=lambda *a, **k: sent.append(a[3])):
            bot._handle_link_info(MagicMock(), 1, _msg(), video_id)
        return sent

    def test_only_the_used_fields_are_stored_and_the_listing_is_the_same(self):
        fresh = self._show(self.INFO)
        (stored,), = self.sql("SELECT info_json FROM info_cache WHERE video_id = ?", (VID,))
        self.assertLess(len(stored), 10_000)
        self.assertNotIn("automatic_captions", stored)
        self.assertNotIn("http_headers", stored)
        with patch.object(bot, "_link_shown", {}):
            self.assertEqual(self._show(None), fresh)  # from the stored row: nothing is fetched again

    def test_an_oversized_entry_is_not_stored(self):
        self._show(dict(self.INFO, description="d" * 300_000))
        self.assertEqual(self.sql("SELECT count(*) FROM info_cache WHERE video_id = ?", (VID,)), [(0,)])

    def test_nothing_is_stored_when_the_disk_is_almost_full(self):
        self.disk = MagicMock(total=100, used=95, free=5)
        self.assertEqual(len(self._show(self.INFO)), 1)  # the listing is still sent
        self.assertEqual(self.sql("SELECT count(*) FROM info_cache WHERE video_id = ?", (VID,)), [(0,)])

    def test_the_table_is_bounded_with_one_connection_per_store(self):
        conn = sqlite3.connect(self.db)
        conn.executemany("INSERT INTO info_cache (video_id, info_json, thumb_path, created_at) "
                         "VALUES (?, '{}', '', CAST(strftime('%s','now') AS INTEGER) - 5000 + ?)",
                         [(f"k{i}", i) for i in range(5000)])
        conn.commit()
        conn.close()
        with patch.object(database, "_connect", wraps=database._connect) as connect:
            database.set_cached_info("newest", "{}", "")
        self.assertEqual(connect.call_count, 1)
        self.assertEqual(self.sql("SELECT count(*) FROM info_cache"), [(2000,)])
        self.assertEqual(self.sql("SELECT count(*) FROM info_cache WHERE video_id IN ('newest', 'k4999')"), [(2,)])


class ToolOutput(unittest.TestCase):
    def _run(self, script):
        return asyncio.run(bot._run_tool(["sh", "-c", script], 30))

    def test_too_much_stdout_stops_the_command(self):
        with patch.object(bot, "TOOL_MAX_STDOUT_BYTES", 100_000, create=True):
            with self.assertRaises(bot.DirTooLarge):
                self._run("head -c 3000000 /dev/zero; sleep 20")

    def test_stderr_keeps_its_end(self):
        with patch.object(bot, "TOOL_MAX_STDERR_BYTES", 100_000, create=True):
            rc, out, err = self._run("head -c 3000000 /dev/zero >&2; echo last-line >&2; echo ok; exit 3")
        self.assertEqual((rc, out), (3, b"ok\n"))
        self.assertLessEqual(len(err), 100_000)
        self.assertTrue(err.endswith(b"last-line\n"))


class Library(Case):
    INFO = {"title": "Song", "artist": "Band", "album": "Record"}

    def _source(self, content, name="a.opus"):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as f:
            f.write(content)
        return path

    def _save(self, content, info=None, lyrics=None):
        src = self._source(content)
        if lyrics:
            self._source(lyrics, "a.lrc")
        with patch.object(bot, "_tag_audio_file"):
            return bot._save_to_navidrome(src, info or self.INFO, os.path.join(self.dir, "music"))

    def _read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def test_an_existing_track_and_its_lyrics_are_not_overwritten(self):
        dest, lrc, error = self._save(b"first", lyrics=b"[00:01.00]first")
        self.assertIsNone(error)
        again, _, error = self._save(b"second", lyrics=b"[00:01.00]second")
        self.assertEqual(again, dest)
        self.assertTrue(error)
        self.assertEqual(self._read(dest), b"first")
        self.assertEqual(self._read(lrc), b"[00:01.00]first")

    def test_long_non_latin_names_are_saved(self):
        for text in ("音" * 120, "🎵" * 120, "я" * 120):
            dest, _, error = self._save(b"x", info={"title": text, "artist": text, "album": text})
            self.assertIsNone(error)
            self.assertTrue(os.path.exists(dest))

    def test_lyrics_missed_by_an_earlier_save_are_added(self):
        dest, lrc, _ = self._save(b"first")
        self.assertIsNone(lrc)
        _, lrc, error = self._save(b"second", lyrics=b"[00:01.00]words")
        self.assertTrue(error)
        self.assertEqual(self._read(lrc), b"[00:01.00]words")
        self.assertEqual(self._read(dest), b"first")

    def test_a_track_is_under_its_name_only_when_complete(self):
        music = os.path.join(self.dir, "music")
        final = os.path.join(music, "Band", "Record", "Song.opus")
        seen = []
        real_copy = shutil.copyfileobj

        def copying(src, out, *args):
            seen.append(os.path.exists(final))  # what a kill during the copy would leave behind
            return real_copy(src, out, *args)
        with patch("bot.shutil.copyfileobj", side_effect=copying), \
             patch.object(bot, "_tag_audio_file", side_effect=lambda *a, **k: seen.append(os.path.exists(final))):
            _, _, error = bot._save_to_navidrome(self._source(b"audio"), self.INFO, music)
        self.assertIsNone(error)
        self.assertEqual(seen, [False, False])
        self.assertEqual(self._read(final), b"audio")
        self.assertEqual(os.listdir(os.path.dirname(final)), ["Song.opus"])

    def test_a_failed_copy_leaves_nothing_and_can_be_repeated(self):
        def failing(src, out, *args):
            out.write(b"par")
            raise OSError("disk error")
        with patch("bot.shutil.copyfileobj", side_effect=failing):
            _, _, error = self._save(b"audio")
        self.assertIn("disk error", error)
        self.assertEqual(os.listdir(os.path.join(self.dir, "music", "Band", "Record")), [])
        dest, _, error = self._save(b"audio")
        self.assertIsNone(error)
        self.assertEqual(self._read(dest), b"audio")

    def test_a_track_that_appears_meanwhile_is_kept(self):
        music = os.path.join(self.dir, "music")
        final = os.path.join(music, "Band", "Record", "Song.opus")

        def other_save(*args, **kwargs):
            with open(final, "wb") as f:
                f.write(b"theirs")
        with patch.object(bot, "_tag_audio_file", side_effect=other_save):
            _, _, error = bot._save_to_navidrome(self._source(b"ours"), self.INFO, music)
        self.assertTrue(error)
        self.assertEqual(self._read(final), b"theirs")
        self.assertEqual(os.listdir(os.path.dirname(final)), ["Song.opus"])

    def test_saving_again_says_so_and_offers_the_next_part(self):
        info = {"title": "Song", "artist": "Band", "duration": 7000}
        cached = self._source(b"first", "cached.opus")
        sent = []
        config = ("http://nav", "user", "password", None, None, os.path.join(self.dir, "music"))
        with patch.object(bot, "_get_navidrome_config", return_value=config), \
             patch.object(bot, "_check_disk_space", return_value=True), patch.object(bot, "_react"), \
             patch.object(bot, "_send", side_effect=lambda *a, **k: sent.append(a[3])), \
             patch.object(bot, "_fetch_video_info_with_fallback", new=AsyncMock(return_value=(info, None, 0))), \
             patch.object(bot, "_find_cached_file", return_value=cached), patch.object(bot, "_tag_audio_file"), \
             patch.object(bot, "_trigger_subsonic_scan", side_effect=[(False, "server down"), (True, "started")]) as scan, \
             patch.object(database, "add_download") as add:
            for _ in range(2):
                asyncio.run(bot._do_ytms(MagicMock(), 1, _msg(), VID))
        self.assertIn("Saved to Navidrome library", sent[0])
        self.assertIn("Already in the Navidrome library", sent[1])
        self.assertIn("Next part 2/", sent[1])
        self.assertIn("server down", sent[0])
        self.assertIn("started", sent[1])  # the scan that failed the first time is asked for again
        self.assertEqual((scan.call_count, add.call_count), (2, 1))

    def test_a_forwarded_command_does_not_run(self):
        with patch.object(bot, "_is_dc_admin", return_value=True), patch.object(bot, "_is_bot_blocked", return_value=False), \
             patch.object(bot, "_send") as send, patch("bot.threading.Thread") as thread:
            bot.ytms_command(MagicMock(), 1, _event(mid=901, text=f"/ytms {VID}", forwarded=True))
        thread.assert_not_called()
        self.assertIn("forwarded", send.call_args.args[3])


class TimeRanges(Case):
    RANGES = ("start=10&end=0", "start=0&end=0", "start=100&end=20", "start=-5", "end=-5")

    def test_a_download_with_a_range_that_cannot_be_cut_fetches_no_audio(self):
        for query in self.RANGES:
            with self.subTest(query=query), \
                 patch.object(bot, "_check_disk_space", return_value=True), patch.object(bot, "_react"), \
                 patch.object(bot, "_send") as send, patch.object(bot, "is_safe_url", return_value=True), \
                 patch.object(bot, "_find_cached_file", return_value=None), \
                 patch.object(bot, "_fetch_video_info_with_fallback",
                              new=AsyncMock(return_value=({"duration": 600}, None, 0))), \
                 patch.object(bot, "_download_audio", new=AsyncMock(return_value=(None, None, "x"))) as download:
                asyncio.run(bot._do_download(MagicMock(), 1, _msg(), f"https://youtu.be/{VID}?{query}", "audio"))
                download.assert_not_called()
                self.assertRegex(send.call_args.args[3], "End time must be after|cannot be negative")

    def test_saving_with_such_a_range_fetches_no_audio(self):
        config = ("http://nav", "user", "password", None, None, self.dir)
        with patch.object(bot, "_get_navidrome_config", return_value=config), \
             patch.object(bot, "_check_disk_space", return_value=True), patch.object(bot, "_react"), \
             patch.object(bot, "_send"), patch.object(bot, "_find_cached_file", return_value=None), \
             patch.object(bot, "_fetch_video_info_with_fallback",
                          new=AsyncMock(return_value=({"duration": 600}, None, 0))), \
             patch.object(bot, "_download_audio", new=AsyncMock(return_value=(None, None, "x"))) as download:
            asyncio.run(bot._do_ytms(MagicMock(), 1, _msg(), f"https://youtu.be/{VID}?start=10&end=0"))
        download.assert_not_called()


class SectionBase(unittest.TestCase):
    def test_only_the_time_parameters_are_dropped(self):
        for url, base in (
            ("https://www.facebook.com/watch?v=123456&start=10&end=20", "https://www.facebook.com/watch?v=123456"),
            ("https://vk.com/video?z=video-1_2&t=51", "https://vk.com/video?z=video-1_2"),
            ("https://vimeo.com/123?start=1&end=2", "https://vimeo.com/123"),
            ("https://vimeo.com/123", "https://vimeo.com/123"),
            (f"https://youtu.be/{VID}?t=5", VID),
            (f"{VID}?t=5", VID),
            ("https://vimeo.com/1?share=copy#x", "https://vimeo.com/1?share=copy"),
            ("https://vimeo.com/1?t=5#x", "https://vimeo.com/1"),
            ("https://vimeo.com/1?#x", "https://vimeo.com/1"),
            ("https://vimeo.com/1#t=30", "https://vimeo.com/1"),
            ("https://peertube.example.com/w/abc#comments", "https://peertube.example.com/w/abc"),
            ("https://vimeo.com/1#a?b", "https://vimeo.com/1"),
        ):
            with self.subTest(url=url):
                self.assertEqual(bot._get_base_video_id(url), base)

    def test_a_section_command_keeps_its_range(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        with patch.object(database, "DB_PATH", os.path.join(folder, "t.db")):
            database.init_db()
            for url in ("https://vimeo.com/1?share=copy#x", "https://vimeo.com/1?share=copy&t=5#x",
                        "https://vimeo.com/2?share=copy", "https://vimeo.com/3#t=30", "https://vimeo.com/4#a?b"):
                with self.subTest(url=url):
                    base = bot._get_base_video_id(url)  # as the buttons of a listing are built
                    short_id = bot._get_cache_id(base)
                    database.add_url_mapping(short_id, base)
                    command = bot._extract_video_id(f"{short_id}_600_1200")
                    self.assertEqual(bot._parse_time_param(command), (600, 1200))


class PictureRoute(Case):
    """Thumbnails and cover art go the way the page went."""
    PAGE = "https://vimeo.com/1"
    INFO = {"id": "1", "title": "T", "duration": 100, "thumbnail": "https://img.example.org/t.jpg"}

    def setUp(self):
        super().setUp()
        for name, value in (("PROXY", "http://global:1"), ("RU_PROXY", "http://ru:1"), ("BACKUP_PROXY", "http://backup:1"),
                            ("YANDEX_PROXY", None)):
            self.use(patch.object(bot, name, value))
        self.seen = []
        self.broken = False

        def fetch(url, **kwargs):
            self.seen.append(kwargs.get("upstream"))
            if self.broken:
                raise OSError("timed out")
            return JPEG
        self.use(patch.object(bot, "_http_fetch", side_effect=fetch))
        self.use(patch.object(bot, "is_safe_url", return_value=True))
        self.use(patch.object(bot, "_extract_chapters_from_comments", return_value=[]))
        self.use(patch.object(bot, "_get_fallback_configs", return_value=[
            {"use_cookies": False, "proxy": None, "name": "default", "desc": "default"},
            {"use_cookies": False, "proxy": "", "name": "direct", "desc": "direct"}]))
        self.use(patch.object(bot, "_link_shown", {}))

    def _show(self, working_proxy, chat=2):
        async def info(video_id, use_cookies=True, custom_proxy=None, **kwargs):
            if custom_proxy != working_proxy:
                return None, "Timeout (30s)"
            return dict(self.INFO), None
        with patch.object(bot, "_fetch_video_info", side_effect=info), patch.object(bot, "_send"), \
             patch.object(bot, "_react"), patch.object(bot, "_is_dc_admin", return_value=False), \
             patch.object(bot, "_note_all_failed"):
            bot._handle_link_info(MagicMock(), 1, _msg(chat=chat), self.PAGE)

    def test_a_page_reached_without_the_proxy_gets_its_thumbnail_without_it(self):
        self._show(working_proxy="")
        self.assertEqual(self.seen, [""])

    def test_a_page_reached_through_the_proxy_never_goes_direct(self):
        self.broken = True
        self._show(working_proxy=None)
        self.assertEqual(self.seen, ["http://global:1"])  # one try, no second one without the proxy

    def test_a_thumbnail_fetched_again_later_uses_the_stored_route(self):
        self.broken = True
        self._show(working_proxy="")
        self.broken = False
        self._show(working_proxy=None, chat=3)  # from the stored row: no info fetch
        self.assertEqual(self.seen, ["", ""])

    def _cover(self, info):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        track = os.path.join(folder, "a.mp3")
        with open(track, "wb") as f:
            f.write(b"\0" * 100)
        self.seen.clear()
        with patch.dict(sys.modules, {"mutagen": MagicMock(), "mutagen.id3": MagicMock()}):
            bot._tag_audio_file(track, dict(info, thumbnail=self.INFO["thumbnail"]), webpage_url=self.PAGE)
        return self.seen

    def test_cover_art_follows_the_channel(self):
        for channel, upstream in (("direct+cookies", ""), ("backup", "http://backup:1"), ("ru", "http://ru:1"),
                                  ("default", "http://global:1"), (None, "http://global:1")):
            with self.subTest(channel=channel):
                self.assertEqual(self._cover({"_bot_channel": channel} if channel else {}), [upstream])

    def test_the_download_sets_the_channel_itself(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        with open(os.path.join(folder, f"{VID}.opus"), "wb") as f:
            f.write(b"x")
        stdout = json.dumps(dict(self.INFO, _bot_channel="direct")).encode()  # whatever the tool says
        with patch.object(bot, "_run_ytdlp", new=AsyncMock(return_value=(0, stdout, b""))), \
             patch.object(bot, "_process_subtitles_and_lyrics"), \
             patch.dict(sys.modules, {"mutagen": MagicMock(), "mutagen.oggopus": MagicMock(), "mutagen.flac": MagicMock()}):
            _, info, error = asyncio.run(bot._download_audio(VID, folder, 100, use_cookies=False,
                                                             custom_proxy="http://backup:1"))
        self.assertIsNone(error)
        self.assertEqual(info["_bot_channel"], "backup")
        self.assertEqual(self.seen, ["http://backup:1"])


class LoadPerShownLink(Case):
    def test_connections_and_free_space_checks_stay_bounded_with_a_full_table(self):
        conn = sqlite3.connect(self.db)
        conn.executemany("INSERT INTO info_cache (video_id, info_json, thumb_path) VALUES (?, ?, '')",
                         [(f"k{i}", "x" * 2000) for i in range(2000)])
        conn.commit()
        conn.close()
        self.use(patch.object(bot, "is_safe_url", return_value=True))
        self.use(patch.object(bot, "_http_fetch", return_value=JPEG))
        self.use(patch.object(bot, "_is_dc_admin", return_value=False))
        self.use(patch.object(bot, "_send"))
        self.use(patch.object(bot, "_react"))
        info = {"id": "1", "title": "T", "duration": 100, "thumbnail": "https://img.example.org/t.jpg"}
        self.use(patch.object(bot, "_fetch_video_info_with_fallback",
                              new=AsyncMock(side_effect=lambda *a, **k: (dict(info), None, 0))))
        checks = self.use(patch.object(bot, "_disk_almost_full", return_value=False))
        with patch.object(database, "_connect", wraps=database._connect) as connect:
            for i in range(50):
                bot._handle_link_info(MagicMock(), 1, _msg(), f"https://vimeo.com/{i}")
        self.assertLessEqual(connect.call_count, 50 * 5)
        self.assertLessEqual(checks.call_count, 50 * 2)


class YandexTrack(unittest.TestCase):
    URL = "https://music.yandex.ru/album/1/track/2"

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ym_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        for patcher in (patch.dict(os.environ, {"YANDEX_TOKEN": "t"}), patch.object(bot, "_tag_audio_file")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _run(self, duration, size=10, **kwargs):
        def write(track_id, token, path):
            with open(path, "wb") as f:
                f.write(b"\0" * size)
        with patch.object(bot, "_fetch_yandex_metadata", return_value={"title": "t", "duration": duration}), \
             patch.object(bot, "_download_yandex_track", side_effect=write) as download:
            result = asyncio.run(bot._download_audio(self.URL, self.dir, 100, **kwargs))
        return result, download

    def test_a_long_track_is_not_downloaded(self):
        (path, _, error), download = self._run(duration=6 * 3600)
        self.assertIsNone(path)
        self.assertIn("longer than", error)
        download.assert_not_called()

    def test_an_oversized_file_is_not_sent_or_kept(self):
        with patch.object(bot, "MAX_FILESIZE_BYTES", 100):
            (path, _, error), _ = self._run(duration=100, size=1000)
        self.assertIsNone(path)
        self.assertIn("exceeds", error)
        self.assertEqual(os.listdir(self.dir), [])

    def test_a_download_needs_a_free_slot(self):
        slots = threading.BoundedSemaphore(1)
        slots.acquire()
        with patch.object(bot, "_ytdlp_slots", slots), patch.object(bot, "SLOT_WAIT_DOWNLOAD", 0.05):
            (path, _, error), download = self._run(duration=100)
        self.assertTrue(error.startswith("The bot is busy"))
        download.assert_not_called()


class ProxyChoice(unittest.TestCase):
    def setUp(self):
        for name, value in (("PROXY", "http://global:1"), ("RU_PROXY", "http://ru:1"), ("YANDEX_PROXY", "http://ya:1")):
            patcher = patch.object(bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_only_the_host_name_decides(self):
        for url in ("https://example.com/vk.com/w/abc", "https://example.com/w/abc?u=yandex.ru",
                    "https://vk.com.example.com/w/abc", "https://yandex.example.com/w/abc",
                    "https://vk.com@example.com/w/abc", "https://kenya.run/w/abc"):
            with self.subTest(url=url):
                self.assertEqual(bot._get_active_proxy(url), "http://global:1")
        for url, proxy in (("https://m.vk.com/video1", "http://ru:1"), ("https://music.yandex.by/track/1", "http://ya:1"),
                           ("https://ya.ru/video/1", "http://ya:1")):
            self.assertEqual(bot._get_active_proxy(url), proxy)

    def test_thumbnails_and_cover_art_use_the_proxy_setting(self):
        seen = []

        def fetch(url, **kwargs):
            seen.append(kwargs.get("upstream"))
            return JPEG
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        track = os.path.join(folder, "a.mp3")
        with open(track, "wb") as f:
            f.write(b"\0" * 100)
        with patch.object(bot, "_http_fetch", side_effect=fetch), patch.object(bot, "is_safe_url", return_value=True), \
             patch.object(bot, "THUMB_CACHE_DIR", folder), patch.object(bot, "_disk_almost_full", return_value=False, create=True), \
             patch.dict(sys.modules, {"mutagen": MagicMock(), "mutagen.id3": MagicMock()}):
            bot._download_thumbnail("https://img.example.org/t.jpg", "x")
            bot._tag_audio_file(track, {"thumbnail": "https://img.example.org/t.jpg"}, webpage_url="https://vimeo.com/1")
        self.assertEqual(seen, ["http://global:1", "http://global:1"])


class Replies(Case):
    def setUp(self):
        super().setUp()
        self.use(patch.object(bot, "_is_dc_admin", return_value=False))
        self.use(patch.object(bot, "_is_bot_blocked", return_value=False))
        self.send = self.use(patch.object(bot, "_send"))
        self.use(patch.object(bot, "_react"))
        self.use(patch("bot.threading.Thread"))
        self.mid = 10_000

    def _spam(self, handler, text, times=1000, sender=3):
        self.send.reset_mock()
        for _ in range(times):
            self.mid += 1
            handler(MagicMock(), 1, _event(mid=self.mid, sender=sender, text=text))
        return self.send.call_count

    def test_wait_usage_and_refusal_notices_are_not_repeated(self):
        self.assertEqual(self._spam(bot.yt_command, f"/yt {VID}"), 1)
        self.assertEqual(self._spam(bot.yt_command, f"/yt {VID}", sender=4), 1)  # each user gets their own
        self.assertEqual(self._spam(bot.yt_command, "/yt"), 1)
        self.assertEqual(self._spam(bot.ytms_command, f"/ytms {VID}"), 1)
        self.assertEqual(self._spam(bot.yts_command, f"/yts {VID}"), 1)

    def test_help_stats_and_donate_are_limited(self):
        with patch.object(bot, "_get_help_text", return_value="help"), \
             patch.object(bot, "_get_help_chat_id", return_value=2), \
             patch.object(database, "get_stats", return_value={"by_type": {}, "total": 0, "last_24h": 0, "total_size": 0}), \
             patch.object(bot, "CACHE_DIR", self.dir):
            for handler, text in ((bot.help_command, "/help"), (bot.stats_command, "/stats"),
                                  (bot.donate_command, "/donate")):
                with self.subTest(text=text):
                    self.assertEqual(self._spam(handler, text, times=100), 3)

    def test_a_notice_comes_back_after_its_window(self):
        self.assertTrue(bot._reply_allowed(1, "x", now=100.0))
        self.assertFalse(bot._reply_allowed(1, "x", now=159.0))
        self.assertTrue(bot._reply_allowed(1, "x", now=161.0))


class AdminCommands(Case):
    def setUp(self):
        super().setUp()
        self.use(patch.object(bot, "_is_dc_admin", return_value=True))
        self.private = self.use(patch.object(bot, "_is_private_chat", return_value=True))
        self.send = self.use(patch.object(bot, "_send"))
        self.rpc_bot = MagicMock()
        self.rpc_bot.rpc.list_transports.return_value = [{"addr": "a@example.com"}, {"addr": "b@example.com"}]

    def _run(self, command, payload="", forwarded=False):
        event = _event(forwarded=forwarded)
        event.payload = payload
        command(self.rpc_bot, 1, event)

    def test_forwarded_commands_do_not_run(self):
        for command, payload in ((bot.addtransport_command, "DCACCOUNT:relay.example.com"),
                                 (bot.addtransport_command, "c@example.com password"),
                                 (bot.rmtransport_command, "a@example.com"),
                                 (bot.transports_command, ""), (bot.initadmin_command, "")):
            with self.subTest(command=command.__name__, payload=payload), patch.object(bot, "_link_info_hits", {}):
                self.rpc_bot.reset_mock()
                self.send.reset_mock()
                with patch.object(database, "set_admin_fingerprint") as claim, \
                     patch.object(bot, "_get_contact_fingerprint", return_value="A" * 40):
                    self._run(command, payload, forwarded=True)
                self.assertEqual(self.rpc_bot.rpc.method_calls, [])
                claim.assert_not_called()
                self.assertIn("forwarded", self.send.call_args.args[3])

    def test_a_relay_is_removed_from_a_private_chat_only(self):
        self.private.return_value = False
        self._run(bot.rmtransport_command, "a@example.com")
        self.rpc_bot.rpc.delete_transport.assert_not_called()
        self.assertIn("private 1:1 chat", self.send.call_args.args[3])
        self.private.return_value = True
        self._run(bot.rmtransport_command, "a@example.com")
        self.rpc_bot.rpc.delete_transport.assert_called_once_with(1, "a@example.com")


class YandexByHost(unittest.TestCase):
    OTHER = ("https://vimeo.com/1?ref=music.yandex.ru/album/1/track/2",
             "https://example.com/w/x?u=music.yandex.ru/track/999",
             "https://music.yandex.ru.example.com/track/999")

    def setUp(self):
        for patcher in (patch.dict(os.environ, {"YANDEX_TOKEN": "t"}), patch.object(bot, "_active_yandex_tld", "kz")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_only_a_yandex_music_host_uses_its_api(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        for url in self.OTHER:
            with self.subTest(url=url), \
                 patch.object(bot, "_run_ytdlp", new=AsyncMock(return_value=(1, b"", b"ERROR: x"))) as ytdlp, \
                 patch.object(bot, "_fetch_yandex_metadata", side_effect=ValueError("no")) as api:
                self.assertEqual(bot._make_yt_url(url), url)
                asyncio.run(bot._fetch_video_info(url))
                asyncio.run(bot._download_audio(url, folder, 10))
                api.assert_not_called()
                self.assertTrue(ytdlp.await_count)
        url = "https://music.yandex.ru/album/1/track/2"
        self.assertEqual(bot._make_yt_url(url), "https://music.yandex.kz/album/1/track/2")
        with patch.object(bot, "_fetch_yandex_metadata", return_value={"title": "t"}) as api:
            asyncio.run(bot._fetch_video_info(url))
        api.assert_called_once()


class LimitsAreFinal(Case):
    """A size or duration refusal costs one run, not one per channel and resolution."""
    CONFIGS = [{"use_cookies": False, "proxy": "", "name": f"c{i}", "desc": "x"} for i in range(4)]
    URL = f"https://youtu.be/{VID}"

    def setUp(self):
        super().setUp()
        for name, value in (("_get_fallback_configs", self.CONFIGS), ("_check_disk_space", True),
                            ("_find_cached_file", None), ("is_safe_url", True)):
            self.use(patch.object(bot, name, return_value=value))
        self.send = self.use(patch.object(bot, "_send"))
        self.use(patch.object(bot, "_react"))
        self.alert = self.use(patch.object(bot, "_note_all_failed"))

    def _info(self):
        self.use(patch.object(bot, "_fetch_video_info_with_fallback",
                              new=AsyncMock(return_value=({"duration": 100, "extractor": "youtube"}, None, 0))))

    def _save(self, error):
        config = ("http://nav", "user", "password", None, None, self.dir)
        with patch.object(bot, "_get_navidrome_config", return_value=config), \
             patch.object(bot, "_download_audio", new=AsyncMock(return_value=(None, None, error))) as download:
            asyncio.run(bot._do_ytms(MagicMock(), 1, _msg(), self.URL))
        return download.await_count

    def test_saving_stops_at_the_first_refusal(self):
        self._info()
        for error in ("📦 Audio file exceeds 50 MB", "⏱ Audio is longer than 120 minutes",
                      "⏱ This recording is too long to cut sections from (limit 4 hours)"):
            with self.subTest(error=error):
                self.assertEqual(self._save(error), 1)
        self.alert.assert_not_called()

    def test_a_timeout_or_stall_still_goes_to_the_next_channel(self):
        self._info()
        for error in ("⏱ Download timed out (5 min limit)", "⏱ Download stalled (no data for 60 s)"):
            with self.subTest(error=error):
                self.assertEqual(self._save(error), 4)

    def test_too_much_output_ends_the_info_fetch_after_one_run(self):
        with patch.object(bot, "_run_ytdlp", new=AsyncMock(side_effect=bot.OutputTooLarge())) as run:
            info, error, _ = asyncio.run(bot._fetch_video_info_with_fallback(self.URL))
        self.assertEqual((info, run.await_count), (None, 1))
        self.assertIn("too large", error)

    def test_too_much_output_ends_a_download_after_one_run(self):
        self._info()
        for kind in ("video", "audio"):
            with self.subTest(kind=kind), \
                 patch.object(bot, "_run_ytdlp", new=AsyncMock(side_effect=bot.OutputTooLarge())) as run:
                asyncio.run(bot._do_download(MagicMock(), 1, _msg(), VID, kind))
                self.assertEqual(run.await_count, 1)
                self.assertIn("too large", self.send.call_args.args[3])

    def test_a_video_that_is_too_big_is_still_tried_at_lower_resolutions_on_one_channel(self):
        self._info()
        error = "📦 Video exceeds 50 MB size limit"
        with patch.object(bot, "_download_video", new=AsyncMock(return_value=(None, None, error))) as download:
            asyncio.run(bot._do_download(MagicMock(), 1, _msg(), VID, "video"))
        self.assertEqual([c.kwargs["max_height"] for c in download.await_args_list], [480, 360, 240, 144])


if __name__ == "__main__":
    unittest.main()
