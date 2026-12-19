"""Speech-to-text backends behind one small interface: load() / unload() / transcribe(audio16k) -> str.

* "onnx"  - onnx-asr models (GigaAM v3/v4 for Russian, Whisper ONNX) on DirectML (any DX12 GPU, AMD included)
            or on CPU.
* "faster-whisper" - CTranslate2 Whisper on CPU (the old path, also the fallback when the GPU path fails).

The model stays resident while the service runs (no load per call); the service unloads it when busy mode
is switched on (gaming: free the VRAM) and loads it again when busy mode goes off.
"""
from __future__ import annotations

import gc
import logging
import threading
import time

import numpy as np

log = logging.getLogger("tgcall")

PROMPT = ("Разговор по-русски, технические термины по-английски: Claude, GitHub, Python, Discord, "
          "Telegram, commit, pull request, deploy, build, bug, фикс, ветка.")
# typical Whisper hallucinations on near-silence
JUNK = ("субтитры", "продолжение следует", "спасибо за просмотр", "редактор субтитров", "корректор")

# short names -> onnx-asr model names / HF repos
ONNX_ALIASES = {
    "whisper-turbo": "onnx-community/whisper-large-v3-turbo",
    "whisper-large-v3-turbo": "onnx-community/whisper-large-v3-turbo",
}


def clean(text: str) -> str:
    text = " ".join(text.split()).strip()
    low = text.lower()
    if not any(ch.isalnum() for ch in text) or any(j in low for j in JUNK):
        return ""
    return text


class Transcriber:
    """faster-whisper on CPU."""

    backend = "faster-whisper"

    def __init__(self, model: str = "small", cpu_threads: int = 8):
        self.model_name = model
        self.cpu_threads = cpu_threads
        self._model = None
        self._lock = threading.Lock()
        self._run_lock = threading.Lock()
        self.load_seconds: float | None = None
        self.device = "cpu"

    @property
    def loaded(self) -> bool:
        return self._model is not None

    @property
    def name(self) -> str:
        return f"{self.backend}:{self.model_name}@{self.device}"

    def load(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            from faster_whisper import WhisperModel

            t0 = time.time()
            self._model = WhisperModel(self.model_name, device="cpu", compute_type="int8", cpu_threads=self.cpu_threads)
            self.load_seconds = time.time() - t0
            log.info("whisper '%s' loaded in %.1fs", self.model_name, self.load_seconds)

    def unload(self) -> None:
        with self._lock:
            self._model = None
        gc.collect()

    def transcribe(self, audio: np.ndarray) -> str:
        self.load()
        with self._run_lock:
            segs, _ = self._model.transcribe(audio, language="ru", beam_size=1, condition_on_previous_text=False,
                                             initial_prompt=PROMPT, vad_filter=False, temperature=0.0)
            text = " ".join(s.text.strip() for s in segs)
        return clean(text)


class OnnxTranscriber:
    """onnx-asr model on DirectML (device "dml" / "gpu") or CPU. Falls back to CPU if the GPU session fails."""

    backend = "onnx"

    def __init__(self, model: str = "gigaam-v3-e2e-rnnt", device: str = "dml", quantization: str | None = None,
                 cpu_threads: int = 8):
        self.model_name = ONNX_ALIASES.get(model, model)
        self.device = "dml" if device in ("dml", "gpu", "directml") else "cpu"
        self.quantization = quantization or None
        self.cpu_threads = cpu_threads
        self._model = None
        self._lock = threading.Lock()
        self._run_lock = threading.Lock()  # one inference at a time (partials + final share the session)
        self.load_seconds: float | None = None
        self.active_device: str | None = None

    @property
    def loaded(self) -> bool:
        return self._model is not None

    @property
    def name(self) -> str:
        return f"onnx:{self.model_name}@{self.active_device or self.device}"

    def _open(self, device: str):
        import onnx_asr
        import onnxruntime as rt

        so = rt.SessionOptions()
        so.graph_optimization_level = rt.GraphOptimizationLevel.ORT_ENABLE_ALL
        so.log_severity_level = 3
        if device == "dml":
            so.enable_mem_pattern = False  # required by DirectML
            so.execution_mode = rt.ExecutionMode.ORT_SEQUENTIAL
            providers = ["DmlExecutionProvider", "CPUExecutionProvider"]
        else:
            so.intra_op_num_threads = self.cpu_threads
            providers = ["CPUExecutionProvider"]
        path = None
        if device == "dml" and self.model_name.startswith("gigaam"):
            from .dml_patch import patched_dir

            path = patched_dir(self.model_name, self.quantization)
        return onnx_asr.load_model(self.model_name, path, quantization=self.quantization, sess_options=so,
                                   providers=providers)

    def load(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            t0 = time.time()
            try:
                self._model = self._open(self.device)
                self.active_device = self.device
                self._warm()
            except Exception as e:  # noqa: BLE001
                if self.device == "cpu":
                    raise
                log.warning("STT на GPU не поднялся (%s: %s), беру CPU / GPU STT failed, using CPU",
                            type(e).__name__, str(e)[:120])
                self._model = self._open("cpu")
                self.active_device = "cpu"
                self._warm()
            self.load_seconds = time.time() - t0
            log.info("STT '%s' loaded in %.1fs", self.name, self.load_seconds)

    def _warm(self) -> None:
        """First runs on DirectML compile shaders: do them now, not on the first phrase of a call."""
        x = (np.random.default_rng(0).normal(0, 0.05, 16000 * 3)).astype(np.float32)
        for n in (8000, 24000, 48000):
            self._recognize(x[:n])

    def unload(self) -> None:
        with self._lock:
            self._model = None
            self.active_device = None
        gc.collect()

    def _recognize(self, audio: np.ndarray) -> str:
        kw = {"language": "ru"} if "whisper" in self.model_name else {}
        with self._run_lock:
            r = self._model.recognize(np.ascontiguousarray(audio, dtype=np.float32), sample_rate=16000, **kw)
        return r if isinstance(r, str) else getattr(r, "text", str(r))

    def transcribe(self, audio: np.ndarray) -> str:
        self.load()
        if len(audio) < 1600:  # < 0.1 s
            return ""
        return clean(self._recognize(audio))


def make_transcriber(backend: str, model: str, device: str = "dml", threads: int = 8, quantization: str = ""):
    b = backend.lower().strip()
    if b in ("faster-whisper", "fw"):
        return Transcriber(model, threads)
    if b in ("onnx", "directml", "dml", "gigaam"):
        return OnnxTranscriber(model, device, quantization or None, threads)
    raise ValueError(f"unknown stt_backend {backend!r} (onnx | faster-whisper)")


class FallbackTranscriber:
    """Primary backend; if it cannot load at all (even on CPU), switch to faster-whisper for good."""

    def __init__(self, primary, make_fallback):
        self.primary, self._make_fallback = primary, make_fallback
        self.cur = primary

    @property
    def loaded(self) -> bool:
        return self.cur.loaded

    @property
    def name(self) -> str:
        return self.cur.name

    def load(self) -> None:
        try:
            self.cur.load()
        except Exception as e:  # noqa: BLE001
            if self.cur is not self.primary:
                raise
            log.error("STT %s не загрузился (%s: %s), беру faster-whisper / falling back",
                      self.primary.name, type(e).__name__, str(e)[:160])
            self.cur = self._make_fallback()
            self.cur.load()

    def unload(self) -> None:
        self.cur.unload()

    def transcribe(self, audio: np.ndarray) -> str:
        self.load()
        return self.cur.transcribe(audio)


def make_service_transcriber(cfg):
    """From Config: stt_backend / stt_model / stt_device (+ faster-whisper whisper_model as the fallback)."""
    if cfg.stt_backend.lower() in ("faster-whisper", "fw"):
        return Transcriber(cfg.whisper_model, cfg.whisper_threads)
    primary = make_transcriber(cfg.stt_backend, cfg.stt_model, cfg.stt_device, cfg.whisper_threads,
                               cfg.stt_quantization)
    return FallbackTranscriber(primary, lambda: Transcriber(cfg.whisper_model, cfg.whisper_threads))


def make_transcriber_from_spec(spec: str):
    """Bench helper: 'fw:small', 'gigaam-v3-e2e-rnnt@dml', 'whisper-turbo@dml#fp16'."""
    if spec.startswith("fw:"):
        return Transcriber(spec[3:], 8)
    q = None
    if "#" in spec:
        spec, q = spec.split("#", 1)
    model, _, dev = spec.partition("@")
    return OnnxTranscriber(model, dev or "dml", q)
