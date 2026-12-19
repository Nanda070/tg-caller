"""Voice samples v2: buddy-style lines, all free local voices, numbers that stand in for "lively / human".

For every voice spec: recordings/samples/v2/<spec>.wav with the same lines, and a table:
  first   - TTS time of the first short phrase (first-audio cost), warm
  syl/s   - speaking rate, syllables per second of speech (normal Russian talk ~4.5-5.5; >6 sounds rushed)
  F0 st   - intonation range: std of pitch in semitones (flat robot ~1.5, lively speech 3+)
  WER     - round-trip pronunciation check (GigaAM on CPU), lower = clearer, stress errors show up here
Naturalness itself needs ears: listen to the files.

Run:  .venv\\Scripts\\python.exe tests\\make_voice_samples_v2.py [--rate -5%] [spec ...]
"""
from __future__ import annotations

import re
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.bench_asr import wer  # noqa: E402
from tgcaller import stt, voices  # noqa: E402
from tgcaller.speechtext import speakable  # noqa: E402

OUT = ROOT / "recordings" / "samples" / "v2"
FIRST = "Угу, слушаю."
LINES = [
    "Здорово! Да норм всё, чё как сам?",
    "Слушай, короче, глянул логи: билд упал на тестах. Ща поправлю и закину пиар.",
    "Хз, братан, по-моему это баг в настройках. Повтори, что сделать?",
]
DEFAULT = (["silero:aidar", "silero:eugene", "silero:baya", "silero:kseniya", "silero:xenia", "silero5:eugene",
            "silero5:aidar"]
           + [f"silerocis:{v}" for v in ("dmitriy", "igor", "roman", "alexandr", "eduard", "bogdan", "marat",
                                         "ekaterina", "oksana", "vika")]
           + ["piper:dmitri", "piper:ruslan", "piper:denis"])
VOWELS = re.compile(r"[аеёиоуыэюяАЕЁИОУЫЭЮЯ]")


def to16k(pcm: np.ndarray, sr: int) -> np.ndarray:
    x = pcm.astype(np.float32) / 32768
    t = np.arange(0, len(x) / sr, 1 / 16000)
    return np.interp(t, np.arange(len(x)) / sr, x).astype(np.float32)


def f0_track(x: np.ndarray, sr: int = 16000) -> np.ndarray:
    """Plain autocorrelation pitch per 40 ms frame, 70-350 Hz, voiced frames only."""
    n, hop = int(0.04 * sr), int(0.01 * sr)
    lo, hi = int(sr / 350), int(sr / 70)
    out = []
    thr = 0.02 * np.max(np.abs(x)) if len(x) else 0
    for i in range(0, len(x) - n, hop):
        f = x[i:i + n] - np.mean(x[i:i + n])
        if np.sqrt(np.mean(f ** 2)) < thr:
            continue
        ac = np.correlate(f, f, "full")[n - 1:]
        if ac[0] <= 0:
            continue
        lag = lo + int(np.argmax(ac[lo:hi]))
        if ac[lag] / ac[0] > 0.5:
            out.append(sr / lag)
    return np.array(out)


def speech_s(x: np.ndarray, sr: int = 16000) -> float:
    """Seconds of non-silent audio (20 ms frames above 3% of peak)."""
    n = int(0.02 * sr)
    if not len(x):
        return 0.0
    thr = 0.03 * np.max(np.abs(x))
    fr = [np.sqrt(np.mean(x[i:i + n] ** 2)) > thr for i in range(0, len(x) - n, n)]
    return sum(fr) * 0.02


def main() -> None:
    args = sys.argv[1:]
    rate = "+0%"
    if args[:1] == ["--rate"]:
        rate, args = args[1], args[2:]
    speed = voices.rate_to_speed(rate)
    specs = args or DEFAULT
    OUT.mkdir(parents=True, exist_ok=True)
    asr = stt.OnnxTranscriber("gigaam-v4-e2e-rnnt", "cpu")
    asr.load()
    rows = []
    for spec in specs:
        try:
            eng = voices.get_engine(spec, speed)
            t = time.time()
            eng.load()
            load_s = time.time() - t
            _, sr, first = voices.timed_synth(eng, FIRST)
            _, sr, first = voices.timed_synth(eng, FIRST)  # warm
            parts, errs, words, syl, sp, f0s = [], 0, 0, 0, 0.0, []
            for line in LINES:
                pcm, sr, _ = voices.timed_synth(eng, speakable(line))
                parts.append(pcm)
                x = to16k(pcm, sr)
                e, n = wer(line.replace("пиар", "пиар"), asr.transcribe(x))
                errs, words = errs + e, words + n
                syl += len(VOWELS.findall(speakable(line)))
                sp += speech_s(x)
                f = f0_track(x)
                if len(f) > 10:
                    f0s.append(np.std(12 * np.log2(f / np.median(f))))
            gap = np.zeros(int(sr * 0.6), np.int16)
            audio = np.concatenate([x for p in parts for x in (p, gap)])
            tag = "" if rate in ("+0%", "0%") else "_" + rate.replace("%", "").replace("+", "p").replace("-", "m")
            voices.write_wav(OUT / f"{spec.replace(':', '_')}{tag}.wav", audio, sr)
            row = (spec, first, syl / max(sp, 0.1), float(np.mean(f0s)) if f0s else 0.0, errs / max(words, 1), load_s)
            rows.append(row)
            print(f"{spec}: first {first*1000:.0f} ms, {row[2]:.1f} syl/s, F0 {row[3]:.2f} st, WER {row[4]*100:.0f}%, "
                  f"load {load_s:.1f}s", flush=True)
            eng.unload()
        except Exception as e:  # noqa: BLE001
            print(f"!! {spec}: {type(e).__name__}: {e}", flush=True)
    print(f"\nrate {rate}\n| голос | первый звук | слогов/с | интонация F0 (полутона) | WER обратного распознавания | загрузка |")
    print("|:---|---:|---:|---:|---:|---:|")
    for spec, f, r, f0, w, ld in rows:
        print(f"| `{spec}` | {f*1000:.0f} мс | {r:.1f} | {f0:.2f} | {w*100:.0f}% | {ld:.1f} с |")


if __name__ == "__main__":
    main()
