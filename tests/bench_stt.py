"""Manual benchmark: edge-tts Russian sample -> 48k PCM -> VAD -> faster-whisper (WHISPER_MODEL, default medium).
Run: uv run python tests/bench_stt.py   (needs network once for edge-tts and the model download)"""
import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tgcaller import tts  # noqa: E402
from tgcaller.stt import Transcriber  # noqa: E402
from tgcaller.vad import Segmenter  # noqa: E402

TEXT = "Привет! Запусти тесты и сделай коммит в ветку main, пожалуйста."


def rss_mb() -> float:
    out = subprocess.run(["tasklist", "/FI", f"PID eq {os.getpid()}", "/FO", "CSV", "/NH"], capture_output=True, text=True).stdout
    return int(out.split('","')[4].replace(" K", "").replace(",", "").replace("\xa0", "").replace('"', "").strip().split()[0]) / 1024


async def main():
    mp3 = await tts.synthesize(TEXT, "ru-RU-DmitryNeural", Path("recordings/bench.mp3"))
    pcm = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(mp3), "-f", "s16le", "-ar", "48000", "-ac", "1", "pipe:1"],
                         capture_output=True, check=True).stdout
    sil = bytes(48000 * 2 * 2)  # 2 s of silence
    stream = sil + pcm + sil
    print("pcm seconds:", len(pcm) / 96000)
    seg = Segmenter(48000, 1)
    utts = []
    for i in range(0, len(stream), 1920):  # 20 ms chunks like a call would give
        utts += seg.push(stream[i:i + 1920])
    print("utterances:", [round(len(u) / 16000, 2) for u in utts])
    print("idle RSS before model: %.0f MB" % rss_mb())
    tr = Transcriber(os.getenv("WHISPER_MODEL", "medium"), int(os.getenv("WHISPER_THREADS", "8")))
    t = time.time(); tr.load(); print("model load: %.1f s" % (time.time() - t))
    print("RSS with model: %.0f MB" % rss_mb())
    for _ in range(2):
        t = time.time(); text = tr.transcribe(utts[-1]); print("transcribe %.1fs audio: %.2f s -> %r" % (len(utts[-1]) / 16000, time.time() - t, text))
    tr.unload()
    import gc; gc.collect(); time.sleep(1)
    print("RSS after unload: %.0f MB" % rss_mb())

asyncio.run(main())

