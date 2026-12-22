"""Coordinator hub, offline: gaps of the listener, restarts of the service, dead and idle sessions."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from ainanda.hub import Hub

from .test_ainanda import GEN, OWNER, Clock, settings


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.file = Path(self.tmp.name) / "relays.json"
        self.clock = Clock(10_000.0)
        self.s = settings()
        self.hub = self.new_hub()

    def new_hub(self):
        return Hub(self.s, clock=self.clock, state_file=self.file)

    def listen(self, key="my-app-aaaa", claude_pid=11, hub=None):
        """What `ainanda listen` does on (re)connect."""
        hub = hub or self.hub
        c = hub.register("my-app", "C:/code/my-app", self.clock.t, 1, claude_pid, key=key)
        return c, hub.connect(c)

    @staticmethod
    def drain(q):
        out = []
        while not q.empty():
            out.append(q.get_nowait())
        return [e for e in out if e["type"] != "hello"]

    async def relay(self, summary="ship it"):
        r = self.hub.new_relay(project="my-app", source="discord", chat_id=GEN, message_id="m", author_id=OWNER,
                               author_name="Nanda", is_owner=True, kind="task", text=summary, summary=summary)
        await self.hub.route(r)
        return r

    async def tick(self, seconds):
        self.clock.t += seconds
        for r in self.hub.reap():
            await self.hub.route(r)
        self.hub.flush_queued()


class AckedRelays(Base):
    """A request the session confirmed is not told a second time, and not given to another session meanwhile."""

    async def test_service_restart(self):
        a, qa = self.listen()
        r = await self.relay()
        self.hub.ack([r.id], a.id)
        self.hub = self.new_hub()   # ainanda-serve restarted: another session happens to reconnect first
        b, qb = self.listen("my-app-bbbb", 22)
        self.assertEqual(self.drain(qb), [])
        a, qa = self.listen()
        self.assertEqual(self.drain(qa), [])
        r = self.hub.relays[r.id]
        self.assertEqual((r.status, r.coord_id, r.acked), ("assigned", a.id, True))

    async def test_service_restart_and_the_session_does_not_return(self):
        a, _ = self.listen()
        r = await self.relay()
        self.hub.ack([r.id], a.id)
        self.hub = self.new_hub()
        b, qb = self.listen("my-app-bbbb", 22)
        await self.tick(self.s.dead_after_s + 1)
        self.assertEqual([e["id"] for e in self.drain(qb)], [r.id])

    async def test_app_restart_tells_it_again(self):
        a, _ = self.listen()
        r = await self.relay()
        self.hub.ack([r.id], a.id)
        self.hub = self.new_hub()
        _, q = self.listen(claude_pid=99)   # same session, new claude process: it was interrupted
        self.assertEqual([e["id"] for e in self.drain(q)], [r.id])

    async def test_long_listener_gap(self):
        a, qa = self.listen()
        r = await self.relay()
        self.hub.ack([r.id], a.id)
        self.hub.disconnect(a, qa)
        self.clock.t += self.s.working_window_s
        await self.tick(self.s.dead_after_s + 1)
        self.assertEqual(r.status, "queued")
        a, qa = self.listen()
        self.assertEqual(self.drain(qa), [])
        self.assertEqual((r.status, r.acked), ("assigned", True))

    async def test_working_session_without_listener_keeps_its_work(self):
        a, qa = self.listen()
        b, qb = self.listen("my-app-bbbb", 22)
        self.hub.touch(a, busy=True)
        self.clock.t += 1
        self.hub.touch(a)
        mine = await self.relay()
        self.assertEqual(mine.coord_id, a.id)
        self.hub.ack([mine.id], a.id)
        self.hub.disconnect(a, qa)
        missed = await self.relay("never seen")
        self.assertEqual(missed.coord_id, a.id)
        self.clock.t += self.s.dead_after_s
        self.hub.touch(a)   # its transcript moves
        await self.tick(1)
        self.assertEqual([e["id"] for e in self.drain(qb)], [missed.id])
        self.assertEqual(mine.coord_id, a.id)
        self.assertNotIn(a.id, [c.id for c in self.hub.live()])
        await self.tick(self.s.working_window_s + 1)   # and now it is quiet too
        self.assertEqual([e["id"] for e in self.drain(qb)], [mine.id])


class ListenerGap(Base):
    """The listener is restarted every 30 minutes: what is sent in between waits for it."""

    async def test_followup_and_peer_message(self):
        a, qa = self.listen()
        r = await self.relay()
        self.hub.ack([r.id], a.id)
        self.hub.disconnect(a, qa)
        await self.hub.followup(r, "and the changelog", "Nanda")
        self.assertIs(self.hub.send_to_session("other", a.id, "ping"), a)
        self.clock.t += 20
        _, qa = self.listen()
        self.assertEqual([(e["type"], e["text"]) for e in self.drain(qa)], [("followup", "and the changelog"), ("peer", "ping")])
        self.hub.disconnect(a, qa)
        self.assertEqual(self.drain(self.listen()[1]), [])   # once

    async def test_followup_to_an_unseen_relay_comes_inside_it(self):
        a, qa = self.listen()
        self.hub.disconnect(a, qa)
        r = await self.relay()
        await self.hub.followup(r, "and the changelog", "Nanda")
        (ev,) = self.drain(self.listen()[1])
        self.assertEqual((ev["id"], [f["text"] for f in ev["followups"]]), (r.id, ["and the changelog"]))
        self.assertNotIn("changelog", ev["text"])

    async def test_write_to_a_listener_that_has_just_died(self):
        a, qa = self.listen()
        self.drain(qa)
        self.hub.send_to_session("other", a.id, "one")
        self.hub.send_to_session("other", a.id, "two")
        self.hub.disconnect(a, qa, qa.get_nowait())
        self.assertEqual([e["text"] for e in self.drain(self.listen()[1])], ["one", "two"])

    async def test_an_old_request_to_open_a_session_is_dropped(self):
        a, qa = self.listen()
        self.hub.disconnect(a, qa)
        r = self.hub.new_relay(project="my-site", source="discord", chat_id=GEN, message_id="m", author_id=OWNER,
                               author_name="Nanda", is_owner=True, kind="task", text="x", summary="x")
        self.hub.request_start("my-site", r, "prompt", "C:/code/my-site")
        self.clock.t += 700
        self.assertEqual(self.drain(self.listen()[1]), [])


class StaleBusy(Base):
    async def test_interrupted_turn_does_not_stay_busy(self):
        a, _ = self.listen()
        b, _ = self.listen("my-app-bbbb", 22)
        self.hub.activity(a.id, "prompt")   # then Esc: no Stop hook
        self.clock.t += 1200
        self.hub.touch(b)
        self.assertEqual(self.hub.pick("my-app").id, a.id)   # a long tool run looks the same: still busy
        self.clock.t += 700
        self.hub.touch(b)
        self.assertEqual(self.hub.pick("my-app").id, b.id)
        self.assertFalse(a.public(self.clock.t, self.s)["busy"])


class NothingStuck(Base):
    async def test_failed_rerouting_is_tried_again(self):
        a, qa = self.listen()
        r = await self.relay()
        self.hub.disconnect(a, qa)
        self.clock.t += self.s.dead_after_s + self.s.working_window_s
        self.assertEqual([x.id for x in self.hub.reap()], [r.id])   # the caller failed here (OSError in autostart)
        self.assertEqual([x.id for x in self.hub.reap()], [r.id])

    async def test_queue_goes_to_a_session_that_wakes_up(self):
        a, qa = self.listen()
        self.clock.t += self.s.idle_skip_s + 1
        r = await self.relay()
        self.assertEqual(r.status, "queued")
        self.hub.touch(a)   # he opened it again
        await self.tick(5)
        self.assertEqual([e["id"] for e in self.drain(qa)], [r.id])

    async def test_one_bad_record_does_not_lose_the_others(self):
        r = await self.relay()
        data = json.loads(self.file.read_text(encoding="utf-8"))
        self.file.write_text(json.dumps([{"id": "broken"}, {**data[0], "from_a_newer_version": 1}]), encoding="utf-8")
        self.assertEqual(list(self.new_hub().relays), [r.id])

    async def test_late_second_answer_after_a_restart(self):
        r = await self.relay()
        self.hub.answered(r.id, "", text="done")
        self.hub = self.new_hub()
        self.assertEqual(self.hub.answered(r.id, "", text="and one more thing").status, "answered")
        self.assertEqual(self.hub.open_relays(), [])


if __name__ == "__main__":
    unittest.main()
