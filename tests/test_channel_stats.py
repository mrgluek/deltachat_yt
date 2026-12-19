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
        cfgs = [{"use_cookies": True, "proxy": None, "name": "ru+cookies", "desc": "x"},
                {"use_cookies": False, "proxy": "", "name": "direct", "desc": "y"}]

        async def fake_fetch(video_id, use_cookies=True, custom_proxy=None, player_client=None, slot_wait=None):
            return None, "YouTube asks to sign in (bot or age check). Try again later."
        with patch.object(bot, "_get_fallback_configs", return_value=cfgs), \
                patch.object(bot, "_fetch_video_info", fake_fetch):
            asyncio.run(bot._fetch_video_info_with_fallback(VID))
        self.assertEqual([(r[1], r[2], r[3], r[5]) for r in self.rows()], [("*", "info", "all_failed", VID)])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("All download routes failed: 1 request", self.sent[0])

    def test_success_on_a_later_channel_is_not_all_failed(self):
        cfgs = [{"use_cookies": True, "proxy": None, "name": "a", "desc": "x"},
                {"use_cookies": False, "proxy": "", "name": "b", "desc": "y"}]
        answers = iter([(None, "boom"), ({"id": VID}, None)])

        async def fake_fetch(*a, **k):
            return next(answers)
        with patch.object(bot, "_get_fallback_configs", return_value=cfgs), patch.object(bot, "_fetch_video_info", fake_fetch):
            info, err, idx = asyncio.run(bot._fetch_video_info_with_fallback(VID))
        self.assertEqual((info, idx), ({"id": VID}, 1))
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.sent, [])

    def test_video_level_and_busy_failures_do_not_count(self):
        for err in ("This video is not available.", "Private video.", "📦 Video exceeds 50 MB size limit",
                    "The bot is busy right now, please try again in a minute."):
            bot._note_all_failed("video", VID, err)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.sent, [])

    def test_budget_stop_is_not_all_failed(self):
        cfgs = [{"use_cookies": True, "proxy": None, "name": "a", "desc": "x"},
                {"use_cookies": False, "proxy": "", "name": "b", "desc": "y"}]

        async def fake_fetch(*a, **k):
            return None, "boom"
        with patch.object(bot, "_get_fallback_configs", return_value=cfgs), patch.object(bot, "_fetch_video_info", fake_fetch):
            asyncio.run(bot._fetch_video_info_with_fallback(VID, budget=-1))
        self.assertEqual(self.rows(), [])

    def test_switch_off(self):
        with patch.object(bot, "ALERT_ADMIN_ON_ALL_FAILED", False):
            bot._note_all_failed("video", VID, "boom")
        self.assertEqual(len(self.rows()), 1)  # still counted for /stats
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
        with patch.object(bot, "_notify_admin", return_value=True):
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
