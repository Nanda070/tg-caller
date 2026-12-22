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
- `task_result` tells the model next turn where it went;
- `web_search` (a lookup tool, see Brain.lookup) asks ainanda-serve to search the web in a call of its own.
  Why not the API's server tool inside this stream: a speculative turn is thrown away at every pause and would pay for
  its searches; the pages would sit in the call's history and slow down every later turn; and this brain can start
  tasks and hang up, so it should not read web pages at all. It gets a two-sentence answer instead.
If ainanda-serve is not running, each turn uses tgcaller's own prompt and tools (old behaviour).
"""
from __future__ import annotations

import json
import logging
import re
import time

import aiohttp

from tgcaller import lang

from . import lang_defaults  # noqa: F401
from .config import CHANNEL_SERVE_FILE, SERVE_FILE

log = logging.getLogger("tgcall")

STATIC_TTL_S = 600
STATIC_TIMEOUT_S = 8.0   # first build of the knowledge text after an ainanda restart can take a few seconds
STATIC_RETRY_S = 20.0    # not reachable: do not hammer it (and do not add seconds to every turn), log once per try
STATE_TIMEOUT_S = 0.35
SEARCH_TIMEOUT_S = 20.0   # a bit over web.VOICE_TIMEOUT_S: ainanda-serve gives up first and says why
PROJECT_RE = re.compile(r"^\[([\w.-]+)\]\s*")


def split_project(summary: str, default: str = "") -> tuple[str, str]:
    """'[my-app] do X' -> ('my-app', 'do X')."""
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
        self._static_failed_at = 0.0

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

    async def search(self, query: str, is_owner: bool = True) -> str:
        """Answer text from ainanda-serve (or why there is none). Cancelling it drops the search there too."""
        info = self.serve()
        if info:
            if self._session is None or self._session.closed:
                self._session = aiohttp.ClientSession()
            try:
                async with self._session.post(f"http://127.0.0.1:{info['port']}/voice/search",
                                              json={"query": query, "is_owner": is_owner},
                                              headers={"Authorization": f"Bearer {info['token']}"},
                                              timeout=aiohttp.ClientTimeout(total=SEARCH_TIMEOUT_S)) as r:
                    if r.status == 200:
                        return str((await r.json()).get("text") or lang.t("voice.web_failed"))
            except Exception as e:  # noqa: BLE001
                log.warning("web search failed: %s", type(e).__name__)
        return lang.t("voice.web_failed")

    async def context(self, gender: str = "male") -> dict | None:
        """{'system': [blocks], 'projects': [...], 'default_project': p, 'where': {...}} or None (not running)."""
        if self._static is None or self._static.get("_gender") != gender or time.time() - self._static_at > STATIC_TTL_S:
            if time.time() - self._static_failed_at >= STATIC_RETRY_S:
                st = await self._get(f"/voice/static?gender={gender}", STATIC_TIMEOUT_S)  # serve file re-read each time
                if st:
                    st["_gender"] = gender
                    self._static, self._static_at = st, time.time()
                    self._static_failed_at = 0.0
                else:
                    self._static_failed_at = time.time()
                    log.warning("ainanda-serve /voice/static not reachable: this turn runs without AI Nanda context "
                                "(%s)", "stale persona kept" if self._static else "plain voice brain")
        if self._static is None:
            return None
        state = await self._get("/voice/state", STATE_TIMEOUT_S) or {}
        system = [{"type": "text", "text": self._static["system"], "cache_control": {"type": "ephemeral"}}]
        if state.get("state"):
            system.append({"type": "text", "text": state["state"]})
        return {"system": system, "projects": self._static.get("projects", []), "model": self._static.get("model", ""),
                "web": bool(self._static.get("web")), "web_who": self._static.get("web_who", "everyone"),
                "default_project": self._static.get("default_project", ""), "where": state.get("where", {})}


def dispatch_tool(projects: list[str], default: str) -> dict:
    return {
        "name": "dispatch_task",
        "description": lang.t("voice.tool_desc"),
        "input_schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": lang.t("voice.tool_summary")},
                "project": {"type": "string", "enum": projects or [default],
                            "description": lang.t("voice.tool_project", default=default)},
                "call_back": {"type": "boolean", "description": lang.t("voice.tool_callback")},
            },
            "required": ["summary", "project"],
        },
    }


def search_tool() -> dict:
    return {"name": "web_search", "description": lang.t("voice.web_desc"),
            "input_schema": {"type": "object", "properties": {
                "query": {"type": "string", "description": lang.t("voice.web_query")}}, "required": ["query"]}}


def callback_tool() -> dict:
    return {"name": "callback_when_answered", "description": lang.t("voice.cb_desc"),
            "input_schema": {"type": "object", "properties": {}}}


def voice_brain_factory(cfg, link: AinandaLink | None = None, client=None):
    """Brain factory for tgcaller's Service (fast mode). One link + one API client for the whole process."""
    from tgcaller.brain import Brain, hangup_tool, make_client

    link = link or AinandaLink()
    shared = {"client": client}
    gender = getattr(cfg, "gender", "male")

    class AinandaVoiceBrain(Brain):
        lookup_tools = ("web_search",)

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
            if self._ctx and self._ctx.get("model"):
                self.model = self._ctx["model"]  # ainanda.toml voice_model (calls stay on the fast model)

        def turn_system(self):
            if not self._ctx:
                return super().turn_system()
            blk = self.call_block()
            return self._ctx["system"] + ([{"type": "text", "text": blk}] if blk else [])

        def tools(self) -> list[dict]:
            if not self._ctx:
                return super().tools()
            return [dispatch_tool(self._ctx["projects"], self._ctx["default_project"]), callback_tool(),
                    *([search_tool()] if self._may_search() else []), *self.answer_tools(), hangup_tool()]

        def _may_search(self) -> bool:
            # in a group call others may be talking: with who = "owner" nobody searches there
            ctx = self._ctx or {}
            return bool(ctx.get("web")) and (ctx.get("web_who") != "owner" or self.group_title is None)

        async def lookup(self, name: str, tool_input: dict) -> str:
            if not self._may_search():
                return lang.t("voice.web_off")
            return await link.search(str(tool_input.get("query") or ""), is_owner=self.group_title is None)

        def _project(self, tool_input: dict) -> str:
            ctx = self._ctx or {}
            p = str(tool_input.get("project") or "")
            return p if p in ctx.get("projects", []) else ctx.get("default_project", "")

        def task_text(self, tool_input: dict) -> str:
            s = super().task_text(tool_input)
            if not self._ctx or not s:
                return s
            return f"[{self._project(tool_input)}] {s}"

        def task_extra(self, tool_input: dict) -> dict:
            return {"call_back": True} if tool_input.get("call_back") is True else {}

        def task_result(self, tool_input: dict) -> str:
            if not self._ctx:
                return super().task_result(tool_input)
            p = self._project(tool_input)
            return lang.t("voice.result", project=p, where=(self._ctx.get("where") or {}).get(p, lang.t("voice.result_default")))

    return AinandaVoiceBrain
