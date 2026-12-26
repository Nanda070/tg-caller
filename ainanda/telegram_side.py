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

from tgcaller import lang

from .config import RUN_DIR, TGCALL_SERVE_FILE, Settings, preview
from .engine import Engine, Msg
from .voice import split_project

log = logging.getLogger("ainanda")
OWNER_CHAT = "owner"
STATE_FILE = RUN_DIR / "ainanda_telegram.json"   # {"last_ts": ts of the last tgcall event handled}
FRESH_S = 120          # no saved state: only events this young count (the ring is old news)
TASK_MAX_AGE_S = 3600  # saved state: the owner's voice tasks and texts missed while we were down still count
CALL_EVENTS = ("call_started", "call_ended")
NOT_RUNNING = ("tgcall-serve is not running, so no Telegram texts or calls; the owner starts it with the "
               "\"Calls - on\" shortcut or `uv run tgcall-serve --resident` (it has no autostart)")


def read_serve(path=TGCALL_SERVE_FILE) -> dict | None:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if d.get("port") and d.get("token") else None
    except Exception:  # noqa: BLE001
        return None


class TelegramSide:
    name = "telegram"

    def __init__(self, s: Settings, serve_file=TGCALL_SERVE_FILE, state_file=None):
        self.s = s
        self.serve_file = serve_file
        self.state_file = state_file      # None: no persistence (tests)
        self._last_ts: float | None = self._load_ts()
        self._had_state = self._last_ts is not None
        self.engine: Engine | None = None
        self._hist: deque = deque(maxlen=60)
        self._last_id: int | None = None   # last event id seen (log only: ids restart at 1 with tgcall)
        self._n = 0
        self.connected = False
        self._seen_stream = False
        self.call_id = ""          # the live call (from tgcall's call_started / call_ended events)

    def _load_ts(self) -> float | None:
        if not self.state_file:
            return None
        try:
            return float(json.loads(self.state_file.read_text(encoding="utf-8"))["last_ts"])
        except Exception:  # noqa: BLE001
            return None

    def _save_ts(self) -> None:
        if not self.state_file or self._last_ts is None:
            return
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(json.dumps({"last_ts": self._last_ts}), encoding="utf-8")
        except OSError as e:
            log.warning("telegram: cannot save %s: %s", self.state_file, e)

    def _skip(self, ev: dict, first_connect: bool) -> bool:
        """Replay filter. Events are identified by their timestamp (monotonic across a tgcall restart; the ids
        restart at 1 and cannot be compared). Seen ones are skipped; on the first connect after our start only
        young events count, unless we have a saved position: then missed voice tasks and texts still count."""
        try:
            ts = float(ev.get("ts", 0))
        except (TypeError, ValueError):
            ts = 0.0
        if self._last_ts is not None and ts <= self._last_ts:
            return True
        if ev.get("type") in CALL_EVENTS:
            return False   # cheap state, replayed in order it ends up right
        age = time.time() - ts
        if ev.get("type") in ("task", "tg_text", "team_text") and self._had_state:
            return age > TASK_MAX_AGE_S
        return first_connect and age > FRESH_S

    async def _api(self, method: str, path: str, body: dict | None = None) -> dict:
        info = read_serve(self.serve_file)
        if not info:
            raise RuntimeError(NOT_RUNNING)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as sess:
                async with sess.request(method, f"http://127.0.0.1:{info['port']}{path}", json=body,
                                        headers={"Authorization": f"Bearer {info['token']}"}) as r:
                    d = await r.json(content_type=None)
                    if r.status >= 400 or (isinstance(d, dict) and d.get("ok") is False):
                        raise RuntimeError(f"tgcall {path}: {d.get('error') if isinstance(d, dict) else r.status}")
                    return d
        except aiohttp.ClientConnectorError:
            # serve.json is there but nobody listens: Windows was shut down with the service on
            raise RuntimeError(NOT_RUNNING) from None
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise RuntimeError(f"tgcall {path}: no answer ({type(e).__name__}); the request may have gone through") from e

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
                    log.info("telegram: tgcall-serve not available (%s), waiting", type(e).__name__)
                    warned = True
            self.connected = False
            await asyncio.sleep(3)

    async def _stream_once(self) -> None:
        info = read_serve(self.serve_file)
        if not info:
            raise RuntimeError("no serve.json")
        q = "?since=0"   # always the whole ring: tgcall may have restarted (ids from 1); we dedupe by timestamp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_read=60)) as sess:
            async with sess.get(f"http://127.0.0.1:{info['port']}/events{q}",
                                headers={"Authorization": f"Bearer {info['token']}"}) as r:
                if r.status != 200:
                    raise RuntimeError(f"events HTTP {r.status}")
                self.connected = True
                log.info("telegram: following tgcall events (last handled ts %s)", self._last_ts)
                first = not self._seen_stream
                self._seen_stream = True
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
                        if not isinstance(ev, dict):
                            continue
                        if isinstance(ev.get("id"), int):
                            self._last_id = ev["id"]
                        if self._skip(ev, first):
                            log.debug("telegram: skip %s id=%s (seen or old)", ev.get("type"), ev.get("id"))
                            continue
                        log.info("telegram: event %s id=%s", ev.get("type"), ev.get("id"))
                        try:
                            await self.on_event(ev)
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:  # noqa: BLE001
                            log.warning("telegram: event %s failed: %s: %s", ev.get("type"), type(e).__name__, e)
                        try:
                            self._last_ts = max(self._last_ts or 0.0, float(ev.get("ts", 0)))
                        except (TypeError, ValueError):
                            pass
                        self._save_ts()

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
        elif t == "team_text":
            # Somebody of the team, not the owner: told to the owner and to the project's session, never a task.
            name, text = str(ev.get("name", "?")), str(ev.get("text", "")).strip()
            log.info("telegram <- %s: %r", name, preview(text))
            self.engine.hub.team_message(self.s.tg_project, name, text)
            await self.send(OWNER_CHAT, f"{name}:\n\n{text}")
        elif t == "call_started":
            self.call_id = str(ev.get("call_id", ""))
        elif t == "call_ended":
            if str(ev.get("call_id", "")) == self.call_id:
                self.call_id = ""
        elif t == "task" and self.s.tg_route_voice_tasks:
            project, summary = split_project(str(ev.get("summary", "")), "")
            if project not in self.s.projects:
                project = self.s.guess_project(summary, self.s.tg_project)
            call_key = str(ev.get("call_id", "")) or "call"
            call_back = ev.get("call_back") is True
            if summary:
                r, merged = await self.engine.hub.voice_relay(call_key, project, summary, self.s.owner_id,
                                                              urgent=call_back)
                log.info("voice task -> %s%s%s", r.id, " (added to the request)" if merged else "",
                         ", call back when answered" if call_back else "")
            elif call_back:
                n = self.engine.hub.mark_callback(call_key)
                log.info("call back when answered: %d open request(s) of this call", n)

    # ---------- Platform interface ----------
    async def send(self, chat_id: str, text: str, reply_to: str | None = None, files: list[str] | None = None) -> list[str]:
        if files:
            raise ValueError("files cannot be sent to Telegram; nothing was sent, repeat it without files")
        if chat_id != OWNER_CHAT:   # one of the team, by name
            await self._api("POST", "/message", {"text": text, "to": chat_id})
            self._n += 1
            return [f"tg-out-{self._n}"]
        await self._api("POST", "/message", {"text": text})   # tgcall-serve splits a long one
        self._hist.append(f"[{time.strftime('%H:%M')}] AI Nanda: {' '.join(text.split())[:300]}")
        self._n += 1
        return [f"tg-out-{self._n}"]

    async def say_or_send(self, text: str, urgent: bool = False, call_id: str = "") -> str:
        """Answer for a voice task: spoken into the call while one is live; after it, a Telegram text
        (urgent: and a call back that reads it). Returns how it went: said | text | text+call."""
        try:
            st = await self._api("GET", "/status")
            call = st.get("call")
            if call and not (call.get("group") and call.get("id") != call_id):   # others listen in a group call: text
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
        return lang.t("chat.label.telegram_second")

    def default_project(self, chat_id: str) -> str:
        return self.s.tg_project
