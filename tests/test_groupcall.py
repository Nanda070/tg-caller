"""Group voice chats: service-message parsing, owner gate, allowlist, audio mixing, speaker attribution."""
import unittest

import numpy as np
from pyrogram.raw import types as rt

from tgcaller import groupcall as gc

OWNER, ME, OTHER = 111, 222, 333
CALL = rt.InputGroupCall(id=1, access_hash=2)


def svc_msg(action, peer, from_user=None, out=False, mid=7):
    return rt.MessageService(id=mid, peer_id=peer, date=0, action=action, out=out,
                             from_id=rt.PeerUser(user_id=from_user) if from_user else None)


class ParseTest(unittest.TestCase):
    def test_started_in_supergroup(self):
        ev = gc.parse_service_message(svc_msg(rt.MessageActionGroupCall(call=CALL), rt.PeerChannel(channel_id=55), OWNER),
                                      {55: rt.Channel(id=55, title="Team", photo=rt.ChatPhotoEmpty(), date=0, username="team")})
        self.assertEqual((ev.kind, ev.chat_id, ev.from_id, ev.title, ev.username), (gc.STARTED, -1000000000055, OWNER, "Team", "team"))

    def test_started_in_basic_group_and_ended(self):
        ev = gc.parse_service_message(svc_msg(rt.MessageActionGroupCall(call=CALL), rt.PeerChat(chat_id=9), OWNER))
        self.assertEqual((ev.kind, ev.chat_id), (gc.STARTED, -9))
        ev = gc.parse_service_message(svc_msg(rt.MessageActionGroupCall(call=CALL, duration=30), rt.PeerChat(chat_id=9), OWNER))
        self.assertEqual(ev.kind, gc.ENDED)

    def test_invite(self):
        ev = gc.parse_service_message(svc_msg(rt.MessageActionInviteToGroupCall(call=CALL, users=[ME, OTHER]),
                                              rt.PeerChannel(channel_id=55), OWNER))
        self.assertEqual((ev.kind, ev.invited), (gc.INVITED, (ME, OTHER)))

    def test_conference_invite_in_private_chat(self):
        ev = gc.parse_service_message(svc_msg(rt.MessageActionConferenceCall(call_id=5), rt.PeerUser(user_id=OWNER), mid=42))
        self.assertEqual((ev.kind, ev.chat_id, ev.from_id, ev.message_id), (gc.CONFERENCE, OWNER, OWNER, 42))
        # our own outgoing / a missed one / a finished one: nothing to join
        self.assertIsNone(gc.parse_service_message(svc_msg(rt.MessageActionConferenceCall(call_id=5), rt.PeerUser(user_id=OWNER), out=True)))
        self.assertIsNone(gc.parse_service_message(svc_msg(rt.MessageActionConferenceCall(call_id=5, missed=True), rt.PeerUser(user_id=OWNER))))
        self.assertIsNone(gc.parse_service_message(svc_msg(rt.MessageActionConferenceCall(call_id=5, duration=9), rt.PeerUser(user_id=OWNER))))

    def test_other_messages_ignored(self):
        self.assertIsNone(gc.parse_service_message(svc_msg(rt.MessageActionChatJoinedByLink(inviter_id=1), rt.PeerChat(chat_id=9), OWNER)))
        self.assertIsNone(gc.parse_service_message(rt.Message(id=1, peer_id=rt.PeerChat(chat_id=9), date=0, message="hi")))
        # a group-call action in a private chat is not a group voice chat
        self.assertIsNone(gc.parse_service_message(svc_msg(rt.MessageActionGroupCall(call=CALL), rt.PeerUser(user_id=OWNER), OWNER)))


class GateTest(unittest.TestCase):
    def ev(self, kind, frm=OWNER, chat=-100123, invited=(), username=""):
        return gc.GroupEvent(kind, chat, frm, invited=invited, username=username)

    def test_owner_only(self):
        self.assertEqual(gc.owner_event(self.ev(gc.STARTED), OWNER, ME, []), "join")
        self.assertIsNone(gc.owner_event(self.ev(gc.STARTED, frm=OTHER), OWNER, ME, []))
        self.assertIsNone(gc.owner_event(self.ev(gc.STARTED, frm=None), OWNER, ME, []))
        self.assertIsNone(gc.owner_event(self.ev(gc.STARTED), None, ME, []))

    def test_invite_must_name_us(self):
        self.assertEqual(gc.owner_event(self.ev(gc.INVITED, invited=(ME,)), OWNER, ME, []), "join")
        self.assertIsNone(gc.owner_event(self.ev(gc.INVITED, invited=(OTHER,)), OWNER, ME, []))
        self.assertIsNone(gc.owner_event(self.ev(gc.INVITED, frm=OTHER, invited=(ME,)), OWNER, ME, []))

    def test_allowlist(self):
        self.assertEqual(gc.owner_event(self.ev(gc.STARTED), OWNER, ME, ["-100123"]), "join")
        self.assertEqual(gc.owner_event(self.ev(gc.STARTED, username="Team"), OWNER, ME, ["@team"]), "join")
        self.assertIsNone(gc.owner_event(self.ev(gc.STARTED), OWNER, ME, [-100999]))
        # conference calls come from the owner's private chat: the group allowlist does not apply
        self.assertEqual(gc.owner_event(self.ev(gc.CONFERENCE, chat=OWNER), OWNER, ME, [-100999]), "join")

    def test_ended_always_leaves(self):
        self.assertEqual(gc.owner_event(self.ev(gc.ENDED, frm=OTHER), OWNER, ME, []), "leave")


class MixTest(unittest.TestCase):
    def test_single_and_mixed(self):
        a = np.full(480, 1000, dtype="<i2").tobytes()
        b = np.full(480, 30000, dtype="<i2").tobytes()
        pcm, en = gc.mix_frames([(1, a)])
        self.assertEqual(pcm, a)
        pcm, en = gc.mix_frames([(1, a), (2, b), (1, a)])
        out = np.frombuffer(pcm, dtype="<i2")
        self.assertEqual(len(out), 960)  # speaker 1 sent two chunks
        self.assertEqual(out[0], 31000)
        self.assertEqual(out[-1], 1000)
        self.assertGreater(en[2], en[1])
        pcm, _ = gc.mix_frames([(1, b), (2, b)])
        self.assertEqual(np.frombuffer(pcm, dtype="<i2")[0], 32767)  # clipped
        self.assertEqual(gc.mix_frames([]), (b"", {}))


class SpeakerTest(unittest.TestCase):
    def test_attribution(self):
        log = gc.SpeakerLog(OWNER)
        log.add({10: 5.0, 20: 100.0}, now=100.0)
        self.assertEqual(log.speaker(99, 101), "owner")  # no participant list: everyone is the owner
        log.ssrc_user = {10: OWNER, 20: OTHER}
        self.assertEqual(log.speaker(99, 101), "other")
        log.add({10: 500.0}, now=101.0)
        self.assertEqual(log.speaker(99, 102), "owner")
        self.assertEqual(log.speaker(200, 201), "owner")  # nothing logged then

    def test_addressed(self):
        names = ["AI Nanda", "nanda bot"]
        self.assertTrue(gc.addressed("hey, AI nanda, what's up?", names))
        self.assertTrue(gc.addressed("Nanda-bot tell him", names))
        self.assertFalse(gc.addressed("nanda what's up", names))
        self.assertFalse(gc.addressed("anything", []))


class BrainContextTest(unittest.TestCase):
    def test_group_block(self):
        from tgcaller.brain import Brain

        b = Brain(client=object())
        self.assertEqual(b.call_block(), "")
        b.set_group_context("Team chat")
        self.assertIn("Team chat", b.call_block())
        self.assertIn("Team chat", b.turn_system())
        b.set_call_context("Hi, about the release")
        self.assertIn("Team chat", b.call_block())
        self.assertIn("about the release", b.call_block())
        b2 = Brain(client=object())
        b2.set_group_context("")
        self.assertTrue(b2.call_block())  # default title


if __name__ == "__main__":
    unittest.main()
