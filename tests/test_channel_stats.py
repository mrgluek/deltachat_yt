"""Per-channel download statistics, admin alerts and the admin block of /stats. SQLite in a temp file, no network.
Messages are real deltachat2 types; yt-dlp itself is replaced at the _run_tool boundary."""
import asyncio
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import bot
import database
from deltachat2 import types

SINGLE = types.AttrDict({"chatType": "Single", "id": 10})
GROUP = types.AttrDict({"chatType": "Group", "id": 10})
VID = "dQw4w9WgXcQ"
SECRET_PROXY = "http://proxyuser:proxysecret@proxy.example:3128"


SIGNIN = b"ERROR: [youtube] x: Sign in to confirm you're not a bot"
PRIVATE = b"ERROR: [youtube] x: Private video. Sign in if you've been granted access to this video"
UNAVAILABLE = b"ERROR: [youtube] x: Video unavailable"
SIZE_FILTERED = b"does not pass filter (duration<=?1800), skipping"
RATELIMIT = b"ERROR: [youtube] x: Video unavailable. This content isn't available, try again later."
GEO = b"ERROR: [youtube] x: Video unavailable. The uploader has not made this video available in your country"
OK = (0, b'{"id": "dQw4w9WgXcQ", "duration": 60}', b"")


def fake_ytdlp(answers, cfgs=None):
    """yt-dlp replaced at the _run_tool boundary: the n-th run answers answers[n] (stderr bytes of a failed
    run, a (rc, out, err) tuple, or an exception); the last answer repeats. Config names come from cfgs."""
    from contextlib import ExitStack
    calls = {"n": 0}

    async def fake_run_tool(cmd, timeout, env=None, **kw):
        a = answers[min(calls["n"], len(answers) - 1)]
        calls["n"] += 1
        if isinstance(a, BaseException):
            raise a
        return a if isinstance(a, tuple) else (1, b"", a)
    cfgs = cfgs or [{"use_cookies": False, "proxy": "", "name": f"c{i}", "desc": "x"} for i in range(max(2, len(answers)))]
    stack = ExitStack()
    for p in (patch.object(bot, "_run_tool", fake_run_tool), patch.object(bot, "_get_fallback_configs", return_value=cfgs),
              patch.object(bot.netsafe, "local_proxy_url", return_value="http://127.0.0.1:4999")):
        stack.enter_context(p)
    stack.calls = calls
    return stack


class DbCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="chanstats_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.db = os.path.join(self.dir, "t.db")
        patches = [patch.object(database, "DB_PATH", self.db),
                   patch.object(database, "_last_attempts_cleanup", 0.0),
                   patch("bot._spawn", lambda fn, *a: fn(*a)),
                   patch.dict(bot._alert_state, {"all": 0.0, "soft_check": 0.0, "soft": {}})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        database.init_db()
        self.statements = []

    def rows(self, where=""):
        c = sqlite3.connect(self.db)
        try:
            return c.execute("SELECT ts, channel, kind, outcome, duration_ms, video_id FROM channel_attempts " + where).fetchall()
        finally:
            c.close()

    def count_statements(self):
        """Wrap database._connect so every SELECT/INSERT/DELETE/WITH run on a connection is counted."""
        real = database._connect
        self.statements = []

        def traced(*a, **k):
            conn = real(*a, **k)
            conn.set_trace_callback(lambda s: self.statements.append(s) if s.split(None, 1)[0].upper() in
                                    ("SELECT", "INSERT", "DELETE", "WITH", "UPDATE") else None)
            return conn
        return patch.object(database, "_connect", traced)


class ErrorClasses(unittest.TestCase):
    def test_classes(self):
        cases = {
            "ERROR: [youtube] x: Sign in to confirm you’re not a bot": "signin",
            "YouTube asks to sign in (bot or age check). Try again later.": "signin",
            "⏱ Download stalled (no data for 60 s)": "stall",
            "⏱ Download timed out (5 min limit)": "timeout",
            "Timeout (30s)": "timeout",
            "ERROR: read timeout": "timeout",
            "ERROR: Private video. Sign in if you've been granted access": "private",
            "ERROR: Video unavailable": "unavailable",
            "ERROR: Unsupported URL: https://x.example/": "unsupported",
            "Instagram error: There is no video in this post.": "unsupported",
            "This live event will begin in 2 hours": "live",
            "members-only content": "members",
            "blocked it on copyright grounds": "copyright",
            "📦 Video exceeds 50 MB size limit": "size",
            "⏱ Video is longer than 30 minutes": "size",
            "ERROR: HTTP Error 403: Forbidden": "forbidden",
            "ERROR: [youtube] ab403cdefgh: something odd": "other",
            "ERROR: [youtube] x: Video unavailable. This content isn't available, try again later.": "ratelimit",
            "ERROR: [youtube] x: Video unavailable. The uploader has not made this video available in your country": "geo",
            "This video is not available in the bot's country/region.": "geo",
            "The bot is busy right now, please try again in a minute.": "busy",
            "something odd": "other",
            "": "other",
        }
        for text, want in cases.items():
            self.assertEqual(bot._error_class(text), want, text)

    def test_every_public_error_has_a_class(self):
        self.assertEqual(len(bot._PUBLIC_ERRORS), len(bot._PUBLIC_ERROR_CLASSES))
        for needles, message in bot._PUBLIC_ERRORS:
            self.assertEqual(bot._error_class(needles[0]), bot._PUBLIC_ERROR_CLASSES[
                [m for _, m in bot._PUBLIC_ERRORS].index(message)])


class Recording(DbCase):
    def run_ytdlp(self, result=None, exc=None, cmd=None, channel="ru+cookies", proxy=SECRET_PROXY,
                  url=f"https://youtu.be/{VID}", cookies=True, **kw):
        async def fake_run_tool(c, timeout, env=None, **k):
            await asyncio.sleep(0.01)
            if exc:
                raise exc
            return result

        async def go():
            if channel:
                bot._stat_channel.set(channel)
            return await bot._run_ytdlp(cmd or ["yt-dlp", "--no-playlist"], url, active_proxy=proxy,
                                        use_cookies=cookies, timeout=5, **kw)
        with patch.object(bot, "_run_tool", fake_run_tool), \
                patch.object(bot.netsafe, "local_proxy_url", return_value="http://127.0.0.1:4999"):
            try:
                return asyncio.run(go())
            except Exception as e:
                return e

    def test_success_row(self):
        self.run_ytdlp(result=(0, b"{}", b""))
        (ts, ch, kind, outcome, ms, vid), = self.rows()
        self.assertEqual((ch, kind, outcome, vid), ("ru+cookies", "video", "ok", VID))
        self.assertAlmostEqual(ts, time.time(), delta=5)
        self.assertGreaterEqual(ms, 5)

    def test_one_insert_per_attempt(self):
        with self.count_statements():
            self.run_ytdlp(result=(0, b"{}", b""))
        self.assertEqual(len(self.statements), 1, self.statements)

    def test_failures_by_class(self):
        cases = [
            (dict(result=(1, b"", b"ERROR: Sign in to confirm you're not a bot")), "signin"),
            (dict(result=(1, b"", b"ERROR: Video unavailable")), "unavailable"),
            (dict(result=(1, b"", b"ERROR: HTTP Error 403: Forbidden")), "forbidden"),
            (dict(result=(1, b"", b"boom")), "other"),
            (dict(result=(0, b"", b"does not pass filter (duration<=?1800), skipping")), "size"),
            (dict(exc=bot.DownloadStalled()), "stall"),
            (dict(exc=asyncio.TimeoutError()), "timeout"),
            (dict(exc=bot.DirTooLarge()), "size"),
        ]
        for kw, want in cases:
            with self.subTest(want=want):
                database.cleanup_channel_attempts(force=True, now=time.time() + 40 * 86400)
                self.run_ytdlp(**kw)
                self.assertEqual(self.rows()[-1][3], want)

    def test_kinds(self):
        for cmd, kw, want in ((["yt-dlp", "--dump-json"], {}, "info"),
                              (["yt-dlp", "--download-sections", "*0-60"], {}, "section"),
                              (["yt-dlp", "-x", "--audio-format", "opus"], {}, "audio"),
                              (["yt-dlp"], {}, "video")):
            self.run_ytdlp(result=(0, b"{}", b""), cmd=cmd, **kw)
            self.assertEqual(self.rows()[-1][2], want)

    def test_busy_slot_is_not_an_attempt(self):
        with patch.object(bot, "_slot", side_effect=bot.SlotBusy()):
            self.run_ytdlp(result=(0, b"{}", b""))
        self.assertEqual(self.rows(), [])

    def test_channel_falls_back_to_the_proxy_when_none_is_set(self):
        with patch.object(bot, "RU_PROXY", SECRET_PROXY):
            self.run_ytdlp(result=(0, b"{}", b""), channel=None, proxy=SECRET_PROXY, cookies=False)
        self.run_ytdlp(result=(0, b"{}", b""), channel=None, proxy=None, cookies=True)
        # the context variable of the first test case may still be set in this thread's context: asyncio.run
        # copies the context, so each run starts clean
        self.assertEqual([r[1] for r in self.rows()], ["ru", "direct+cookies"])

    def test_non_youtube_url_stores_no_url(self):
        self.run_ytdlp(result=(0, b"{}", b""), url="https://vk.com/video-1_2?token=abc")
        self.assertEqual(self.rows()[0][5], "")
        self.assertEqual(bot._stat_video_id("https://youtu.be/dQw4w9WgXcQ?start=5&end=9"), VID)

    def test_no_secret_reaches_the_table(self):
        self.run_ytdlp(result=(1, b"", b"ERROR: proxy http://proxyuser:proxysecret@proxy.example:3128 refused cookie SID=abc"))
        c = sqlite3.connect(self.db)
        try:
            dump = "\n".join(c.iterdump())
        finally:
            c.close()
        for secret in ("proxysecret", "proxyuser", "proxy.example", "SID=abc", "http"):
            self.assertNotIn(secret, dump)

    def test_a_broken_database_does_not_break_the_download(self):
        with patch.object(database, "add_channel_attempt", side_effect=sqlite3.OperationalError("locked")):
            res = self.run_ytdlp(result=(0, b"{}", b""))
        self.assertEqual(res, (0, b"{}", b""))


class ChannelLabel(DbCase):
    def test_label_is_cleared_after_the_fallback_loop(self):
        cfgs = [{"use_cookies": True, "proxy": None, "name": "backup", "desc": "x"}]

        async def fake_fetch(*a, **k):
            return {"id": VID}, None

        async def go():
            await bot._fetch_video_info_with_fallback(VID)
            return bot._stat_channel.get()
        with patch.object(bot, "_get_fallback_configs", return_value=cfgs), patch.object(bot, "_fetch_video_info", fake_fetch):
            self.assertIsNone(asyncio.run(go()))


class AllFailed(DbCase):
    def setUp(self):
        super().setUp()
        self.sent = []
        p = patch.object(bot, "_notify_admin", lambda text: self.sent.append(text) or True)
        p.start()
        self.addCleanup(p.stop)

    def test_every_channel_failing_is_recorded_and_alerts(self):
        with fake_ytdlp([SIGNIN, SIGNIN]):
            asyncio.run(bot._fetch_video_info_with_fallback(VID))
        self.assertEqual([(r[1], r[2], r[3], r[5]) for r in self.rows("WHERE channel = '*'")], [("*", "info", "all_failed", VID)])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("All download routes failed: 1 request", self.sent[0])

    def test_success_on_a_later_channel_is_not_all_failed(self):
        with fake_ytdlp([SIGNIN, OK]):
            info, err, idx = asyncio.run(bot._fetch_video_info_with_fallback(VID))
        self.assertEqual(idx, 1)
        self.assertEqual(self.rows("WHERE channel = '*'"), [])
        self.assertEqual(self.sent, [])

    def test_verdict_comes_from_the_set_of_outcomes_not_the_last_channel(self):
        cases = {
            "private first, sign-in after (the audit's case)": ([PRIVATE, SIGNIN, SIGNIN], False),
            "sign-in first, private last": ([SIGNIN, SIGNIN, PRIVATE], False),
            "dead video on every channel": ([UNAVAILABLE, UNAVAILABLE, UNAVAILABLE], False),
            "size limit then sign-in": ([SIZE_FILTERED, SIGNIN, SIGNIN], False),
            "address limit everywhere": ([RATELIMIT, RATELIMIT, SIGNIN], True),
            "geo block on one, sign-in on the others": ([GEO, SIGNIN, SIGNIN], True),
            "stderr with a retry line and a final 403": ([b"[download] Got error: The read operation timed out. Retrying (1/3)\nERROR: HTTP Error 403: Forbidden"] * 3, True),
        }
        for name, (answers, want) in cases.items():
            with self.subTest(name):
                database.cleanup_channel_attempts(force=True, now=time.time() + 40 * 86400)
                self.sent.clear()
                bot._alert_state["all"] = 0.0
                cfgs = [{"use_cookies": False, "proxy": "", "name": f"c{i}", "desc": "x"} for i in range(len(answers))]
                with fake_ytdlp(answers, cfgs):
                    asyncio.run(bot._fetch_video_info_with_fallback(VID))
                self.assertEqual(len(self.rows("WHERE channel = '*'")), 1 if want else 0)
                self.assertEqual(len(self.sent), 1 if want else 0)

    def test_requests_without_an_attempt_do_not_count(self):
        bot._begin_request()
        bot._note_all_failed("info", VID)   # Yandex without a token, busy bot: yt-dlp never ran
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.sent, [])

    def test_other_sites_do_not_alert(self):
        bot._begin_request()
        bot._note_attempt("info", "", "direct", "signin", time.monotonic())
        bot._note_all_failed("info", "https://www.instagram.com/reel/abc/")
        self.assertEqual(self.rows("WHERE channel = '*'"), [])
        self.assertEqual(self.sent, [])

    def test_cached_file_never_alerts(self):
        path = os.path.join(self.dir, "cached.mp4")
        with open(path, "wb") as f:
            f.write(b"x" * 100)
        msg = types.Message({"id": 5, "chatId": 10, "fromId": 100, "text": "/yt_" + VID, "isBot": False, "viewtype": "Text"})
        with fake_ytdlp([SIGNIN, SIGNIN]), patch("bot._send"), patch("bot._react"), \
                patch("bot._is_dc_admin", return_value=False), patch("bot._is_private_chat", return_value=True):
            try:
                asyncio.run(bot._send_from_cache(MagicMock(), 1, msg, VID, "video", path, None))
            except Exception as e:  # what happens after the info step is not under test here
                self.assertNotIn("all_failed", str(e))
        self.assertEqual(self.rows("WHERE channel = '*'"), [])
        self.assertEqual(self.sent, [])

    def test_switch_off(self):
        with patch.object(bot, "ALERT_ADMIN_ON_ALL_FAILED", False):
            bot._begin_request()
            bot._note_attempt("video", VID, "direct", "signin", time.monotonic())
            bot._note_all_failed("video", VID)
        self.assertEqual(len(self.rows("WHERE channel = '*'")), 1)  # still counted for /stats
        self.assertEqual(self.sent, [])

    def test_rate_limit_and_counter(self):
        t0 = 1_800_000_000
        db = database.add_channel_attempt
        db("ru", "video", "signin", 900, VID, ts=t0 - 5)
        db("*", "video", "all_failed", 0, VID, ts=t0 - 5)
        self.assertTrue(bot._alert_all_failed(now=t0))
        self.assertIn("1 request in the last 30 min", self.sent[0])
        self.assertIn("• ru: signin 1", self.sent[0])
        # three more failures, all inside the interval: no message
        for i in range(3):
            db("direct", "video", "stall", 900, VID, ts=t0 + 60 + i)
            db("ru", "video", "timeout", 900, VID, ts=t0 + 60 + i)
            db("*", "video", "all_failed", 0, VID, ts=t0 + 60 + i)
            self.assertFalse(bot._alert_all_failed(now=t0 + 60 + i))
        self.assertEqual(len(self.sent), 1)
        # after the interval the next failure sends a message that counts everything since the first one
        db("*", "video", "all_failed", 0, VID, ts=t0 + 1900)
        self.assertTrue(bot._alert_all_failed(now=t0 + 1900))
        msg = self.sent[1]
        self.assertIn("4 requests in the last 32 min", msg)
        self.assertIn("• direct: stall 3", msg)
        self.assertIn("• ru: timeout 3", msg)
        self.assertNotIn("signin", msg)

    def test_throttled_check_runs_no_query(self):
        bot._alert_state["all"] = time.time()
        with self.count_statements():
            self.assertFalse(bot._alert_all_failed())
        self.assertEqual(self.statements, [])

    def test_interval_setting(self):
        with patch.object(bot, "ALERT_INTERVAL_MIN", 5):
            self.assertTrue(bot._alert_all_failed(now=1_800_000_000))
            self.assertFalse(bot._alert_all_failed(now=1_800_000_200))
            self.assertTrue(bot._alert_all_failed(now=1_800_000_400))


class SoftAlert(DbCase):
    def setUp(self):
        super().setUp()
        self.sent = []
        p = patch.object(bot, "_notify_admin", lambda text: self.sent.append(text) or True)
        p.start()
        self.addCleanup(p.stop)
        self.now = int(time.time())
        p2 = patch.object(bot, "ALERT_CHANNEL_SUCCESS_MIN", 50.0)  # off by default
        p2.start()
        self.addCleanup(p2.stop)

    def add(self, channel, outcome, n):
        for i in range(n):
            database.add_channel_attempt(channel, "video", outcome, 1000, VID, ts=self.now - 600 - i)

    def test_low_success_with_enough_attempts_alerts_once_per_interval(self):
        self.add("direct", "ok", 2)
        self.add("direct", "signin", 4)
        self.add("ru", "ok", 5)
        self.add("ru", "signin", 1)
        self.assertTrue(bot._alert_low_success(now=self.now))
        self.assertIn("• direct: 2 of 6 succeeded (33%); signin 4", self.sent[0])
        self.assertNotIn("ru:", self.sent[0])
        self.assertFalse(bot._alert_low_success(now=self.now + 60))
        self.assertTrue(bot._alert_low_success(now=self.now + 1900))

    def test_too_few_attempts_or_video_level_failures_do_not_alert(self):
        self.add("direct", "signin", 4)               # 4 < 5 attempts
        self.add("ru", "ok", 1)
        self.add("ru", "private", 20)                 # not the channel's fault
        self.assertFalse(bot._alert_low_success(now=self.now))
        self.assertEqual(self.sent, [])

    def test_old_attempts_are_ignored(self):
        for i in range(8):
            database.add_channel_attempt("direct", "video", "signin", 1, VID, ts=self.now - 7200 - i)
        self.assertFalse(bot._alert_low_success(now=self.now))

    def test_threshold_zero_disables(self):
        self.add("direct", "signin", 8)
        with patch.object(bot, "ALERT_CHANNEL_SUCCESS_MIN", 0.0):
            bot._maybe_soft_alert()
        self.assertEqual(self.sent, [])

    def test_check_is_started_after_a_failed_attempt_at_most_every_5_minutes(self):
        self.add("direct", "ok", 1)
        self.add("direct", "signin", 5)
        with self.count_statements():
            bot._note_attempt("video", VID, "direct", "signin", time.monotonic())   # insert + one grouped query
            n_first = len(self.statements)
            bot._note_attempt("video", VID, "direct", "signin", time.monotonic())   # insert only
        self.assertEqual(n_first, 2, self.statements)   # INSERT, then one grouped SELECT for the alert
        self.assertEqual(len(self.statements), n_first + 1)
        self.assertEqual(len(self.sent), 1)

    def test_success_or_video_level_failure_does_not_start_the_check(self):
        with self.count_statements():
            bot._note_attempt("video", VID, "direct", "ok", time.monotonic())
            bot._note_attempt("video", VID, "direct", "private", time.monotonic())
        self.assertEqual(len(self.statements), 2)


class StatsBlock(DbCase):
    def event(self):
        msg = types.Message({"id": 1, "chatId": 10, "fromId": 100, "text": "/stats", "isBot": False, "viewtype": "Text"})
        return types.NewMsgEvent(command="/stats", payload="", msg=msg)

    def run_stats(self, admin, chat):
        b = MagicMock()
        b.rpc.get_basic_chat_info.return_value = chat
        with patch("bot._is_dc_admin", return_value=admin), patch("bot._send") as send, \
                patch("bot._check_youtube_status", return_value=(True, "ok")), \
                patch("bot._check_yandex_status", return_value=(True, "ok")), \
                patch("bot._check_navidrome_status", return_value=(True, "ok")), \
                patch("bot._check_jellyfin_status", return_value=(True, "ok")):
            bot._status_cache.clear()
            bot.stats_command(b, 1, self.event())
        return send.call_args[0][3]

    def seed(self):
        now = int(time.time())
        add = lambda ch, o, ms, ago: database.add_channel_attempt(ch, "video", o, ms, VID, ts=now - ago)
        for i in range(8):
            add("ru", "ok", 8000 + i * 1000, 600)          # median of 8 values: (11000+12000)/2 -> 11.5 s
        add("ru", "signin", 2000, 600)
        add("ru", "private", 500, 600)                     # not counted in the rate
        for i in range(3):
            add("direct+cookies", "signin", 1000, 600)
        add("direct+cookies", "ok", 14000, 3 * 86400)      # 7 days only
        add("*", "all_failed", 0, 700)
        add("*", "all_failed", 0, 2 * 86400)

    def test_admin_in_a_private_chat_sees_the_block(self):
        self.seed()
        reply = self.run_stats(True, SINGLE)
        self.assertIn("YouTube:", reply)                    # the old admin part is still there
        self.assertIn("📡 Channels, last 24 h", reply)
        self.assertIn("📡 Channels, last 7 days", reply)
        h24, d7 = reply.split("📡 Channels, last 24 h")[1].split("📡 Channels, last 7 days")
        ru24 = next(l for l in h24.splitlines() if l.startswith("ru "))
        self.assertEqual(ru24.split()[:4], ["ru", "10", "89%", "12s"])     # 8 ok of 9 counted; median 11.5 s
        self.assertIn("signin 1", ru24)
        d24 = next(l for l in h24.splitlines() if l.startswith("direct+cookies"))
        self.assertEqual(d24.split()[:4], ["direct+cookies", "3", "0%", "-"])
        d7row = next(l for l in d7.splitlines() if l.startswith("direct+cookies"))
        self.assertEqual(d7row.split()[:3], ["direct+cookies", "4", "25%"])
        self.assertIn("Requests failed on all channels: 1", h24)
        self.assertIn("Requests failed on all channels: 2", d7)
        self.assertLess(len(reply), 2500)

    def test_admin_in_a_group_does_not(self):
        self.seed()
        reply = self.run_stats(True, GROUP)
        self.assertIn("YouTube:", reply)
        self.assertNotIn("Channels", reply)

    def test_other_users_do_not(self):
        self.seed()
        for chat in (SINGLE, GROUP):
            reply = self.run_stats(False, chat)
            self.assertNotIn("Channels", reply)
            self.assertNotIn("direct+cookies", reply)
            self.assertIn("Total downloads", reply)

    def test_empty_database(self):
        reply = self.run_stats(True, SINGLE)
        self.assertIn("no attempts recorded", reply)
        self.assertIn("Requests failed on all channels: 0", reply)

    def test_database_error_leaves_the_rest_of_stats(self):
        with patch.object(database, "channel_stats_report", side_effect=sqlite3.OperationalError("x")):
            reply = self.run_stats(True, SINGLE)
        self.assertIn("YouTube:", reply)
        self.assertNotIn("Channels", reply)


class Load(DbCase):
    N = 10_000

    def fill(self):
        now = int(time.time())
        chans = ["ru+cookies", "direct", "direct+cookies", "backup", "default"]
        outs = ["ok", "ok", "signin", "stall", "timeout", "other", "private"]
        rows = [(now - (i * 7 * 86400 // self.N) - 1, chans[i % 5], "video", outs[i % 7], 1000 + i % 9000, VID)
                for i in range(self.N)]
        rows += [(now - 100 - i, "*", "video", "all_failed", 0, VID) for i in range(50)]
        c = sqlite3.connect(self.db)
        c.executemany("INSERT INTO channel_attempts (ts, channel, kind, outcome, duration_ms, video_id) VALUES (?,?,?,?,?,?)", rows)
        c.commit()
        c.close()
        return now

    def test_stats_block_runs_a_bounded_number_of_queries(self):
        self.fill()
        with self.count_statements():
            text = bot._channel_stats_text()
        self.assertLessEqual(len(self.statements), 2, self.statements)
        self.assertIn("direct+cookies", text)
        self.assertIn("Requests failed on all channels: 50", text)

    def test_alert_checks_run_one_query_each(self):
        now = self.fill()
        with patch.object(bot, "_notify_admin", return_value=True), patch.object(bot, "ALERT_CHANNEL_SUCCESS_MIN", 50.0):
            with self.count_statements():
                bot._alert_all_failed(now=now)
            self.assertEqual(len(self.statements), 1, self.statements)
            with self.count_statements():
                bot._alert_low_success(now=now)
            self.assertEqual(len(self.statements), 1, self.statements)

    def test_reads_use_the_time_index_not_a_full_scan(self):
        self.fill()
        c = sqlite3.connect(self.db)
        try:
            for sql in ("SELECT channel, outcome, COUNT(*) FROM channel_attempts WHERE ts >= ? GROUP BY channel, outcome",
                        "SELECT channel, outcome, COUNT(*) FROM channel_attempts WHERE ts >= ? AND ts < ? GROUP BY channel, outcome"):
                n = sql.count("?")
                plan = " ".join(r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, (1,) * n))
                self.assertIn("idx_channel_attempts_ts", plan)
                self.assertNotIn("SCAN channel_attempts", plan.replace("USING", "using"))
        finally:
            c.close()

    def test_retention_is_one_delete_a_day(self):
        now = self.fill()
        c = sqlite3.connect(self.db)
        c.execute("INSERT INTO channel_attempts (ts, channel, kind, outcome, duration_ms, video_id) VALUES (?, 'x', 'video', 'ok', 1, '')",
                  (now - 31 * 86400,))
        c.commit()
        c.close()
        with self.count_statements():
            self.assertEqual(database.cleanup_channel_attempts(now=now), 1)
            self.assertEqual(database.cleanup_channel_attempts(now=now + 3600), 0)   # same day: nothing runs
            self.assertEqual(database.cleanup_channel_attempts(now=now + 86401), 0)  # next day: one DELETE again
        self.assertEqual(len(self.statements), 2, self.statements)
        self.assertTrue(all(s.startswith("DELETE") for s in self.statements))
        self.assertEqual(len(self.rows("WHERE channel = 'x'")), 0)


class CleanupRetry(DbCase):
    def test_a_failed_delete_is_retried_not_skipped_for_a_day(self):
        with patch.object(database, "_connect", side_effect=sqlite3.OperationalError("locked")):
            with self.assertRaises(sqlite3.OperationalError):
                database.cleanup_channel_attempts(now=1_800_000_000)
        self.assertEqual(database.cleanup_channel_attempts(now=1_800_000_100), 0)
        self.assertEqual(database._last_attempts_cleanup, 1_800_000_100)


class NotifyAdmin(DbCase):
    """The real _notify_admin path (admin contact -> chat -> send) and the alert slot that is spent only on success."""

    def setUp(self):
        super().setUp()
        self.b = MagicMock()
        self.b.rpc.create_chat_by_contact_id.return_value = 9
        for p in (patch.object(bot, "dc_bot_instance", self.b), patch.object(bot, "dc_accid", 1),
                  patch.object(bot, "admin_key_contact_id", return_value=7),
                  patch.object(bot, "ALERT_CHANNEL_SUCCESS_MIN", 50.0)):
            p.start()
            self.addCleanup(p.stop)
        database.add_channel_attempt("*", "video", "all_failed", 0, VID)

    def test_message_goes_to_the_admin_chat(self):
        self.assertTrue(bot._alert_all_failed())
        self.b.rpc.create_chat_by_contact_id.assert_called_once_with(1, 7)
        self.assertEqual(self.b.rpc.send_msg.call_args[0][1], 9)

    def test_failed_send_keeps_the_slot_and_retries_after_a_minute(self):
        self.b.rpc.send_msg.side_effect = RuntimeError("core busy")
        t0 = time.time()
        self.assertFalse(bot._alert_all_failed(now=t0))
        self.assertFalse(bot._alert_all_failed(now=t0 + 30))        # backoff: not yet
        self.assertEqual(self.b.rpc.send_msg.call_count, 1)
        self.b.rpc.send_msg.side_effect = None
        self.assertTrue(bot._alert_all_failed(now=t0 + 61))         # the slot was not spent
        self.assertEqual(self.b.rpc.send_msg.call_count, 2)
        self.assertFalse(bot._alert_all_failed(now=t0 + 120))       # now it is

    def test_no_admin_contact_or_no_bot_is_a_failure_not_a_success(self):
        with patch.object(bot, "admin_key_contact_id", return_value=None):
            self.assertFalse(bot._alert_all_failed())
        with patch.object(bot, "dc_bot_instance", None):
            self.assertFalse(bot._notify_admin("x"))
        self.assertTrue(bot._alert_all_failed(now=time.time() + 70))

    def test_failed_soft_alert_stays_due(self):
        now = int(time.time())
        for i in range(6):
            database.add_channel_attempt("direct", "video", "signin", 1, VID, ts=now - 100 - i)
        self.b.rpc.send_msg.side_effect = RuntimeError("core busy")
        self.assertFalse(bot._alert_low_success(now=now))
        self.b.rpc.send_msg.side_effect = None
        self.assertTrue(bot._alert_low_success(now=now + 5))
        self.assertFalse(bot._alert_low_success(now=now + 10))


class SoftAlertDefault(unittest.TestCase):
    def test_off_by_default(self):
        import importlib
        with patch.dict(os.environ, {"ALERT_CHANNEL_SUCCESS_MIN": ""}):
            self.assertEqual(float(os.getenv("ALERT_CHANNEL_SUCCESS_MIN") or 0), 0.0)
        with open(os.path.join(os.path.dirname(bot.__file__), "docker-compose.yml")) as f:
            self.assertIn("ALERT_CHANNEL_SUCCESS_MIN=${ALERT_CHANNEL_SUCCESS_MIN:-0}", f.read())
        with patch.object(bot, "ALERT_CHANNEL_SUCCESS_MIN", 0.0), patch.object(database, "channel_outcome_counts") as q:
            self.assertFalse(bot._alert_low_success())
            q.assert_not_called()


class LoopsSetup(DbCase):
    """The download loops of _do_download, _do_ytms and _do_yts: real _download_video/_download_audio/_run_ytdlp with
    a fake yt-dlp process, so the attempt set of the request decides whether the admin is alerted."""

    def setUp(self):
        super().setUp()
        self.sent_admin = []
        self.chat = []
        self._real_fetch = bot._fetch_video_info_with_fallback
        self.addCleanup(setattr, bot, "_fetch_video_info_with_fallback", self._real_fetch)
        info = {"duration": 60, "extractor": "youtube", "title": "T", "id": VID}

        async def fake_info(video_id, *a, **k):
            return dict(info), None, 0
        patches = [patch.object(bot, "_notify_admin", lambda text: self.sent_admin.append(text) or True),
                   patch.object(bot, "_fetch_video_info_with_fallback", fake_info),
                   patch.object(bot, "_check_disk_space", return_value=True),
                   patch.object(bot, "_find_cached_file", return_value=None),
                   patch.object(bot, "_react"),
                   patch.object(bot, "_send", lambda b, a, c, text, *x, **k: self.chat.append(text)),
                   patch.object(bot, "_get_navidrome_config", return_value=("http://n.example", "u", "p", None, None, "/music")),
                   patch.object(bot, "_get_jellyfin_config", return_value=(None, None, self.dir)),
                   patch.object(bot, "_yts_free_space_error", return_value=None),
                   patch.object(bot, "_processing", set())]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.msg = types.Message({"id": 5, "chatId": 10, "fromId": 100, "text": "/yt", "isBot": False, "viewtype": "Text"})

    def all_failed_rows(self):
        return self.rows("WHERE channel = '*'")

    def run_fn(self, fn, answers, *args):
        with fake_ytdlp(answers):
            asyncio.run(fn(MagicMock(), 1, self.msg, VID, *args))


class Loops(LoopsSetup):
    def check(self, fn, args, label):
        # every channel blocks the address: alert, and the rows say which channels
        self.run_fn(fn, [SIGNIN], *args)
        self.assertEqual(len(self.all_failed_rows()), 1, label)
        self.assertEqual(len(self.sent_admin), 1, label)
        self.assertGreaterEqual(len(self.rows("WHERE channel = 'c0'")), 1)
        self.assertGreaterEqual(len(self.rows("WHERE channel = 'c1'")), 1)
        self.assertTrue(self.chat and self.chat[-1].startswith("❌"), self.chat)
        # a private video on the first channel, sign-in answers afterwards: no alert, no row
        database.cleanup_channel_attempts(force=True, now=time.time() + 40 * 86400)
        bot._alert_state["all"] = 0.0
        self.sent_admin.clear()
        self.run_fn(fn, [PRIVATE, SIGNIN], *args)
        self.assertEqual(len(self.all_failed_rows()), 0, label)
        self.assertEqual(self.sent_admin, [], label)

    def test_do_download_video(self):
        self.check(bot._do_download, ("video",), "video")

    def test_do_download_audio(self):
        self.check(bot._do_download, ("audio",), "audio")

    def test_do_download_section(self):
        with patch.object(bot, "_parse_time_param", return_value=(10, 40)):
            self.check(bot._do_download, ("video",), "section")
        self.assertIn("section", {r[2] for r in self.rows()})

    def test_do_ytms(self):
        self.check(bot._do_ytms, (), "ytms")

    def test_do_yts(self):
        self.check(bot._do_yts, (), "yts")

    def test_address_limit_counts_as_a_channel_failure_for_the_info_step(self):
        bot._fetch_video_info_with_fallback = self._real_fetch
        with fake_ytdlp([RATELIMIT]):
            asyncio.run(bot._fetch_video_info_with_fallback(VID))
        self.assertEqual(len(self.all_failed_rows()), 1)
        self.assertEqual(len(self.sent_admin), 1)
        self.assertIn("ratelimit", {r[3] for r in self.rows()})

TWEET_NOVIDEO = b"ERROR: [twitter] 1234567890: No video could be found in this tweet"
YT_UNAVAILABLE = b"ERROR: [youtube] dQw4w9WgXcQ: Video unavailable. This video is not available"


class VideoErrorStopsFallback(LoopsSetup):
    """1.19.1: an error about the video itself ends the channel loop at the first channel, is stored as a
    video-level outcome (not a channel failure) and never counts as "failed on all channels"."""

    CASES = ((TWEET_NOVIDEO, "unsupported", "no video in this post"), (YT_UNAVAILABLE, "unavailable", "not available"))

    def assert_stopped(self, answers, calls, outcome, text, label):
        self.assertEqual(calls["n"], 1, label)                      # only the first channel was asked
        rows = self.rows("WHERE channel != '*'")
        self.assertEqual([(r[1], r[3]) for r in rows], [("c0", outcome)], label)
        self.assertIn(outcome, bot.VIDEO_LEVEL_CLASSES)
        self.assertEqual(self.all_failed_rows(), [], label)
        self.assertEqual(self.sent_admin, [], label)                # no admin alert
        self.assertTrue(self.chat and self.chat[-1].startswith("❌") and text in self.chat[-1].lower(), self.chat)

    def test_each_loop_stops_after_the_first_channel(self):
        for answer, outcome, text in self.CASES:
            for label, fn, args in (("video", bot._do_download, ("video",)), ("audio", bot._do_download, ("audio",)),
                                    ("ytms", bot._do_ytms, ()), ("yts", bot._do_yts, ())):
                database.cleanup_channel_attempts(force=True, now=time.time() + 40 * 86400)
                self.chat.clear()
                with fake_ytdlp([answer]) as st:
                    asyncio.run(fn(MagicMock(), 1, self.msg, VID, *args))
                    self.assert_stopped([answer], st.calls, outcome, text, f"{label} {outcome}")

    def test_info_step_stops_after_the_first_channel(self):
        bot._fetch_video_info_with_fallback = self._real_fetch
        for answer, outcome, text in self.CASES:
            database.cleanup_channel_attempts(force=True, now=time.time() + 40 * 86400)
            with fake_ytdlp([answer]) as st:
                info, err, _ = asyncio.run(bot._fetch_video_info_with_fallback(VID))
            self.assertIsNone(info)
            self.assertIn(text, err.lower())
            self.assertEqual(st.calls["n"], 1)
            self.assertEqual([(r[1], r[3]) for r in self.rows("WHERE channel != '*'")], [("c0", outcome)])
            self.assertEqual(self.all_failed_rows(), [])
            self.assertEqual(self.sent_admin, [])

    def test_stats_block_does_not_count_a_video_error_against_the_channel(self):
        with fake_ytdlp([TWEET_NOVIDEO]):
            asyncio.run(bot._do_download(MagicMock(), 1, self.msg, VID, "video"))
        text = bot._channel_stats_text()
        self.assertIn("-", text.split("\n")[3])                 # no success percentage from video-level rows only
        self.assertIn("Requests failed on all channels: 0", text)

    def test_signin_and_timeout_still_go_to_the_next_channel(self):
        bot._fetch_video_info_with_fallback = self._real_fetch
        for label, answers in (("signin", [SIGNIN, OK]), ("timeout", [asyncio.TimeoutError(), OK])):
            with fake_ytdlp(answers) as st:
                asyncio.run(bot._fetch_video_info_with_fallback(VID))
            self.assertEqual(st.calls["n"], 2, label)
        async def fake_info(video_id, *a, **k):
            return {"duration": 60, "extractor": "youtube", "title": "T", "id": VID}, None, 0
        bot._fetch_video_info_with_fallback = fake_info
        for label, answers in (("signin", [SIGNIN]), ("timeout", [asyncio.TimeoutError()])):
            for fn, args in ((bot._do_download, ("video",)), (bot._do_download, ("audio",)), (bot._do_ytms, ()), (bot._do_yts, ())):
                if label == "timeout" and fn is bot._do_yts:
                    continue  # /yts ends on a timeout by design (its own terminal prefixes), not changed here
                with fake_ytdlp(answers) as st:
                    asyncio.run(fn(MagicMock(), 1, self.msg, VID, *args))
                self.assertGreaterEqual(st.calls["n"], 2, f"{label} {fn.__name__}")

    def test_ambiguous_texts_stay_channel_errors(self):
        for text in ("Sign in to confirm you're not a bot", "Video unavailable. Sign in to confirm you’re not a bot",
                     "Video unavailable. This content isn't available, try again later.",
                     "Video unavailable. The uploader has not made this video available in your country",
                     "Download stalled (no data for 60 s)", "Timeout (30s)", "HTTP Error 403: Forbidden"):
            self.assertFalse(bot._is_video_error(text), text)
        # what the loops see is the user-facing text, not the raw yt-dlp line
        self.assertEqual(bot._error_class(bot._public_error(RATELIMIT.decode())), "ratelimit")
        self.assertFalse(bot._is_video_error(bot._public_error(RATELIMIT.decode())))
        self.assertFalse(bot._is_video_error(bot._public_error(SIGNIN.decode())))
        self.assertTrue(bot._is_video_error(bot._public_error(YT_UNAVAILABLE.decode())))
        self.assertTrue(bot._is_video_error(bot._public_error(TWEET_NOVIDEO.decode())))
        for text in ("ERROR: [twitter] 1: No video could be found in this tweet", "Private video.",
                     "ERROR: [youtube] x: Video unavailable. This video is not available", "This video has been removed by the uploader",
                     "This video is for channel members only."):
            self.assertTrue(bot._is_video_error(text), text)


class ConfigNames(unittest.TestCase):
    def test_fallback_configs_carry_the_names_of_the_config_order(self):
        with patch("os.path.exists", return_value=True), patch.object(bot, "RU_PROXY", SECRET_PROXY), \
                patch.object(bot, "BACKUP_PROXY", SECRET_PROXY), \
                patch.dict(os.environ, {"DOWNLOAD_CONFIG_ORDER": "direct+cookies,ru,backup+cookies"}):
            self.assertEqual([c["name"] for c in bot._get_fallback_configs(VID)], ["direct+cookies", "ru", "backup+cookies"])
        with patch("os.path.exists", return_value=True), patch.object(bot, "BACKUP_PROXY", SECRET_PROXY), \
                patch.dict(os.environ, {"DOWNLOAD_CONFIG_ORDER": ""}):
            self.assertEqual([c["name"] for c in bot._get_fallback_configs(VID)],
                             ["default+cookies", "default", "backup", "backup+cookies"])


if __name__ == "__main__":
    unittest.main()
