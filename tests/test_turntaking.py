"""Turn-taking: text heuristics + the service with a mock backend/brain (barge-in both ways, adaptive end of turn,
fillers, goodbye/hang-up, long monologue). No network, no Telegram, no models."""
import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from tgcaller import service, tts
from tgcaller.brain import Brain
from tgcaller.config import Config
from tgcaller.turntaking import goodbye, is_filler, looks_unfinished, normalize
from tgcaller.vad import BargeDetector
from tests.test_brain import FakeClient, text_turn
from tests.test_service import FakeBackend, TARGET, f_phrase, f_prepare, pcm, wav


class TextTest(unittest.TestCase):
    def test_normalize_english_interjections(self):
        self.assertEqual(normalize("Mm-hmm."), "Mm-hmm.")
        self.assertEqual(normalize("mhm"), "Mm-hmm.")
        self.assertEqual(normalize("Uh-huh"), "Mm-hmm.")
        self.assertEqual(normalize("Aha."), "Aha.")
        self.assertEqual(normalize("Hello."), "Hello.")
        self.assertEqual(normalize("Bye-bye."), "Bye.")
        self.assertEqual(normalize("Hey, check the PR"), "Hey, check the PR")

    def test_filler(self):
        for t in ("uh-huh", "Yeah.", "okay okay", "Mm-hmm.", "yeah, ok", "Yes yes.", ""):
            self.assertTrue(is_filler(t), t)
        for t in ("yes, run the tests", "uh-huh, and what about the release?", "hello there", "no"):
            self.assertFalse(is_filler(t), t)

    def test_unfinished(self):
        for t in ("i think that", "listen, and", "basically", "we need to fix it in", "well like,", "well this...",
                  "look, kind of", "because"):
            self.assertTrue(looks_unfinished(t), t)
        for t in ("Hello.", "How are you?", "run the tests", "check the logs please", "Bye."):
            self.assertFalse(looks_unfinished(t), t)

    def test_goodbye(self):
        self.assertEqual(goodbye("hang up now, right now"), "command")
        self.assertEqual(goodbye("End the call"), "command")
        self.assertEqual(goodbye("ok, disconnect"), "command")
        self.assertEqual(goodbye("don't hang up"), "")
        self.assertEqual(goodbye("Well, bye"), "bye")
        self.assertEqual(goodbye("okay, talk later"), "bye")
        self.assertEqual(goodbye("later, not now"), "")
        self.assertEqual(goodbye("run the tests"), "")

    def test_stop_words(self):
        from tgcaller.turntaking import is_stop
        for t in ("Stop.", "wait, wait", "hold on", "shut up", "Wait."):
            self.assertTrue(is_stop(t), t)
        for t in ("okay", "run the tests", "a stopwatch"):
            self.assertFalse(is_stop(t), t)


class BargeDetectorTest(unittest.TestCase):
    def test_needs_sustained_loud_voice(self):
        d = BargeDetector(48000, 1, min_s=0.2, min_rms=700)
        self.assertFalse(d.push(pcm(0.1, 6000) + pcm(0.6, 100)))  # click / cough
        self.assertFalse(d.push(pcm(1.0, 500)))  # quiet murmur under the level
        self.assertTrue(d.push(pcm(0.35, 6000)))
        self.assertGreater(len(d.audio()), 0)


SPOKEN = []
PLAY_S = 0.6  # each sentence "plays" this long in the fake call


async def f_speech(text, voice):
    await asyncio.sleep(0.01)
    SPOKEN.append(text)
    return wav(f"say_{len(SPOKEN)}.wav"), PLAY_S


class CallBackend(FakeBackend):
    """Plays for PLAY_S unless stopped; records play / stop order."""

    def __init__(self):
        super().__init__()
        self._h = None

    async def play(self, uid, audio):
        self.log.append(("play", Path(audio).name))
        self._h = asyncio.get_event_loop().call_later(PLAY_S, self.on_stream_end, uid)

    async def stop_playback(self, uid):
        self.log.append(("stop", uid))
        if self._h:
            self._h.cancel()


class ScriptTr:
    """Transcript by utterance order (list), or a fixed text."""
    loaded = True

    def __init__(self, texts):
        self.texts, self.n = list(texts), 0

    def load(self): ...
    def unload(self): ...

    def transcribe(self, audio):
        if not len(audio):
            return ""
        return self.texts[min(self.n, len(self.texts) - 1)]


def tool_turn(text, name, inp=None):
    return [text], [NS(type="text", text=text), NS(type="tool_use", id="h1", name=name, input=inp or {})]


class CallTest(unittest.IsolatedAsyncioTestCase):
    cfg_kw: dict = {}

    async def asyncSetUp(self):
        SPOKEN.clear()
        tmp = Path(tempfile.mkdtemp())
        for p in [mock.patch.object(service, "STATE_FILE", tmp / "state.json"), mock.patch.object(service, "RUN_DIR", tmp),
                  mock.patch.object(tts, "prepare", f_prepare), mock.patch.object(tts, "speech_file", f_speech),
                  mock.patch.object(tts, "phrase", f_phrase), mock.patch.object(tts, "duration", lambda p: 0.1),
                  mock.patch.object(tts, "cleanup", lambda *a: None)]:
            p.start()
            self.addCleanup(p.stop)
        self.client = FakeClient()
        self.be = CallBackend()
        self.tr = ScriptTr(["Hey there."])
        kw = dict(fast_mode=True, silence_s=0.5, eot_unfinished_s=1.2, early_stt_s=0.2, barge_min_s=0.2,
                  barge_resume_s=0.5, backchannel_after_s=0)
        kw.update(self.cfg_kw)
        self.svc = service.Service(Config(1, "h", "me", "v", **kw), self.be, self.tr,
                                   brain_factory=lambda: Brain(client=self.client))
        await self.svc.start()
        await self.be.on_incoming(TARGET)

    async def asyncTearDown(self):
        if self.svc.call:
            await self.svc.hangup()

    async def feed(self, sec, amp):
        """Real-time-ish: one 20 ms frame per loop turn (the early transcript gets to run, as in a call)."""
        chunk = pcm(sec, amp)
        for i in range(0, len(chunk), 1920):
            self.be.on_frame(TARGET, chunk[i:i + 1920])
            await asyncio.sleep(0.002)

    async def say(self, sec=1.0, quiet=1.5):
        await self.feed(0.3, 100)
        await self.feed(sec, 6000)
        await self.feed(quiet, 100)

    async def wait_for(self, cond, timeout=4):
        for _ in range(int(timeout / 0.02)):
            if cond():
                return
            await asyncio.sleep(0.02)
        self.fail("timeout")

    def ev(self, t):
        return [e for e in self.svc.hub._ring if e["type"] == t]

    def user_texts(self):
        return [m["content"][-1]["text"] for m in self.svc.call.brain.messages if m["role"] == "user"]


class EndOfTurnTest(CallTest):
    async def test_finished_phrase_ends_at_short_pause(self):
        self.client.turns[:] = [text_turn("Great. ")]
        self.tr.texts = ["Hey there."]
        await self.say(quiet=0.9)
        await self.wait_for(lambda: self.ev("transcript"))
        self.assertLess(self.ev("transcript")[0]["pause_s"], 0.7)  # ~0.5 s, not 1.2

    async def test_unfinished_phrase_waits_longer(self):
        self.client.turns[:] = [text_turn("Yeah. ")]
        self.tr.texts = ["Listen, I think that"]
        await self.say(quiet=0.9)  # 0.9 s pause: a finished phrase would have ended, this one must not
        await asyncio.sleep(0.1)
        self.assertEqual(self.ev("transcript"), [])
        await self.feed(0.5, 100)
        await self.wait_for(lambda: self.ev("transcript"))
        self.assertGreaterEqual(self.ev("transcript")[0]["pause_s"], 1.19)

    async def test_reply_merged_when_he_goes_on_before_audio(self):
        global PLAY_S
        self.client.turns[:] = [text_turn("First answer. "), text_turn("Combined answer. ")]
        self.tr.texts = ["Check the logs."]
        slow = asyncio.Event()

        async def slow_speech(text, voice):  # TTS not ready yet when he goes on
            await slow.wait()
            SPOKEN.append(text)
            return wav("say_s.wav"), PLAY_S

        with mock.patch.object(tts, "speech_file", slow_speech):
            await self.say(quiet=0.7)
            await self.wait_for(lambda: len(self.client.calls) == 1)
            self.tr.texts = ["And the release too."]
            await self.feed(0.6, 6000)  # he continues before any audio
            await self.wait_for(lambda: self.ev("merged"))
            slow.set()
            await self.feed(0.8, 100)
            await self.wait_for(lambda: len(self.client.calls) == 2)
        await self.wait_for(lambda: "Combined answer." in SPOKEN)
        await asyncio.sleep(0.2)
        plays = [x for x in self.be.log if x[0] == "play" and x[1].startswith("say_")]
        self.assertEqual(len(plays), 1)  # "First answer." was synthesized but never played
        self.assertEqual(self.user_texts(), ["Check the logs. And the release too."])


class BargeInTest(CallTest):
    def plays(self):
        return [x for x in self.be.log if x[0] == "play" and x[1].startswith("say_")]

    async def test_he_talks_over_it_finishes_sentence_then_listens(self):
        self.client.turns[:] = [text_turn("First phrase. ", "Second phrase. ", "Third phrase. "), text_turn("Got it. ")]
        await self.say(quiet=0.7)
        await self.wait_for(lambda: self.svc.call.speaking)
        await asyncio.sleep(0.1)
        self.tr.texts = ["Listen, let's talk about the release instead."]
        await self.feed(0.5, 6000)  # he talks over the bot (short of the hard limit)
        self.assertTrue(self.ev("barge_in"))
        self.assertNotIn(("stop", TARGET), self.be.log)  # the current sentence is not chopped
        await self.feed(0.8, 100)
        await self.wait_for(lambda: len(self.client.calls) == 2)
        await self.wait_for(lambda: "Got it." in SPOKEN)
        await asyncio.sleep(PLAY_S + 0.2)
        self.assertEqual(len(self.plays()), 2)  # first sentence (to its end), then the new answer
        cut = self.svc.call.brain.messages[1]["content"][0]["text"]
        self.assertIn("First phrase.", cut)
        self.assertNotIn("Second", cut)
        self.assertIn("rest of the reply", cut)
        self.assertEqual(self.user_texts()[-1], "Listen, let's talk about the release instead.")  # said during playback, kept

    async def test_long_speech_over_it_stops_at_once(self):
        global PLAY_S
        self.client.turns[:] = [text_turn("A very long first phrase. ", "Second. "), text_turn("Okay. ")]
        with mock.patch(f"{__name__}.PLAY_S", 3.0):
            await self.say(quiet=0.7)
            await self.wait_for(lambda: self.svc.call.speaking)
            self.tr.texts = ["No hold on, I mean something else entirely."]
            t0 = time.time()
            await self.feed(1.7, 6000)
            self.assertIn(("stop", TARGET), self.be.log)
            self.assertLess(time.time() - t0, 2.0)
            await self.feed(0.8, 100)
            await self.wait_for(lambda: len(self.client.calls) == 2)
        cut = self.svc.call.brain.messages[1]["content"][0]["text"]
        self.assertIn("he interrupted you at: A very long first phrase.", cut)
        self.assertTrue(self.ev("barge_latency"))

    async def test_stop_word_stops_at_once(self):
        self.client.turns[:] = [text_turn("First phrase. ", "Second phrase. "), text_turn("Quiet. ")]
        with mock.patch(f"{__name__}.PLAY_S", 3.0):
            await self.say(quiet=0.7)
            await self.wait_for(lambda: self.svc.call.speaking)
            self.tr.texts = ["Stop."]
            await self.feed(0.4, 6000)
            await self.feed(0.4, 100)  # pause: early transcript "Stop." -> stop now
            await self.wait_for(lambda: ("stop", TARGET) in self.be.log, timeout=1)

    async def _call_with_lookup(self):
        """A call whose first reply says "Sec." and then searches for a long time."""
        class Looker(Brain):
            lookup_tools = ("web_search",)

            async def lookup(self, name, tool_input):
                await asyncio.sleep(30)

        self.svc.call.brain = Looker(client=self.client)
        await self.say(quiet=0.7)
        await self.wait_for(lambda: "Sec." in SPOKEN)
        await self.wait_for(lambda: self.svc._looking(self.svc.call))

    async def test_he_talks_during_a_silent_search(self):
        self.client.turns[:] = [tool_turn("Sec. ", "web_search", {"query": "q"}), text_turn("Vienna then. ")]
        await self._call_with_lookup()
        self.tr.texts = ["No, I meant the hospitals in Vienna."]
        await self.feed(0.6, 6000)
        await self.feed(0.8, 100)
        await self.wait_for(lambda: "Vienna then." in SPOKEN)   # not after the search: right away
        self.assertIn("Sec.", self.svc.call.brain.messages[1]["content"][0]["text"])
        self.assertEqual(self.user_texts()[-1], "No, I meant the hospitals in Vienna.")

    async def test_stop_during_a_silent_search(self):
        self.client.turns[:] = [tool_turn("Sec. ", "web_search", {"query": "q"})]
        await self._call_with_lookup()
        self.tr.texts = ["Stop."]
        await self.feed(0.5, 6000)
        await self.feed(0.8, 100)
        await self.wait_for(lambda: self.svc.call.active is None)
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.client.calls), 1)             # dropped, nothing to answer
        self.assertFalse(self.svc.call.brain.looking)

    async def test_lone_aga_resumes(self):
        self.client.turns[:] = [text_turn("First phrase. ", "Second phrase. ")]
        await self.say(quiet=0.7)
        await self.wait_for(lambda: self.svc.call.speaking)
        self.tr.texts = ["Mm-hmm."]
        await self.feed(0.4, 6000)
        await self.wait_for(lambda: self.ev("barge_in"))
        await self.feed(0.8, 100)
        await self.wait_for(lambda: self.ev("barge_resumed"))
        await self.wait_for(lambda: len(self.plays()) >= 2)
        self.assertEqual(len(self.client.calls), 1)  # "uh-huh" was not sent to the brain
        self.assertEqual(self.ev("transcript")[-1]["text"], "Mm-hmm.")
        self.assertNotIn(("stop", TARGET), self.be.log)

    async def test_short_noise_does_not_cut(self):
        self.client.turns[:] = [text_turn("First phrase. ")]
        await self.say(quiet=0.7)
        await self.wait_for(lambda: self.svc.call.speaking)
        await self.feed(0.06, 8000)  # click
        await self.feed(0.2, 100)
        self.assertFalse(self.ev("barge_in"))


class FillerAndByeTest(CallTest):
    async def test_lone_filler_not_answered_unless_asked(self):
        self.client.turns[:] = [text_turn("Fine, and you? "), text_turn("Well, great. ")]
        self.tr.texts = ["Mm-hmm."]
        await self.say(quiet=0.9)
        await self.wait_for(lambda: self.ev("transcript"))
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.client.calls), 0)
        self.tr.texts = ["How are you?"]
        await self.say(quiet=0.9)
        await self.wait_for(lambda: SPOKEN)
        await asyncio.sleep(1.0)
        self.tr.texts = ["Yeah."]  # now it answers our question
        await self.say(quiet=0.9)
        await self.wait_for(lambda: len(self.client.calls) == 2)

    async def test_goodbye_hangs_up_after_reply(self):
        self.client.turns[:] = [text_turn("Alright, bye. ")]
        self.tr.texts = ["Hang up now, right now."]
        await self.say(quiet=0.9)
        await self.wait_for(lambda: self.svc.call is None, timeout=5)
        self.assertEqual(SPOKEN, ["Alright, bye."])
        self.assertEqual(self.ev("call_ended")[-1]["reason"], "bot_hangup")
        self.assertIn(("leave", TARGET), self.be.log)

    async def test_hang_up_tool(self):
        self.client.turns[:] = [tool_turn("Ok, talk later.", "hang_up")]
        self.tr.texts = ["Well, I have to run, we will talk later sometime."]
        await self.say(quiet=0.9)
        await self.wait_for(lambda: self.svc.call is None, timeout=5)
        self.assertEqual(self.ev("call_ended")[-1]["reason"], "bot_hangup")
        self.assertIn("hang_up", [t["name"] for t in self.client.calls[0]["tools"]])


class MonologueTest(CallTest):
    cfg_kw = {"max_utt_s": 1.0}

    async def test_long_monologue_answered_once(self):
        self.client.turns[:] = [text_turn("Got you. ")]
        self.tr.texts = ["piece"]
        await self.feed(0.3, 100)
        await self.feed(2.5, 6000)  # cut at 1 s twice: pieces kept, not answered
        await asyncio.sleep(0.1)
        self.assertEqual(len(self.client.calls), 0)
        await self.feed(1.5, 100)
        await self.wait_for(lambda: len(self.client.calls) == 1)
        self.assertEqual(self.user_texts()[0].count("piece"), 3)


if __name__ == "__main__":
    unittest.main()


class PersonaTest(unittest.IsolatedAsyncioTestCase):
    def test_gender_follows_voice(self):
        from tgcaller.brain import system_prompt
        self.assertEqual(Config(1, "h", "me", "silero:eugene").gender, "male")
        self.assertEqual(Config(1, "h", "me", "silero:xenia").gender, "female")
        self.assertEqual(Config(1, "h", "me", "silero:xenia", persona_gender="male").gender, "male")
        self.assertIn("masculine", system_prompt("male"))
        self.assertNotIn("feminine", system_prompt("male"))
        self.assertIn("feminine", system_prompt("female"))
        self.assertIn("Never invent a status", system_prompt())

    async def test_brain_does_not_repeat_itself(self):
        client = FakeClient(text_turn("There is nothing specific pending on the statuses. ", "Ask me something."),
                            text_turn("Like I said. ", "There is nothing specific pending on the statuses. ", "Anything else?"),
                            text_turn("Tests passed, all of them green, ready to release now. ", "Go on."))
        b = Brain(client=client)
        out = []

        async def on_s(s):
            out.append(s)

        async def on_t(_):
            pass

        await b.respond("what is pending?", on_s, on_t)
        out.clear()
        await b.respond("so what is pending?", on_s, on_t)
        self.assertEqual(out, ["Like I said.", "Anything else?"])  # the same statement is not said twice
        b.note("Tests passed, all green, ready to release now.")  # the session said it into the call
        out.clear()
        await b.respond("what about the tests?", on_s, on_t)
        self.assertEqual(out, ["Go on."])

    async def test_dropped_turn_does_not_count_as_said(self):
        client = FakeClient(text_turn("Let me tell you everything in detail now. "), text_turn("Let me tell you everything in detail now. "))
        b = Brain(client=client)
        snap = b.snapshot()

        async def on_s(s):
            pass

        async def on_t(_):
            pass

        await b.respond("tell me", on_s, on_t)
        b.restore(snap)  # speculative turn dropped: never spoken
        out = []

        async def on_s2(s):
            out.append(s)

        await b.respond("tell me", on_s2, on_t)
        self.assertEqual(out, ["Let me tell you everything in detail now."])


class BargeLiveFixTest(CallTest):
    """Live 2026-12-19 03:06: he could not cut in with short bursts; long /say paragraphs played on."""

    def plays(self):
        return [x for x in self.be.log if x[0] == "play" and x[1].startswith("say_")]

    async def test_say_paragraph_is_chunked(self):
        await self.svc.say("Listen, I looked at the server logs, and here is the situation: the build failed on "
                           "tests because somebody changed the config and forgot to update the fixtures. Fixing it now.")
        await self.wait_for(lambda: len(self.plays()) >= 4, timeout=6)

    async def test_long_chunk_stops_within_soft_max(self):
        self.client.turns[:] = [text_turn("First phrase. ", "Second phrase. ")]
        with mock.patch(f"{__name__}.PLAY_S", 4.0):
            await self.say(quiet=0.7)
            await self.wait_for(lambda: self.svc.call.speaking)
            self.tr.texts = ["Uh-uh-uh."]
            t0 = time.time()
            await self.feed(0.3, 6000)
            await self.feed(0.3, 100)
            await self.feed(0.2, 6000)
            await self.wait_for(lambda: ("stop", TARGET) in self.be.log, timeout=1.5)
            self.assertLess(time.time() - t0, 1.1)  # ~0.12 s onset + 0.7 s, not the whole 4 s chunk

    async def test_short_bursts_with_words_never_resume(self):
        self.client.turns[:] = [text_turn("First phrase. ", "Second phrase. ", "Third phrase. "), text_turn("Got it. ")]
        await self.say(quiet=0.7)
        await self.wait_for(lambda: self.svc.call.speaking)
        n0 = len(self.plays())
        self.tr.texts = ["No, it does not work."]
        for _ in range(3):  # bursts with short gaps
            await self.feed(0.35, 6000)
            await self.feed(0.3, 100)
        await self.feed(1.0, 100)
        await asyncio.sleep(1.0)
        self.assertFalse(self.ev("barge_resumed"))
        later = [x for x in self.plays()[n0:]]
        self.assertTrue(all("Second" not in s for s in SPOKEN[1:2]) or len(later) <= 2)
        await self.wait_for(lambda: len(self.client.calls) == 2)  # he is answered instead

    async def test_net_net_stops_while_he_talks(self):
        self.client.turns[:] = [text_turn("A very long first phrase. ", "Second. ")]
        with mock.patch(f"{__name__}.PLAY_S", 4.0), mock.patch.object(self.svc.cfg, "barge_soft_max_s", 3.0):
            await self.say(quiet=0.7)
            await self.wait_for(lambda: self.svc.call.speaking)
            self.tr.texts = ["No, no, no."]
            t0 = time.time()
            await self.feed(0.7, 6000)  # no pause at all
            await self.wait_for(lambda: ("stop", TARGET) in self.be.log, timeout=1)
            self.assertLess(time.time() - t0, 1.0)

    async def test_noise_without_words_resumes(self):
        self.client.turns[:] = [text_turn("First phrase. ", "Second phrase. ")]
        await self.say(quiet=0.7)
        await self.wait_for(lambda: self.svc.call.speaking)
        self.tr.texts = [""]
        await self.feed(0.35, 6000)
        await self.feed(1.6, 100)  # frames keep coming in a call
        await self.wait_for(lambda: self.ev("barge_resumed"), timeout=3)
