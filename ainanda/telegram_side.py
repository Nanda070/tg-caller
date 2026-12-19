"""Telegram text chat with the owner, through tgcall-serve (which owns the Telegram session of the 2nd account).

tgcall-serve publishes `tg_text` events (owner's text messages to the second account) on GET /events; we answer
with POST /message. Optional: voice `task` events become coordinator relays (route_voice_tasks), and the
coordinator's answer is spoken into the call if one is active (POST /say), else sent as text.
No Telegram client here: one process per session file.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections import deque

import aiohttp

from .config import TGCALL_SERVE_FILE, Settings, preview
from .engine import Engine, Msg
from .voice import split_project

log = logging.getLogger("ainanda")
OWNER_CHAT = "owner"


def read_serve(path=TGCALL_SERVE_FILE) -> dict | None:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if d.get("port") and d.get("token") else None
    except Exception:  # noqa: BLE001
        return None


class TelegramSide:
    name = "telegram"

    def __init__(self, s: Settings, serve_file=TGCALL_SERVE_FILE):
        self.s = s
        self.serve_file = serve_file
        self.engine: Engine | None = None
        self._hist: deque = deque(maxlen=60)
        self._last_id: int | None = None
        self._n = 0
        self.connected = False
        self.call_id = ""          # the live call (from tgcall's call_started / call_ended events)

    async def _api(self, method: str, path: str, body: dict | None = None) -> dict:
        info = read_serve(self.serve_file)
        if not info:
            raise RuntimeError("tgcall-serve is not running")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as sess:
            async with sess.request(method, f"http://127.0.0.1:{info['port']}{path}", json=body,
                                    headers={"Authorization": f"Bearer {info['token']}"}) as r:
                d = await r.json(content_type=None)
                if r.status >= 400 or (isinstance(d, dict) and d.get("ok") is False):
                    raise RuntimeError(f"tgcall {path}: {d.get('error') if isinstance(d, dict) else r.status}")
                return d

    async def run(self) -> None:
        """Follow tgcall-serve's event stream forever (reconnects; waits while the service is down)."""
        warned = False
        while True:
            try:
                await self._stream_once()
                warned = False
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                if not warned:
                    log.info("telegram: tgcall-serve недоступен / not available (%s), жду", type(e).__name__)
                    warned = True
            self.connected = False
            await asyncio.sleep(3)

    async def _stream_once(self) -> None:
        info = read_serve(self.serve_file)
        if not info:
            raise RuntimeError("no serve.json")
        q = f"?since={self._last_id}" if self._last_id is not None else ""
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_read=60)) as sess:
            async with sess.get(f"http://127.0.0.1:{info['port']}/events{q}",
                                headers={"Authorization": f"Bearer {info['token']}"}) as r:
                if r.status != 200:
                    raise RuntimeError(f"events HTTP {r.status}")
                self.connected = True
                first = self._last_id is None
                buf = ""
                async for raw in r.content:
                    buf += raw.decode("utf-8", "replace")
                    while "\n\n" in buf:
                        block, buf = buf.split("\n\n", 1)
                        data = "\n".join(l[6:] for l in block.split("\n") if l.startswith("data: "))
                        if not data:
                            continue
                        try:
                            ev = json.loads(data)
                        except ValueError:
                            continue
                        if isinstance(ev.get("id"), int):
                            self._last_id = ev["id"]
                        if first and time.time() - float(ev.get("ts", 0)) > 120:
                            continue  # ring replay from before we started: old news
                        await self.on_event(ev)

    async def on_event(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "tg_text" and self.s.tg_enabled:
            text = str(ev.get("text", "")).strip()
            if not text:
                return
            self._hist.append(f"[{time.strftime('%H:%M')}] Nanda: {' '.join(text.split())[:300]}")
            log.info("telegram <- Nanda: %r", preview(text))
            await self.engine.incoming(Msg("telegram", OWNER_CHAT, str(ev.get("message_id", ev.get("id", ""))),
                                           self.s.owner_id, "Nanda", text))
        elif t == "call_started":
            self.call_id = str(ev.get("call_id", ""))
        elif t == "call_ended":
            if str(ev.get("call_id", "")) == self.call_id:
                self.call_id = ""
        elif t == "task" and self.s.tg_route_voice_tasks:
            project, summary = split_project(str(ev.get("summary", "")), "")
            if project not in self.s.projects:
                project = self.s.guess_project(summary, self.s.tg_project)
            if summary:
                r, merged = await self.engine.hub.voice_relay(str(ev.get("call_id", "")) or "call", project, summary,
                                                              self.s.owner_id)
                log.info("голосовая задача / voice task -> %s%s", r.id, " (добавлено к запросу)" if merged else "")

    # ---------- Platform interface ----------
    async def send(self, chat_id: str, text: str, reply_to: str | None = None, files: list[str] | None = None) -> list[str]:
        await self._api("POST", "/message", {"text": text[:4000]})
        self._hist.append(f"[{time.strftime('%H:%M')}] AI Nanda: {' '.join(text.split())[:300]}")
        self._n += 1
        return [f"tg-out-{self._n}"]

    async def say_or_send(self, text: str, urgent: bool = False, call_id: str = "") -> str:
        """Answer for a voice task: spoken into the call while one is live; after it, a Telegram text
        (urgent: and a call back that reads it). Returns how it went: said | text | text+call."""
        try:
            st = await self._api("GET", "/status")
            if st.get("call"):
                await self._api("POST", "/say", {"text": text[:2000]})
                return "said"
        except Exception:  # noqa: BLE001
            pass
        await self.send(OWNER_CHAT, text)
        if urgent:
            try:
                await self._api("POST", "/call", {"text": text[:600], "listen": True})
                return "text+call"
            except Exception as e:  # noqa: BLE001
                log.warning("callback failed: %s", e)
        return "text"

    async def react(self, chat_id: str, message_id: str, emoji: str) -> None:
        return None  # no reactions through tgcall-serve yet; silence is fine

    async def unreact(self, chat_id: str, message_id: str, emoji: str) -> None:
        return None

    @contextlib.asynccontextmanager
    async def typing(self, chat_id: str):
        yield

    async def history(self, chat_id: str, limit: int, before: str | None = None) -> list[str]:
        h = list(self._hist)
        return h[-(limit + 1):-1] if h else []  # the newest line is the message being answered

    def chat_label(self, chat_id: str) -> str:
        return "Telegram, личка с Nanda (второй аккаунт)"

    def default_project(self, chat_id: str) -> str:
        return self.s.tg_project
