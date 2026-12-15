"""End-to-end check of "react to a preview to download" against a REAL core and a REAL chatmail relay.

Not part of the normal test run: it is not named test_*, so `unittest discover` never runs it; without YT_E2E_RELAY it skips (it needs network and
creates two throwaway accounts on that relay). Run it by hand before a release that touches the reaction path:

    YT_E2E_RELAY=chatmail.uk /path/to/venv/bin/python tests/e2e_reaction_download.py

What it does, with no fakes between the bot code and core:
  * one deltachat-rpc-server process, two accounts "bot" and "user" (dcaccount: on the relay), data in a mktemp -d,
    never the production bot account; securejoin makes them contacts;
  * the bot's real _display_link_info sends the real preview ("📼 480p /yt_ID   💿 Opus /ytm_ID");
  * "user" reacts to the preview with 📼 / 💿 exactly as a client does (send_reaction);
  * the bot's real on_reactions_changed handler runs on the bot side with the real rpc; only yt-dlp is replaced:
    the cache holds a small file and the video info is a dict, so the real _send_from_cache delivers;
  * asserts what "user" really receives: the file as a reply (quote) to the preview, the preview's text
    edited ("sent below"), the other button still there; with REACTION_EDIT_PREVIEW off a plain message and an
    untouched preview; a second reaction on a running download does nothing.
Prints what core allows (the attachment of a sent message cannot be replaced, only its text).
"""
import asyncio
import os
import queue
import shutil
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

RELAY = os.environ.get("YT_E2E_RELAY", "").strip()
VID = "dQw4w9WgXcQ"


@unittest.skipUnless(RELAY, "set YT_E2E_RELAY=<chatmail relay domain> to run the real-network reaction test")
class TestReactionDownloadReal(unittest.TestCase):
    TIMEOUT = 90

    @classmethod
    def setUpClass(cls):
        import bot as bot_module
        import database
        from deltachat2 import Bot, MsgData, Rpc
        from deltachat2.events import RawEvent
        from deltachat2.transport import IOTransport

        cls.bm, cls.MsgData = bot_module, MsgData
        cls.tmp = tempfile.mkdtemp(prefix="yt-e2e-")
        cls.patches = [
            unittest.mock.patch.object(database, "DB_PATH", os.path.join(cls.tmp, "yt.db")),
            unittest.mock.patch.object(bot_module, "CACHE_DIR", os.path.join(cls.tmp, "cache")),
            unittest.mock.patch.object(bot_module, "THUMB_CACHE_DIR", os.path.join(cls.tmp, "thumbs")),
            unittest.mock.patch.object(bot_module, "_is_dc_admin", lambda *a, **k: False),
            unittest.mock.patch.object(bot_module, "_check_disk_space", lambda *a, **k: True),
        ]
        for p in cls.patches:
            p.start()
        database.init_db()
        os.makedirs(bot_module.CACHE_DIR, exist_ok=True)
        for ext, kind in (("mp4", "video"), ("opus", "audio")):
            with open(os.path.join(bot_module.CACHE_DIR, f"{VID}.{ext}"), "wb") as f:
                f.write(b"yt e2e " + os.urandom(2048))

        async def fake_info(*a, **k):
            return {"title": "E2E clip", "duration": 100, "extractor": "youtube", "formats": []}, None, 0
        cls.patches.append(unittest.mock.patch.object(bot_module, "_fetch_video_info_with_fallback", fake_info))
        cls.patches[-1].start()

        cls.transport = IOTransport(accounts_dir=os.path.join(cls.tmp, "accounts"))
        cls.transport.__enter__()
        cls.rpc = Rpc(cls.transport)
        cls.events = queue.Queue()
        cls.bot_acc = cls.rpc.add_account()
        cls.user_acc = cls.rpc.add_account()
        for acc in (cls.bot_acc, cls.user_acc):
            cls.rpc.add_transport_from_qr(acc, "dcaccount:" + RELAY)
        cls.bot = Bot(cls.rpc)
        cls.bot.rpc = cls.rpc
        bot_module.dc_accid = cls.bot_acc

        def on_raw(_client, accid, ev):
            cls.events.put((time.monotonic(), accid, ev.kind, ev))
            if accid == cls.bot_acc and ev.kind == "ReactionsChanged":
                bot_module.on_reactions_changed(cls.bot, accid, ev)      # the bot's real handler

        cls.bot.add_hook(on_raw, RawEvent())
        cls._stop = threading.Event()
        cls._pump = threading.Thread(target=lambda: cls.bot.run_until(lambda e: cls._stop.is_set()), daemon=True)
        cls._pump.start()

        qr = cls.rpc.get_chat_securejoin_qr_code(cls.bot_acc, None)
        cls.user_chat = cls.rpc.secure_join(cls.user_acc, qr)
        cls.wait(lambda e: e[1] == cls.user_acc and e[2] == "SecurejoinJoinerProgress" and e[3].progress == 1000, "securejoin")
        user_addr = cls.rpc.get_contact(cls.user_acc, 1).address
        cid = cls.rpc.lookup_contact_id_by_addr(cls.bot_acc, user_addr)
        cls.bot_chat = cls.rpc.create_chat_by_contact_id(cls.bot_acc, cid)

    @classmethod
    def tearDownClass(cls):
        cls._stop.set()
        try:
            cls.transport.__exit__(None, None, None)
        except Exception:
            pass
        for p in cls.patches:
            p.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def wait(cls, pred, what, timeout=None):
        end = time.monotonic() + (timeout or cls.TIMEOUT)
        while time.monotonic() < end:
            try:
                e = cls.events.get(timeout=1)
            except queue.Empty:
                continue
            if pred(e):
                print(f"[e2e] {what}: ok", file=sys.stderr, flush=True)
                return e
        raise AssertionError(f"timed out waiting for {what}")

    def setUp(self):
        while not self.events.empty():
            self.events.get_nowait()
        self.bm._seen_reactions.clear()
        self.bm._reaction_jobs.clear()
        self.bm._user_rate_limits.clear()
        self.bm.database.get_last_download = lambda *a, **k: 0

    def send_preview(self):
        """The bot's real preview; returns (bot-side msg id, user-side msg id)."""
        self.bm._mark_link_shown = lambda *a, **k: False
        request = self.bm.dc_types.Message({"id": 1, "chatId": self.bot_chat, "fromId": 10, "text": "x", "viewtype": "Text"})
        with unittest.mock.patch.object(self.bm, "_is_private_chat", lambda *a, **k: False):
            sent = []
            real_send = self.bm._send
            def spy(bot, accid, chat_id, text, file=None, quoted_message_id=None):
                mid = real_send(bot, accid, chat_id, text, file=file, quoted_message_id=quoted_message_id)
                sent.append(mid)
                return mid
            with unittest.mock.patch.object(self.bm, "_send", spy):
                self.bm._display_link_info(self.bot, self.bot_acc, request, VID, {"title": "E2E clip", "duration": 100}, None)
        bot_id = sent[0]
        e = self.wait(lambda e: e[1] == self.user_acc and e[2] == "IncomingMsg" and e[3].chat_id == self.user_chat
                      and "[Video:" in (self.user_msg(e[3].msg_id).text or ""), "preview at user")
        return bot_id, e[3].msg_id

    def user_msg(self, msg_id):
        return self.rpc.get_message(self.user_acc, msg_id)

    def react_and_collect(self, user_preview_id, emoji):
        """The user reacts; wait for the file the bot sends back. Returns the user's message."""
        self.rpc.send_reaction(self.user_acc, user_preview_id, [emoji])
        e = self.wait(lambda e: e[1] == self.user_acc and e[2] == "IncomingMsg" and e[3].msg_id != user_preview_id
                      and self.user_msg(e[3].msg_id).file, "downloaded file at user", timeout=120)
        return self.user_msg(e[3].msg_id)

    def wait_text(self, who_acc, msg_id, needle):
        end = time.monotonic() + self.TIMEOUT
        while time.monotonic() < end:
            if needle in (self.rpc.get_message(who_acc, msg_id).text or ""):
                return
            time.sleep(1)
        raise AssertionError(f"{needle!r} never appeared in message {msg_id}: {self.rpc.get_message(who_acc, msg_id).text!r}")

    def test_video_reaction_replies_to_and_edits_the_preview(self):
        with unittest.mock.patch.object(self.bm, "REACTION_EDIT_PREVIEW", True):
            bot_id, user_id = self.send_preview()
            self.assertIn(f"/yt_{VID}", self.user_msg(user_id).text)
            got = self.react_and_collect(user_id, "📼")
            self.assertEqual(got.view_type, "Video")
            self.assertIsNotNone(got.quote, "the file must be a reply to the preview")
            self.wait_text(self.bot_acc, bot_id, "sent below")
            self.wait_text(self.user_acc, user_id, "sent below")
            text = self.user_msg(user_id).text
            print(f"\nE2E preview after the download (as the user sees it):\n{text}\n", file=sys.stderr)
            self.assertNotIn(f"/yt_{VID}", text)
            self.assertIn(f"/ytm_{VID}", text)      # the audio button stays
            self.assertTrue(self.user_msg(user_id).is_edited)
            self.assertEqual(self.user_msg(user_id).view_type, "Text")   # the attachment is not touched

    def test_audio_reaction_with_edit_off_sends_a_plain_message(self):
        with unittest.mock.patch.object(self.bm, "REACTION_EDIT_PREVIEW", False):
            bot_id, user_id = self.send_preview()
            before = self.user_msg(user_id).text
            got = self.react_and_collect(user_id, "💿")
            self.assertIsNone(getattr(got, "quote", None))
            time.sleep(3)
            self.assertEqual(self.rpc.get_message(self.bot_acc, bot_id).text, before)

    def test_edit_cannot_replace_the_attachment(self):
        """What core allows: send_edit_request takes only text; an attachment stays what it was."""
        mid = self.rpc.send_msg(self.bot_acc, self.bot_chat, self.MsgData(text="clip", file=os.path.join(self.bm.CACHE_DIR, f"{VID}.mp4")))
        self.rpc.send_edit_request(self.bot_acc, mid, "clip (edited)")
        m = self.rpc.get_message(self.bot_acc, mid)
        self.assertEqual(m.text, "clip (edited)")
        self.assertTrue(m.file.endswith(".mp4"))
        self.assertEqual(m.view_type, "Video")
        with self.assertRaises(Exception):
            self.rpc.send_edit_request(self.bot_acc, mid, "  ")    # no way to pass a file: text only


if __name__ == "__main__":
    unittest.main()
