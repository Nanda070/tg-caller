"""End-to-end latency without Telegram: real VAD + STT + brain (Haiku, needs ANTHROPIC_API_KEY in .env) + TTS.

A fake backend stands in for the call: phone-like samples (recordings/bench, made by bench_asr.py) are fed as
48 kHz frames in real time (20 ms each), and "play" is the moment the first reply file would go into the call.
The service logs/publishes `latency` = end of speech -> first audio (what the owner hears, minus the network
and ntgcalls' ffmpeg start, ~0.1 s).

Run:  .venv\\Scripts\\python.exe tests\\bench_pipeline.py [n_phrases]   (uses config.toml settings)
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
from tests.bench_asr import PHRASES, make_samples  # noqa: E402
from tgcaller import service, tts  # noqa: E402
from tgcaller.backend import ANSWERED, Backend  # noqa: E402
from tgcaller import config as tgconfig  # noqa: E402
from tgcaller.config import load_config  # noqa: E402

UID = 7


class TimingBackend(Backend):
    def __init__(self):
        self.plays: list[tuple[float, str]] = []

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
        dur = tts.duration(Path(audio))
        asyncio.get_event_loop().call_later(dur, self.on_stream_end, uid)


def frames(audio16k: np.ndarray, lead_s=0.6, tail_s=1.2):
    x = np.concatenate([np.zeros(int(16000 * lead_s), np.float32), audio16k, np.zeros(int(16000 * tail_s), np.float32)])
    x48 = np.repeat(x, 3)
    x48 += np.random.default_rng(1).normal(0, 0.002, len(x48)).astype(np.float32)
    pcm = (x48 * 32767).clip(-32768, 32767).astype("<i2").tobytes()
    for i in range(0, len(pcm), 1920):
        yield pcm[i:i + 1920]


async def main(n: int) -> None:
    tgconfig.LOG_FILE = ROOT / "recordings" / "bench" / "pipeline.log"  # not the live service's log
    tgconfig.setup_logging(verbose=False)
    cfg = load_config(need_api=False)
    tmp = Path(tempfile.mkdtemp())
    with mock.patch.object(service, "STATE_FILE", tmp / "s.json"), mock.patch.object(service, "RUN_DIR", tmp):
        be = TimingBackend()
        svc = service.Service(cfg, be)
        print(f"fast_mode={svc.fast} stt={cfg.stt_backend}:{cfg.stt_model}@{cfg.stt_device} voice={cfg.voice} "
              f"silence={cfg.silence_s} early={cfg.early_stt_s}")
        await svc.start()
        t = time.time()
        await asyncio.to_thread(svc.tr.load)
        print(f"STT ready in {time.time() - t:.1f}s ({svc.tr.name})")
        await asyncio.sleep(3)  # prewarm (TTS voice, API connection)
        samples = (await make_samples())[::2][:n]
        await svc._on_incoming(UID)
        lat = []
        q = svc.hub.subscribe()
        for ref, audio in samples:
            t0 = time.perf_counter()
            for k, f in enumerate(frames(audio)):
                be.on_frame(UID, f)
                await asyncio.sleep(max(0.0, t0 + (k + 1) * 0.02 - time.perf_counter()))
            got = None
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    ev = await asyncio.wait_for(q.get(), 1)
                except asyncio.TimeoutError:
                    continue
                if ev["type"] == "transcript":
                    print(f"  heard: {ev['text']!r}   (said: {ref!r})")
                if ev["type"] == "latency":
                    got = ev["seconds"]
                    break
            print(f"  -> end of speech to first audio: {got}s")
            if got is not None:
                lat.append(got)
            while svc.call and (svc.call.speaking or not svc.call.say_q.empty()):
                await asyncio.sleep(0.1)
            await asyncio.sleep(1.0)
        await svc.hangup()
        if lat:
            print(f"\nlatency: mean {np.mean(lat):.2f}s, median {np.median(lat):.2f}s, min {min(lat):.2f}s, "
                  f"max {max(lat):.2f}s over {len(lat)} phrases")


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 6))
