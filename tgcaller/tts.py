"""Speech synthesis for calls: local engines (Silero / Piper / Vosk, see voices.py) or edge-tts (cloud),
plus ffmpeg post-processing for outgoing-call audio (lead-in silence, repeats).

`voice` everywhere is a voice spec: "silero:eugene", "piper:dmitri", "vosk:2", "edge:ru-RU-DmitryNeural"
(a bare "ru-RU-...Neural" is edge, as in old configs).
"""
from __future__ import annotations

import asyncio
import hashlib
import itertools
import os
import subprocess
import time
import wave
from pathlib import Path

from . import voices
from .speechtext import speakable
from .config import TMP_DIR

_style = {"rate": "+0%", "pitch": "+0Hz"}
_rates: dict[str, str] = {}  # per-voice rate overrides
_engines: dict[str, voices.Engine] = {}
LEAD_S = 0.03  # a hair of silence so the first phoneme is not clipped when the stream starts
_seq = itertools.count(1)


def unique_stem(prefix: str) -> str:
    """A file stem no other render in this process (or another process) gets.

    time.time_ns() alone is not enough: on Windows it ticks every 15.6 ms, so the sentences of one reply, whose TTS
    starts in the same loop turn, got the same say_<ns>.wav and overwrote each other; the call then played one
    sentence several times and lost the others (live 2026-12-19)."""
    return f"{prefix}_{time.time_ns()}_{os.getpid()}_{next(_seq)}"


def set_style(rate: str, pitch: str, rates: dict | None = None) -> None:
    """Global prosody (from config): rate like '+15%' (all engines), pitch like '+2Hz' (edge only);
    `rates` = per-voice rate overrides {"silero:eugene": "-5%"}."""
    _style["rate"], _style["pitch"] = rate, pitch
    _rates.clear()
    _rates.update({k.strip().lower(): v for k, v in (rates or {}).items()})


def rate_for(voice: str) -> str:
    return _rates.get(voice.strip().lower(), _style["rate"])


def engine_for(voice: str) -> voices.Engine | None:
    """Local engine for a voice spec (cached, so the model stays loaded), or None for edge-tts."""
    name, v = voices.parse_spec(voice)
    if name == "edge":
        return None
    rate = rate_for(voice)
    key = f"{voice}|{rate}"
    eng = _engines.get(key)
    if eng is None:
        eng = _engines[key] = voices.get_engine(voice, voices.rate_to_speed(rate))
    return eng


def edge_voice(voice: str) -> str:
    name, v = voices.parse_spec(voice)
    return v if name == "edge" else "ru-RU-DmitryNeural"


async def warm(voice: str) -> float:
    """Load the local voice model now (service start), returns seconds. No-op for edge."""
    eng = engine_for(voice)
    if eng is None:
        return 0.0
    t = time.time()
    await asyncio.to_thread(eng.load)
    return time.time() - t


async def synthesize(text: str, voice: str, out: Path, rate: str | None = None, pitch: str | None = None) -> Path:
    """edge-tts to an mp3 file."""
    import edge_tts

    out.parent.mkdir(parents=True, exist_ok=True)
    await edge_tts.Communicate(text, edge_voice(voice), rate=rate or rate_for(voice),
                               pitch=pitch or _style["pitch"]).save(str(out))
    if not out.exists() or out.stat().st_size == 0:
        raise RuntimeError("empty edge-tts output")
    return out


async def render(text: str, voice: str, stem: str, lead: float = LEAD_S) -> tuple[Path, float]:
    """Text -> audio file in TMP_DIR. Local engines write a wav straight from memory (no ffmpeg)."""
    eng = engine_for(voice)
    if eng is None:
        path = await synthesize(text, voice, TMP_DIR / f"{stem}.mp3")
        return path, await asyncio.to_thread(duration, path)
    pcm, sr = await asyncio.to_thread(eng.render, speakable(text))
    if len(pcm) == 0:
        raise RuntimeError("empty TTS output")
    path = voices.write_wav(TMP_DIR / f"{stem}.wav", pcm, sr, lead_s=lead)
    return path, lead + len(pcm) / sr


def build_call_audio(speech: Path, repeat: int, out: Path, lead: float = 1.5, gap: float = 1.5) -> Path:
    """lead silence + speech, repeated `repeat` times with a gap -> one wav."""
    inputs = ["-f", "lavfi", "-t", str(lead), "-i", "anullsrc=r=48000:cl=mono"]
    n = 1
    for i in range(max(1, repeat)):
        if i:
            inputs += ["-f", "lavfi", "-t", str(gap), "-i", "anullsrc=r=48000:cl=mono"]
            n += 1
        inputs += ["-i", str(speech)]
        n += 1
    flt = "".join(f"[{i}:a]aresample=48000,aformat=channel_layouts=mono[a{i}];" for i in range(n))
    flt += "".join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[o]"
    cmd = ["ffmpeg", "-y", "-loglevel", "error", *inputs, "-filter_complex", flt, "-map", "[o]", str(out)]
    subprocess.run(cmd, check=True)
    return out


def duration(path: Path) -> float:
    path = Path(path)
    if path.suffix == ".wav":
        try:
            with wave.open(str(path), "rb") as w:
                return w.getnframes() / w.getframerate()
        except (wave.Error, EOFError):
            pass
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    )
    return float(r.stdout.strip())


async def prepare(text: str, voice: str, repeat: int) -> tuple[Path, float]:
    stamp = unique_stem("x")[2:]
    speech, _ = await render(text, voice, f"tts_{stamp}", lead=0.0)
    final = TMP_DIR / f"call_{stamp}.wav"
    await asyncio.to_thread(build_call_audio, speech, repeat, final)
    return final, await asyncio.to_thread(duration, final)


async def speech_file(text: str, voice: str) -> tuple[Path, float]:
    """Plain TTS of one reply (no lead silence); caller plays it into an open call."""
    return await render(text, voice, unique_stem("say"))


def _phrase_path(text: str, voice: str, lead: float) -> Path:
    key = hashlib.sha1(f"{voice}|{rate_for(voice)}|{_style['pitch']}|{text}|{lead}".encode()).hexdigest()[:10]
    return TMP_DIR / f"keep_{key}.wav"


def phrase_cached(text: str, voice: str, lead: float = 0.4) -> bool:
    return _phrase_path(text, voice, lead).exists()


def unload_all() -> None:
    """Light mode: free the local voice models (they load again with the next call)."""
    for eng in _engines.values():
        eng.unload()
    import gc

    gc.collect()


async def phrase(text: str, voice: str, lead: float = 0.4) -> tuple[Path, float]:
    """Cached short phrase ("Listening", "one sec"): generated once per voice, kept on disk."""
    final = _phrase_path(text, voice, lead)
    key = final.stem[len("keep_"):]
    if not final.exists():
        if engine_for(voice) is None:
            sp = await synthesize(text, voice, TMP_DIR / f"{unique_stem('tts_' + key)}.mp3")
            await asyncio.to_thread(build_call_audio, sp, 1, final, lead)
            sp.unlink(missing_ok=True)
        else:
            tmp, _ = await render(text, voice, unique_stem(f"tmpkeep_{key}"), lead=lead)
            tmp.replace(final)
    return final, await asyncio.to_thread(duration, final)


def cleanup(older_than_s: int = 3600) -> None:
    if not TMP_DIR.exists():
        return
    now = time.time()
    for f in TMP_DIR.glob("*"):
        if f.suffix in (".mp3", ".wav") and not f.name.startswith("keep_") and now - f.stat().st_mtime > older_than_s:
            f.unlink(missing_ok=True)
