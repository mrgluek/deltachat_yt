"""Per-channel switches of 1.19.2: DOWNLOAD_STREAM_RETRY, DOWNLOAD_SKIP_HLS, DOWNLOAD_SECTION_LOCAL.
yt-dlp is replaced at the _run_tool boundary; SQLite in a temp file; no network."""
import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import bot
from test_channel_stats import DbCase, SECRET_PROXY, VID

STREAM = b"ERROR: unable to download video data: HTTP Error 404 ... [download] Got error: The read operation timed out. Giving up after 3 retries"
READ_TIMEOUT = b"ERROR: [download] Got error: Read timed out. (read timeout=15.0)"
SIGNIN = b"ERROR: [youtube] x: Sign in to confirm you're not a bot"
UNAVAILABLE = b"ERROR: [youtube] x: Video unavailable. This video is not available"
FORBIDDEN = b"ERROR: unable to download video data: HTTP Error 403: Forbidden"
OK = (0, b'{"id": "dQw4w9WgXcQ", "duration": 60}', b"")
VARS = ("DOWNLOAD_STREAM_RETRY", "DOWNLOAD_SKIP_HLS", "DOWNLOAD_SECTION_LOCAL")


class Env(DbCase):
    def setUp(self):
        super().setUp()
        env = {k: v for k, v in os.environ.items() if k not in VARS}
        p = patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.cmds = []

    def set_env(self, **kw):
        for k, v in kw.items():
            os.environ[k] = v


class Parsing(Env):
    CHANNELS = ("ru", "ru+cookies", "direct", "direct+cookies", "backup", "backup+cookies", "default")

    def test_defaults_are_on_for_ru_only(self):
        for ch in self.CHANNELS:
            on = ch in ("ru", "ru+cookies")
            self.assertEqual(bot._stream_retries(ch), 1 if on else 0, ch)
            self.assertEqual(bot._skip_hls(ch), on, ch)
            self.assertEqual(bot._section_local(ch), on, ch)

    def test_empty_value_is_the_default(self):
        self.set_env(DOWNLOAD_STREAM_RETRY="", DOWNLOAD_SKIP_HLS=" ", DOWNLOAD_SECTION_LOCAL="")
        self.assertEqual(bot._stream_retries("ru"), 1)
        self.assertTrue(bot._skip_hls("ru"))
        self.assertTrue(bot._section_local("ru"))

    def test_explicit_lists_replace_the_defaults(self):
        self.set_env(DOWNLOAD_STREAM_RETRY="direct:2, backup:1", DOWNLOAD_SKIP_HLS="direct+cookies", DOWNLOAD_SECTION_LOCAL="backup")
        self.assertEqual([bot._stream_retries(c) for c in ("ru", "direct", "backup")], [0, 2, 1])
        self.assertEqual([bot._skip_hls(c) for c in ("ru", "direct", "direct+cookies")], [False, False, True])
        self.assertEqual([bot._section_local(c) for c in ("ru", "backup")], [False, True])

    def test_none_turns_it_off_everywhere(self):
        self.set_env(DOWNLOAD_STREAM_RETRY="none", DOWNLOAD_SKIP_HLS="none", DOWNLOAD_SECTION_LOCAL="none")
        self.assertEqual(bot._stream_retries("ru"), 0)
        self.assertFalse(bot._skip_hls("ru"))
        self.assertFalse(bot._section_local("ru"))

    def test_bad_values_are_ignored_and_the_count_is_capped(self):
        self.set_env(DOWNLOAD_STREAM_RETRY="ru:9,direct:x,nosuch:1,backup", DOWNLOAD_SKIP_HLS="nosuch,ru")
        self.assertEqual(bot._stream_retries("ru"), bot.MAX_STREAM_RETRY)
        self.assertEqual(bot._stream_retries("direct"), 0)
        self.assertEqual(bot._stream_retries("backup"), 1)  # a name alone means one repeat
        self.assertEqual(bot._stream_retries("nosuch"), 0)
        self.assertTrue(bot._skip_hls("ru"))


class Retry(Env):
    def run_ytdlp(self, answers, channel="ru", cmd=None):
        calls = {"n": 0}

        async def fake_run_tool(c, timeout, env=None, **k):
            a = answers[min(calls["n"], len(answers) - 1)]
            calls["n"] += 1
            if isinstance(a, BaseException):
                raise a
            return a if isinstance(a, tuple) else (1, b"", a)

        async def go():
            bot._stat_channel.set(channel)
            try:
                return await bot._run_ytdlp(cmd or ["yt-dlp", "--no-playlist"], f"https://youtu.be/{VID}", active_proxy=SECRET_PROXY,
                                            use_cookies=False, timeout=5, watch_dir=self.dir, max_dir_bytes=10 ** 9)
            finally:
                bot._stat_channel.set(None)
        with patch.object(bot, "_run_tool", fake_run_tool), \
                patch.object(bot.netsafe, "local_proxy_url", return_value="http://127.0.0.1:4999"):
            try:
                result = asyncio.run(go())
            except Exception as e:
                result = e
        return result, calls["n"]

    def outcomes(self):
        return [(r[1], r[3]) for r in self.rows("ORDER BY rowid")]

    def test_a_stream_error_is_repeated_once_on_the_same_channel(self):
        result, n = self.run_ytdlp([STREAM, OK])
        self.assertEqual(n, 2)
        self.assertEqual(result[0], 0)
        self.assertEqual(self.outcomes(), [("ru", "retried"), ("ru", "ok")])

    def test_the_repeat_is_exactly_one(self):
        result, n = self.run_ytdlp([READ_TIMEOUT])
        self.assertEqual(n, 2)
        self.assertEqual(result[0], 1)
        # one neutral row and one real failure row: a stream error never makes two failure rows
        self.assertEqual(self.outcomes(), [("ru", "retried"), ("ru", "timeout")])

    def test_a_stalled_stream_is_repeated_too(self):
        result, n = self.run_ytdlp([bot.DownloadStalled(), OK])
        self.assertEqual(n, 2)
        self.assertEqual(self.outcomes(), [("ru", "retried"), ("ru", "ok")])
        result, n = self.run_ytdlp([bot.DownloadStalled()])
        self.assertIsInstance(result, bot.DownloadStalled)
        self.assertEqual(n, 2)
        self.assertEqual(self.outcomes()[-2:], [("ru", "retried"), ("ru", "stall")])

    def test_other_errors_are_not_repeated(self):
        for label, answer in (("signin", SIGNIN), ("unavailable", UNAVAILABLE), ("403", FORBIDDEN),
                              ("size", b"does not pass filter (duration<=?1800), skipping"), ("other", b"ERROR: something else")):
            result, n = self.run_ytdlp([answer])
            self.assertEqual(n, 1, label)
            self.assertNotIn("retried", [o for _, o in self.outcomes()], label)
        result, n = self.run_ytdlp([asyncio.TimeoutError()])
        self.assertEqual(n, 1)

    def test_a_video_error_text_with_a_stream_word_is_not_repeated(self):
        result, n = self.run_ytdlp([b"ERROR: [youtube] x: Video unavailable. This video is not available. Got error"])
        self.assertEqual(n, 1)

    def test_other_channels_do_not_repeat_by_default(self):
        for ch in ("direct", "direct+cookies", "backup"):
            result, n = self.run_ytdlp([STREAM, OK], channel=ch)
            self.assertEqual(n, 1, ch)
            self.assertEqual(result[0], 1)
            self.assertEqual(self.outcomes()[-1][0], ch)

    def test_link_info_is_never_repeated(self):
        result, n = self.run_ytdlp([STREAM, OK], cmd=["yt-dlp", "--dump-json"])
        self.assertEqual(n, 1)

    def test_a_channel_switched_on_by_the_setting_repeats(self):
        self.set_env(DOWNLOAD_STREAM_RETRY="direct:1")
        result, n = self.run_ytdlp([STREAM, OK], channel="direct")
        self.assertEqual(n, 2)
        result, n = self.run_ytdlp([STREAM, OK], channel="ru")  # an explicit list replaces the default
        self.assertEqual(n, 1)

    def test_retried_is_neutral_for_the_verdict_stats_and_alerts(self):
        self.assertFalse(bot._all_failed_verdict(["retried", "ok"]))
        self.assertFalse(bot._all_failed_verdict(["retried"]))
        self.assertTrue(bot._all_failed_verdict(["retried", "timeout"]))
        for _ in range(6):
            bot._note_attempt("video", VID, "ru", "retried", 0.0)
        bot._note_attempt("video", VID, "ru", "ok", 0.0)
        text = bot._channel_stats_text()
        self.assertIn("100%", text)   # 1 ok of 1 counted; the six retried rows are not failures
        with patch.object(bot, "ALERT_CHANNEL_SUCCESS_MIN", 90.0), patch.object(bot, "_notify_admin", return_value=True) as notify:
            self.assertFalse(bot._alert_low_success())
            notify.assert_not_called()


class Capture(Env):
    """Commands of the download functions as yt-dlp would be started."""

    def setUp(self):
        super().setUp()

        async def fake_run_tool(c, timeout, env=None, **k):
            self.cmds.append(list(c))
            return 1, b"", UNAVAILABLE
        for p in (patch.object(bot, "_run_tool", fake_run_tool), patch.object(bot, "_find_cached_file", return_value=None),
                  patch.object(bot.netsafe, "local_proxy_url", return_value="http://127.0.0.1:4999")):
            p.start()
            self.addCleanup(p.stop)

    def extractor_args(self, cmd):
        return [cmd[i + 1] for i, a in enumerate(cmd) if a == "--extractor-args" and cmd[i + 1].startswith("youtube:")]

    def run_as(self, channel, coro_fn):
        async def go():
            bot._stat_channel.set(channel)
            try:
                return await coro_fn()
            finally:
                bot._stat_channel.set(None)
        proxy = "" if channel.startswith("direct") else SECRET_PROXY
        self.cmds.clear()
        asyncio.run(go())
        return proxy

    def test_skip_hls_only_on_the_named_channels(self):
        for ch in ("ru", "ru+cookies", "direct", "direct+cookies", "backup"):
            proxy = "" if ch.startswith("direct") else SECRET_PROXY
            for what, fn in (("info", lambda: bot._fetch_video_info(VID, use_cookies=False, custom_proxy=proxy)),
                             ("video", lambda: bot._download_video(VID, self.dir, use_cookies=False, custom_proxy=proxy)),
                             ("audio", lambda: bot._download_audio(VID, self.dir, 60, use_cookies=False, custom_proxy=proxy)),
                             ("library", lambda: bot._download_video_library(VID, self.dir, False, proxy))):
                self.run_as(ch, fn)
                self.assertTrue(self.cmds, (ch, what))
                args = self.extractor_args(self.cmds[0])
                want = ch in ("ru", "ru+cookies")
                self.assertEqual(args, ["youtube:skip=hls"] if want else [], (ch, what))

    def test_skip_hls_joins_the_mobile_client_argument(self):
        self.run_as("ru", lambda: bot._download_video(VID, self.dir, use_cookies=False, custom_proxy=SECRET_PROXY, player_client="android,ios,web"))
        self.assertEqual(self.extractor_args(self.cmds[0]), ["youtube:player_client=android,ios,web;skip=hls"])
        self.run_as("direct", lambda: bot._download_video(VID, self.dir, use_cookies=False, custom_proxy="", player_client="android,ios,web"))
        self.assertEqual(self.extractor_args(self.cmds[0]), ["youtube:player_client=android,ios,web"])

    def test_other_sites_get_no_youtube_arguments(self):
        self.run_as("ru", lambda: bot._download_video("https://x.com/a/status/1", self.dir, use_cookies=False, custom_proxy=SECRET_PROXY))
        self.assertEqual(self.extractor_args(self.cmds[0]), [])

    def test_setting_moves_skip_hls_to_another_channel(self):
        self.set_env(DOWNLOAD_SKIP_HLS="backup")
        self.run_as("backup", lambda: bot._download_video(VID, self.dir, use_cookies=False, custom_proxy=SECRET_PROXY))
        self.assertEqual(self.extractor_args(self.cmds[0]), ["youtube:skip=hls"])
        self.run_as("ru", lambda: bot._download_video(VID, self.dir, use_cookies=False, custom_proxy=SECRET_PROXY))
        self.assertEqual(self.extractor_args(self.cmds[0]), [])

    def sections(self):
        return [c for c in self.cmds if "--download-sections" in c]

    def test_section_skips_ffmpeg_sections_on_ru_and_only_there(self):
        for ch, local in (("ru", True), ("ru+cookies", True), ("direct", False), ("direct+cookies", False), ("backup", False)):
            proxy = "" if ch.startswith("direct") else SECRET_PROXY
            self.run_as(ch, lambda: bot._download_video(VID, self.dir, start_time=10, end_time=40, use_cookies=False, custom_proxy=proxy))
            self.assertEqual(bool(self.sections()), not local, ch)
            if local:
                self.assertTrue(self.cmds, "the full download is still attempted")  # base download, no section argument
        # audio sections are always the full audio cut locally, on every channel (nothing to switch)
        self.run_as("direct", lambda: bot._download_audio(VID, self.dir, 600, start_time=10, end_time=40, use_cookies=False, custom_proxy=""))
        self.assertEqual(self.sections(), [])

    def test_a_failed_local_section_reports_the_download_error(self):
        async def go():
            bot._stat_channel.set("ru")
            return await bot._download_video(VID, self.dir, start_time=10, end_time=40, use_cookies=False, custom_proxy=SECRET_PROXY)
        path, info, err = asyncio.run(go())
        self.assertIsNone(path)
        self.assertIn("not available", err)          # the error of the full download, not the internal marker
        self.assertNotIn("DOWNLOAD_SECTION_LOCAL", err)

    def test_section_on_ru_is_downloaded_whole_and_cut_locally(self):
        out_dir = tempfile.mkdtemp(prefix="sectlocal_")
        self.addCleanup(__import__("shutil").rmtree, out_dir, True)
        base = os.path.join(out_dir, f"{bot._get_cache_id(VID)}.mp4")

        async def fake_run_tool(c, timeout, env=None, **k):
            self.cmds.append(list(c))
            with open(base, "wb") as f:
                f.write(b"x" * 100)
            return 0, json.dumps({"_filename": base, "id": VID, "duration": 60}).encode(), b""
        trims = []

        async def fake_ffmpeg(cmd, *a, **k):
            trims.append(cmd)
            with open(cmd[-1], "wb") as f:
                f.write(b"y" * 10)
            return 0, b"", b""
        sliced_expected = os.path.join(out_dir, f"{bot._get_cache_id(VID)}.mp4")
        with patch.object(bot, "_run_tool", fake_run_tool), patch.object(bot, "_run_ffmpeg", fake_ffmpeg):
            async def go():
                bot._stat_channel.set("ru")
                return await bot._download_video(VID, out_dir, start_time=10, end_time=40, use_cookies=False, custom_proxy=SECRET_PROXY)
            path, info, err = asyncio.run(go())
        self.assertIsNone(err)
        self.assertEqual(path, sliced_expected)
        self.assertEqual(len(self.cmds), 1)
        self.assertNotIn("--download-sections", self.cmds[0])
        self.assertEqual(len(trims), 1)
        self.assertIn("-ss", trims[0])
        self.assertEqual(trims[0][trims[0].index("-ss") + 1], "10")
        self.assertEqual(trims[0][trims[0].index("-t") + 1], "30")


if __name__ == "__main__":
    unittest.main()
