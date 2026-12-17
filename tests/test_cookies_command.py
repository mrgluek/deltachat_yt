"""/cookies: the admin attaches a Netscape cookies.txt in a private chat and the bot merges it into
data/cookies.txt by (domain, path, name). Messages are real deltachat2 types; the admin check and the
network status check are patched. Cookie values here are fake."""
import os
import shutil
import stat
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import bot
from deltachat2 import types

H = "# Netscape HTTP Cookie File\n"


def line(domain, name, value, path="/", secure="TRUE", exp=1900000000, http_only=False):
    flag = "TRUE" if domain.startswith(".") else "FALSE"
    return f"{'#HttpOnly_' if http_only else ''}{domain}\t{flag}\t{path}\t{secure}\t{exp}\t{name}\t{value}\n"


# What is on the server: YouTube/Google session, plus other services that must survive.
OLD = H + "".join([
    line(".youtube.com", "SID", "old-sid"),
    line(".youtube.com", "LOGIN_INFO", "old-login", http_only=True),
    line(".youtube.com", "STALE_ONLY_OLD", "gone"),
    line("www.youtube.com", "PREF", "old-pref"),
    line(".google.com", "SAPISID", "old-sapisid"),
    line(".google.com", "NID", "old-nid"),
    line("accounts.google.com", "OLD_ACC", "x"),
    line(".yandex.ru", "Session_id", "yandex-session"),
    line(".yandex.ru", "yandexuid", "yandex-uid"),
    line(".instagram.com", "sessionid", "ig-session"),
    line("music.example.org", "token", "tok", path="/api"),
])

# A fresh browser export: YouTube and Google only.
UPLOAD = H + "# comment from the extension\n\n" + "".join([
    line(".youtube.com", "SID", "new-sid"),
    line(".youtube.com", "LOGIN_INFO", "new-login", http_only=True),
    line(".youtube.com", "VISITOR_INFO1_LIVE", "new-visitor"),
    line(".google.com", "SAPISID", "new-sapisid"),
    line(".google.com", "SIDCC", "new-sidcc"),
    line("music.youtube.com", "YSC", "new-ysc"),
])


def cookies(text):
    """{(domain, path, name): value} of a cookie file's text."""
    out = {}
    for l in text.splitlines():
        s = l[len("#HttpOnly_"):] if l.startswith("#HttpOnly_") else l
        if not s.strip() or s.startswith("#"):
            continue
        p = s.split("\t")
        out[(p[0], p[2], p[5])] = p[6]
    return out


class MergeText(unittest.TestCase):
    def merge(self, old=OLD, up=UPLOAD):
        text, stats = bot.merge_cookie_texts(old, up)
        return cookies(text), stats, text

    def test_upload_replaces_or_adds_by_identity(self):
        c, stats, _ = self.merge()
        self.assertEqual(c[(".youtube.com", "/", "SID")], "new-sid")
        self.assertEqual(c[(".youtube.com", "/", "LOGIN_INFO")], "new-login")
        self.assertEqual(c[(".youtube.com", "/", "VISITOR_INFO1_LIVE")], "new-visitor")
        self.assertEqual(c[(".google.com", "/", "SIDCC")], "new-sidcc")
        self.assertEqual(c[("music.youtube.com", "/", "YSC")], "new-ysc")

    def test_stale_cookies_of_an_uploaded_google_domain_are_removed(self):
        c, stats, _ = self.merge()
        self.assertNotIn((".youtube.com", "/", "STALE_ONLY_OLD"), c)
        self.assertNotIn((".google.com", "/", "NID"), c)

    def test_google_domains_missing_from_the_upload_stay(self):
        c, stats, _ = self.merge()
        self.assertEqual(c[("www.youtube.com", "/", "PREF")], "old-pref")
        self.assertEqual(c[("accounts.google.com", "/", "OLD_ACC")], "x")

    def test_other_services_are_untouched(self):
        c, stats, _ = self.merge()
        self.assertEqual(c[(".yandex.ru", "/", "Session_id")], "yandex-session")
        self.assertEqual(c[(".yandex.ru", "/", "yandexuid")], "yandex-uid")
        self.assertEqual(c[(".instagram.com", "/", "sessionid")], "ig-session")
        self.assertEqual(c[("music.example.org", "/api", "token")], "tok")

    def test_non_google_domain_in_the_upload_is_not_purged(self):
        up = H + line(".yandex.ru", "Session_id", "new-yandex")
        c, stats, _ = self.merge(up=up)
        self.assertEqual(c[(".yandex.ru", "/", "Session_id")], "new-yandex")
        self.assertEqual(c[(".yandex.ru", "/", "yandexuid")], "yandex-uid")  # not in the upload, not google: kept
        self.assertEqual(c[(".youtube.com", "/", "SID")], "old-sid")
        self.assertEqual(stats["yandex.ru"], {"added": 0, "updated": 1, "removed": 0, "kept": 1})

    def test_dotted_and_plain_spelling_are_one_domain_for_the_purge(self):
        up = H + line("youtube.com", "SID", "new-sid")
        c, stats, _ = self.merge(up=up)
        self.assertNotIn((".youtube.com", "/", "LOGIN_INFO"), c)
        self.assertEqual(c[("youtube.com", "/", "SID")], "new-sid")

    def test_counts_per_domain(self):
        _, stats, _ = self.merge()
        self.assertEqual(stats["youtube.com"], {"added": 1, "updated": 2, "removed": 1, "kept": 0})
        self.assertEqual(stats["google.com"], {"added": 1, "updated": 1, "removed": 1, "kept": 0})
        self.assertEqual(stats["music.youtube.com"], {"added": 1, "updated": 0, "removed": 0, "kept": 0})
        self.assertEqual(stats["www.youtube.com"]["kept"], 1)
        self.assertEqual(stats["yandex.ru"]["kept"], 2)

    def test_httponly_prefix_and_header(self):
        _, _, text = self.merge()
        self.assertTrue(text.startswith(H))
        self.assertEqual(text.count("Netscape HTTP Cookie File"), 1)
        self.assertIn("#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1900000000\tLOGIN_INFO\tnew-login\n", text)

    def test_merge_into_nothing(self):
        c, stats, _ = self.merge(old="")
        self.assertEqual(len(c), 6)
        self.assertEqual(sum(s["added"] for s in stats.values()), 6)

    def test_space_separated_upload_is_fixed_like_the_sanitizer(self):
        up = H + ".youtube.com  FALSE  /  TRUE  1900000000  SID  v1\n"
        c, _, text = self.merge(up=up)
        self.assertEqual(c[(".youtube.com", "/", "SID")], "v1")
        self.assertIn(".youtube.com\tTRUE\t/", text)  # domain_specified flag corrected

    def test_no_valid_lines_is_refused(self):
        for up in (H, H + "junk line\nnot\ta\tcookie\n", H + ".a.com\tTRUE\t/\tTRUE\tNOTANUMBER\tn\tv\n"):
            with self.assertRaises(bot.CookieUploadError):
                bot.merge_cookie_texts(OLD, up)


class ApplyFile(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="cookies_cmd_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "cookies.txt")
        with open(self.path, "w") as f:
            f.write(OLD)
        os.chmod(self.path, 0o600)

    def apply(self, raw=UPLOAD.encode()):
        return bot.apply_cookie_upload(raw, self.path)

    def baks(self):
        return sorted(n for n in os.listdir(self.dir) if ".bak-" in n)

    def test_file_is_merged_with_mode_600_and_a_backup_of_the_old_one(self):
        self.apply()
        with open(self.path) as f:
            self.assertEqual(cookies(f.read())[(".youtube.com", "/", "SID")], "new-sid")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(os.stat(self.path).st_uid, os.getuid())
        baks = self.baks()
        self.assertEqual(len(baks), 1)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.dir, baks[0])).st_mode), 0o600)
        with open(os.path.join(self.dir, baks[0])) as f:
            self.assertEqual(f.read(), OLD)
        self.assertEqual([n for n in os.listdir(self.dir) if n.startswith(".cookies-")], [])  # no temp file left

    def test_only_the_last_three_backups_stay(self):
        for i in range(5):
            with open(os.path.join(self.dir, f"cookies.txt.bak-2026010{i}-000000"), "w") as f:
                f.write("x")
        self.apply()
        baks = self.baks()
        self.assertEqual(len(baks), 3)
        self.assertNotIn("cookies.txt.bak-20260100-000000", baks)
        self.assertNotIn("cookies.txt.bak-20260101-000000", baks)
        self.assertNotIn("cookies.txt.bak-20260102-000000", baks)

    def test_two_uploads_in_one_second_keep_both_backups(self):
        self.apply()
        self.apply()
        self.assertEqual(len(self.baks()), 2)

    def test_refused_uploads_leave_the_file_and_make_no_backup(self):
        cases = {
            "no header": b"example.com\tFALSE\t/\tTRUE\t1900000000\tn\tv\n",
            "binary": H.encode() + b"\0\1\2",
            "too big": H.encode() + b"#" + b"x" * bot.COOKIES_UPLOAD_MAX_BYTES,
            "no cookies": H.encode() + b"# nothing\n",
            "empty": b"",
        }
        for name, raw in cases.items():
            with self.subTest(name), self.assertRaises(bot.CookieUploadError):
                self.apply(raw)
        with open(self.path) as f:
            self.assertEqual(f.read(), OLD)
        self.assertEqual(self.baks(), [])

    def test_no_stored_file_creates_one_with_mode_600(self):
        os.unlink(self.path)
        self.apply()
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(self.baks(), [])

    def test_result_loads_with_the_stdlib_jar_and_sanitizer_leaves_it_alone(self):
        self.apply()
        with open(self.path) as f:
            before = f.read()
        jar = bot._load_cookiejar(self.path)
        self.assertEqual(len(list(jar)), len(cookies(before)))
        with open(self.path) as f:
            self.assertEqual(f.read(), before)

    def test_the_cookie_lock_is_taken(self):
        with bot._cookie_lock:
            t = bot.threading.Thread(target=self.apply, daemon=True)
            t.start()
            t.join(0.3)
            self.assertTrue(t.is_alive())
            with open(self.path) as f:
                self.assertEqual(f.read(), OLD)
        t.join(5)
        self.assertFalse(t.is_alive())


SINGLE = types.AttrDict({"chatType": "Single", "id": 10})
GROUP = types.AttrDict({"chatType": "Group", "id": 10})
_ids = iter(range(70000, 80000))


def make_event(file=None, text="/cookies", **kw):
    data = {"id": next(_ids), "chatId": 10, "fromId": 100, "text": text, "isBot": False,
            "viewtype": "File" if file else "Text"}
    if file:
        data.update(file=file, fileName="cookies.txt", fileBytes=os.path.getsize(file))
    data.update(kw)
    return types.NewMsgEvent(command="/cookies", payload="", msg=types.Message(data))


class Handler(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="cookies_cmd_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.stored = os.path.join(self.dir, "cookies.txt")
        with open(self.stored, "w") as f:
            f.write(OLD)
        self.upload = os.path.join(self.dir, "upload.txt")
        with open(self.upload, "w") as f:
            f.write(UPLOAD)
        for p in (patch.object(bot, "dc_accid", 1), patch.object(bot, "COOKIES_PATH", self.stored),
                  patch("bot._spawn", lambda fn, *a: fn(*a))):
            p.start()
            self.addCleanup(p.stop)
        self.bot = MagicMock()

    def run_cmd(self, event, admin=True, chat=SINGLE, status=(True, "Logged in as @me")):
        self.bot.rpc.get_basic_chat_info.return_value = chat
        with patch("bot._is_dc_admin", return_value=admin), patch("bot._send") as send, \
                patch("bot._check_youtube_status", return_value=status) as chk:
            bot.cookies_command(self.bot, 1, event)
        return send, chk

    def stored_text(self):
        with open(self.stored) as f:
            return f.read()

    def test_admin_upload_is_merged_the_message_deleted_and_the_summary_has_no_values(self):
        event = make_event(self.upload)
        send, chk = self.run_cmd(event)
        self.assertIn("new-sid", self.stored_text())
        self.assertIn("yandex-session", self.stored_text())
        self.bot.rpc.delete_messages.assert_called_once_with(1, [event.msg.id])
        chk.assert_called_once()
        reply = send.call_args[0][3]
        self.assertIn("youtube.com: 1 added, 2 updated, 1 removed, 0 kept", reply)
        self.assertIn("yandex.ru", reply)
        self.assertIn("logged in", reply)
        self.assertIn("🟢", reply)
        for secret in ("new-sid", "old-sid", "yandex-session", "new-login", "ig-session"):
            self.assertNotIn(secret, reply)

    def test_not_logged_in_is_reported(self):
        send, _ = self.run_cmd(make_event(self.upload), status=(False, "Session EXPIRED"))
        self.assertIn("not logged in", send.call_args[0][3])
        self.assertIn("🔴", send.call_args[0][3])

    def test_failed_delete_tells_the_admin(self):
        self.bot.rpc.delete_messages.side_effect = RuntimeError("no")
        send, _ = self.run_cmd(make_event(self.upload))
        self.assertIn("Delete your cookies.txt message", send.call_args[0][3])
        self.assertIn("new-sid", self.stored_text())

    def test_non_admin_is_refused_and_nothing_changes(self):
        send, _ = self.run_cmd(make_event(self.upload), admin=False)
        self.assertIn("Only the bot administrator", send.call_args[0][3])
        self.assertEqual(self.stored_text(), OLD)
        self.bot.rpc.delete_messages.assert_not_called()

    def test_group_chat_is_refused(self):
        send, _ = self.run_cmd(make_event(self.upload), chat=GROUP)
        self.assertIn("private chat", send.call_args[0][3])
        self.assertEqual(self.stored_text(), OLD)

    def test_forwarded_is_refused(self):
        send, _ = self.run_cmd(make_event(self.upload, isForwarded=True))
        self.assertIn("forwarded", send.call_args[0][3])
        self.assertEqual(self.stored_text(), OLD)

    def test_command_without_a_file_shows_usage(self):
        send, _ = self.run_cmd(make_event())
        self.assertIn("Usage:", send.call_args[0][3])
        self.assertEqual(self.stored_text(), OLD)

    def test_bad_file_is_refused_with_a_reason_and_no_delete(self):
        with open(self.upload, "w") as f:
            f.write("a.com\tFALSE\t/\tTRUE\t1900000000\tn\tsecretvalue\n")
        send, chk = self.run_cmd(make_event(self.upload))
        reply = send.call_args[0][3]
        self.assertIn("Netscape header", reply)
        self.assertNotIn("secretvalue", reply)
        self.assertEqual(self.stored_text(), OLD)
        chk.assert_not_called()

    def test_oversized_file_is_refused_without_reading_it(self):
        with open(self.upload, "wb") as f:
            f.write(b"#" * (bot.COOKIES_UPLOAD_MAX_BYTES + 1))
        send, _ = self.run_cmd(make_event(self.upload))
        self.assertIn("larger than", send.call_args[0][3])
        self.assertEqual(self.stored_text(), OLD)

    def test_the_command_is_listed_in_the_admin_help(self):
        with open(bot.__file__) as f:
            src = f.read()
        self.assertIn('"/cookies — ', src)


if __name__ == "__main__":
    unittest.main()
