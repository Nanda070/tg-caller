"""Tiny energy-based voice activity detector / utterance segmenter.

Input: raw PCM s16le (any sample rate that is a multiple of 16000, mono or
interleaved stereo). Output: complete utterances as float32 mono 16 kHz arrays
(what faster-whisper wants). An utterance ends after `silence_s` of quiet, or
is cut at `max_s`. Noise floor adapts, so a steady hiss does not count as speech.
"""
from __future__ import annotations

import numpy as np

FRAME_MS = 20


class Segmenter:
    def __init__(self, rate: int = 48000, channels: int = 1, silence_s: float = 1.0, max_s: float = 30.0,
                 min_speech_s: float = 0.3, start_s: float = 0.12, preroll_s: float = 0.3,
                 min_rms: float = 350.0, floor_mult: float = 3.0):
        self.rate, self.channels = rate, channels
        self.frame_len = rate * FRAME_MS // 1000
        self.silence_frames = round(silence_s * 1000 / FRAME_MS)
        self.max_frames = round(max_s * 1000 / FRAME_MS)
        self.min_speech_frames = round(min_speech_s * 1000 / FRAME_MS)
        self.start_frames = max(1, round(start_s * 1000 / FRAME_MS))
        self.preroll_frames = round(preroll_s * 1000 / FRAME_MS)
        self.min_rms, self.floor_mult = min_rms, floor_mult
        self.reset()

    def reset(self) -> None:
        self._rem = b""
        self._noise = 0.0
        self._state = "idle"  # idle | speech
        self._run = 0  # consecutive voiced frames while idle
        self._quiet = 0  # consecutive quiet frames while in speech
        self._voiced = 0
        self._buf: list[np.ndarray] = []
        self._pre: list[np.ndarray] = []
        self.utt_no = getattr(self, "utt_no", 0)  # increments when an utterance starts
        self.last_voiced = 0  # voiced frames of the last finished utterance
        self.last_cut = getattr(self, "last_cut", False)  # the last utterance was cut at max_s (speaker went on)

    @property
    def voiced(self) -> int:
        """Voiced frames so far in the current utterance (changes only while the speaker talks)."""
        return self._voiced

    @property
    def quiet_s(self) -> float:
        """Trailing silence of the current utterance, seconds (0 when idle)."""
        return self._quiet * FRAME_MS / 1000 if self._state == "speech" else 0.0

    def snapshot(self, min_voiced: int | None = None) -> np.ndarray | None:
        """The current (unfinished) utterance as 16 kHz float, for an early transcript during a pause."""
        need = self.min_speech_frames if min_voiced is None else min_voiced
        if self._state != "speech" or self._voiced < need:
            return None
        return to_16k_float(np.concatenate(self._buf), self.rate)

    @property
    def in_speech(self) -> bool:
        return self._state == "speech"

    def _threshold(self) -> float:
        return max(self.min_rms, self._noise * self.floor_mult)

    def push(self, data: bytes) -> list[np.ndarray]:
        out: list[np.ndarray] = []
        data = self._rem + data
        step = self.frame_len * self.channels * 2
        n = len(data) // step
        self._rem = data[n * step:]
        for i in range(n):
            pcm = np.frombuffer(data, dtype="<i2", count=self.frame_len * self.channels, offset=i * step)
            if self.channels > 1:
                pcm = pcm.reshape(-1, self.channels).mean(axis=1).astype(np.int16)
            r = self._frame(pcm)
            if r is not None:
                out.append(r)
        return out

    def end_now(self) -> np.ndarray | None:
        """End the current utterance right now (the service decided the turn is over before silence_s)."""
        if self._state != "speech":
            return None
        return self._finish()

    @property
    def speech_s(self) -> float:
        """Length of the current utterance so far, seconds (0 when idle)."""
        return len(self._buf) * FRAME_MS / 1000 if self._state == "speech" else 0.0

    @property
    def noise(self) -> float:
        return self._noise

    def flush(self) -> np.ndarray | None:
        """Call at hangup: return a partially captured utterance, if long enough."""
        r = self._finish() if self._state == "speech" else None
        self.reset()
        return r

    def _frame(self, pcm: np.ndarray) -> np.ndarray | None:
        rms = float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2))) if len(pcm) else 0.0
        voiced = rms > self._threshold()
        if self._state == "idle":
            if not voiced:  # learn the floor only from quiet frames
                self._noise = rms if self._noise == 0 else 0.95 * self._noise + 0.05 * rms
            self._pre.append(pcm)
            if len(self._pre) > self.preroll_frames + self.start_frames:
                self._pre.pop(0)
            self._run = self._run + 1 if voiced else 0
            if self._run >= self.start_frames:
                self._state = "speech"
                self.utt_no += 1
                self._buf = list(self._pre)
                self._voiced = self._run
                self._quiet = 0
            return None
        self._buf.append(pcm)
        if voiced:
            self._voiced += 1
            self._quiet = 0
        else:
            self._quiet += 1
        if self._quiet >= self.silence_frames:
            return self._finish()
        if len(self._buf) >= self.max_frames:
            return self._finish(cut=True)
        return None

    def _finish(self, cut: bool = False) -> np.ndarray | None:
        self.last_cut = cut
        voiced = self._voiced
        self.last_voiced = voiced
        audio = np.concatenate(self._buf) if self._buf else np.zeros(0, np.int16)
        self._buf, self._pre = [], []
        self._state, self._run, self._quiet, self._voiced = "idle", 0, 0, 0
        if voiced < self.min_speech_frames:
            return None
        return to_16k_float(audio, self.rate)


def to_16k_float(pcm: np.ndarray, rate: int) -> np.ndarray:
    x = pcm.astype(np.float32) / 32768.0
    if rate == 16000:
        return x
    if rate % 16000 == 0:
        k = rate // 16000
        n = len(x) // k * k
        return x[:n].reshape(-1, k).mean(axis=1)
    t = np.arange(0, len(x) / rate, 1 / 16000)
    return np.interp(t, np.arange(len(x)) / rate, x).astype(np.float32)


def frame_rms(pcm: bytes) -> float:
    x = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.float64)
    return float(np.sqrt(np.mean(x ** 2))) if len(x) else 0.0


class BargeDetector:
    """While the bot speaks: did the owner start talking over it? (Telegram does not send our own voice back.)

    Stricter than the segmenter: a higher level (min_rms, or `floor_mult` x the noise floor learned by the
    segmenter) and `min_s` of voiced frames within the last `window_s` (speech has consonant/syllable dips, so
    "stop" triggers after ~0.15-0.25 s), while a click, a cough or a breath does not. A short "uh-huh" may trigger
    it: the service then resumes the reply once the transcript turns out to be just that.
    Keeps the last `ring_s` of audio so the interrupting words are not lost.
    """

    def __init__(self, rate: int = 48000, channels: int = 1, min_s: float = 0.12, min_rms: float = 500.0,
                 floor_mult: float = 4.0, window_s: float = 0.4, ring_s: float = 1.2):
        self.rate, self.channels = rate, channels
        self.bytes_per_frame = rate * FRAME_MS // 1000 * channels * 2
        self.need = max(1, round(min_s * 1000 / FRAME_MS))
        self.window = max(self.need, round(window_s * 1000 / FRAME_MS))
        self.ring_frames = round(ring_s * 1000 / FRAME_MS)
        self.min_rms, self.floor_mult = min_rms, floor_mult
        self.noise = 0.0
        self.reset()

    def reset(self) -> None:
        self._rem = b""
        self._win: list[bool] = []
        self._count = 0
        self.ring: list[bytes] = []

    def push(self, data: bytes) -> bool:
        data = self._rem + data
        n = len(data) // self.bytes_per_frame
        self._rem = data[n * self.bytes_per_frame:]
        hit = False
        thr = max(self.min_rms, self.noise * self.floor_mult)
        for i in range(n):
            fr = data[i * self.bytes_per_frame:(i + 1) * self.bytes_per_frame]
            self.ring.append(fr)
            if len(self.ring) > self.ring_frames:
                self.ring.pop(0)
            v = frame_rms(fr) > thr
            self._win.append(v)
            self._count += v
            if len(self._win) > self.window:
                self._count -= self._win.pop(0)
            if v and self._count >= self.need:
                hit = True
        return hit

    def audio(self, last_s: float | None = None) -> bytes:
        """Buffered audio (all of the ring, or only the last `last_s`)."""
        fr = self.ring if last_s is None else self.ring[-max(1, round(last_s * 1000 / FRAME_MS)):]
        return b"".join(fr)
