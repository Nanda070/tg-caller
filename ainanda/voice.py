"""Voice calls get the same AI Nanda as Discord and Telegram text: shared persona + knowledge + relay rules
(persona.py) with the voice style layer, and the live "where would it go / what happened to it" state.

Runs inside tgcall-serve: `tgcaller/serve.py` passes `voice_brain_factory(cfg)` as the Service's brain_factory.
It is tgcaller's streaming Brain (barge-in, repeat filter, hang_up, persona gender all unchanged) with its
seams overridden:
- `before_turn` fetches the shared persona (voice layer, the call's gender) + knowledge (cached) and the
  per-turn state (where a relay goes now, this call's relays and status) from ainanda-serve;
- `turn_system` / `tools` use them; dispatch_task also takes the project; hang_up stays;
- `task_text` gives the service "[project] summary", so the `task` event carries the project; ainanda-serve
  turns it into a relay (several from one call are merged into one) and the answer comes back into the call
  (/say) or as a Telegram text after it;
- `task_result` tells the model next turn where it went.
If ainanda-serve is not running, each turn uses tgcaller's own prompt and tools (old behaviour).
"""
from __future__ import annotations

import json
import logging
import re
import time

import aiohttp

from .config import CHANNEL_SERVE_FILE, SERVE_FILE

log = logging.getLogger("tgcall")

STATIC_TTL_S = 600
STATE_TIMEOUT_S = 0.35
PROJECT_RE = re.compile(r"^\[([\w.-]+)\]\s*")


def split_project(summary: str, default: str = "") -> tuple[str, str]:
    """'[phoecord] сделай X' -> ('phoecord', 'сделай X')."""
    m = PROJECT_RE.match(summary or "")
    if m:
        return m.group(1), summary[m.end():].strip()
    return default, (summary or "").strip()


def _serve() -> dict | None:
    for f in (CHANNEL_SERVE_FILE, SERVE_FILE):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if d.get("port") and d.get("token"):
                return d
        except Exception:  # noqa: BLE001
            continue
    return None


class AinandaLink:
    """Small client for ainanda-serve's /voice endpoints, shared by all calls of the process."""

    def __init__(self, serve=_serve):
        self.serve = serve
        self._static: dict | None = None
        self._static_at = 0.0
        self._session: aiohttp.ClientSession | None = None

    async def _get(self, path: str, timeout: float) -> dict | None:
        info = self.serve()
        if not info:
            return None
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        try:
            async with self._session.get(f"http://127.0.0.1:{info['port']}{path}",
                                         headers={"Authorization": f"Bearer {info['token']}"},
                                         timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                return await r.json() if r.status == 200 else None
        except Exception:  # noqa: BLE001
            return None

    async def context(self, gender: str = "male") -> dict | None:
        """{'system': [blocks], 'projects': [...], 'default_project': p, 'where': {...}} or None (not running)."""
        if self._static is None or self._static.get("_gender") != gender or time.time() - self._static_at > STATIC_TTL_S:
            st = await self._get(f"/voice/static?gender={gender}", 3.0)
            if st:
                st["_gender"] = gender
                self._static, self._static_at = st, time.time()
        if self._static is None:
            return None
        state = await self._get("/voice/state", STATE_TIMEOUT_S) or {}
        system = [{"type": "text", "text": self._static["system"], "cache_control": {"type": "ephemeral"}}]
        if state.get("state"):
            system.append({"type": "text", "text": state["state"]})
        return {"system": system, "projects": self._static.get("projects", []),
                "default_project": self._static.get("default_project", ""), "where": state.get("where", {})}


def dispatch_tool(projects: list[str], default: str) -> dict:
    return {
        "name": "dispatch_task",
        "description": "Передать задачу или вопрос сессии-координатору проекта (код, PR, проверки, Discord, релизы, "
                       "любые изменения, то чего ты не знаешь). Сам ты это сделать не можешь. Перед вызовом одной "
                       "короткой фразой скажи, куда (по блоку «Куда уйдёт сейчас»).",
        "input_schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "Задача по-русски, со всеми деталями из просьбы."},
                "project": {"type": "string", "enum": projects or [default],
                            "description": f"Проект; не ясно - {default}."},
            },
            "required": ["summary", "project"],
        },
    }


def voice_brain_factory(cfg, link: AinandaLink | None = None, client=None):
    """Brain factory for tgcaller's Service (fast mode). One link + one API client for the whole process."""
    from tgcaller.brain import HANGUP_TOOL, Brain, make_client

    link = link or AinandaLink()
    shared = {"client": client}
    gender = getattr(cfg, "gender", "male")

    class AinandaVoiceBrain(Brain):
        def __init__(self):
            if shared["client"] is None:
                shared["client"] = make_client()
            super().__init__(cfg.brain_model, cfg.brain_max_tokens, cfg.brain_history, client=shared["client"],
                             gender=gender)
            self._ctx: dict | None = None

        async def before_turn(self) -> None:
            try:
                self._ctx = await link.context(gender)
            except Exception:  # noqa: BLE001
                self._ctx = None

        def turn_system(self):
            return self._ctx["system"] if self._ctx else super().turn_system()

        def tools(self) -> list[dict]:
            if not self._ctx:
                return super().tools()
            return [dispatch_tool(self._ctx["projects"], self._ctx["default_project"]), HANGUP_TOOL]

        def _project(self, tool_input: dict) -> str:
            ctx = self._ctx or {}
            p = str(tool_input.get("project") or "")
            return p if p in ctx.get("projects", []) else ctx.get("default_project", "")

        def task_text(self, tool_input: dict) -> str:
            s = super().task_text(tool_input)
            if not self._ctx or not s:
                return s
            return f"[{self._project(tool_input)}] {s}"

        def task_result(self, tool_input: dict) -> str:
            if not self._ctx:
                return super().task_result(tool_input)
            p = self._project(tool_input)
            return f"передано ({p}): {(self._ctx.get('where') or {}).get(p, 'в сессию')}"

    return AinandaVoiceBrain
