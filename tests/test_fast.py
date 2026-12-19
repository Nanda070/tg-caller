"""Fast mode in the service: brain (mocked) answers a transcript, tts pipelined, task/reply events, latency log."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from types import SimpleNamespace as NS

import aiohttp

from tgcaller import api, service, tts
from tgcaller.brain import Brain
from tgcaller.config import Config
from tests.test_brain import FakeClient, text_turn
from tests.test_service import FakeBackend, FakeTr, TARGET, f_phrase, f_prepare, pcm, wav

SPOKEN = []


async def f_speech(text, voice):
    SPOKEN.append(text)
    return wav("say_f.mp3"), 0.1


class FastTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        SPOKEN.clear()
        tmp = Path(tempfile.mkdtemp())
        for p in [mock.patch.object(service, "STATE_FILE", tmp / "state.json"), mock.patch.object(service, "RUN_DIR", tmp),
                  mock.patch.object(tts, "prepare", f_prepare), mock.patch.object(tts, "speech_file", f_speech),
                  mock.patch.object(tts, "phrase", f_phrase), mock.patch.object(tts, "duration", lambda p: 0.1),
                  mock.patch.object(tts, "cleanup", lambda *a: None)]:
            p.start()
            self.addCleanup(p.stop)
        blocks = [NS(type="text", text="Ok, passing it to the session."),
                  NS(type="tool_use", id="t1", name="dispatch_task", input={"summary": "run the tests"})]
        self.client = FakeClient((["Ok, passing it ", "to the session."], blocks), text_turn("Hello. ", "I am here."))
        self.be, self.tr = FakeBackend(), FakeTr()
        cfg = Config(1, "h", "me", "v", fast_mode=True, silence_s=0.4, eot_unfinished_s=0.4)  # fixed pause: frames come all at once here
        self.svc = service.Service(cfg, self.be, self.tr, brain_factory=lambda: Brain(client=self.client))
        await self.svc.start()
        self.runner, self.port, self.token = await api.start_api(self.svc, write_file=False)

    async def asyncTearDown(self):
        await self.runner.cleanup()
        if self.svc.call:
            await self.svc.hangup()

    def speak_utterance(self):
        for chunk in (pcm(0.5, 100), pcm(1.0, 6000), pcm(1.0, 100)):
            for i in range(0, len(chunk), 1920):
                self.be.on_frame(TARGET, chunk[i:i + 1920])

    async def wait_for(self, cond, timeout=3):
        for _ in range(int(timeout / 0.05)):
            if cond():
                return
            await asyncio.sleep(0.05)
        self.fail("timeout")

    def types(self):
        return [e["type"] for e in self.svc.hub._ring]

    async def test_task_and_reply_events_and_pipelined_tts(self):
        await self.be.on_incoming(TARGET)
        self.speak_utterance()
        await self.wait_for(lambda: "reply" in self.types())
        evs = {e["type"]: e for e in self.svc.hub._ring}
        self.assertEqual(evs["transcript"]["text"], "hello world")
        self.assertEqual(evs["task"]["summary"], "run the tests")
        self.assertEqual(evs["reply"]["text"], "Ok, passing it to the session.")
        await self.wait_for(lambda: "latency" in self.types())
        self.assertEqual(SPOKEN, ["Ok, passing it to the session."])
        self.assertIn(("play", "say"), self.be.log)
        self.assertTrue(self.svc.status()["fast_mode"])

    async def test_session_say_is_spoken_and_noted(self):
        await self.be.on_incoming(TARGET)
        await self.svc.say("Tests passed")
        await self.wait_for(lambda: "Tests passed" in SPOKEN)
        self.assertEqual(self.svc.call.brain._notes, ["Tests passed"])

    async def test_fast_off_uses_filler_path(self):
        svc2 = service.Service(Config(1, "h", "me", "v"), FakeBackend(), FakeTr())
        self.assertFalse(svc2.fast)
        self.assertIsNone(svc2._new_session(TARGET, "incoming").brain)

    async def feed(self, *chunks, pause_after=()):
        for n, chunk in enumerate(chunks):
            for i in range(0, len(chunk), 1920):
                self.be.on_frame(TARGET, chunk[i:i + 1920])
            if n in pause_after:
                await asyncio.sleep(0.15)  # let the early transcript / speculative turn run

    async def test_speculative_turn_committed_once(self):
        await self.be.on_incoming(TARGET)
        # speech, then a 0.3 s pause (early transcript at 0.2 s starts the brain), then the end (0.4 s)
        await self.feed(pcm(0.5, 100), pcm(1.0, 6000), pcm(0.3, 100), pause_after=(2,))
        self.assertIsNotNone(self.svc.call.early)
        self.assertEqual(len(self.client.calls), 1)  # brain already asked, nothing spoken yet
        self.assertEqual(SPOKEN, [])
        await self.feed(pcm(0.8, 100))
        await self.wait_for(lambda: "reply" in self.types())
        await self.wait_for(lambda: SPOKEN)
        self.assertEqual(len(self.client.calls), 1)  # committed, not asked again
        self.assertEqual(SPOKEN, ["Ok, passing it to the session."])
        self.assertEqual([e["type"] for e in self.svc.hub._ring].count("transcript"), 1)

    async def test_speculative_turn_dropped_when_speech_resumes(self):
        lens = []
        self.tr.transcribe = lambda a: (lens.append(len(a)), f"phrase {len(lens)}")[1]
        self.client.turns[:] = [text_turn("First. "), text_turn("Second. ")]
        await self.be.on_incoming(TARGET)
        await self.feed(pcm(0.5, 100), pcm(1.0, 6000), pcm(0.3, 100), pause_after=(2,))
        self.assertEqual(len(self.client.calls), 1)  # speculative turn on "phrase 1"
        await self.feed(pcm(0.6, 6000), pcm(0.8, 100))  # the owner kept talking, then stopped
        await self.wait_for(lambda: SPOKEN)
        await asyncio.sleep(0.1)
        self.assertEqual(SPOKEN, ["Second."])
        hist = self.svc.call.brain.messages
        self.assertEqual([m["role"] for m in hist], ["user", "assistant"])  # dropped turn rolled back
        self.assertEqual(hist[0]["content"][-1]["text"], "phrase 2")
        self.assertGreater(lens[1], lens[0])  # final transcript covers the whole utterance

    async def test_brain_failure_speaks_fallback(self):
        self.client.turns.clear()  # next stream() pops from empty -> IndexError
        await self.be.on_incoming(TARGET)
        self.speak_utterance()
        await self.wait_for(lambda: SPOKEN)
        self.assertIn("glitched", SPOKEN[0])


if __name__ == "__main__":
    unittest.main()
