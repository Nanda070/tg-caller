"""Local (free, offline) Russian TTS engines behind one interface.

    eng = get_engine("silero:eugene"); eng.load(); pcm, sr = eng.synth("Hello!")   # int16 mono

Voice spec is "engine:voice" (one config line, tts_voice in config.toml):
    silero:<speaker>   Silero ru, newest model on disk (v5_6_ru: questions/exclamations intonation, homographs;
                       else v5_ru): aidar, baya, eugene, kseniya, xenia. "silero5:" = v5_ru, "silero4:" = v4_ru
    silerocis:<name>   Silero v5 CIS base (MIT), Russian speakers ru_dmitriy, ru_igor, ru_roman, ...; stress marks
                       come from silero-stress (pip silero-stress)
    piper:<name>       Piper medium voices (denis, dmitri, irina, ruslan)
    vosk:<id>          Vosk TTS ru multi (speaker id 0..4)
    edge:<voice>       Microsoft edge-tts (cloud, free): ru-RU-DmitryNeural, ru-RU-SvetlanaNeural
A bare "ru-RU-..." is edge (old config). Models live in models/ (gitignored); see README for downloads.
`speed` is a factor (1.15 = 15% faster) from tts_rate.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from pathlib import Path

import numpy as np

from . import lang
from .config import ROOT

log = logging.getLogger("tgcall")
MODELS = ROOT / "models"


def parse_spec(spec: str) -> tuple[str, str]:
    spec = spec.strip()
    if ":" in spec:
        eng, voice = spec.split(":", 1)
        return eng.strip().lower(), voice.strip()
    if spec.lower().startswith(("ru-ru-", "en-us-")) or spec.endswith("Neural"):
        return "edge", spec
    return spec.lower(), ""


def rate_to_speed(rate: str) -> float:
    """'+15%' -> 1.15 (edge-style rate string to a speed factor)."""
    m = re.fullmatch(r"\s*([+-]?\d+(?:\.\d+)?)\s*%\s*", rate or "")
    return 1.0 + float(m.group(1)) / 100 if m else 1.0


class Engine:
    name = "base"
    local = True

    def __init__(self, voice: str, speed: float = 1.0):
        self.voice, self.speed = voice, speed
        self._lock = threading.Lock()  # load/unload
        self._synth_lock = threading.Lock()  # models are not thread-safe: one synthesis at a time
        self.loaded = False

    def load(self) -> None: ...

    def render(self, text: str) -> tuple[np.ndarray, int]:
        with self._synth_lock:
            return self.synth(text)

    def unload(self) -> None:
        self.loaded = False

    def synth(self, text: str) -> tuple[np.ndarray, int]:
        raise NotImplementedError

    @property
    def spec(self) -> str:
        return f"{self.name}:{self.voice}"


# --- Silero (torch, CPU) ---------------------------------------------------------------------------
def silero_latest() -> str:
    """Newest Silero ru model present in models/silero."""
    for v in ("v5_6_ru", "v5_5_ru", "v5_4_ru", "v5_ru"):
        if (MODELS / "silero" / f"{v}.pt").exists():
            return v
    return "v5_ru"


_accentor = None
_acc_lock = threading.Lock()


def accentor():
    """silero-stress (free, local, ~40 ms a phrase): stress marks added by context, for models that need marks."""
    global _accentor
    with _acc_lock:
        if _accentor is None:
            import torch

            n = torch.get_num_threads()
            from silero_stress import load_accentor  # its import sets torch threads to 1: put them back

            _accentor = load_accentor("ru")
            torch.set_num_threads(n)
        return _accentor


class SileroEngine(Engine):
    name = "silero"
    SPEAKERS = ("aidar", "baya", "eugene", "kseniya", "xenia")

    def __init__(self, voice: str = "eugene", speed: float = 1.0, version: str = "v5_ru", threads: int = 4,
                 sample_rate: int = 48000):
        super().__init__(voice or "eugene", speed)
        self.version, self.threads, self.sr = version, threads, sample_rate
        self._model = None
        self.cis = version.startswith("v5_cis")
        if self.cis:
            self.name = "silerocis"
            if not self.voice.startswith("ru_"):
                self.voice = "ru_" + self.voice
        elif version == "v4_ru":
            self.name = "silero4"

    def load(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            import torch

            torch.set_num_threads(self.threads)
            path = MODELS / "silero" / f"{self.version}.pt"
            if not path.exists():
                raise FileNotFoundError(f"no Silero model at {path} (see README)")
            imp = torch.package.PackageImporter(str(path))
            self._model = imp.load_pickle("tts_models", "model")
            self._model.to(torch.device("cpu"))
            if self.cis:
                accentor()
                torch.set_num_threads(self.threads)
            self.loaded = True
            self.synth(lang.t("tts.warmup"))  # warm up (first call is slow)

    def unload(self) -> None:
        with self._lock:
            self._model = None
            self.loaded = False

    def synth(self, text: str) -> tuple[np.ndarray, int]:
        import torch

        if self._model is None:
            self.load()
        if self.cis:
            text = accentor()(text)
        text = _ssml_escape(text)
        if abs(self.speed - 1.0) > 0.01:
            ssml = f'<speak><prosody rate="{round(self.speed * 100)}%">{text}</prosody></speak>'
        else:
            ssml = f"<speak>{text}</speak>"
        with torch.inference_mode():
            kw = {} if self.cis else {"put_accent": True, "put_yo": True}
            audio = self._model.apply_tts(ssml_text=ssml, speaker=self.voice, sample_rate=self.sr, **kw)
        return (audio.numpy() * 32767).clip(-32768, 32767).astype(np.int16), self.sr


def _ssml_escape(s: str) -> str:
    return s.replace("&", lang.t("tts.ssml_and")).replace("<", " ").replace(">", " ")


# --- Piper (onnxruntime, CPU) ----------------------------------------------------------------------
class PiperEngine(Engine):
    name = "piper"

    def __init__(self, voice: str = "dmitri", speed: float = 1.0, noise_scale: float | None = None,
                 noise_w: float | None = None):
        super().__init__(voice or "dmitri", speed)
        self.noise_scale, self.noise_w = noise_scale, noise_w
        self._v = None

    def load(self) -> None:
        with self._lock:
            if self._v is not None:
                return
            from piper_tts import PiperVoice

            name = self.voice if self.voice.endswith(".onnx") else f"ru_RU-{self.voice}-medium.onnx"
            path = MODELS / "piper" / name
            if not path.exists():
                raise FileNotFoundError(f"no Piper voice at {path} (see README)")
            self._v = PiperVoice.load(str(path))
            self.loaded = True
            self.synth(lang.t("tts.warmup"))

    def unload(self) -> None:
        with self._lock:
            self._v = None
            self.loaded = False

    def synth(self, text: str) -> tuple[np.ndarray, int]:
        from piper_tts import SynthesisConfig

        if self._v is None:
            self.load()
        cfg = SynthesisConfig(length_scale=1.0 / max(0.5, self.speed), noise_scale=self.noise_scale,
                              noise_w_scale=self.noise_w)
        chunks = [c.audio_int16_array for c in self._v.synthesize(text, syn_config=cfg)]
        return (np.concatenate(chunks) if chunks else np.zeros(0, np.int16)), self._v.config.sample_rate


# --- Vosk TTS (onnxruntime, CPU) -------------------------------------------------------------------
class VoskEngine(Engine):
    name = "vosk"

    def __init__(self, voice: str = "0", speed: float = 1.0):
        super().__init__(voice or "0", speed)
        self._synth = None
        self._sr = 22050

    def load(self) -> None:
        with self._lock:
            if self._synth is not None:
                return
            from vosk_tts import Model, Synth

            dirs = sorted((MODELS / "vosk").glob("vosk-model-tts-ru-*"))
            if not dirs:
                raise FileNotFoundError("no Vosk TTS model in models/vosk (see README)")
            model = Model(model_path=str(dirs[-1]))
            self._sr = int(model.config.get("audio", {}).get("sample_rate", 22050))
            self._synth = Synth(model)
            self.loaded = True
            self.synth(lang.t("tts.warmup"))

    def unload(self) -> None:
        with self._lock:
            self._synth = None
            self.loaded = False

    def synth(self, text: str) -> tuple[np.ndarray, int]:
        if self._synth is None:
            self.load()
        audio = self._synth.synth_audio(text, speaker_id=int(self.voice), speech_rate=self.speed)
        return np.asarray(audio, dtype=np.int16).reshape(-1), self._sr


class EdgeEngine(Engine):
    """Marker: edge-tts is async and cloud; tts.py handles it directly."""
    name = "edge"
    local = False


def get_engine(spec: str, speed: float = 1.0, threads: int = 4) -> Engine:
    eng, voice = parse_spec(spec)
    if eng == "silero":
        return SileroEngine(voice, speed, silero_latest(), threads)
    if eng == "silero5":
        return SileroEngine(voice, speed, "v5_ru", threads)
    if eng in ("silero56", "silero5_6"):
        return SileroEngine(voice, speed, "v5_6_ru", threads)
    if eng == "silerocis":
        return SileroEngine(voice, speed, "v5_cis_base_nostress", threads)
    if eng == "silero4":
        return SileroEngine(voice, speed, "v4_ru", threads)
    if eng == "piper":
        return PiperEngine(voice, speed)
    if eng == "vosk":
        return VoskEngine(voice, speed)
    if eng == "edge":
        return EdgeEngine(voice or "ru-RU-DmitryNeural", speed)
    raise ValueError(f"unknown TTS engine {eng!r} (silero | silero5 | silero4 | silerocis | piper | vosk | edge)")


def timed_synth(eng: Engine, text: str) -> tuple[np.ndarray, int, float]:
    t = time.time()
    pcm, sr = eng.synth(text)
    return pcm, sr, time.time() - t


def write_wav(path: Path, pcm: np.ndarray, sr: int, lead_s: float = 0.0, tail_s: float = 0.0) -> Path:
    import wave

    path.parent.mkdir(parents=True, exist_ok=True)
    parts = [np.zeros(int(sr * lead_s), np.int16), pcm.astype(np.int16), np.zeros(int(sr * tail_s), np.int16)]
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(np.concatenate(parts).tobytes())
    return path
