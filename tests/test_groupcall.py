"""Group voice chats: service-message parsing, owner gate, allowlist, audio mixing, speaker attribution, and the
service state machine + API with a fake backend (no Telegram)."""
import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest import mock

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


from tests.test_service import TARGET, FakeBackend, ServiceTest, pcm  # noqa: E402

CHAT = -1000000000055
OWNER_SSRC, OTHER_SSRC = 1001, 2002
assert TARGET == OWNER


class FakeGroupBackend(FakeBackend):
    def __init__(self):
        super().__init__()
        self.me_id = ME
        self.parts = [(OWNER, OWNER_SSRC), (OTHER, OTHER_SSRC)]
        self.join_error = None

    async def resolve_chat(self, target):
        if str(target) in ("@team", str(CHAT)):
            return CHAT, "Team", "team"
        if str(target) == "@someone":
            return 444, "", "someone"
        raise KeyError(target)

    async def join_group(self, chat_id, wav, conference=None):
        if self.join_error:
            raise self.join_error
        self.log.append(("join", chat_id, conference))

    async def group_participants(self, chat_id):
        return list(self.parts)


class GroupServiceTest(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = ServiceTest.asyncTearDown
    post = ServiceTest.post

    async def asyncSetUp(self):
        import tests.test_service as ts

        with mock.patch.object(ts, "FakeBackend", FakeGroupBackend):  # ServiceTest.asyncSetUp builds the backend
            await ServiceTest.asyncSetUp(self)
        self.assertIsInstance(self.be, FakeGroupBackend)

    def published(self, type_):
        return [e for e in self.svc.hub._ring if e["type"] == type_]

    def started(self, frm=OWNER, chat=CHAT, username="team"):
        return gc.GroupEvent(gc.STARTED, chat, frm, username=username, title="Team")

    def speak(self, ssrc, sec=1.0):
        for chunk in (pcm(0.5, 100), pcm(sec, 6000), pcm(1.5, 100)):
            for i in range(0, len(chunk), 1920):
                frames = [(ssrc, chunk[i:i + 1920])]
                if ssrc != OWNER_SSRC:
                    frames.append((OWNER_SSRC, pcm(0.02, 50)))  # the owner is quiet meanwhile
                self.be.on_group_frames(CHAT, frames)

    async def test_owner_starts_voice_chat_bot_joins(self):
        await self.be.on_group(self.started())
        self.assertIn(("join", CHAT, None), self.be.log)
        self.assertIn(("record", CHAT), self.be.log)
        st = self.svc.status()
        self.assertEqual(st["call"]["direction"], "group")
        self.assertEqual(st["call"]["group"]["chat"], CHAT)
        self.assertTrue(st["call"]["group"]["owner_present"])
        self.assertEqual(st["call"]["group"]["participants"], 2)
        j = self.published("group_call_joined")
        self.assertEqual((j[0]["chat"], j[0]["via"]), (CHAT, "started"))
        self.assertEqual(self.published("call_started")[0]["direction"], "group")
        await self.be.on_group(self.started())  # the same event again: nothing new
        self.assertEqual(len([x for x in self.be.log if x[0] == "join"]), 1)

    async def test_not_the_owner_or_not_allowed(self):
        await self.be.on_group(self.started(frm=OTHER))
        self.assertIsNone(self.svc.call)
        self.svc.cfg.group_chats = ["@other"]
        await self.be.on_group(self.started())
        self.assertIsNone(self.svc.call)
        self.svc.cfg.group_chats = ["@team"]
        await self.be.on_group(self.started())
        self.assertIsNotNone(self.svc.call)

    async def test_group_calls_off_and_busy(self):
        self.svc.cfg.group_calls = False
        await self.be.on_group(self.started())
        self.assertIsNone(self.svc.call)
        self.svc.cfg.group_calls = True
        self.svc.set_busy(True)
        await self.be.on_group(self.started())
        self.assertIsNone(self.svc.call)
        self.assertEqual(self.published("group_call_skipped")[0]["reason"], "busy mode is on")

    async def test_invite_and_conference(self):
        await self.be.on_group(gc.GroupEvent(gc.INVITED, CHAT, OWNER, invited=(OTHER,)))
        self.assertIsNone(self.svc.call)
        await self.be.on_group(gc.GroupEvent(gc.INVITED, CHAT, OWNER, invited=(ME,)))
        self.assertIn(("join", CHAT, None), self.be.log)
        await self.svc.leave_group()
        await self.be.on_group(gc.GroupEvent(gc.CONFERENCE, OWNER, OWNER, message_id=42))
        self.assertIn(("join", OWNER, 42), self.be.log)
        self.assertEqual(self.svc.status()["call"]["group"]["via"], "conference")

    async def test_owner_is_answered_others_only_by_name(self):
        await self.be.on_group(self.started())
        self.speak(OWNER_SSRC)
        await asyncio.sleep(0.3)
        tr = self.published("transcript")
        self.assertEqual([e["text"] for e in tr], ["hello world"])
        self.speak(OTHER_SSRC)
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.published("transcript")), 1)  # not to the bot: not answered
        self.assertEqual(self.published("group_transcript")[0]["speaker"], "other")
        self.tr.transcribe = lambda audio: "AI Nanda, hello"
        self.speak(OTHER_SSRC)
        await asyncio.sleep(0.3)
        tr = self.published("transcript")
        self.assertEqual(len(tr), 2)
        self.assertIn("AI Nanda, hello", tr[1]["text"])
        self.assertNotEqual(tr[1]["text"], "AI Nanda, hello")  # marked as someone else

    async def _task_said_by(self, ssrc):
        from tgcaller.brain import Brain
        offered = []

        class Tasker(Brain):
            async def _stream(self, kwargs, buf, spoken, first, t0, on_sentence):
                offered.append([t["name"] for t in kwargs["tools"]])
                return NS(content=[NS(type="tool_use", id="t", name="dispatch_task", input={"summary": "delete it"})])
        self.svc.fast, self.svc.brain_factory = True, lambda: Tasker(client=object())
        self.tr.transcribe = lambda audio: "AI Nanda, delete the old database."
        await self.be.on_group(self.started())
        self.speak(ssrc)
        for _ in range(400):   # a loaded PC may need seconds
            await asyncio.sleep(0.05)
            if offered and not self.svc.call.brain_busy and self.svc.call.brain_q.empty():
                break
        return offered[-1], self.published("task")

    async def test_owner_gives_tasks(self):
        tools, tasks = await self._task_said_by(OWNER_SSRC)
        self.assertIn("dispatch_task", tools)
        self.assertEqual([t["summary"] for t in tasks], ["delete it"])

    async def test_nobody_else_gives_tasks(self):
        tools, tasks = await self._task_said_by(OTHER_SSRC)
        self.assertNotIn("dispatch_task", tools)
        self.assertEqual(tasks, [])

    async def test_owner_not_in_the_call_nobody_is_taken_for_him(self):
        self.be.parts = [(OTHER, OTHER_SSRC)]
        tools, tasks = await self._task_said_by(OTHER_SSRC)
        self.assertEqual(tasks, [])

    async def test_owner_leaves_bot_leaves(self):
        await self.be.on_group(self.started())
        self.be.on_participant(CHAT, OTHER, "left", OTHER_SSRC)
        await asyncio.sleep(0.05)
        self.assertIsNotNone(self.svc.call)
        self.be.on_participant(CHAT, OWNER, "left", OWNER_SSRC)
        await asyncio.sleep(0.05)
        self.assertIsNone(self.svc.call)
        self.assertIn(("leave", CHAT), self.be.log)
        left = self.published("group_call_left")
        self.assertEqual((left[0]["chat"], left[0]["reason"]), (CHAT, "owner_left"))
        self.assertEqual(self.published("call_ended")[0]["chat"], CHAT)

    async def test_call_ended_message_and_closed_call(self):
        await self.be.on_group(self.started())
        await self.be.on_group(gc.GroupEvent(gc.ENDED, CHAT, OTHER))
        self.assertIsNone(self.svc.call)
        self.assertNotIn(("leave", CHAT), self.be.log)  # the call is gone, nothing to leave
        await self.be.on_group(self.started())
        self.be.on_left(CHAT)
        await asyncio.sleep(0.05)
        self.assertEqual(self.published("group_call_left")[-1]["reason"], "call_closed")

    async def test_idle_timeout(self):
        self.svc.cfg.group_idle_s = 0.2
        await self.be.on_group(self.started())
        await asyncio.sleep(0.6)
        self.assertIsNone(self.svc.call)
        self.assertEqual(self.published("group_call_left")[0]["reason"], "idle")

    async def test_private_call_during_group_call_is_declined_busy(self):
        await self.be.on_group(self.started())
        await self.be.on_incoming(TARGET)
        self.assertIn(("decline", TARGET, True), self.be.log)
        self.assertEqual(self.svc.call.direction, "group")
        self.assertEqual(self.published("incoming_declined")[0]["reason"], "in_call")
        # and the other way: no group join while a private call is on
        await self.svc.leave_group()
        await self.be.on_incoming(TARGET)
        await self.be.on_group(self.started())
        self.assertEqual(self.svc.call.direction, "incoming")
        self.assertEqual(self.published("group_call_skipped")[0]["reason"], "a call is already active")

    async def test_join_failure(self):
        self.be.join_error = RuntimeError("no call")
        await self.be.on_group(self.started())
        self.assertIsNone(self.svc.call)
        self.assertEqual(self.published("group_call_left")[0]["reason"], "join_failed")

    async def test_api_join_leave(self):
        self.assertEqual((await self.post("/group/leave"))[0], 409)
        self.assertEqual((await self.post("/group/join"))[0], 400)
        self.assertEqual((await self.post("/group/join", chat=True))[0], 400)
        self.assertEqual((await self.post("/group/join", chat="@nope"))[0], 404)
        self.assertEqual((await self.post("/group/join", chat="@someone"))[0], 400)  # a user, not a group
        self.svc.cfg.group_chats = ["-1"]
        self.assertEqual((await self.post("/group/join", chat="@team"))[0], 403)
        self.svc.cfg.group_chats = []
        st, d = await self.post("/group/join", chat="@team")
        self.assertEqual((st, d["chat"], d["owner_present"]), (200, CHAT, True))
        st, d = await self.post("/group/join", chat=CHAT)
        self.assertTrue(d["already"])
        self.assertEqual((await self.post("/say", text="hi all"))[0], 200)
        st, d = await self.post("/group/leave")
        self.assertEqual(st, 200)
        self.assertIsNone(self.svc.call)
        self.assertEqual(self.published("group_call_left")[0]["reason"], "api")


if __name__ == "__main__":
    unittest.main()
