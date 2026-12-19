"""Live 2026-12-19: in calls the owner heard one sentence of a reply several times.

Root cause: tts.speech_file named its file say_<time.time_ns()>.wav; on Windows that clock ticks every 15.6 ms, so the
sentences of one reply (their TTS starts in the same loop turn) shared one file and overwrote each other. These tests
pin the fix and the guards around it: every sentence gets its own file, a played sentence is never played again,
a missing stream end does not replay, a hard-cut sentence is replayed at most once, our own voice coming back
from his phone is not him."""
import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from tgcaller import service, tts
from tests.test_brain import text_turn
from tests.test_service import TARGET
from tests import test_turntaking as tt


class FakeEngine:
    loaded = True

    def load(self): ...
    def unload(self): ...

    def render(self, text):
        time.sleep(0.01 * (len(text) % 3))  # finish in another order than started
        return np.full(1600, len(text), dtype=np.int16), 16000


class UniqueFilesTest(unittest.IsolatedAsyncioTestCase):
    def test_unique_stem(self):
        with mock.patch.object(tts.time, "time_ns", lambda: 1):
            self.assertEqual(len({tts.unique_stem("say") for _ in range(5000)}), 5000)

    async def test_sentences_of_one_reply_get_their_own_files(self):
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(tts, "TMP_DIR", tmp), mock.patch.object(tts, "engine_for", lambda v: FakeEngine()), \
                mock.patch.object(tts, "speakable", lambda t: t), \
                mock.patch.object(tts.time, "time_ns", lambda: 1797700981867956600):  # one coarse clock tick
            texts = ["a", "bb", "ccc", "dddd", "eeeee", "ffffff", "ggggggg"]
            res = await asyncio.gather(*(tts.speech_file(t, "silero:x") for t in texts))  # same loop turn
        paths = [p for p, _ in res]
        self.assertEqual(len(set(paths)), len(texts))
        for t, p in zip(texts, paths):  # each file still holds its own sentence
            import wave

            with wave.open(str(p), "rb") as w:
                data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
            self.assertEqual(int(data[-1]), len(t))


class NoEndBackend(tt.CallBackend):
    """ntgcalls never reports the end of the stream."""

    async def play(self, uid, audio):
        self.log.append(("play", Path(audio).name))


SHORT = 0.05


async def short_speech(text, voice):
    tt.SPOKEN.append(text)
    return tt.wav(f"say_{len(tt.SPOKEN)}.wav"), SHORT


class ReplayTest(tt.CallTest):
    def plays(self):
        return [x[1] for x in self.be.log if x[0] == "play" and x[1].startswith("say_")]

    async def test_each_sentence_played_once(self):
        self.client.turns[:] = [text_turn("Fine, holding on. ", "What about you? ")]
        await self.say(quiet=0.7)
        await self.wait_for(lambda: len(self.plays()) >= 2)
        await asyncio.sleep(tt.PLAY_S + 0.5)
        self.assertEqual(len(self.plays()), 2)
        self.assertEqual(len(set(self.plays())), 2)

    async def test_missing_stream_end_does_not_replay(self):
        self.be.__class__ = NoEndBackend
        self.client.turns[:] = [text_turn("Fine, holding on. ", "What about you? ")]
        with mock.patch.object(tts, "speech_file", short_speech), self.assertLogs("tgcall", "WARNING") as logs:
            await self.say(quiet=0.7)
            await self.wait_for(lambda: len(self.plays()) >= 2, timeout=12)
            await asyncio.sleep(0.5)
        self.assertEqual(len(self.plays()), 2)
        self.assertEqual(len(set(self.plays())), 2)
        self.assertTrue(any("no stream end" in m for m in logs.output))

    def _cut_at(self, it):
        c = self.svc.call
        c.now = it
        c.pending_cut = service.Cut(None, [], time.time(), playing=it)
        return c, c.pending_cut

    async def test_hard_cut_replays_once_then_never(self):
        it = service.Item("file", tt.wav("say_x.wav"), 0.1, "A long sentence.", plays=1)
        c, cut = self._cut_at(it)
        self.svc._hard_stop(c, "test")
        self.assertIs(cut.stash[0], it)  # first hard cut: said again on resume
        c.pending_cut = None
        it.plays = 2  # it was replayed and cut again
        c, cut = self._cut_at(it)
        self.svc._hard_stop(c, "test")
        self.assertNotIn(it, cut.stash)
        self.assertTrue(it.done)
        c.now = None

    async def test_resume_skips_finished_items(self):
        done = service.Item("file", tt.wav("say_d.wav"), 0.1, "Done one.", plays=1, done=True)
        new = service.Item("file", tt.wav("say_n.wav"), 0.1, "New one.")
        c = self.svc.call
        cut = c.pending_cut = service.Cut(None, [done, new], time.time())
        self.svc._resume(c, cut, "test")
        q = [c.say_q.get_nowait() for _ in range(c.say_q.qsize())]
        self.assertEqual(q, [new])

    async def test_speaker_never_plays_a_finished_item(self):
        c = self.svc.call
        c.say_q.put_nowait(service.Item("file", tt.wav("say_old.wav"), 0.1, "Old.", plays=1, done=True))
        await asyncio.sleep(0.3)
        self.assertNotIn(("play", "say_old.wav"), self.be.log)

    async def test_echo_of_our_voice_is_not_him(self):
        c = self.svc.call
        c.said.append((time.time(), "Fine, holding on. What about you?"))
        self.assertTrue(self.svc._is_echo(c, "Holding on, what about you?"))
        self.assertFalse(self.svc._is_echo(c, "Check the release logs"))
        self.assertFalse(self.svc._is_echo(c, "you"))  # one word: too little to tell
        c.said.clear()
        c.said.append((time.time() - service.ECHO_WINDOW_S - 1, "Fine, holding on."))
        self.assertFalse(self.svc._is_echo(c, "Fine, holding on."))

    async def test_echo_over_the_bot_no_hard_stop_no_reply(self):
        self.client.turns[:] = [text_turn("First phrase here. ", "Second phrase here. ")]
        with mock.patch.object(tt, "PLAY_S", 2.5):
            await self.say(quiet=0.7)
            await self.wait_for(lambda: self.svc.call.speaking)
            self.tr.texts = ["First phrase here."]  # his phone sends our sentence back
            await self.feed(0.5, 6000)
            await self.wait_for(lambda: self.ev("barge_in"))
            await asyncio.sleep(0.4)
            self.assertTrue(self.svc.call.pending_cut is None or self.svc.call.pending_cut.echo)
            await self.feed(1.6, 100)
            await self.wait_for(lambda: self.ev("barge_resumed"), timeout=4)
        self.assertNotIn(("stop", TARGET), self.be.log)
        self.assertEqual(len(self.client.calls), 1)  # the echo was not answered


if __name__ == "__main__":
    unittest.main()
