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
        self.assertEqual(normalize("Mm-hmm."), "Угу.")
        self.assertEqual(normalize("mhm"), "Угу.")
        self.assertEqual(normalize("Uh-huh"), "Угу.")
        self.assertEqual(normalize("Aha."), "Ага.")
        self.assertEqual(normalize("Hello."), "Алло.")
        self.assertEqual(normalize("A bad boy?"), "Ну, бай-бай?")
        self.assertEqual(normalize("Bye-bye."), "Пока.")
        self.assertEqual(normalize("Привет, глянь PR"), "Привет, глянь PR")

    def test_filler(self):
        for t in ("угу", "Ага.", "ну да", "Mm-hmm.", "ага, понял", "Да-да.", ""):
            self.assertTrue(is_filler(t), t)
        for t in ("да, запускай тесты", "угу, а что с релизом?", "привет", "нет"):
            self.assertFalse(is_filler(t), t)

    def test_unfinished(self):
        for t in ("я думаю, что", "слушай, и", "короче", "там надо поправить в", "ну типа,", "ну вот это...",
                  "смотри, в общем", "потому что"):
            self.assertTrue(looks_unfinished(t), t)
        for t in ("Привет.", "Как дела?", "запусти тесты", "глянь логи пожалуйста", "Пока."):
            self.assertFalse(looks_unfinished(t), t)

    def test_goodbye(self):
        self.assertEqual(goodbye("дай отбой мне, ну вот сейчас"), "command")
        self.assertEqual(goodbye("Клади трубку"), "command")
        self.assertEqual(goodbye("всё, отключайся"), "command")
        self.assertEqual(goodbye("не клади трубку"), "")
        self.assertEqual(goodbye("Ну ладно, пока"), "bye")
        self.assertEqual(goodbye("A bad boy?"), "bye")
        self.assertEqual(goodbye("давай, до связи"), "bye")
        self.assertEqual(goodbye("пока не надо, потом"), "")
        self.assertEqual(goodbye("запусти тесты"), "")

    def test_stop_words(self):
        from tgcaller.turntaking import is_stop
        for t in ("Стоп.", "подожди, подожди", "погоди", "заткнись", "Wait."):
            self.assertTrue(is_stop(t), t)
        for t in ("хорошо", "запусти тесты", "стопка документов"):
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
        self.tr = ScriptTr(["Привет."])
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
        self.client.turns[:] = [text_turn("Здорово. ")]
        self.tr.texts = ["Привет."]
        await self.say(quiet=0.9)
        await self.wait_for(lambda: self.ev("transcript"))
        self.assertLess(self.ev("transcript")[0]["pause_s"], 0.7)  # ~0.5 s, not 1.2

    async def test_unfinished_phrase_waits_longer(self):
        self.client.turns[:] = [text_turn("Ага. ")]
        self.tr.texts = ["Слушай, я думаю, что"]
        await self.say(quiet=0.9)  # 0.9 s pause: a finished phrase would have ended, this one must not
        await asyncio.sleep(0.1)
        self.assertEqual(self.ev("transcript"), [])
        await self.feed(0.5, 100)
        await self.wait_for(lambda: self.ev("transcript"))
        self.assertGreaterEqual(self.ev("transcript")[0]["pause_s"], 1.19)

    async def test_reply_merged_when_he_goes_on_before_audio(self):
        global PLAY_S
        self.client.turns[:] = [text_turn("Первый ответ. "), text_turn("Общий ответ. ")]
        self.tr.texts = ["Глянь логи."]
        slow = asyncio.Event()

        async def slow_speech(text, voice):  # TTS not ready yet when he goes on
            await slow.wait()
            SPOKEN.append(text)
            return wav("say_s.wav"), PLAY_S

        with mock.patch.object(tts, "speech_file", slow_speech):
            await self.say(quiet=0.7)
            await self.wait_for(lambda: len(self.client.calls) == 1)
            self.tr.texts = ["И релиз тоже."]
            await self.feed(0.6, 6000)  # he continues before any audio
            await self.wait_for(lambda: self.ev("merged"))
            slow.set()
            await self.feed(0.8, 100)
            await self.wait_for(lambda: len(self.client.calls) == 2)
        await self.wait_for(lambda: "Общий ответ." in SPOKEN)
        await asyncio.sleep(0.2)
        plays = [x for x in self.be.log if x[0] == "play" and x[1].startswith("say_")]
        self.assertEqual(len(plays), 1)  # "Первый ответ." was synthesized but never played
        self.assertEqual(self.user_texts(), ["Глянь логи. И релиз тоже."])


class BargeInTest(CallTest):
    def plays(self):
        return [x for x in self.be.log if x[0] == "play" and x[1].startswith("say_")]

    async def test_he_talks_over_it_finishes_sentence_then_listens(self):
        self.client.turns[:] = [text_turn("Первая фраза. ", "Вторая фраза. ", "Третья фраза. "), text_turn("Понял. ")]
        await self.say(quiet=0.7)
        await self.wait_for(lambda: self.svc.call.speaking)
        await asyncio.sleep(0.1)
        self.tr.texts = ["Слушай, давай лучше про релиз."]
        await self.feed(0.5, 6000)  # he talks over the bot (short of the hard limit)
        self.assertTrue(self.ev("barge_in"))
        self.assertNotIn(("stop", TARGET), self.be.log)  # the current sentence is not chopped
        await self.feed(0.8, 100)
        await self.wait_for(lambda: len(self.client.calls) == 2)
        await self.wait_for(lambda: "Понял." in SPOKEN)
        await asyncio.sleep(PLAY_S + 0.2)
        self.assertEqual(len(self.plays()), 2)  # first sentence (to its end), then the new answer
        cut = self.svc.call.brain.messages[1]["content"][0]["text"]
        self.assertIn("Первая фраза.", cut)
        self.assertNotIn("Вторая", cut)
        self.assertIn("остаток", cut)
        self.assertEqual(self.user_texts()[-1], "Слушай, давай лучше про релиз.")  # said during playback, kept

    async def test_long_speech_over_it_stops_at_once(self):
        global PLAY_S
        self.client.turns[:] = [text_turn("Очень длинная первая фраза. ", "Вторая. "), text_turn("Ок. ")]
        with mock.patch(f"{__name__}.PLAY_S", 3.0):
            await self.say(quiet=0.7)
            await self.wait_for(lambda: self.svc.call.speaking)
            self.tr.texts = ["Да погоди ты, я говорю про другое вообще."]
            t0 = time.time()
            await self.feed(1.7, 6000)
            self.assertIn(("stop", TARGET), self.be.log)
            self.assertLess(time.time() - t0, 2.0)
            await self.feed(0.8, 100)
            await self.wait_for(lambda: len(self.client.calls) == 2)
        cut = self.svc.call.brain.messages[1]["content"][0]["text"]
        self.assertIn("перебил тебя на: Очень длинная первая фраза.", cut)
        self.assertTrue(self.ev("barge_latency"))

    async def test_stop_word_stops_at_once(self):
        self.client.turns[:] = [text_turn("Первая фраза. ", "Вторая фраза. "), text_turn("Молчу. ")]
        with mock.patch(f"{__name__}.PLAY_S", 3.0):
            await self.say(quiet=0.7)
            await self.wait_for(lambda: self.svc.call.speaking)
            self.tr.texts = ["Стоп."]
            await self.feed(0.4, 6000)
            await self.feed(0.4, 100)  # pause: early transcript "Стоп." -> stop now
            await self.wait_for(lambda: ("stop", TARGET) in self.be.log, timeout=1)

    async def test_lone_aga_resumes(self):
        self.client.turns[:] = [text_turn("Первая фраза. ", "Вторая фраза. ")]
        await self.say(quiet=0.7)
        await self.wait_for(lambda: self.svc.call.speaking)
        self.tr.texts = ["Mm-hmm."]
        await self.feed(0.4, 6000)
        await self.wait_for(lambda: self.ev("barge_in"))
        await self.feed(0.8, 100)
        await self.wait_for(lambda: self.ev("barge_resumed"))
        await self.wait_for(lambda: len(self.plays()) >= 2)
        self.assertEqual(len(self.client.calls), 1)  # "угу" was not sent to the brain
        self.assertEqual(self.ev("transcript")[-1]["text"], "Угу.")
        self.assertNotIn(("stop", TARGET), self.be.log)

    async def test_short_noise_does_not_cut(self):
        self.client.turns[:] = [text_turn("Первая фраза. ")]
        await self.say(quiet=0.7)
        await self.wait_for(lambda: self.svc.call.speaking)
        await self.feed(0.06, 8000)  # click
        await self.feed(0.2, 100)
        self.assertFalse(self.ev("barge_in"))


class FillerAndByeTest(CallTest):
    async def test_lone_filler_not_answered_unless_asked(self):
        self.client.turns[:] = [text_turn("Норм, а у тебя как? "), text_turn("Ну и отлично. ")]
        self.tr.texts = ["Mm-hmm."]
        await self.say(quiet=0.9)
        await self.wait_for(lambda: self.ev("transcript"))
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.client.calls), 0)
        self.tr.texts = ["Как дела?"]
        await self.say(quiet=0.9)
        await self.wait_for(lambda: SPOKEN)
        await asyncio.sleep(1.0)
        self.tr.texts = ["Ага."]  # now it answers our question
        await self.say(quiet=0.9)
        await self.wait_for(lambda: len(self.client.calls) == 2)

    async def test_goodbye_hangs_up_after_reply(self):
        self.client.turns[:] = [text_turn("Давай, пока. ")]
        self.tr.texts = ["Дай отбой мне, ну вот сейчас."]
        await self.say(quiet=0.9)
        await self.wait_for(lambda: self.svc.call is None, timeout=5)
        self.assertEqual(SPOKEN, ["Давай, пока."])
        self.assertEqual(self.ev("call_ended")[-1]["reason"], "bot_hangup")
        self.assertIn(("leave", TARGET), self.be.log)

    async def test_hang_up_tool(self):
        self.client.turns[:] = [tool_turn("Ок, на связи.", "hang_up")]
        self.tr.texts = ["Ну всё, мне бежать надо, созвонимся позже как-нибудь."]
        await self.say(quiet=0.9)
        await self.wait_for(lambda: self.svc.call is None, timeout=5)
        self.assertEqual(self.ev("call_ended")[-1]["reason"], "bot_hangup")
        self.assertIn("hang_up", [t["name"] for t in self.client.calls[0]["tools"]])


class MonologueTest(CallTest):
    cfg_kw = {"max_utt_s": 1.0}

    async def test_long_monologue_answered_once(self):
        self.client.turns[:] = [text_turn("Понял тебя. ")]
        self.tr.texts = ["кусок"]
        await self.feed(0.3, 100)
        await self.feed(2.5, 6000)  # cut at 1 s twice: pieces kept, not answered
        await asyncio.sleep(0.1)
        self.assertEqual(len(self.client.calls), 0)
        await self.feed(1.5, 100)
        await self.wait_for(lambda: len(self.client.calls) == 1)
        self.assertEqual(self.user_texts()[0].count("кусок"), 3)


if __name__ == "__main__":
    unittest.main()


class PersonaTest(unittest.IsolatedAsyncioTestCase):
    def test_gender_follows_voice(self):
        from tgcaller.brain import system_prompt
        self.assertEqual(Config(1, "h", "me", "silero:eugene").gender, "male")
        self.assertEqual(Config(1, "h", "me", "silero:xenia").gender, "female")
        self.assertEqual(Config(1, "h", "me", "silero:xenia", persona_gender="male").gender, "male")
        self.assertIn("мужском роде", system_prompt("male"))
        self.assertNotIn("женском роде", system_prompt("male"))
        self.assertIn("женском роде", system_prompt("female"))
        self.assertIn("не придумывай статус", system_prompt())

    async def test_brain_does_not_repeat_itself(self):
        client = FakeClient(text_turn("По статусам ничего конкретного не висит. ", "Спроси что-нибудь."),
                            text_turn("Ну я ж говорю. ", "По статусам ничего конкретного не висит. ", "Что ещё?"),
                            text_turn("Тесты прошли, там все зелёные, можно релизить. ", "Го дальше."))
        b = Brain(client=client)
        out = []

        async def on_s(s):
            out.append(s)

        async def on_t(_):
            pass

        await b.respond("что там висит?", on_s, on_t)
        out.clear()
        await b.respond("так что висит?", on_s, on_t)
        self.assertEqual(out, ["Ну я ж говорю.", "Что ещё?"])  # the same statement is not said twice
        b.note("Тесты прошли, все зелёные, можно релизить.")  # the session said it into the call
        out.clear()
        await b.respond("а тесты?", on_s, on_t)
        self.assertEqual(out, ["Го дальше."])

    async def test_dropped_turn_does_not_count_as_said(self):
        client = FakeClient(text_turn("Сейчас всё подробно расскажу тебе. "), text_turn("Сейчас всё подробно расскажу тебе. "))
        b = Brain(client=client)
        snap = b.snapshot()

        async def on_s(s):
            pass

        async def on_t(_):
            pass

        await b.respond("расскажи", on_s, on_t)
        b.restore(snap)  # speculative turn dropped: never spoken
        out = []

        async def on_s2(s):
            out.append(s)

        await b.respond("расскажи", on_s2, on_t)
        self.assertEqual(out, ["Сейчас всё подробно расскажу тебе."])


class BargeLiveFixTest(CallTest):
    """Live 2026-12-19 03:06: he could not cut in with short bursts; long /say paragraphs played on."""

    def plays(self):
        return [x for x in self.be.log if x[0] == "play" and x[1].startswith("say_")]

    async def test_say_paragraph_is_chunked(self):
        await self.svc.say("Слушай, я тут посмотрел логи на сервере, и там короче такая ситуация: билд упал на "
                           "тестах потому что кто-то поменял конфиг и забыл обновить фикстуры. Ща поправлю.")
        await self.wait_for(lambda: len(self.plays()) >= 4, timeout=6)

    async def test_long_chunk_stops_within_soft_max(self):
        self.client.turns[:] = [text_turn("Первая фраза. ", "Вторая фраза. ")]
        with mock.patch(f"{__name__}.PLAY_S", 4.0):
            await self.say(quiet=0.7)
            await self.wait_for(lambda: self.svc.call.speaking)
            self.tr.texts = ["Э-э-э."]
            t0 = time.time()
            await self.feed(0.3, 6000)
            await self.feed(0.3, 100)
            await self.feed(0.2, 6000)
            await self.wait_for(lambda: ("stop", TARGET) in self.be.log, timeout=1.5)
            self.assertLess(time.time() - t0, 1.1)  # ~0.12 s onset + 0.7 s, not the whole 4 s chunk

    async def test_short_bursts_with_words_never_resume(self):
        self.client.turns[:] = [text_turn("Первая фраза. ", "Вторая фраза. ", "Третья фраза. "), text_turn("Понял. ")]
        await self.say(quiet=0.7)
        await self.wait_for(lambda: self.svc.call.speaking)
        n0 = len(self.plays())
        self.tr.texts = ["Нет, не получается."]
        for _ in range(3):  # bursts with short gaps
            await self.feed(0.35, 6000)
            await self.feed(0.3, 100)
        await self.feed(1.0, 100)
        await asyncio.sleep(1.0)
        self.assertFalse(self.ev("barge_resumed"))
        later = [x for x in self.plays()[n0:]]
        self.assertTrue(all("Вторая" not in s for s in SPOKEN[1:2]) or len(later) <= 2)
        await self.wait_for(lambda: len(self.client.calls) == 2)  # he is answered instead

    async def test_net_net_stops_while_he_talks(self):
        self.client.turns[:] = [text_turn("Первая очень длинная фраза. ", "Вторая. ")]
        with mock.patch(f"{__name__}.PLAY_S", 4.0), mock.patch.object(self.svc.cfg, "barge_soft_max_s", 3.0):
            await self.say(quiet=0.7)
            await self.wait_for(lambda: self.svc.call.speaking)
            self.tr.texts = ["Нет, нет, нет."]
            t0 = time.time()
            await self.feed(0.7, 6000)  # no pause at all
            await self.wait_for(lambda: ("stop", TARGET) in self.be.log, timeout=1)
            self.assertLess(time.time() - t0, 1.0)

    async def test_noise_without_words_resumes(self):
        self.client.turns[:] = [text_turn("Первая фраза. ", "Вторая фраза. ")]
        await self.say(quiet=0.7)
        await self.wait_for(lambda: self.svc.call.speaking)
        self.tr.texts = [""]
        await self.feed(0.35, 6000)
        await self.feed(1.6, 100)  # frames keep coming in a call
        await self.wait_for(lambda: self.ev("barge_resumed"), timeout=3)
