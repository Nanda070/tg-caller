"""Config from .env + shared helpers (no secrets are ever logged)."""
from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
SESSION_NAME = "tgcaller"  # -> tgcaller.session in ROOT
LOG_FILE = ROOT / "tgcall.log"
TMP_DIR = ROOT / "recordings"  # gitignored; TTS files live here
RUN_DIR = ROOT / "run"  # gitignored; serve.json (port + token), state.json
SERVE_FILE = RUN_DIR / "serve.json"
CHANNEL_SERVE_FILE = Path(os.getenv("TGCALL_STATE_DIR") or Path.home() / ".claude" / "channels" / "tgcall") / "serve.json"
STATE_FILE = RUN_DIR / "state.json"
REC_RATE = 48000  # incoming PCM format we ask ntgcalls for (s16le, mono)
REC_CHANNELS = 1

DEFAULT_VOICE = "silero:aidar"

EXIT_OK, EXIT_ERROR, EXIT_NO_ANSWER, EXIT_NOT_LOGGED_IN, EXIT_CONFIG = 0, 1, 2, 3, 4


class ConfigError(Exception):
    pass


@dataclass
class Config:
    api_id: int
    api_hash: str
    target: str
    voice: str
    whisper_model: str = "small"  # faster-whisper model (stt_backend = "faster-whisper", or the fallback)
    whisper_threads: int = 8
    stt_backend: str = "onnx"  # onnx (GigaAM / Whisper ONNX via onnx-asr) | faster-whisper
    stt_model: str = "gigaam-v4-e2e-rnnt"
    stt_device: str = "dml"  # dml (GPU via DirectML) | cpu
    stt_quantization: str = ""  # "", "int8", "fp16" (onnx exports)
    stt_resident: bool = True  # models_resident: keep STT+TTS loaded between calls (unloaded in busy mode);
    #                            false = light: load when a call starts, unload unload_after_s after it
    unload_after_s: float = 90.0
    early_stt_s: float = 0.2  # pause length that triggers an early transcript (+ speculative brain); 0 = off
    busy_text: str = ""  # empty = the language pack text (service.busy_text)
    busy_notify: bool = False
    tts_rate: str = "+0%"
    tts_pitch: str = "+0Hz"
    tts_rates: dict = field(default_factory=dict)  # per-voice rate: {"silero:eugene": "-5%"} ([tts_rates] table)
    silence_s: float = 1.1  # end of turn after a finished-looking phrase (the transcript decides, see eot_*)
    eot_unfinished_s: float = 1.9  # end of turn when the phrase looks cut mid-thought ("and", "that", "like", ",")
    max_utt_s: float = 30.0  # longer monologue is cut into pieces, but answered only when he really stops
    min_rms: float = 350.0
    barge_in: bool = True  # he can interrupt the bot: his voice stops the playback
    barge_min_s: float = 0.12  # voice (within 0.4 s) he needs over the bot before it stops; clicks are shorter
    barge_min_rms: float = 500.0  # level for that (a bit above min_rms)
    barge_hard_s: float = 1.0  # he talks this long over the bot (or says "stop"/"no, no"): it stops mid-word
    barge_soft_max_s: float = 0.7  # after he starts, the current chunk may play on at most this long
    barge_resume_s: float = 1.0  # stopped by noise or a lone "uh-huh": the bot goes on after this pause
    backchannel_after_s: float = 25.0  # a monologue this long: a quiet "uh-huh" in his next short pause; 0 = never
    persona_gender: str = "auto"  # how the bot speaks of itself: auto (from the voice) | male | female
    hangup_on_goodbye: bool = True  # "bye" / "hang up": short goodbye, then the bot hangs up
    fast_mode: bool = False  # True only when ANTHROPIC_API_KEY is set (and FAST_MODE is not off)
    brain_model: str = "claude-haiku-5-5"
    brain_max_tokens: int = 220
    brain_history: int = 24  # messages kept per call
    group_calls: bool = True  # join group voice chats the owner starts or invites this account into
    group_chats: list = field(default_factory=list)  # allowlist: chat ids / usernames; empty = any group
    group_idle_s: float = 600.0  # leave a group call after this long with nobody talking
    team: dict = field(default_factory=dict)  # name -> Telegram user id or @username: their texts are passed on, never as tasks
    group_names: list = field(default_factory=list)  # names others use to address the bot; empty = language pack


FEMALE_VOICES = {"xenia", "kseniya", "baya", "irina", "ru-ru-svetlananeural", "ru-ru-dariyaneural", "ekaterina",
                 "oksana", "vika", "aigul", "albina", "alfia", "alfia2", "karina", "kermen", "miyau", "nurgul",
                 "ramilia", "saida", "zara", "zhadyra", "zhazira", "zinaida", "onaoy", "kejilgan"}


def voice_gender(voice: str) -> str:
    v = voice.split(":", 1)[-1].strip().lower()
    v = v[3:] if v.startswith("ru_") else v
    return "female" if v in FEMALE_VOICES else "male"


def _gender(cfg: "Config") -> str:
    g = (cfg.persona_gender or "auto").lower()
    return g if g in ("male", "female") else voice_gender(cfg.voice)


Config.gender = property(_gender)


LOG_MAX_BYTES = 10_000_000


def rotate_log(path: Path) -> None:
    """At a start: a big log becomes <name>.1 (the previous .1 goes). Not while running: Windows cannot rename an open file."""
    try:
        if path.stat().st_size > LOG_MAX_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass  # no log yet, or another process has it open: next time


def setup_logging(verbose: bool = False) -> logging.Logger:
    log = logging.getLogger("tgcall")
    if not log.handlers:
        log.setLevel(logging.DEBUG)
        rotate_log(LOG_FILE)
        fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        fh.setLevel(logging.INFO)
        log.addHandler(fh)
        if sys.stderr is not None:  # pythonw (autostart) has no stderr
            sh = logging.StreamHandler()
            sh.setFormatter(logging.Formatter("%(message)s"))
            sh.setLevel(logging.DEBUG if verbose else logging.INFO)
            log.addHandler(sh)
        # keep libraries quiet and out of the log (they may print peer ids etc.)
        logging.getLogger("pyrogram").setLevel(logging.ERROR)
        logging.getLogger("pytgcalls").setLevel(logging.WARNING)
    return log


def preview(text: str, n: int = 60) -> str:
    """Only the first n chars of a message ever go to the log."""
    t = " ".join(text.split())
    return t[:n] + ("..." if len(t) > n else "")


def _file_settings() -> dict:
    """Non-secret settings from config.toml (optional); env vars override it."""
    f = ROOT / "config.toml"
    if not f.exists():
        return {}
    import tomllib

    try:
        return tomllib.loads(f.read_text(encoding="utf-8-sig"))
    except Exception as e:  # noqa: BLE001
        raise ConfigError(f"config.toml: {e}")


def _pick(file: dict, key: str, default: str) -> str:
    """env VAR (upper-case key) > config.toml key > default."""
    v = os.getenv(key.upper(), "").strip()
    if v:
        return v
    fv = file.get(key)
    return str(fv).strip() if fv not in (None, "") else default


def _num(v: str, name: str) -> float:
    try:
        return float(v)
    except ValueError:
        raise ConfigError(f"{name} must be a number")


def _bool(v: str) -> bool:
    return str(v).strip().lower() not in ("0", "false", "no", "off", "")


def _list(file: dict, key: str) -> list:
    """env VAR (comma-separated) > config.toml list (or comma-separated string) > []."""
    v = os.getenv(key.upper(), "").strip()
    if not v:
        fv = file.get(key)
        if isinstance(fv, list):
            return [str(x).strip() for x in fv if str(x).strip()]
        v = str(fv or "")
    return [x.strip() for x in v.split(",") if x.strip()]


def load_config(need_api: bool = True) -> Config:
    load_dotenv(ROOT / ".env")
    api_id = os.getenv("TG_API_ID", "").strip()
    api_hash = os.getenv("TG_API_HASH", "").strip()
    target = os.getenv("TG_TARGET", "").strip()
    fs = _file_settings()
    voice = _pick(fs, "tts_voice", DEFAULT_VOICE)
    has_key = bool(os.getenv("ANTHROPIC_API_KEY", "").strip())
    fast_off = _pick(fs, "fast_mode", "auto").lower() in ("0", "false", "no", "off")
    missing = [k for k, v in (("TG_API_ID", api_id), ("TG_API_HASH", api_hash), ("TG_TARGET", target)) if not v]
    if need_api and missing:
        raise ConfigError("missing in .env: " + ", ".join(missing))
    if api_id and not api_id.isdigit():
        raise ConfigError("TG_API_ID must be a number")
    return Config(
        int(api_id or 0), api_hash, target.lstrip("@") if target else "", voice,
        whisper_model=_pick(fs, "whisper_model", "small"),
        stt_backend=_pick(fs, "stt_backend", "onnx"),
        stt_model=_pick(fs, "stt_model", "gigaam-v4-e2e-rnnt"),
        stt_device=_pick(fs, "stt_device", "dml"),
        stt_quantization=_pick(fs, "stt_quantization", ""),
        stt_resident=_bool(_pick(fs, "models_resident", _pick(fs, "stt_resident", "true"))),
        unload_after_s=_num(_pick(fs, "unload_after_s", "90"), "UNLOAD_AFTER_S"),
        early_stt_s=_num(_pick(fs, "early_stt_s", "0.2"), "EARLY_STT_S"),
        whisper_threads=int(_num(_pick(fs, "whisper_threads", "8"), "WHISPER_THREADS")),
        tts_rate=_pick(fs, "tts_rate", "+0%"),
        tts_rates={str(k): str(v) for k, v in (fs.get("tts_rates") or {}).items()},
        tts_pitch=_pick(fs, "tts_pitch", "+0Hz"),
        silence_s=_num(_pick(fs, "silence_s", "1.1"), "SILENCE_S"),
        max_utt_s=_num(_pick(fs, "max_utt_s", "30"), "MAX_UTT_S"),
        min_rms=_num(_pick(fs, "min_rms", "350"), "MIN_RMS"),
        eot_unfinished_s=_num(_pick(fs, "eot_unfinished_s", "1.9"), "EOT_UNFINISHED_S"),
        barge_in=_bool(_pick(fs, "barge_in", "true")),
        barge_min_s=_num(_pick(fs, "barge_min_s", "0.12"), "BARGE_MIN_S"),
        barge_min_rms=_num(_pick(fs, "barge_min_rms", "500"), "BARGE_MIN_RMS"),
        barge_hard_s=_num(_pick(fs, "barge_hard_s", "1.0"), "BARGE_HARD_S"),
        barge_soft_max_s=_num(_pick(fs, "barge_soft_max_s", "0.7"), "BARGE_SOFT_MAX_S"),
        barge_resume_s=_num(_pick(fs, "barge_resume_s", "1.0"), "BARGE_RESUME_S"),
        backchannel_after_s=_num(_pick(fs, "backchannel_after_s", "25"), "BACKCHANNEL_AFTER_S"),
        persona_gender=_pick(fs, "persona_gender", "auto"),
        hangup_on_goodbye=_bool(_pick(fs, "hangup_on_goodbye", "true")),
        fast_mode=has_key and not fast_off,
        brain_model=_pick(fs, "brain_model", "claude-haiku-5-5"),
        brain_max_tokens=int(_num(_pick(fs, "brain_max_tokens", "220"), "BRAIN_MAX_TOKENS")),
        brain_history=int(_num(_pick(fs, "brain_history", "24"), "BRAIN_HISTORY")),
        group_calls=_bool(_pick(fs, "group_calls", "true")),
        group_chats=_list(fs, "group_chats"),
        group_idle_s=_num(_pick(fs, "group_idle_s", "600"), "GROUP_IDLE_S"),
        group_names=_list(fs, "group_names"),
        team={str(k): v for k, v in (fs.get("team") or {}).items()},
        busy_text=os.getenv("BUSY_TEXT", "").strip(),
        busy_notify=os.getenv("BUSY_NOTIFY", "").strip().lower() in ("1", "true", "yes"),
    )


def make_client(cfg: Config):
    from pyrogram import Client

    return Client(
        SESSION_NAME,
        api_id=cfg.api_id,
        api_hash=cfg.api_hash,
        workdir=str(ROOT),
    )
