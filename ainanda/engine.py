"""Conversation engine shared by Discord and Telegram text: debounce, guards, one Haiku call, relays, answers.

Platforms (discord_side.py, telegram_side.py, fakes in tests) implement the small `Platform` interface.
Messages reaching `incoming()` already passed the platform's gate (who may talk, mention rules).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Protocol

from . import persona
from .chat import ChatBrain, Decision, Turn, humanize, is_ban_question
from .config import Settings, preview
from .hub import Hub, Relay

log = logging.getLogger("ainanda")

BOT_WINDOW_S = 600
BAN_NOTE_COOLDOWN_S = 3600


class Platform(Protocol):
    name: str

    async def send(self, chat_id: str, text: str, reply_to: str | None = None, files: list[str] | None = None) -> list[str]: ...
    async def react(self, chat_id: str, message_id: str, emoji: str) -> None: ...
    async def unreact(self, chat_id: str, message_id: str, emoji: str) -> None: ...
    def typing(self, chat_id: str): ...
    async def history(self, chat_id: str, limit: int, before: str | None = None) -> list[str]: ...
    def chat_label(self, chat_id: str) -> str: ...
    def default_project(self, chat_id: str) -> str: ...


@dataclass
class Msg:
    platform: str
    chat_id: str
    message_id: str
    author_id: str
    author_name: str
    text: str
    author_is_bot: bool = False
    reply_to: str = ""          # id of the message this one replies to
    attachments: int = 0


class Engine:
    def __init__(self, s: Settings, brain: ChatBrain, hub: Hub, platforms: dict[str, Platform]):
        self.s = s
        self.brain = brain
        self.hub = hub
        self.platforms = platforms
        self.msg_relay: dict[tuple[str, str], str] = {}     # (platform, message id) -> relay id
        self._buf: dict[tuple[str, str, str], list[Msg]] = {}
        self._timers: dict[tuple[str, str, str], asyncio.Task] = {}
        self._bot_replies: dict[str, deque] = defaultdict(deque)
        self._ban_noted: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        hub.on_status = self._relay_status

    # ---------- inbound ----------
    async def incoming(self, m: Msg) -> None:
        p = self.platforms[m.platform]
        rid = self.msg_relay.get((m.platform, m.reply_to)) if m.reply_to else None
        r = self.hub.relays.get(rid) if rid else None
        if r and r.status in ("queued", "assigned"):
            await self.hub.followup(r, m.text, m.author_name)
            self.msg_relay[(m.platform, m.message_id)] = r.id
            await _quiet(p.react(m.chat_id, m.message_id, "👀"))
            return
        if is_ban_question(m.text):
            await self._ban_note(m)
            return
        key = (m.platform, m.chat_id, m.author_id)
        self._buf.setdefault(key, []).append(m)
        old = self._timers.get(key)
        if old and not old.done():
            old.cancel()
        self._timers[key] = asyncio.create_task(self._fire(key))

    async def _fire(self, key) -> None:
        try:
            await asyncio.sleep(self.s.debounce_s)
        except asyncio.CancelledError:
            return
        batch = self._buf.pop(key, [])
        self._timers.pop(key, None)
        if batch:
            try:
                await self.process(batch)
            except Exception as e:  # noqa: BLE001
                log.warning("reply failed: %s: %s", type(e).__name__, e)

    def _bot_budget_ok(self, chat_id: str) -> bool:
        q = self._bot_replies[chat_id]
        now = time.time()
        while q and now - q[0] > BOT_WINDOW_S:
            q.popleft()
        return len(q) < self.s.bot_reply_limit

    async def process(self, batch: list[Msg]) -> Decision:
        last = batch[-1]
        p = self.platforms[last.platform]
        is_owner = last.author_id == self.s.owner_id
        if last.author_is_bot and not self._bot_budget_ok(last.chat_id):
            log.info("bot loop guard: молчу / silent in %s", last.chat_id)
            return Decision(skipped="bot loop")
        async with self._locks[last.chat_id]:
            hist = await p.history(last.chat_id, self.s.history_messages, before=batch[0].message_id)
            opened = [f"{r.id}: {preview(r.summary, 120)}" for r in self.hub.open_relays()
                      if r.source == last.platform and r.chat_id == last.chat_id]
            turn = Turn(source=last.platform, chat_label=p.chat_label(last.chat_id),
                        default_project=p.default_project(last.chat_id), history=hist,
                        new=[(m.author_name, m.author_id, m.text + (f" [+{m.attachments} влож.]" if m.attachments else ""))
                             for m in batch],
                        author_is_owner=is_owner, author_is_bot=last.author_is_bot, open_relays=opened,
                        state=persona.state_block(self.hub, sorted(self.s.projects), source=last.platform,
                                                  chat_id=last.chat_id))
            t0 = time.time()
            typing = p.typing(last.chat_id) if self.s.typing else contextlib.nullcontext()
            async with typing:
                if self.brain.budget.allow():
                    d = await self.brain.respond(turn)
                elif is_owner:
                    # out of model budget: the owner still gets through, raw, to the session
                    d = Decision(relays=[{"project": turn.default_project, "kind": "task",
                                          "summary": "\n".join(m.text for m in batch)}], skipped="budget")
                else:
                    return Decision(skipped="budget")
                if d.text and self.s.typing:
                    await asyncio.sleep(max(0.0, min(0.6 + len(d.text) / 40, 3.5) - (time.time() - t0)))
            sent: list[str] = []
            if d.text:
                sent = await p.send(last.chat_id, d.text, reply_to=last.message_id if len(batch) > 1 or last.reply_to else None)
                if last.author_is_bot:
                    self._bot_replies[last.chat_id].append(time.time())
            if d.react:
                await _quiet(p.react(last.chat_id, last.message_id, d.react))
            for rel in d.relays:
                r = self.hub.new_relay(project=rel["project"], source=last.platform, chat_id=last.chat_id,
                                       message_id=last.message_id, author_id=last.author_id,
                                       author_name=last.author_name, is_owner=is_owner, kind=rel["kind"],
                                       text="\n".join(m.text for m in batch), summary=rel["summary"],
                                       channel_name=p.chat_label(last.chat_id))
                for mid in [m.message_id for m in batch] + sent:
                    self.msg_relay[(last.platform, mid)] = r.id
                await self.hub.route(r)
                if not d.text and not d.react:
                    await _quiet(p.react(last.chat_id, last.message_id, "👀"))
            return d

    async def _ban_note(self, m: Msg) -> None:
        """No answer at all; the owner's session hears that it was asked (once per person per hour)."""
        log.info("вопрос про баны/ToS: не отвечаю / ban question ignored (%s)", m.author_name)
        if time.time() - self._ban_noted.get(m.author_id, 0) < BAN_NOTE_COOLDOWN_S:
            return
        self._ban_noted[m.author_id] = time.time()
        p = self.platforms[m.platform]
        r = self.hub.new_relay(project=self.s.default_project, source="note", chat_id=m.chat_id, message_id=m.message_id,
                               author_id=m.author_id, author_name=m.author_name, is_owner=False, kind="info",
                               text=m.text, summary=f"{m.author_name} спросил про баны/ToS/риск в {p.chat_label(m.chat_id)}. "
                                                    "AI Nanda не отвечал (правило владельца). Ответ не нужен.",
                               channel_name=p.chat_label(m.chat_id))
        await self.hub.route(r)

    # ---------- relay status / answers ----------
    async def _relay_status(self, r: Relay) -> None:
        p = self.platforms.get(r.source)
        if not p or r.source != "discord":
            return
        if r.status == "queued":
            await _quiet(p.react(r.chat_id, r.message_id, "⏳"))
        elif r.status == "assigned":
            await _quiet(p.unreact(r.chat_id, r.message_id, "⏳"))

    async def deliver(self, r: Relay, text: str, style: str = "verbatim", files: list[str] | None = None) -> list[str]:
        """A coordinator's answer to relay r goes back where the question came from."""
        if r.source == "note":
            return []
        if r.source == "telegram_voice":
            await self.platforms["telegram"].say_or_send(humanize(text), urgent=r.urgent, call_id=r.message_id)
            return []
        p = self.platforms.get(r.source)
        if p is None:
            raise ValueError(f"no platform for {r.source}")
        if style == "voice":
            text = await self.brain.rewrite(text, p.chat_label(r.chat_id))
        else:
            text = humanize(text)
        ids = await p.send(r.chat_id, text, reply_to=r.message_id, files=files)
        for mid in ids:
            self.msg_relay[(r.source, mid)] = r.id
        return ids


async def _quiet(coro) -> None:
    try:
        await coro
    except Exception as e:  # noqa: BLE001
        log.debug("ignored: %s", type(e).__name__)
