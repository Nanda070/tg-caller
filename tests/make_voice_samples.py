"""Voice samples for choosing the TTS (recordings/samples/*.wav) + latency + a pronunciation check.

For every voice: the same call-like phrases, synthesized warm; we log the time to synthesize the first short
sentence (= first-audio cost of TTS), and run the result back through GigaAM to catch broken stress/words
(round-trip WER, lower = clearer). Naturalness itself needs ears: listen to the files.

Run:  .venv\\Scripts\\python.exe tests\\make_voice_samples.py [spec ...]
"""
from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.bench_asr import wer  # noqa: E402
from tgcaller import stt, voices  # noqa: E402

OUT = ROOT / "recordings" / "samples"
PHRASES = [
    "Слушаю.",
    "Привет! Да норм всё, чем займёмся?",
    "Ок, кидаю в сессию, сейчас глянет.",
    "Слушай, я глянул логи: там упал билд на тестах, сейчас поправлю и закину пулл реквест.",
    "Хз, по-моему это баг в настройках. Повтори, что сделать?",
]
DEFAULT = ["silero:eugene", "silero:aidar", "silero:xenia", "silero:baya", "silero:kseniya",
           "silero4:eugene", "silero4:xenia",
           "piper:dmitri", "piper:denis", "piper:ruslan", "piper:irina",
           "vosk:0", "vosk:1", "vosk:2", "vosk:3", "vosk:4",
           "edge:ru-RU-DmitryNeural", "edge:ru-RU-SvetlanaNeural"]
SPEED = 1.1


async def edge(text: str, voice: str) -> tuple[np.ndarray, int, float]:
    import edge_tts

    t = time.time()
    tmp = OUT / "_edge.mp3"
    await edge_tts.Communicate(text, voice, rate="+15%").save(str(tmp))
    dt = time.time() - t
    pcm = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(tmp), "-f", "s16le", "-ar", "24000", "-ac", "1", "pipe:1"],
                         capture_output=True, check=True).stdout
    tmp.unlink()
    return np.frombuffer(pcm, np.int16), 24000, dt


def to16k(pcm: np.ndarray, sr: int) -> np.ndarray:
    x = pcm.astype(np.float32) / 32768
    t = np.arange(0, len(x) / sr, 1 / 16000)
    return np.interp(t, np.arange(len(x)) / sr, x).astype(np.float32)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    specs = sys.argv[1:] or DEFAULT
    asr = stt.OnnxTranscriber("gigaam-v4-e2e-rnnt", "cpu")
    asr.load()
    rows = []
    for spec in specs:
        eng_name, voice = voices.parse_spec(spec)
        try:
            if eng_name == "edge":
                synth = lambda s, v=voice: asyncio.run(edge(s, v))  # noqa: E731
                load_s = 0.0
            else:
                eng = voices.get_engine(spec, SPEED)
                t = time.time()
                eng.load()
                load_s = time.time() - t
                synth = lambda s, e=eng: voices.timed_synth(e, s)  # noqa: E731
            parts, times, errs, words, sr = [], [], 0, 0, 24000
            for p in PHRASES:
                pcm, sr, dt = synth(p)
                times.append(dt)
                parts.append(pcm)
                e, n = wer(p, asr.transcribe(to16k(pcm, sr)))
                errs, words = errs + e, words + n
            gap = np.zeros(int(sr * 0.5), np.int16)
            audio = np.concatenate([x for p in parts for x in (p, gap)])
            fname = spec.replace(":", "_").replace("ru-RU-", "")
            voices.write_wav(OUT / f"{fname}.wav", audio, sr)
            dur = sum(len(p) for p in parts) / sr
            rows.append((spec, times[0], float(np.mean(times)), sum(times) / dur, errs / words, load_s))
            print(f"{spec}: first {times[0]*1000:.0f} ms, mean {np.mean(times)*1000:.0f} ms, RTF {sum(times)/dur:.3f}, "
                  f"round-trip WER {errs/words*100:.0f}%, load {load_s:.1f}s", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"!! {spec}: {type(e).__name__}: {e}", flush=True)
    print("\n| голос | первый звук (короткая фраза) | средн. на фразу | RTF | WER обратного распознавания | загрузка |")
    print("|:---|---:|---:|---:|---:|---:|")
    for spec, f, m, rtf, w, ld in rows:
        print(f"| {spec} | {f*1000:.0f} ms | {m*1000:.0f} ms | {rtf:.3f} | {w*100:.0f}% | {ld:.1f} s |")


if __name__ == "__main__":
    main()
