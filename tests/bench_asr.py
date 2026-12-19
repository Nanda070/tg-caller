"""Manual STT benchmark: latency + word error rate on Russian call-like phrases (with English tech words).

Samples: edge-tts (two voices) -> phone-like channel (band-pass, Opus 16 kbit, light noise) -> 16 kHz float.
They are cached in recordings/bench/. Then every backend from STT_BACKENDS is loaded once (resident) and each
sample is transcribed 2x (2nd run = warm latency).

Run:  .venv\\Scripts\\python.exe tests\\bench_asr.py [backend ...]
Backends: fw:small fw:medium  gigaam-v3-e2e-rnnt@cpu gigaam-v3-e2e-rnnt@dml  whisper-turbo@dml ...
"""
from __future__ import annotations

import asyncio
import re
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tgcaller import stt  # noqa: E402

BENCH = ROOT / "recordings" / "bench"

PHRASES = [
    "Привет, как дела?",
    "Запусти тесты и сделай коммит в main.",
    "Глянь, что там с CI на последнем PR.",
    "Смёржи пулл реквест, если всё зелёное.",
    "Короче, в PhoeCord опять краш при запуске, глянь логи.",
    "Лан, го потом, я в катке.",
    "Кинь в дискорд, что релиз будет вечером.",
    "Проверь, задеплоился ли бот на сервер.",
    "Сколько сейчас открытых issues на гитхабе?",
    "Окей, давай, спасибо, пока.",
    "Слушай, а агент уже закончил с билдом или ещё висит?",
    "Хз, по-моему там баг в настройках, пофикси пожалуйста.",
]
VOICES = [("dm", "ru-RU-DmitryNeural", "+15%"), ("sv", "ru-RU-SvetlanaNeural", "+5%")]

# spelling variants that mean the same word (STT may write English terms in Cyrillic and vice versa)
ALIASES = {
    "pr": ["пиар", "пи ар", "пр", "пэ эр", "пул реквест"], "ci": ["си ай", "сиай", "си-ай", "ci/cd"],
    "main": ["мейн", "майн", "мэйн"], "phoecord": ["фоекорд", "фиокорд", "фокорд", "phoe cord", "фикорд", "фоукорд"],
    "issues": ["ишью", "ишьюс", "ишьюз", "иссуес", "ишшуз", "issue"], "пулл": ["пул"], "реквест": ["риквест"],
    "смержи": ["смерджи", "смёрджи", "смерж", "merge"], "лан": ["ладно"], "го": ["go"], "коммит": ["commit", "комит"],
    "хз": ["хэзэ", "хы зы", "хазе", "ха-зэ", "хазэ", "хазы", "ха зэ"], "окей": ["о'кей", "ок"], "дискорд": ["discord"], "гитхабе": ["github", "гитхаб"], "билдом": ["build", "билд"],
    "задеплоился": ["задеплоился", "задиплоился", "deploy"],
}


def norm(s: str) -> list[str]:
    s = s.lower().replace("ё", "е")
    for canon, alts in ALIASES.items():
        for a in sorted(alts, key=len, reverse=True):
            s = re.sub(rf"(?<!\w){re.escape(a.replace('ё', 'е'))}(?!\w)", canon, s)
    s = re.sub(r"[^\w\s]", " ", s)
    return s.split()


def wer(ref: str, hyp: str) -> tuple[int, int]:
    r, h = norm(ref), norm(hyp)
    d = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(h) + 1):
            cur = min(d[j] + 1, d[j - 1] + 1, prev + (r[i - 1] != h[j - 1]))
            prev, d[j] = d[j], cur
    return d[len(h)], len(r)


async def make_samples() -> list[tuple[str, np.ndarray]]:
    import edge_tts

    BENCH.mkdir(parents=True, exist_ok=True)
    out = []
    rng = np.random.default_rng(7)
    for i, text in enumerate(PHRASES):
        for tag, voice, rate in VOICES:
            raw = BENCH / f"s{i:02d}_{tag}.f32"
            if not raw.exists():
                mp3 = BENCH / f"s{i:02d}_{tag}.mp3"
                await edge_tts.Communicate(text, voice, rate=rate).save(str(mp3))
                # phone-ish: band-pass, Opus 16 kbit round trip (what Telegram does to voice), back to 16 kHz
                opus = BENCH / f"s{i:02d}_{tag}.opus"
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp3), "-af", "highpass=f=150,lowpass=f=6000",
                                "-ar", "48000", "-ac", "1", "-c:a", "libopus", "-b:a", "16k", str(opus)], check=True)
                pcm = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(opus), "-f", "f32le", "-ar", "16000", "-ac", "1",
                                      "pipe:1"], capture_output=True, check=True).stdout
                x = np.frombuffer(pcm, np.float32).copy()
                x += rng.normal(0, 0.004, len(x)).astype(np.float32)  # light line noise
                x.astype(np.float32).tofile(raw)
            out.append((text, np.fromfile(raw, np.float32)))
    return out


def run_backend(spec: str, samples) -> dict:
    tr = stt.make_transcriber_from_spec(spec)
    t = time.time()
    tr.load()
    load_s = time.time() - t
    errs = words = 0
    lat, rows = [], []
    for ref, audio in samples:
        tr.transcribe(audio)  # cold (first call per shape on GPU compiles kernels)
        t = time.time()
        hyp = tr.transcribe(audio)
        dt = time.time() - t
        e, n = wer(ref, hyp)
        errs, words = errs + e, words + n
        lat.append(dt)
        rows.append((dt, len(audio) / 16000, e, ref, hyp))
    name = tr.name
    tr.unload()
    return {"spec": name, "load_s": load_s, "wer": errs / words, "lat_mean": float(np.mean(lat)),
            "lat_max": float(np.max(lat)), "rows": rows}


def main() -> None:
    specs = sys.argv[1:] or ["fw:small", "gigaam-v3-e2e-rnnt@cpu", "gigaam-v3-e2e-rnnt@dml"]
    samples = asyncio.run(make_samples())
    print(f"{len(samples)} samples, {sum(len(a) for _, a in samples) / 16000:.0f} s audio")
    res = []
    for spec in specs:
        try:
            r = run_backend(spec, samples)
        except Exception as e:  # noqa: BLE001
            print(f"!! {spec}: {type(e).__name__}: {e}")
            continue
        res.append(r)
        print(f"\n== {spec}: load {r['load_s']:.1f}s, WER {r['wer']*100:.1f}%, latency mean {r['lat_mean']*1000:.0f} ms, "
              f"max {r['lat_max']*1000:.0f} ms")
        for dt, dur, e, ref, hyp in r["rows"]:
            if e:
                print(f"   {dt*1000:5.0f}ms {dur:.1f}s e={e}  {ref!r} -> {hyp!r}")
    print("\n| backend | WER | latency mean | max | load |")
    for r in res:
        print(f"| {r['spec']} | {r['wer']*100:.1f}% | {r['lat_mean']*1000:.0f} ms | {r['lat_max']*1000:.0f} ms | {r['load_s']:.1f} s |")


if __name__ == "__main__":
    main()
