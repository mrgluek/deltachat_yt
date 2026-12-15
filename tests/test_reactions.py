"""Reactions on a link preview start the download listed on it (📼 video, 💿 audio).
Messages, contacts and reactions are real deltachat2 types; only the download itself is stubbed."""
import unittest
from unittest.mock import MagicMock, patch

import bot
from deltachat2 import types

VID = "dQw4w9WgXcQ"
PREVIEW = (f'📺 [Video: "Song" (03:32)](https://youtu.be/{VID})\n\n'
           f"📼 480p (~10.6 MB) /yt_{VID}   💿 Opus (~2.5 MB) /ytm_{VID}")
PREVIEW_SAVE = PREVIEW + f"\n📼 💾 Save to Jellyfin /yts_{VID}   💿💾 Save to Navidrome /ytms_{VID}"
SENT_CAPTION = f"📺 Song (03:32, 9 MB, MP4)\n\n🔗 https://youtu.be/{VID}\n\n▶️ Next chunk (10:00-20:00): /yt_{VID}_600_1200"


def message(text=PREVIEW, from_id=1, msg_id=77):
    return types.Message({"id": msg_id, "chatId": 12, "fromId": from_id, "text": text, "viewtype": "Text"})


def fake_bot(text=PREVIEW, from_id=1, contact_is_bot=False):
    b = MagicMock()
    b.rpc.get_message.return_value = message(text, from_id)
    b.rpc.get_contact.return_value = types.AttrDict({"id": 11, "address": "u@x", "isBot": contact_is_bot})
    return b


class Commands(unittest.TestCase):
    def test_both_buttons_are_found(self):
        self.assertEqual(bot._preview_commands(PREVIEW), {"video": f"/yt_{VID}", "audio": f"/ytm_{VID}"})

    def test_save_buttons_are_not_download_buttons(self):
        self.assertEqual(bot._preview_commands(PREVIEW_SAVE), {"video": f"/yt_{VID}", "audio": f"/ytm_{VID}"})
        only_save = f'📺 [Video: "x" (1:00)](u)\n\n📼 Too long (> 30m)\n📼 💾 Save to Jellyfin /yts_{VID}'
        self.assertEqual(bot._preview_commands(only_save), {})

    def test_range_and_audio_only_previews(self):
        t = f'🎵 [Audio: "x" (1:00)](u)\n\n💿 Opus (~1 MB) /ytm_{VID}_10_70'
        self.assertEqual(bot._preview_commands(t), {"audio": f"/ytm_{VID}_10_70"})

    def test_a_sent_file_caption_is_not_a_preview(self):
        self.assertEqual(bot._preview_commands(SENT_CAPTION), {})
        self.assertEqual(bot._preview_commands(""), {})
        self.assertEqual(bot._preview_commands(None), {})


class Kinds(unittest.TestCase):
    def setUp(self):
        bot._seen_reactions.clear()

    def test_mapping_and_variation_selector(self):
        self.assertEqual(bot._new_reaction_kinds(1, 5, ["📼"]), ["video"])
        self.assertEqual(bot._new_reaction_kinds(2, 5, ["💿"]), ["audio"])
        self.assertEqual(bot._new_reaction_kinds(3, 5, ["🎧️"]), ["audio"])
        self.assertEqual(bot._new_reaction_kinds(4, 5, ["👍"]), [])

    def test_only_new_reactions_count(self):
        self.assertEqual(bot._new_reaction_kinds(1, 5, ["📼"]), ["video"])
        self.assertEqual(bot._new_reaction_kinds(1, 5, ["📼", "👍"]), [])          # 👍 is not ours, 📼 is old
        self.assertEqual(bot._new_reaction_kinds(1, 5, ["📼", "💿"]), ["audio"])
        self.assertEqual(bot._new_reaction_kinds(1, 5, []), [])                      # removed
        self.assertEqual(bot._new_reaction_kinds(1, 5, ["📼"]), ["video"])            # added again

    def test_two_emoji_of_one_kind_start_one_download(self):
        self.assertEqual(bot._new_reaction_kinds(1, 5, ["📼", "🎬"]), ["video"])

    def test_the_emoji_sets_come_from_the_environment(self):
        with patch.dict("os.environ", {"REACTION_VIDEO_EMOJI": "🍿, 🎥", "REACTION_AUDIO_EMOJI": ""}):
            self.assertEqual(bot._emoji_set("REACTION_VIDEO_EMOJI", "📼"), frozenset({"🍿", "🎥"}))
            self.assertEqual(bot._emoji_set("REACTION_AUDIO_EMOJI", "💿"), frozenset())
        self.assertEqual(bot._emoji_set("REACTION_NOT_SET_XYZ", "📼,🎬"), frozenset({"📼", "🎬"}))

    def test_edit_switch_values(self):
        for raw, want in (("", True), ("1", True), ("0", False), ("off", False), ("False", False), ("yes", True)):
            with patch.dict("os.environ", {"REACTION_EDIT_PREVIEW": raw}):
                self.assertEqual(bot._env_bool("REACTION_EDIT_PREVIEW", True), want, raw)


class Handler(unittest.TestCase):
    def setUp(self):
        bot._seen_reactions.clear()
        bot._reaction_jobs.clear()
        bot._user_rate_limits.clear()
        self.started = []
        thread = patch("bot.threading.Thread")
        self.thread = thread.start()
        self.addCleanup(thread.stop)
        self.thread.side_effect = lambda target, args, daemon: MagicMock(start=lambda: self.started.append(args))
        for p in (patch("bot._is_dc_admin", return_value=False), patch("bot._react")):
            p.start()
            self.addCleanup(p.stop)

    def react(self, b, kind="video", contact=11):
        bot._handle_download_reaction(b, 1, 12, 77, contact, kind)

    def test_video_reaction_starts_a_video_download_for_the_reactor(self):
        self.react(fake_bot())
        self.assertEqual(len(self.started), 1)
        _bot, accid, req, video_id, dtype, key = self.started[0]
        self.assertEqual((video_id, dtype, key), (VID, "video", (77, "video")))
        self.assertEqual((req.id, req.chat_id, req.from_id), (77, 12, 11))      # the preview is the request

    def test_audio_reaction_starts_an_audio_download(self):
        self.react(fake_bot(), "audio")
        self.assertEqual(self.started[0][3:5], (VID, "audio"))

    def test_time_range_of_the_button_is_kept(self):
        text = f'📺 [Video: "x" (5:00)](u)\n\n📼 (0:10-0:70) /yt_{VID}_10_70   💿 Opus /ytm_{VID}_10_70'
        self.react(fake_bot(text))
        self.assertEqual(self.started[0][3], f"https://youtu.be/{VID}?start=10&end=70")   # as /yt_ID_10_70 gives

    def test_a_second_reaction_on_a_running_download_does_nothing(self):
        b = fake_bot()
        self.react(b)
        self.react(b, contact=12)
        self.assertEqual(len(self.started), 1)
        bot._reaction_jobs.clear()               # the job ended
        self.react(b, contact=12)
        self.assertEqual(len(self.started), 2)

    def test_video_and_audio_of_one_preview_run_side_by_side(self):
        b = fake_bot()
        self.react(b, "video", 11)
        self.react(b, "audio", 12)
        self.assertEqual(len(self.started), 2)

    def test_not_the_bots_own_message_and_not_a_preview(self):
        self.react(fake_bot(from_id=11))
        self.react(fake_bot(SENT_CAPTION))
        self.react(fake_bot("hello"))
        self.assertEqual(self.started, [])

    def test_a_missing_button_starts_nothing(self):
        text = f'📺 [Video: "x" (1:00)](u)\n\n📼 Too long (> 30m)   💿 Opus (~1 MB) /ytm_{VID}'
        self.react(fake_bot(text), "video")
        self.assertEqual(self.started, [])

    def test_rate_limit_applies_and_frees_the_slot(self):
        b = fake_bot()
        with patch("bot._is_rate_limited", return_value=True):
            self.react(b)
        self.assertEqual(self.started, [])
        self.assertEqual(bot._reaction_jobs, set())
        bot._react.assert_called_with(b, 1, 77, "⏱")

    def test_a_blocked_bot_contact_is_ignored(self):
        with patch.dict("os.environ", {"ALLOWED_BOT_EMAILS": ""}):
            self.react(fake_bot(contact_is_bot=True))
        self.assertEqual(self.started, [])
        with patch.dict("os.environ", {"ALLOWED_BOT_EMAILS": "u@x"}):
            self.react(fake_bot(contact_is_bot=True))
        self.assertEqual(len(self.started), 1)


class Event(unittest.TestCase):
    def setUp(self):
        bot._seen_reactions.clear()

    def event(self, contact_id=11):
        return types.AttrDict({"kind": "ReactionsChanged", "chatId": 12, "msgId": 77, "contactId": contact_id})

    def run_event(self, ev, reactions):
        b = fake_bot()
        b.rpc.get_message_reactions.return_value = types.AttrDict(reactions)
        with patch.object(bot, "dc_accid", 1), patch("bot._handle_download_reaction") as h:
            bot.on_reactions_changed(b, 1, ev)
        return h

    def test_reaction_of_a_contact_is_dispatched(self):
        h = self.run_event(self.event(), {"reactionsByContact": {"11": ["📼"]}, "reactions": []})
        h.assert_called_once()
        self.assertEqual(h.call_args[0][2:], (12, 77, 11, "video"))

    def test_the_bots_own_reaction_is_ignored(self):
        h = self.run_event(self.event(contact_id=1), {"reactionsByContact": {"1": ["⏳"]}})
        h.assert_not_called()

    def test_other_reactions_are_ignored(self):
        h = self.run_event(self.event(), {"reactionsByContact": {"11": ["👍"]}})
        h.assert_not_called()


class MarkSent(unittest.TestCase):
    def edited(self, text, dtype):
        b = fake_bot(text)
        bot._mark_preview_sent(b, 1, 77, dtype)
        return b.rpc.send_edit_request.call_args[0][2] if b.rpc.send_edit_request.called else None

    def test_video_button_becomes_sent_other_buttons_stay(self):
        out = self.edited(PREVIEW_SAVE, "video").split("\n")
        self.assertEqual(out[0], PREVIEW_SAVE.split("\n")[0])
        self.assertEqual(out[2], f"✅ 📼 480p (~10.6 MB) sent below ⬇️   💿 Opus (~2.5 MB) /ytm_{VID}")
        self.assertEqual(out[3], PREVIEW_SAVE.split("\n")[3])          # admin save buttons untouched

    def test_audio_button_becomes_sent(self):
        out = self.edited(PREVIEW, "audio").split("\n")
        self.assertEqual(out[2], f"📼 480p (~10.6 MB) /yt_{VID}   ✅ 💿 Opus (~2.5 MB) sent below ⬇️")

    def test_nothing_to_edit_without_the_button(self):
        self.assertIsNone(self.edited(SENT_CAPTION, "video"))

    def test_an_edit_error_is_only_logged(self):
        b = fake_bot()
        b.rpc.send_edit_request.side_effect = RuntimeError("core says no")
        bot._mark_preview_sent(b, 1, 77, "video")        # must not raise


if __name__ == "__main__":
    unittest.main()
