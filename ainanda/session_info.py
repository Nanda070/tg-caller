"""Human description of a coordinator session from its Claude Code transcript (no model calls).

Claude Code writes small records into the session's .jsonl: `custom-title` / `ai-title` (the name you see in
the app), `last-prompt` (what the owner last asked), `pr-link` (a PR the session touched). Only the tail of the
file is read, and only when its mtime changed.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

TAIL_BYTES = 512 * 1024
PROJECTS_DIR = Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def transcript_path(cwd: str, session_id: str) -> str:
    """Where Claude Code keeps the transcript of a session: projects/<cwd with : \\ / . -> ->/<session>.jsonl."""
    if not cwd or not session_id:
        return ""
    p = PROJECTS_DIR / re.sub(r"[:\\/._ ]", "-", cwd.rstrip("\\/")) / f"{session_id}.jsonl"
    return str(p) if p.exists() else ""


@dataclass
class SessionInfo:
    title: str = ""
    last_prompt: str = ""
    pr: str = ""            # "#1128"


def read_info(path: str) -> SessionInfo:
    info = SessionInfo()
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - TAIL_BYTES))
            tail = f.read().decode("utf-8", "replace")
    except OSError:
        return info
    custom = ""
    for line in tail.splitlines():
        if '"type":"' not in line and '"type": "' not in line:
            continue
        if not any(k in line for k in ("custom-title", "ai-title", "last-prompt", "pr-link")):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        t = d.get("type")
        if t == "custom-title":
            custom = str(d.get("customTitle") or d.get("title") or "") or custom
        elif t == "ai-title":
            info.title = str(d.get("aiTitle") or "") or info.title
        elif t == "last-prompt":
            info.last_prompt = " ".join(str(d.get("lastPrompt") or "").split())
        elif t == "pr-link" and d.get("prNumber"):
            info.pr = f"#{d['prNumber']}"
    if custom:
        info.title = custom
    return info


def describe(project: str, title: str, last_prompt: str, pr: str, working: bool, short_id: str = "") -> str:
    """'сессия phoecord «Генерал чат» (сейчас занята: «пока не переключайся…», PR #1128)'"""
    s = f"сессия {project}"
    if title:
        s += f" «{title}»"
    elif short_id:
        s += f" {short_id}"
    bits = []
    if last_prompt:
        lp = last_prompt if len(last_prompt) <= 60 else last_prompt[:57].rstrip() + "…"
        bits.append(("сейчас занята: " if working else "последнее: ") + f"«{lp}»")
    elif working:
        bits.append("сейчас занята")
    if pr:
        bits.append(f"PR {pr}")
    return s + (f" ({', '.join(bits)})" if bits else "")
