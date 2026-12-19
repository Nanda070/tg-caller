"""Language pack: every user-facing or language-specific text (prompts, persona, filler words, goodbye patterns,
transliteration tables, canned replies) is looked up here.

The repository ships English defaults. To run the bot in another language (or with a different persona) point
`lang_pack` (config.toml key, or the LANG_PACK environment variable; for the AI Nanda service also `lang_pack` in
`[ainanda]` of ainanda.toml) at a TOML file or a directory of TOML files. Tables are flattened to dotted keys, so

    [brain]
    system = "..."

overrides the default `brain.system`. Keep such files out of git (`lang.local/` is gitignored).

    lang.t("brain.hangup_done")                -> str (defaults or pack)
    lang.t("persona.core", gender="...")       -> {name} placeholders are filled, other braces stay as they are
    lang.lst("turntaking.filler_words")        -> list[str]
    lang.table("speech.words")                 -> dict[str, str]
    lang.rx("turntaking.stop")                 -> compiled regex (case-insensitive)
"""
from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_defaults: dict = {}
_pack: dict | None = None
_pack_path: str | None = None
_pending: str | None = None  # configured path, read on first lookup
_rx_cache: dict = {}


def register(defaults: dict) -> None:
    """A module declares its English defaults (flat dotted keys)."""
    _defaults.update(defaults)


def _flatten(d: dict, prefix: str = "") -> dict:
    out: dict = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and not _is_table_value(key):
            out.update(_flatten(v, key + "."))
        else:
            out[key] = v
    return out


def _is_table_value(key: str) -> bool:
    """Keys whose value is itself a dict (word tables) stay whole when the defaults say so."""
    return isinstance(_defaults.get(key), dict)


def _read(path: Path) -> dict:
    files = sorted(path.glob("*.toml")) if path.is_dir() else [path]
    out: dict = {}
    for f in files:
        out.update(_flatten(tomllib.loads(f.read_text(encoding="utf-8-sig"))))
    return out


def configure(path: str | os.PathLike | None) -> None:
    """Load the pack at `path` (file or directory; relative paths are against the repo root). None = defaults only."""
    global _pack, _pack_path, _pending
    _rx_cache.clear()
    _pack = None
    if not path:
        _pending, _pack_path = "", ""
        return
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    _pending, _pack_path = str(p), str(p)


def _load() -> None:
    """Read the pack lazily, after every module has registered its defaults (tables stay whole)."""
    global _pack
    from . import lang_defaults  # noqa: F401  (registers the call-service defaults)

    _pack = _read(Path(_pending)) if _pending else {}


def _autoconfigure() -> None:
    path = os.getenv("LANG_PACK", "").strip()
    if not path:
        f = ROOT / "config.toml"
        if f.exists():
            try:
                path = str(tomllib.loads(f.read_text(encoding="utf-8-sig")).get("lang_pack") or "").strip()
            except Exception:  # noqa: BLE001
                path = ""
    configure(path)


def _get(key: str):
    if _pack is None:
        if _pending is None:
            _autoconfigure()
        _load()
    if key in _pack:  # type: ignore[operator]
        return _pack[key]  # type: ignore[index]
    if key in _defaults:
        return _defaults[key]
    raise KeyError(f"no language entry {key!r}")


def active_pack() -> str:
    """Path of the loaded pack ('' = built-in English defaults)."""
    if _pack is None and _pending is None:
        _autoconfigure()
    return _pack_path or ""


def t(key: str, **kw) -> str:
    s = str(_get(key))
    for k, v in kw.items():
        s = s.replace("{" + k + "}", str(v))
    return s


def get_bool(key: str) -> bool:
    v = _get(key)
    return v if isinstance(v, bool) else str(v).strip().lower() not in ("0", "false", "no", "off", "")


def lst(key: str) -> list:
    return list(_get(key))


def table(key: str) -> dict:
    return dict(_get(key))


def rx(key: str, flags: int = re.I) -> re.Pattern:
    ck = (key, flags, _pack_path)
    if ck not in _rx_cache:
        _rx_cache[ck] = re.compile(str(_get(key)), flags)
    return _rx_cache[ck]
