"""/yts: save a video into the Jellyfin library. Messages and events are built from the real
deltachat2 types (a SimpleNamespace fake once hid view_type vs viewtype)."""
import asyncio
import http.server
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from unittest.mock import MagicMock, patch

import database
import bot
from deltachat2 import types


def make_event(text, chat_id=10, from_id=100, msg_id=5, quote=None):
    data = {"id": msg_id, "chatId": chat_id, "fromId": from_id, "text": text, "viewtype": "Text", "isBot": False}
    if quote is not None:
        data["quote"] = {"kind": "WithMessage", "text": quote}
    msg = types.Message(data)
    cmd, _, payload = text.partition(" ")
    return types.NewMsgEvent(command=cmd.split("_")[0], payload=payload, msg=msg)


INFO = {
    "id": "dQw4w9WgXcQ", "title": "Never Gonna <Give> You Up", "channel": "Rick Astley",
    "upload_date": "20091025", "duration": 212, "description": "Line 1\nLine 2 & <b>bold</b>\x00\x07 end",
}


class Base(unittest.TestCase):
    def setUp(self):
        self.test_db = tempfile.mktemp(prefix="yts_db_", suffix=".db")
        database.DB_PATH = self.test_db
        database.init_db()
        self.media = tempfile.mkdtemp(prefix="yts_media_")
        self.src = tempfile.mkdtemp(prefix="yts_src_")
        self.addCleanup(shutil.rmtree, self.media, True)
        self.addCleanup(shutil.rmtree, self.src, True)
        self.addCleanup(lambda: [os.path.exists(self.test_db + s) and os.remove(self.test_db + s) for s in ("", "-wal", "-shm")])

    def make_download(self, size=1000, with_thumb=True, subs=("en",)):
        path = os.path.join(self.src, "dQw4w9WgXcQ.mp4")
        with open(path, "wb") as f:
            f.write(b"\0" * size)
        if with_thumb:
            with open(os.path.join(self.src, "dQw4w9WgXcQ.jpg"), "wb") as f:
                f.write(b"\xff\xd8jpg")
        for lang in subs:
            with open(os.path.join(self.src, f"dQw4w9WgXcQ.{lang}.srt"), "w") as f:
                f.write("1\n00:00:00,000 --> 00:00:01,000\nhi\n")
        return path


class CommandHandler(Base):
    def setUp(self):
        super().setUp()
        self.bot = MagicMock()
        p = patch.object(bot, "dc_accid", 1)
        p.start()
        self.addCleanup(p.stop)

    def run_cmd(self, text, admin=True, **kw):
        with patch("bot._is_dc_admin", return_value=admin), patch("bot._send") as send, \
                patch("bot.threading.Thread") as thread:
            bot.yts_command(self.bot, 1, make_event(text, **kw))
        return send, thread

    def test_non_admin_is_refused(self):
        send, thread = self.run_cmd("/yts dQw4w9WgXcQ", admin=False)
        thread.assert_not_called()
        self.assertIn("Only the bot administrator", send.call_args[0][3])

    def test_url_and_id_forms(self):
        for n, text in enumerate(("/yts https://youtu.be/dQw4w9WgXcQ", "/yts_dQw4w9WgXcQ", "/yts dQw4w9WgXcQ")):
            send, thread = self.run_cmd(text, msg_id=9001 + n)  # fixed ids: a repeated id counts as a duplicate message
            thread.assert_called_once()
            self.assertEqual(thread.call_args.kwargs["args"][3], "dQw4w9WgXcQ", text)
            thread.return_value.start.assert_called_once()

    def test_usage_without_id(self):
        send, thread = self.run_cmd("/yts", msg_id=77)
        thread.assert_not_called()
        self.assertIn("Usage: /yts", send.call_args[0][3])

    def test_quoted_link(self):
        send, thread = self.run_cmd("/yts", msg_id=78, quote="look https://youtu.be/dQw4w9WgXcQ")
        self.assertEqual(thread.call_args.kwargs["args"][3], "dQw4w9WgXcQ")

    def test_help_lists_yts_for_admin_only(self):
        self.bot.rpc.get_contact.return_value = types.AttrDict({"address": "a@b.c", "id": 100})
        with patch("bot._is_dc_admin", return_value=True), patch("bot._cached_status", return_value=(True, "ok")), \
                patch.object(bot.database, "get_config", return_value="a@b.c"):
            self.assertIn("/yts_<video_id>", bot._get_help_text(self.bot, 1, 100))
        with patch("bot._is_dc_admin", return_value=False), patch.object(bot.database, "get_config", return_value="a@b.c"):
            self.assertNotIn("/yts", bot._get_help_text(self.bot, 1, 100))


class Layout(Base):
    def test_components_are_sanitized_and_stay_inside(self):
        for channel, title in (("../../etc", "../../passwd"), ("..", ".."), ("a/b\\c", "x/../../y"),
                               ("/abs", "\x00evil"), ("", "")):
            info = dict(INFO, channel=channel, title=title)
            d, stem = bot._yts_layout(info, "dQw4w9WgXcQ", self.media)
            root = os.path.realpath(self.media)
            self.assertEqual(os.path.commonpath([root, os.path.realpath(d)]), root, (channel, title))
            self.assertNotIn("/", stem)
            self.assertNotIn("..", os.path.relpath(d, self.media).split(os.sep))
            self.assertTrue(stem.endswith(" [dQw4w9WgXcQ]"))

    def test_layout_names(self):
        d, stem = bot._yts_layout(INFO, "dQw4w9WgXcQ", self.media)
        self.assertEqual(d, os.path.join(self.media, "Rick Astley", "2009"))
        self.assertEqual(stem, "Never Gonna _Give_ You Up [dQw4w9WgXcQ]")

    def test_missing_date_and_channel(self):
        d, _ = bot._yts_layout({"id": "x", "title": "t"}, "x", self.media)
        self.assertEqual(os.path.relpath(d, self.media), os.path.join("Unknown Channel", "Unknown"))

    def test_symlinked_channel_outside_is_refused(self):
        outside = tempfile.mkdtemp(prefix="yts_out_")
        self.addCleanup(shutil.rmtree, outside, True)
        os.symlink(outside, os.path.join(self.media, "Rick Astley"))
        with self.assertRaises(ValueError):
            bot._yts_layout(INFO, "dQw4w9WgXcQ", self.media)
        path = self.make_download()
        dest, extras, err = bot._save_to_jellyfin(self.src, path, INFO, self.media, "dQw4w9WgXcQ")
        self.assertIsNone(dest)
        self.assertEqual(os.listdir(outside), [])


class Nfo(Base):
    def test_escaping_and_control_chars(self):
        text = bot._jellyfin_nfo(INFO, "dQw4w9WgXcQ")
        root = ET.fromstring(text.encode("utf-8"))  # well-formed
        self.assertEqual(root.tag, "episodedetails")
        self.assertEqual(root.findtext("title"), "Never Gonna <Give> You Up")
        self.assertEqual(root.findtext("plot"), "Line 1\nLine 2 & <b>bold</b> end")
        self.assertEqual(root.findtext("aired"), "2009-10-25")
        self.assertEqual(root.findtext("year"), "2009")
        self.assertEqual(root.findtext("studio"), "Rick Astley")
        uid = root.find("uniqueid")
        self.assertEqual((uid.get("type"), uid.text), ("youtube", "dQw4w9WgXcQ"))
        self.assertNotIn("<b>", text)  # escaped in the file
        self.assertNotRegex(text, "[\x00-\x08\x0b\x0c\x0e-\x1f]")

    def test_plot_is_trimmed_and_title_single_line(self):
        info = dict(INFO, description="x" * 10000, title="a\nb\x1fc")
        root = ET.fromstring(bot._jellyfin_nfo(info, "v").encode())
        self.assertEqual(len(root.findtext("plot")), 4000)
        self.assertEqual(root.findtext("title"), "a bc")

    def test_lone_surrogate_and_noncharacters(self):
        info = dict(INFO, title="ok\ud800￾￿!")
        text = bot._jellyfin_nfo(info, "v")
        text.encode("utf-8")
        self.assertEqual(ET.fromstring(text.encode()).findtext("title"), "ok!")


class Save(Base):
    def test_files_modes_and_names(self):
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        path = self.make_download(subs=("en", "ru"))
        dest, extras, err = bot._save_to_jellyfin(self.src, path, INFO, self.media, "dQw4w9WgXcQ")
        self.assertIsNone(err)
        d = os.path.join(self.media, "Rick Astley", "2009")
        stem = "Never Gonna _Give_ You Up [dQw4w9WgXcQ]"
        self.assertEqual(dest, os.path.join(d, stem + ".mp4"))
        self.assertEqual(sorted(os.listdir(d)), sorted([
            stem + ".mp4", stem + ".nfo", stem + "-thumb.jpg", stem + ".en.srt", stem + ".ru.srt"]))
        self.assertEqual(sorted(extras), sorted(set(os.listdir(d)) - {stem + ".mp4"}))
        for name in os.listdir(d):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(d, name)).st_mode), 0o644, name)
        for sub in (d, os.path.dirname(d)):
            self.assertEqual(stat.S_IMODE(os.stat(sub).st_mode), 0o755)
        self.assertEqual(os.path.getsize(dest), 1000)

    def test_existing_video_is_found_and_not_overwritten(self):
        path = self.make_download()
        dest, _, _ = bot._save_to_jellyfin(self.src, path, INFO, self.media, "dQw4w9WgXcQ")
        d, stem = bot._yts_layout(dict(INFO, title="Renamed on YouTube"), "dQw4w9WgXcQ", self.media)
        self.assertEqual(bot._yts_existing(d, stem), dest)
        d2, stem2 = bot._yts_layout(dict(INFO, id="AAAAAAAAAAA"), "AAAAAAAAAAA", self.media)
        self.assertIsNone(bot._yts_existing(d2, stem2))

    def test_oversize_and_empty_are_refused(self):
        path = self.make_download(size=0)
        self.assertIn("empty", bot._save_to_jellyfin(self.src, path, INFO, self.media, "v")[2])
        path = self.make_download(size=2000)
        with patch.object(bot, "YTS_MAX_BYTES", 1000):
            dest, _, err = bot._save_to_jellyfin(self.src, path, INFO, self.media, "v")
        self.assertIsNone(dest)
        self.assertIn("exceeds", err)
        self.assertEqual(os.listdir(self.media), [])

    def test_failed_video_placement_leaves_no_partial_file_and_no_sidecars(self):
        path = self.make_download()
        real = os.replace

        def boom(src, dst, *a, **k):
            if str(dst).endswith(".mp4"):
                raise OSError("disk full")
            return real(src, dst, *a, **k)

        with patch("bot.os.replace", boom):
            dest, extras, err = bot._save_to_jellyfin(self.src, path, INFO, self.media, "dQw4w9WgXcQ")
        self.assertIsNone(dest)
        d = os.path.join(self.media, "Rick Astley", "2009")
        self.assertEqual(os.listdir(d), [])  # no .part, no orphaned nfo/thumb/subtitles

    def test_existing_video_is_rechecked_with_the_downloaded_metadata(self):
        path = self.make_download()
        self.assertIsNone(bot._save_to_jellyfin(self.src, path, INFO, self.media, "dQw4w9WgXcQ")[2])
        before = os.path.getmtime(os.path.join(self.media, "Rick Astley", "2009", "Never Gonna _Give_ You Up [dQw4w9WgXcQ].nfo"))
        path = self.make_download(size=555)
        dest, _, err = bot._save_to_jellyfin(self.src, path, dict(INFO, title="Swapped"), self.media, "dQw4w9WgXcQ")
        self.assertIsNone(dest)
        self.assertIn("not overwritten", err)
        d = os.path.join(self.media, "Rick Astley", "2009")
        self.assertEqual(os.path.getsize(os.path.join(d, "Never Gonna _Give_ You Up [dQw4w9WgXcQ].mp4")), 1000)
        self.assertEqual(len(os.listdir(d)), 4)

    def test_brackets_in_id_do_not_defeat_the_duplicate_check(self):
        info = dict(INFO, id="ab[c]d")
        d, stem = bot._yts_layout(info, "x", self.media)
        self.assertEqual(stem[-6:], "[abcd]")
        path = self.make_download()
        dest, _, err = bot._save_to_jellyfin(self.src, path, info, self.media, "x")
        self.assertIsNone(err)
        self.assertEqual(bot._yts_existing(d, stem), dest)

    def test_long_names_fit_255_bytes(self):
        info = dict(INFO, title="Ж" * 100, channel="漢" * 100)
        d, stem = bot._yts_layout(info, "x", self.media)
        for part in [stem + ".en.srt"] + os.path.relpath(d, self.media).split(os.sep):
            self.assertLessEqual(len(part.encode()), 255)
        path = self.make_download()
        self.assertIsNone(bot._save_to_jellyfin(self.src, path, info, self.media, "x")[2])

    def test_sidecar_caps(self):
        path = self.make_download(with_thumb=False, subs=())
        with open(os.path.join(self.src, "dQw4w9WgXcQ.jpg"), "wb") as f:
            f.write(b"x" * (bot.YTS_MAX_THUMB_BYTES + 1))
        for i in range(10):
            with open(os.path.join(self.src, f"dQw4w9WgXcQ.l{i:02d}.srt"), "w") as f:
                f.write("x")
        with open(os.path.join(self.src, "dQw4w9WgXcQ.zz.srt"), "wb") as f:
            f.write(b"x" * (bot.YTS_MAX_SUB_BYTES + 1))
        self.assertIsNone(bot._save_to_jellyfin(self.src, path, INFO, self.media, "x")[2])
        names = os.listdir(os.path.join(self.media, "Rick Astley", "2009"))
        self.assertFalse([n for n in names if n.endswith("-thumb.jpg")])
        self.assertEqual(len([n for n in names if n.endswith(".srt")]), bot.YTS_MAX_SUBS)

    def test_parallel_new_channel_dirs_do_not_fail(self):
        real = os.mkdir

        def racing(d, *a, **k):
            real(d)  # somebody else created it first
            raise FileExistsError(d)

        path = self.make_download()
        with patch("bot.os.mkdir", racing):
            self.assertIsNone(bot._save_to_jellyfin(self.src, path, INFO, self.media, "x")[2])

    def test_startup_sweep_removes_only_stale_part_files(self):
        d = os.path.join(self.media, "Chan", "2024")
        os.makedirs(d)
        for n in (".yts-abc.part", "keep.mp4", ".other.part"):
            open(os.path.join(d, n), "w").close()
        outside = tempfile.mkdtemp(prefix="yts_out_")
        self.addCleanup(shutil.rmtree, outside, True)
        open(os.path.join(outside, ".yts-x.part"), "w").close()
        os.symlink(outside, os.path.join(self.media, "Link"))
        self.assertEqual(bot._clean_yts_leftovers(self.media), 1)
        self.assertEqual(sorted(os.listdir(d)), [".other.part", "keep.mp4"])
        self.assertEqual(os.listdir(outside), [".yts-x.part"])


class Limits(Base):
    def test_download_command_and_watchdog(self):
        seen = {}

        async def fake_run(cmd, url, **kw):
            seen["cmd"], seen["kw"] = cmd, kw
            with open(os.path.join(self.src, "dQw4w9WgXcQ.mp4"), "wb") as f:
                f.write(b"x")
            return 0, json.dumps(INFO).encode(), b""

        with patch("bot._run_ytdlp", fake_run):
            path, info, err = asyncio.run(bot._download_video_library("dQw4w9WgXcQ", self.src))
        self.assertIsNone(err)
        cmd = seen["cmd"]
        self.assertIn(f"duration<={bot.YTS_MAX_SECONDS} & !is_live", cmd)
        self.assertEqual(cmd[cmd.index("--max-filesize") + 1], str(bot.YTS_MAX_BYTES))
        self.assertIn(f"height<={bot.YTS_MAX_HEIGHT}", cmd[cmd.index("-f") + 1])
        self.assertNotIn("height<=1080", cmd[cmd.index("-f") + 1])
        self.assertEqual(cmd[cmd.index("--merge-output-format") + 1], "mp4")
        self.assertEqual(seen["kw"]["max_dir_bytes"], bot.YTS_MAX_DIR_BYTES)
        self.assertGreater(bot.YTS_MAX_DIR_BYTES, 2 * bot.YTS_MAX_BYTES)
        self.assertGreater(bot.YTS_MAX_DIR_BYTES, bot.MAX_VIDEO_DIR_BYTES)  # not the 200 MB chat limit
        self.assertEqual(seen["kw"]["timeout"], bot.YTS_DOWNLOAD_TIMEOUT)
        self.assertTrue(seen["kw"]["long_transfer"])
        self.assertGreater(bot.YTS_DOWNLOAD_TIMEOUT, bot.YTDLP_DOWNLOAD_TIMEOUT)

    def test_defaults_are_the_owners_limits(self):
        self.assertEqual((bot.YTS_MAX_HEIGHT, bot.YTS_MAX_BYTES, bot.YTS_MAX_SECONDS), (720, 2 * 1024 ** 3, 3600))
        self.assertEqual(bot.YTS_MIN_FREE_BYTES, 10 * 1024 ** 3)

    def test_filtered_out_and_too_big_messages(self):
        async def run(stderr):
            async def fake_run(cmd, url, **kw):
                return 0, b"", stderr
            with patch("bot._run_ytdlp", fake_run):
                return await bot._download_video_library("dQw4w9WgXcQ", self.src)

        _, _, err = asyncio.run(run(b"File is larger than max-filesize"))
        self.assertIn("exceeds", err)
        _, _, err = asyncio.run(run(b"does not pass filter (duration<=?3600)"))
        self.assertIn("longer", err)

    def test_long_transfer_uses_a_proxy_that_fits_one_hour_and_2gb(self):
        import netsafe
        seen = {}
        real = netsafe.local_proxy_url

        def spy(upstream, **kw):
            seen.update(kw)
            return real(upstream, **kw)

        async def go():
            async def fake_tool(*a, **k):
                return 0, b"", b""
            with patch("bot.netsafe.local_proxy_url", spy), patch("bot._run_tool", fake_tool):
                await bot._run_ytdlp(["yt-dlp"], "https://youtu.be/x", active_proxy=None, use_cookies=False,
                                     timeout=1, long_transfer=True)
        asyncio.run(go())
        self.assertGreaterEqual(seen["max_lifetime"], bot.YTS_DOWNLOAD_TIMEOUT)
        self.assertGreaterEqual(seen["max_conn_bytes"], 2 * bot.YTS_MAX_BYTES)
        long_url = real(None, max_lifetime=4000.0, max_conn_bytes=5 * 1024 ** 3)
        self.assertNotEqual(long_url, real(None))  # the chat proxy keeps its small caps
        proxies = {k: v for k, v in netsafe._proxies.items()}
        chat = proxies[""]
        self.assertEqual(chat.max_lifetime, 900.0)
        longp = [v for k, v in proxies.items() if "caps:4000.0" in k][0]
        self.assertEqual((longp.max_lifetime, longp.max_conn_bytes), (4000.0, 5 * 1024 ** 3))

    def test_retry_after_403_starts_in_an_empty_directory(self):
        calls = []

        async def fake_run(cmd, url, **kw):
            calls.append(sorted(os.listdir(self.src)))
            if len(calls) == 1:
                open(os.path.join(self.src, "dQw4w9WgXcQ.f137.mp4.part"), "wb").write(b"x" * 100)
                return 1, b"", b"ERROR: HTTP Error 403: Forbidden"
            open(os.path.join(self.src, "dQw4w9WgXcQ.mp4"), "wb").write(b"y")
            return 0, json.dumps(INFO).encode(), b""

        with patch("bot._run_ytdlp", fake_run):
            path, _, err = asyncio.run(bot._download_video_library("dQw4w9WgXcQ", self.src))
        self.assertIsNone(err)
        self.assertEqual(calls, [[], []])

    def test_dir_too_large_kills_download(self):
        async def fake_run(cmd, url, **kw):
            raise bot.DirTooLarge()
        with patch("bot._run_ytdlp", fake_run):
            _, _, err = asyncio.run(bot._download_video_library("dQw4w9WgXcQ", self.src))
        self.assertIn("exceeds", err)


class Flow(Base):
    def setUp(self):
        super().setUp()
        self.msg = types.Message({"id": 5, "chatId": 10, "fromId": 100, "text": "/yts x", "viewtype": "Text"})
        env = {"JELLYFIN_MEDIA_DIR": self.media, "JELLYFIN_URL": "http://jf.invalid", "JELLYFIN_API_KEY": "SECRETKEY123"}
        p = patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        self.sent = []
        self.patches = [
            patch("bot._send", side_effect=lambda b, a, c, text, file=None: self.sent.append(text)),
            patch("bot._react"),
            patch("bot._check_disk_space", return_value=True),
            patch("bot._get_fallback_configs", return_value=[{"use_cookies": False, "proxy": None, "desc": "x"}]),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.downloads = 0

    def run_flow(self, info=INFO, refresh=(True, "Library scan started"), video_id="dQw4w9WgXcQ"):
        async def fetch(vid, *a, **k):
            return dict(info), None, 0

        async def download(vid, out, **k):
            self.downloads += 1
            return self.make_download_in(out), dict(info), None

        with patch("bot._fetch_video_info_with_fallback", fetch), \
                patch("bot._download_video_library", download), \
                patch("bot._trigger_jellyfin_refresh", return_value=refresh) as trig:
            asyncio.run(bot._do_yts(MagicMock(), 1, self.msg, video_id))
        return trig

    def make_download_in(self, out):
        path = os.path.join(out, "dQw4w9WgXcQ.mp4")
        with open(path, "wb") as f:
            f.write(b"\0" * 500)
        return path

    def test_saved_and_scanned(self):
        trig = self.run_flow()
        trig.assert_called_once_with("http://jf.invalid", "SECRETKEY123")
        self.assertTrue(os.path.isfile(os.path.join(self.media, "Rick Astley", "2009", "Never Gonna _Give_ You Up [dQw4w9WgXcQ].mp4")))
        self.assertIn("Saved to Jellyfin library", self.sent[-1])
        self.assertIn("Library scan started", self.sent[-1])
        self.assertNotIn("SECRETKEY123", "".join(self.sent))

    def test_scan_failure_still_saved_and_reported(self):
        self.run_flow(refresh=(False, "Connection failed (URLError)"))
        self.assertTrue(os.path.isfile(os.path.join(self.media, "Rick Astley", "2009", "Never Gonna _Give_ You Up [dQw4w9WgXcQ].mp4")))
        last = self.sent[-1]
        self.assertIn("saved", last.lower())
        self.assertIn("scan failed", last)
        self.assertIn("Connection failed", last)

    def test_second_run_skips_and_says_so(self):
        self.run_flow()
        self.sent.clear()
        trig = self.run_flow()
        self.assertEqual(self.downloads, 1)
        trig.assert_not_called()
        self.assertIn("Already in the Jellyfin library, skipped", self.sent[-1])

    def test_too_long_and_live_are_refused_before_download(self):
        self.run_flow(info=dict(INFO, duration=3601))
        self.assertIn("exceeds the /yts limit", self.sent[-1])
        self.run_flow(info=dict(INFO, is_live=True))
        self.assertIn("Live streams", self.sent[-1])
        self.assertEqual(self.downloads, 0)

    def run_flow_with_two_configs(self, download):
        async def fetch(vid, *a, **k):
            return dict(INFO), None, 0

        configs = [{"use_cookies": True, "proxy": None, "desc": "a"}, {"use_cookies": False, "proxy": None, "desc": "b"}]
        with patch("bot._get_fallback_configs", return_value=configs), \
                patch("bot._fetch_video_info_with_fallback", fetch), \
                patch("bot._download_video_library", download), \
                patch("bot._trigger_jellyfin_refresh", return_value=(True, "ok")):
            asyncio.run(bot._do_yts(MagicMock(), 1, self.msg, "dQw4w9WgXcQ"))

    def test_terminal_errors_do_not_repeat_the_download(self):
        for err in ("📦 Video exceeds the 2.0 GB limit", "⏱ Download timed out (60 min limit)",
                    "⏱ Video is longer than 60 minutes or is a live stream", "⚠️ Video was filtered out"):
            calls = []

            async def download(vid, out, **k):
                calls.append(k)
                return None, None, err
            self.run_flow_with_two_configs(download)
            self.assertEqual(len(calls), 1, err)
            self.assertIn(err.split(" ")[0], self.sent[-1])

    def test_other_errors_still_try_the_next_configuration(self):
        calls = []

        async def download(vid, out, **k):
            calls.append(k)
            if len(calls) == 1:
                return None, None, "yt-dlp error: Sign in to confirm"
            return self.make_download_in(out), dict(INFO), None
        self.run_flow_with_two_configs(download)
        self.assertEqual(len(calls), 2)
        self.assertIn("Saved to Jellyfin library", self.sent[-1])

    def test_only_one_yts_runs_at_a_time(self):
        self.assertTrue(bot._yts_run_lock.acquire(blocking=False))
        try:
            self.run_flow()
        finally:
            bot._yts_run_lock.release()
        self.assertEqual(self.downloads, 0)
        self.assertIn("Another /yts is still running", self.sent[-1])
        self.run_flow()  # the lock is free again, and a refused run did not leave a key behind
        self.assertEqual(self.downloads, 1)
        self.assertTrue(bot._yts_run_lock.acquire(blocking=False))
        bot._yts_run_lock.release()

    def test_lock_is_released_after_an_error(self):
        async def fetch(*a, **k):
            raise RuntimeError("boom")
        with patch("bot._fetch_video_info_with_fallback", fetch):
            asyncio.run(bot._do_yts(MagicMock(), 1, self.msg, "dQw4w9WgXcQ"))
        self.assertTrue(bot._yts_run_lock.acquire(blocking=False))
        bot._yts_run_lock.release()
        self.assertFalse([k for k in bot._processing if k.startswith("yts_")])

    def test_same_video_has_one_key_across_url_forms_and_chats(self):
        keys = []
        real_get = bot._get_base_video_id

        async def fetch(vid, *a, **k):
            keys.extend(k for k in bot._processing if k.startswith("yts_"))
            return dict(INFO), None, 0

        for form in ("dQw4w9WgXcQ", "https://youtu.be/dQw4w9WgXcQ?si=abc", "https://www.youtube.com/watch?v=dQw4w9WgXcQ&lc=1"):
            with patch("bot._fetch_video_info_with_fallback", fetch):
                asyncio.run(bot._do_yts(MagicMock(), 1, types.Message({"id": 6, "chatId": 99, "fromId": 100, "text": "x", "viewtype": "Text"}), form))
        self.assertEqual(set(keys), {"yts_dQw4w9WgXcQ"})

    def test_unknown_duration_is_refused(self):
        for d in (None, 0):
            self.run_flow(info=dict(INFO, duration=d))
            self.assertIn("no known duration", self.sent[-1])
        self.assertEqual(self.downloads, 0)

    def test_low_temp_space_refuses(self):
        def usage(path):
            if os.path.realpath(path) == os.path.realpath(tempfile.gettempdir()):
                return shutil._ntuple_diskusage(100 * 1024 ** 3, 98 * 1024 ** 3, 2 * 1024 ** 3)
            return shutil._ntuple_diskusage(100 * 1024 ** 3, 10 * 1024 ** 3, 90 * 1024 ** 3)
        with patch("bot.shutil.disk_usage", usage):
            self.run_flow()
        self.assertEqual(self.downloads, 0)
        self.assertIn("working space", self.sent[-1])

    def test_free_space_is_checked_again_before_the_copy(self):
        calls = []

        def usage(path):
            calls.append(path)
            # plenty before the download, nearly nothing once the file exists
            free = 50 * 1024 ** 3 if len(calls) <= 2 else 10 * 1024 ** 3 + 100
            return shutil._ntuple_diskusage(100 * 1024 ** 3, 0, free)
        with patch("bot.shutil.disk_usage", usage):
            self.run_flow()
        self.assertEqual(self.downloads, 1)
        self.assertIn("Not enough free disk space", self.sent[-1])
        self.assertEqual(os.listdir(self.media), [])

    def test_forwarded_message_is_refused(self):
        msg = types.Message({"id": 8, "chatId": 10, "fromId": 100, "text": "/yts dQw4w9WgXcQ",
                             "viewtype": "Text", "isForwarded": True})
        event = types.NewMsgEvent(command="/yts", payload="dQw4w9WgXcQ", msg=msg)
        with patch.object(bot, "dc_accid", 1), patch("bot._is_dc_admin", return_value=True), \
                patch("bot._send") as send, patch("bot.threading.Thread") as thread:
            bot.yts_command(MagicMock(), 1, event)
        thread.assert_not_called()
        self.assertIn("forwarded", send.call_args[0][3])

    def test_low_free_space_refuses(self):
        usage = shutil._ntuple_diskusage(100 * 1024 ** 3, 95 * 1024 ** 3, 5 * 1024 ** 3)
        with patch("bot.shutil.disk_usage", return_value=usage):
            self.run_flow()
        self.assertEqual(self.downloads, 0)
        self.assertIn("Not enough free disk space", self.sent[-1])
        self.assertIn("10 GB", self.sent[-1])
        self.assertEqual(os.listdir(self.media), [])

    def test_enough_free_space_passes(self):
        usage = shutil._ntuple_diskusage(100 * 1024 ** 3, 50 * 1024 ** 3, 50 * 1024 ** 3)
        with patch("bot.shutil.disk_usage", return_value=usage):
            self.run_flow()
        self.assertEqual(self.downloads, 1)

    def test_missing_media_folder(self):
        with patch.dict(os.environ, {"JELLYFIN_MEDIA_DIR": "/nonexistent/jf"}):
            self.run_flow()
        self.assertEqual(self.downloads, 0)
        self.assertIn("does not exist", self.sent[-1])

    def test_time_range_is_ignored_with_a_note(self):
        self.run_flow(video_id="https://youtu.be/dQw4w9WgXcQ?start=10&end=50")
        self.assertIn("time range was ignored", self.sent[0])
        self.assertEqual(self.downloads, 1)

    def test_no_url_means_saved_without_scan(self):
        with patch.dict(os.environ, {"JELLYFIN_URL": "", "JELLYFIN_API_KEY": ""}):
            self.run_flow(refresh=(False, "Jellyfin URL is not configured (JELLYFIN_URL)"))
        self.assertIn("scan failed", self.sent[-1])


class FakeJellyfin(http.server.BaseHTTPRequestHandler):
    calls = []
    refresh_status = 204
    seen_headers = []
    KEY = "K3Y-real"

    def authorized(self):
        """Like Jellyfin 12.4: only `Authorization: MediaBrowser Token="<key>"` is accepted."""
        FakeJellyfin.seen_headers.append(dict(self.headers.items()))
        return self.headers.get("Authorization") == f'MediaBrowser Token="{FakeJellyfin.KEY}"'

    def log_message(self, *a):
        pass

    def do_POST(self):
        ok = self.authorized()
        FakeJellyfin.calls.append((self.path, self.headers.get("Authorization")))
        self.send_response(FakeJellyfin.refresh_status if ok else 401)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if self.path == "/System/Info/Public":
            body = json.dumps({"ServerName": "jf", "Version": "10.10.0"}).encode()
            self.send_response(200)
        elif self.path == "/System/Info":
            if self.authorized():
                body = json.dumps({"ServerName": "jf", "Version": "12.4.0"}).encode()
                self.send_response(200)
            else:
                body = b""
                self.send_response(401)
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/x")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        else:
            body = b""
            self.send_response(404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class JellyfinApi(Base):
    def setUp(self):
        super().setUp()
        FakeJellyfin.calls = []
        FakeJellyfin.seen_headers = []
        FakeJellyfin.refresh_status = 204
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeJellyfin)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def test_refresh_sends_key_as_mediabrowser_authorization(self):
        ok, msg = bot._trigger_jellyfin_refresh(self.url + "/", FakeJellyfin.KEY)
        self.assertTrue(ok, msg)
        self.assertEqual(FakeJellyfin.calls, [("/Library/Refresh", f'MediaBrowser Token="{FakeJellyfin.KEY}"')])
        headers = FakeJellyfin.seen_headers[-1]
        self.assertNotIn("X-Emby-Token", headers)  # Jellyfin 12.4 answers 401 to it

    def test_request_object_has_exact_header_and_no_key_in_url(self):
        req = bot._jellyfin_request("http://jf:8096/", "/Library/Refresh", "abc123", "POST")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.full_url, "http://jf:8096/Library/Refresh")
        self.assertEqual(req.get_header("Authorization"), 'MediaBrowser Token="abc123"')
        self.assertIsNone(req.get_header("X-emby-token"))
        self.assertNotIn("abc123", req.full_url)
        get = bot._jellyfin_request("http://jf:8096", "/System/Info", None)
        self.assertEqual(get.get_method(), "GET")
        self.assertIsNone(get.get_header("Authorization"))

    def test_refresh_http_errors(self):
        ok, msg = bot._trigger_jellyfin_refresh(self.url, "WRONGKEY123")  # the server answers 401
        self.assertFalse(ok)
        self.assertIn("rejected the API key (HTTP 401)", msg)
        self.assertNotIn("WRONGKEY123", msg)
        FakeJellyfin.refresh_status = 500
        self.assertIn("HTTP 500", bot._trigger_jellyfin_refresh(self.url, FakeJellyfin.KEY)[1])

    def test_401_log_names_the_header_format_but_not_the_key(self):
        with self.assertLogs("yt_bot", level="WARNING") as cm:
            bot._trigger_jellyfin_refresh(self.url, "WRONGKEY123")
        text = "\n".join(cm.output)
        self.assertIn("MediaBrowser Token", text)
        self.assertNotIn("WRONGKEY123", text)

    def test_refresh_connection_failure_is_a_result_not_an_exception(self):
        ok, msg = bot._trigger_jellyfin_refresh("http://127.0.0.1:1", "SECRETKEY123")
        self.assertFalse(ok)
        self.assertIn("Connection failed", msg)
        self.assertNotIn("SECRETKEY123", msg)

    def test_refresh_without_config(self):
        self.assertFalse(bot._trigger_jellyfin_refresh("", "k")[0])
        self.assertIn("API key", bot._trigger_jellyfin_refresh(self.url, "")[1])

    def test_key_is_not_logged(self):
        with self.assertLogs("yt_bot", level="DEBUG") as cm:
            bot.logger.info("marker")
            bot._trigger_jellyfin_refresh("http://127.0.0.1:1", "SECRETKEY123")
        self.assertNotIn("SECRETKEY123", "\n".join(cm.output))

    def test_redirect_is_not_followed(self):
        req = bot.urllib.request.Request(self.url + "/redirect", headers={"X-Emby-Token": "K"})
        with self.assertRaises(urllib.error.HTTPError):
            bot._jellyfin_open(req, 5)

    def test_status_reachable_with_free_space(self):
        with patch.dict(os.environ, {"JELLYFIN_URL": self.url, "JELLYFIN_API_KEY": FakeJellyfin.KEY, "JELLYFIN_MEDIA_DIR": self.media}):
            ok, msg = bot._check_jellyfin_status()
        self.assertTrue(ok, msg)
        self.assertIn("v12.4.0", msg)  # the authenticated /System/Info answered
        self.assertIn("GB free", msg)
        self.assertIn(self.media, msg)

    def test_status_reports_a_rejected_key(self):
        with patch.dict(os.environ, {"JELLYFIN_URL": self.url, "JELLYFIN_API_KEY": "WRONGKEY123", "JELLYFIN_MEDIA_DIR": self.media}):
            ok, msg = bot._check_jellyfin_status()
        self.assertFalse(ok)
        self.assertIn("API key rejected", msg)
        self.assertNotIn("WRONGKEY123", msg)

    def test_status_without_key_uses_the_public_endpoint(self):
        with patch.dict(os.environ, {"JELLYFIN_URL": self.url, "JELLYFIN_API_KEY": "", "JELLYFIN_MEDIA_DIR": self.media}):
            ok, msg = bot._check_jellyfin_status()
        self.assertTrue(ok, msg)
        self.assertIn("v10.10.0", msg)
        self.assertIn("API key not set", msg)

    def test_status_unreachable_and_unconfigured(self):
        with patch.dict(os.environ, {"JELLYFIN_URL": "http://127.0.0.1:1", "JELLYFIN_MEDIA_DIR": self.media}):
            ok, msg = bot._check_jellyfin_status()
        self.assertFalse(ok)
        self.assertIn("failed", msg.lower())
        with patch.dict(os.environ, {"JELLYFIN_URL": ""}):
            ok, msg = bot._check_jellyfin_status()
        self.assertFalse(ok)
        self.assertIn("Not configured", msg)


if __name__ == "__main__":
    unittest.main()
