"""Turn-taking timings with the real recognizer and voice (no Telegram, no LLM: the brain is a stub that answers
at once, so the numbers are what turn-taking + STT + TTS add; Haiku adds ~0.6 s to the first audio on top).

  end of turn, finished phrase  : his last sound -> transcript, and -> first audio
  end of turn, unfinished phrase: same (should wait ~eot_unfinished_s)
  barge-in soft                  : his voice starts over the bot -> noticed (the bot finishes the sentence)
  barge-in hard                 : he says "стоп" over the bot -> stop_playback() called (service side; the real
                                  py-tgcalls stop time is logged in a live call: "звук остановлен за")

Run:  .venv\\Scripts\\python.exe tests\\bench_turntaking.py [voice]
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.test_brain import FakeClient, text_turn  # noqa: E402
from tgcaller import config as tgconfig, service, tts, voices  # noqa: E402
from tgcaller.backend import ANSWERED, Backend  # noqa: E402
from tgcaller.brain import Brain  # noqa: E402
from tgcaller.config import load_config  # noqa: E402

UID = 7


class Be(Backend):
    def __init__(self):
        self.plays, self.stops, self._h = [], [], None

    async def start(self): ...
    async def stop(self): ...
    async def resolve(self, target): return UID
    async def place_call(self, uid, wav, timeout): return ANSWERED
    async def accept_call(self, uid, wav): ...
    async def start_record(self, uid): ...
    async def leave(self, uid): ...
    async def decline(self, uid, busy): ...
    async def send_text(self, uid, text): ...

    async def play(self, uid, audio):
        self.plays.append((time.time(), Path(audio).name))
        self._h = asyncio.get_event_loop().call_later(tts.duration(Path(audio)), self.on_stream_end, uid)

    async def stop_playback(self, uid):
        self.stops.append(time.time())
        if self._h:
            self._h.cancel()


def to_frames(x16: np.ndarray):
    x48 = np.repeat(x16, 3)
    pcm = (x48 * 32767 * 0.8).clip(-32768, 32767).astype("<i2").tobytes()
    return [pcm[i:i + 1920] for i in range(0, len(pcm), 1920)]


def quiet(sec):
    rng = np.random.default_rng(1)
    return rng.normal(0, 0.002, int(16000 * sec)).astype(np.float32)


async def feed(be, frames):
    t0 = time.perf_counter()
    for k, f in enumerate(frames):
        be.on_frame(UID, f)
        await asyncio.sleep(max(0.0, t0 + (k + 1) * 0.02 - time.perf_counter()))


def synth16(eng, text):
    pcm, sr = eng.render(text)
    x = pcm.astype(np.float32) / 32768
    t = np.arange(0, len(x) / sr, 1 / 16000)
    return np.interp(t, np.arange(len(x)) / sr, x).astype(np.float32)


async def main(voice: str | None) -> None:
    tgconfig.LOG_FILE = ROOT / "recordings" / "bench" / "turntaking.log"
    (ROOT / "recordings" / "bench").mkdir(parents=True, exist_ok=True)
    tgconfig.setup_logging()
    cfg = load_config(need_api=False)
    cfg.fast_mode = True
    cfg.voice = voice or cfg.voice
    cfg.backchannel_after_s = 0
    speaker = voices.get_engine("silero5:xenia")  # "his" voice: a different speaker than the bot
    speaker.load()
    words = ["тестами", "релизом", "сборкой", "логами", "сервером", "плагинами", "агентами", "звонками", "ветками",
             "доками", "фичами", "багами", "фиксами", "конфигом", "ключами", "голосом", "очередью", "кешем", "сетью",
             "диском"]  # different every turn: the brain skips repeats
    client = FakeClient(*[text_turn(f"Ага, понял тебя, сейчас всё подробно расскажу, что там у нас с {w} происходит. ",
                                    f"Сейчас сделаю с {w}, это быстро. ", f"И потом скажу про {w}.")
                          for w in words])
    tmp = Path(tempfile.mkdtemp())
    from tgcaller import brain as brain_mod
    with mock.patch.object(service, "STATE_FILE", tmp / "s.json"), mock.patch.object(service, "RUN_DIR", tmp), \
            mock.patch.object(brain_mod, "is_repeat", lambda *a, **k: False):  # the stub says the same every turn
        be = Be()
        svc = service.Service(cfg, be, brain_factory=lambda: Brain(client=client))
        await svc.start()
        await asyncio.to_thread(svc.tr.load)
        await asyncio.sleep(2)
        await svc._on_incoming(UID)
        q = svc.hub.subscribe()
        res = {}
        cases = [("finished", "Слушай, глянь логи на сервере."), ("unfinished", "Слушай, я тут подумал, и"),
                 ("finished", "Запусти тесты пожалуйста."), ("unfinished", "Короче, там надо поправить, потому что")]
        for kind, text in cases:
            audio = synth16(speaker, text)
            n0 = len(be.plays)
            tail = len(audio) - int(np.nonzero(np.abs(audio) > 0.02 * np.max(np.abs(audio)))[0][-1])
            await feed(be, to_frames(np.concatenate([quiet(0.4), audio])))
            t_end = time.time() - tail / 16000  # his last sound, not the end of the file
            await feed(be, to_frames(quiet(0.2)))
            got_tr = got_play = None
            deadline = time.time() + 6
            pending = asyncio.ensure_future(feed(be, to_frames(quiet(3.0))))
            while time.time() < deadline and got_play is None:
                try:
                    ev = await asyncio.wait_for(q.get(), 0.05)
                    if ev["type"] == "transcript" and got_tr is None:
                        got_tr = time.time() - t_end
                        print(f"  {kind}: heard {ev['text']!r}")
                except asyncio.TimeoutError:
                    pass
                if len(be.plays) > n0:
                    got_play = be.plays[n0][0] - t_end
            await pending
            res.setdefault(kind, []).append((got_tr, got_play))
            print(f"  -> his last sound to transcript {got_tr}s, to first audio {got_play}s")
            while svc.call.speaking or not svc.call.say_q.empty():
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.5)
        # barge-in: he talks over a long reply. Soft: onset -> the bot finishes its sentence and drops the rest.
        # Hard: a stop word ("стоп") -> stop_playback() at once.
        bar = {"soft": [], "hard": []}
        for kind, phrase in [("soft", "Слушай, а релиз?"), ("hard", "Нет, нет, нет, нет.")] * 2:
            audio = synth16(speaker, "Запусти тесты пожалуйста.")
            await feed(be, to_frames(np.concatenate([quiet(0.4), audio, quiet(1.4)])))
            for _ in range(500):
                if svc.call.speaking:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.3)
            over = synth16(speaker, phrase)
            lead = int(np.argmax(np.abs(over) > 0.02 * np.max(np.abs(over))))  # Silero's leading silence
            q2 = svc.hub.subscribe()
            n = len(be.stops)
            t_start = time.time() + lead / 16000
            await feed(be, to_frames(np.concatenate([over, quiet(2.5)])))
            evs = []
            while not q2.empty():
                evs.append(q2.get_nowait())
            svc.hub.unsubscribe(q2)
            soft = [e["ts"] for e in evs if e["type"] == "barge_in" and e.get("mode") == "soft"]
            if kind == "soft" and soft:
                bar["soft"].append(soft[0] - t_start)
            if kind == "hard" and len(be.stops) > n:
                bar["hard"].append(be.stops[n] - t_start)
            while svc.call.speaking or not svc.call.say_q.empty() or svc.call.brain_busy:
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.5)
        await svc.hangup()
    print(f"\nvoice {cfg.voice}, silence_s {cfg.silence_s}, eot_unfinished_s {cfg.eot_unfinished_s}, "
          f"barge_min_s {cfg.barge_min_s}")
    for kind, v in res.items():
        tr = [a for a, _ in v if a is not None]
        pl = [b for _, b in v if b is not None]
        print(f"{kind}: to transcript {np.mean(tr):.2f}s, to first audio {np.mean(pl):.2f}s (n={len(v)})")
    for kind, v in bar.items():
        if v:
            what = "onset noticed (bot finishes its sentence)" if kind == "soft" else "'стоп' -> playback stopped"
            print(f"barge-in {kind}: his voice start -> {what}: {np.mean(v)*1000:.0f} ms (n={len(v)})")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else None))
