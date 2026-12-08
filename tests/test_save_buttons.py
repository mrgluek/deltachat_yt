"""The save buttons (/yts, /ytms) are a second line, only for the admin in a private 1:1 chat.
Messages and chat info are real deltachat2 types; only the admin check is patched."""
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import database
import bot
from deltachat2 import types

VID = "dQw4w9WgXcQ"
SINGLE = types.AttrDict({"chatType": "Single", "id": 10})
GROUP = types.AttrDict({"chatType": "Group", "id": 10})


def msg():
    return types.Message({"id": 1, "chatId": 10, "fromId": 100, "text": "x", "viewtype": "Text"})


class SaveButtons(unittest.TestCase):
    def setUp(self):
        self.db = tempfile.mktemp(prefix="sb_db_", suffix=".db")
        p = patch.object(database, "DB_PATH", self.db)
        p.start()
        self.addCleanup(p.stop)
        database.init_db()
        self.addCleanup(lambda: [os.path.exists(self.db + x) and os.remove(self.db + x) for x in ("", "-wal", "-shm")])

    def render(self, info, *, admin=True, chat=SINGLE, video_id=VID):
        rpc_bot = MagicMock()
        rpc_bot.rpc.get_basic_chat_info.return_value = chat
        with patch("bot._is_dc_admin", return_value=admin), patch("bot._send") as send:
            bot._display_link_info(rpc_bot, 1, msg(), video_id, dict(info), None)
        return send.call_args[0][3]

    info = {"title": "Song", "duration": 212}

    def test_admin_in_private_chat_gets_a_second_line(self):
        lines = self.render(self.info).split("\n")
        self.assertIn(f"/yt_{VID}", lines[-2])
        self.assertIn(f"/ytm_{VID}", lines[-2])
        self.assertNotIn("💾", lines[-2])
        self.assertEqual(lines[-1], f"📼 💾 Save to Jellyfin /yts_{VID}   💿💾 Save to Navidrome /ytms_{VID}")

    def test_group_chat_has_no_save_buttons(self):
        text = self.render(self.info, chat=GROUP)
        self.assertNotIn("💾", text)
        self.assertNotIn("/yts_", text)
        self.assertNotIn("/ytms_", text)
        self.assertIn(f"/yt_{VID}", text)

    def test_non_admin_has_no_save_buttons(self):
        text = self.render(self.info, admin=False)
        self.assertNotIn("💾", text)
        self.assertIn(f"/ytm_{VID}", text)

    def test_long_video_offers_only_navidrome(self):
        text = self.render({"title": "Long", "duration": 5000})
        self.assertNotIn("/yts_", text)
        self.assertIn("💿💾 Save to Navidrome /ytms_", text.split("\n")[-1])

    def test_chapters_listing(self):
        info = {"title": "Mix", "duration": 900, "chapters": [
            {"start_time": 0.0, "end_time": 300.0, "title": "A"}, {"start_time": 300.0, "end_time": 900.0, "title": "B"}]}
        text = self.render(info)
        last = text.split("\n")[-1]
        self.assertEqual(last, f"📼 💾 Save to Jellyfin /yts_{VID}   💿💾 Save to Navidrome /ytms_{VID}_0_300")
        self.assertNotIn("💾", self.render(info, chat=GROUP))

    def test_audio_only_link(self):
        text = self.render(self.info, video_id="https://soundcloud.com/artist/track")
        self.assertEqual(text.split("\n")[-1].count("💾"), 1)
        self.assertNotIn("Jellyfin", text)
        self.assertNotIn("💾", self.render(self.info, video_id="https://soundcloud.com/artist/track", chat=GROUP))

    def test_group_chat_with_two_members_is_not_private_even_if_info_fails(self):
        rpc_bot = MagicMock()
        rpc_bot.rpc.get_basic_chat_info.side_effect = RuntimeError("no")
        rpc_bot.rpc.get_full_chat_by_id.side_effect = RuntimeError("no")
        rpc_bot.rpc.get_chat_contacts.return_value = [100, 101]
        with patch("bot._is_dc_admin", return_value=True), patch("bot._send") as send:
            bot._display_link_info(rpc_bot, 1, msg(), VID, dict(self.info), None)
        self.assertNotIn("💾", send.call_args[0][3])

    def test_download_caption_next_track_save_line_follows_the_same_rule(self):
        import asyncio
        info = {"title": "Mix", "duration": 900, "chapters": [
            {"start_time": 0.0, "end_time": 300.0, "title": "A"}, {"start_time": 300.0, "end_time": 900.0, "title": "B"}]}
        tmp = tempfile.mkdtemp(prefix="sb_")
        self.addCleanup(__import__("shutil").rmtree, tmp, True)
        fake = os.path.join(tmp, "a.opus")
        open(fake, "wb").write(b"x")
        for chat, expect in ((SINGLE, True), (GROUP, False)):
            rpc_bot = MagicMock()
            rpc_bot.rpc.get_basic_chat_info.return_value = chat
            with patch("bot._is_dc_admin", return_value=True), patch("bot._send") as send, patch("bot._react"):
                asyncio.run(bot._send_from_cache(rpc_bot, 1, msg(), f"https://youtu.be/{VID}?start=0&end=300",
                                                 "audio", fake, info=dict(info)))
            caption = send.call_args[0][3]
            self.assertEqual("💿💾 Save to Navidrome /ytms_" in caption, expect, caption)


if __name__ == "__main__":
    unittest.main()
