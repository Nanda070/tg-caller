"""Light mode: first reply when the models are not loaded yet (call starts -> he talks at once).
Stub brain (instant), real GigaAM + Silero. Disk cache is usually warm (models read recently); after a reboot
add a few seconds.  Run:  .venv\\Scripts\\python.exe tests\\bench_cold.py [voice]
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
from tests.bench_turntaking import UID, Be, feed, quiet, synth16, to_frames  # noqa: E402
from tests.test_brain import FakeClient, text_turn  # noqa: E402
from tgcaller import config as tgconfig, lang, service, voices  # noqa: E402
from tgcaller.brain import Brain  # noqa: E402
from tgcaller.config import load_config  # noqa: E402


async def main(voice):
    tgconfig.LOG_FILE = ROOT / "recordings" / "bench" / "cold.log"
    tgconfig.setup_logging()
    cfg = load_config(need_api=False)
    cfg.fast_mode, cfg.stt_resident, cfg.voice = True, False, voice or cfg.voice
    speaker = voices.get_engine("silero5:xenia")
    speaker.load()
    audio = synth16(speaker, lang.t("bench.cold_audio"))  # short: the worst case, models still loading
    tail = len(audio) - int(np.nonzero(np.abs(audio) > 0.02 * np.max(np.abs(audio)))[0][-1])
    tmp = Path(tempfile.mkdtemp())
    with mock.patch.object(service, "STATE_FILE", tmp / "s.json"), mock.patch.object(service, "RUN_DIR", tmp):
        be = Be()
        svc = service.Service(cfg, be, brain_factory=lambda: Brain(client=FakeClient(text_turn(lang.t("bench.cold_reply") + " "))))
        await svc.start()
        await asyncio.sleep(1)
        print("loaded at start:", svc.tr.loaded)
        t_call = time.time()
        await svc._on_incoming(UID)
        await feed(be, to_frames(np.concatenate([quiet(0.3), audio])))
        t_end = time.time() - tail / 16000
        pend = asyncio.ensure_future(feed(be, to_frames(quiet(25))))
        while not any(n.startswith("say_") for _, n in be.plays) and time.time() - t_end < 25:
            await asyncio.sleep(0.02)
        first = next(t for t, n in be.plays if n.startswith("say_"))
        filler = [t for t, n in be.plays if n.startswith("keep_")][1:2]  # [0] is the greeting
        pend.cancel()
        print(f"voice {cfg.voice}: call start -> his last sound {t_end - t_call:.2f}s")
        if filler:
            print(f"  'loading filler' {filler[0] - t_end:.2f}s after his last sound")
        print(f"  first reply audio {first - t_end:.2f}s after his last sound "
              f"({first - t_call:.2f}s after the call started); stub brain, Haiku adds ~0.6 s")
        await svc.hangup()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else None))
