"""Conversation engine shared by Discord and Telegram text: debounce, guards, the chat brain, relays, answers.

Platforms (discord_side.py, telegram_side.py, fakes in tests) implement the small `Platform` interface.
Messages reaching `incoming()` already passed the platform's gate (who may talk, mention rules).

Besides answering, `tick(now)` (called by the service every few seconds) does two things on its own:
- follow-up on the owner's relays: "taken" when the session acknowledges (relays_acked), and one honest status
  line when a relay sits without answer for `nudge_after_s` (at most `max_nudges` times, never more often);
- every `sweep_interval_s` it reads `sweep_channels` (new messages since its last look) and lets the brain decide
  whether to chime in (usually it stays silent).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Callable, Protocol

from . import persona
from .chat import ChatBrain, Decision, Turn, humanize, is_ban_question
from tgcaller import lang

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
    direct: bool = True         # mention / reply to the bot / DM (False: channel without requireMention)
    images: list[dict] = field(default_factory=list)  # API image blocks of the message's pictures


@dataclass
class Track:
    """Follow-up state of one owner relay."""
    relay_id: str
    last: float                 # last thing the owner heard about it (relay, taken, progress, nudge)
    taken: bool = False
    nudges: int = 0


class Engine:
    def __init__(self, s: Settings, brain: ChatBrain, hub: Hub, platforms: dict[str, Platform],
                 clock: Callable[[], float] = time.time):
        self.s = s
        self.now = clock
        self.tracks: dict[str, Track] = {}
        self._said: dict[str, deque] = defaultdict(lambda: deque(maxlen=6))
        self._handled: deque = deque(maxlen=500)
        self._seen: dict[str, str] = {}            # sweep: last message id looked at per channel
        self._swept_at: dict[str, float] = {}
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
        for r in hub.open_relays():   # from before a restart: replies to them and the owner's status lines go on
            self.msg_relay[(r.source, r.message_id)] = r.id
            if r.is_owner and r.source in ("discord", "telegram"):
                self.tracks[r.id] = Track(r.id, self.now(), taken=bool(r.acked_by))

    # ---------- inbound ----------
    async def incoming(self, m: Msg) -> None:
        p = self.platforms[m.platform]
        self._handled.append(m.message_id)   # at once: a sweep in the debounce pause must not answer it too
        rid = self.msg_relay.get((m.platform, m.reply_to)) if m.reply_to else None
        r = self.hub.relays.get(rid) if rid else None
        is_owner = m.author_id == self.s.owner_id
        if r and r.status in ("queued", "assigned") and (is_owner or not r.is_owner):
            # someone else's reply under the owner's task is no part of the task: it goes to the brain as a message
            await self.hub.followup(r, m.text, m.author_name, is_owner=is_owner)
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
            log.info("bot loop guard: silent in %s", last.chat_id)
            return Decision(skipped="bot loop")
        def raw(why: str) -> Decision:
            # no model for this one: the owner still gets through, in his own words, to the session
            return Decision(relays=[{"project": p.default_project(last.chat_id), "kind": "task",
                                     "summary": "\n".join(m.text for m in batch)}], skipped=why)

        async with self._locks[last.chat_id]:
            hist = await p.history(last.chat_id, self.s.history_messages, before=batch[0].message_id)
            opened = [f"{r.id}: {preview(r.summary, 120)}" for r in self.hub.open_relays()
                      if r.source == last.platform and r.chat_id == last.chat_id]
            turn = Turn(source=last.platform, chat_label=p.chat_label(last.chat_id),
                        default_project=p.default_project(last.chat_id), history=hist,
                        new=[(m.author_name, m.author_id, m.text + (lang.t("chat.attach", n=m.attachments) if m.attachments else ""))
                             for m in batch],
                        author_is_owner=is_owner, author_is_bot=last.author_is_bot, open_relays=opened,
                        state=persona.state_block(self.hub, sorted(self.s.projects), source=last.platform,
                                                  chat_id=last.chat_id),
                        direct=any(m.direct for m in batch), chat_id=last.chat_id,
                        said=list(self._said[last.chat_id]),
                        images=[(f"{m.author_name} #{m.message_id}", b) for m in batch for b in m.images])
            t0 = time.time()
            typing = p.typing(last.chat_id) if self.s.typing else contextlib.nullcontext()
            async with typing:
                if self.brain.budget.allow():
                    try:
                        d = await self.brain.respond(turn)
                    except Exception as e:  # noqa: BLE001
                        if not is_owner:
                            raise
                        log.warning("no answer from the model, passing the owner's words on: %s: %s", type(e).__name__, e)
                        d = raw("error")
                    if is_owner and d.skipped == "refusal" and not (d.text or d.relays):
                        d = raw("refusal")
                elif is_owner:
                    d = raw("budget")
                else:
                    return Decision(skipped="budget")
                if d.text and self.s.typing:
                    await asyncio.sleep(max(0.0, min(0.6 + len(d.text) / 40, 3.5) - (time.time() - t0)))
            sent: list[str] = []
            if d.text:
                try:
                    sent = await p.send(last.chat_id, d.text, reply_to=last.message_id if len(batch) > 1 or last.reply_to else None)
                    self._said[last.chat_id].append(d.text)
                except Exception as e:  # noqa: BLE001
                    if not d.relays:
                        raise
                    log.warning("the line about the relay was not posted (%s), the relay goes on", type(e).__name__)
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
                if is_owner:
                    self.tracks[r.id] = Track(r.id, self.now())
                await self.hub.route(r)
                if not d.text and not d.react:
                    await _quiet(p.react(last.chat_id, last.message_id, "👀"))
            return d

    async def _ban_note(self, m: Msg) -> None:
        """No answer at all; the owner's session hears that it was asked (once per person per hour)."""
        log.info("ban question ignored (%s)", m.author_name)
        if time.time() - self._ban_noted.get(m.author_id, 0) < BAN_NOTE_COOLDOWN_S:
            return
        self._ban_noted[m.author_id] = time.time()
        p = self.platforms[m.platform]
        r = self.hub.new_relay(project=self.s.default_project, source="note", chat_id=m.chat_id, message_id=m.message_id,
                               author_id=m.author_id, author_name=m.author_name, is_owner=False, kind="info",
                               text=m.text, summary=lang.t("chat.ban_relay_summary", name=m.author_name, where=p.chat_label(m.chat_id)),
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
            if files:
                raise ValueError("files cannot be sent to Telegram; nothing was sent, repeat it without files")
            how = await self.platforms["telegram"].say_or_send(humanize(text), urgent=r.urgent and not r.called_back,
                                                               call_id=r.message_id)
            if how == "text+call":
                r.called_back = True   # one call per request, whatever comes next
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
        self._said[r.chat_id].append(text)
        tr = self.tracks.get(r.id)
        if tr:
            tr.last, tr.taken = self.now(), True
        return ids

    # ---------- follow-up on the owner's relays ----------
    async def relays_acked(self, relays: list[Relay]) -> None:
        """The session confirmed it got the request: tell the owner once, with which session took it."""
        for r in relays:
            tr = self.tracks.get(r.id)
            if not tr or tr.taken or r.answers or r.status != "assigned":
                continue
            tr.taken, tr.last = True, self.now()
            c = self.hub.coords.get(r.coord_id)
            who = (lang.t("session.name", project=r.project)
                   + (" " + lang.t("session.quote", text=c.title) if c and c.title else ""))
            await self._post_about(r, lang.t("chat.follow.taken", session=who, project=r.project))

    async def followup_tick(self) -> None:
        now = self.now()
        for rid, tr in list(self.tracks.items()):
            r = self.hub.relays.get(rid)
            if r is None or r.status not in ("queued", "assigned"):
                del self.tracks[rid]
                continue
            if now - tr.last < self.s.nudge_after_s or tr.nudges >= self.s.max_nudges:
                continue
            tr.nudges += 1
            tr.last = now
            mins = max(1, round((now - r.created) / 60))
            await self._post_about(r, lang.t("chat.follow.nudge", id=r.id, mins=mins, state=self.hub.relay_state(r)))

    async def _post_about(self, r: Relay, text: str) -> None:
        p = self.platforms.get(r.source)
        if p is None or r.source not in ("discord", "telegram"):
            return
        try:
            ids = await p.send(r.chat_id, humanize(text), reply_to=r.message_id if r.source == "discord" else None)
        except Exception as e:  # noqa: BLE001
            log.warning("follow-up post failed: %s", type(e).__name__)
            return
        for mid in ids:
            self.msg_relay[(r.source, mid)] = r.id
        self._said[r.chat_id].append(text)

    # ---------- the bot's own look at the chat ----------
    async def sweep_tick(self) -> None:
        if self.s.sweep_interval_s <= 0 or "discord" not in self.platforms:
            return
        now = self.now()
        for ch in self.s.sweep_channels or ([self.s.gate_channel] if self.s.gate_channel else []):
            if now - self._swept_at.get(ch, -1e18) < self.s.sweep_interval_s:
                continue
            self._swept_at[ch] = now
            try:
                await self.sweep(ch)
            except Exception as e:  # noqa: BLE001
                log.warning("sweep of %s failed: %s: %s", ch, type(e).__name__, e)

    async def sweep(self, chat_id: str) -> Decision | None:
        p = self.platforms["discord"]
        if not hasattr(p, "since"):
            return None
        marker = self._seen.get(chat_id)
        items = await p.since(chat_id, marker)
        if items:
            self._seen[chat_id] = items[-1]["id"]
        if marker is None:
            return None  # first look after a start: only remember where we are
        bot = self.s.bot_id
        new = [i for i in items if i["author_id"] != bot and i["id"] not in self._handled
               and not is_ban_question(i["line"])]
        if not new or not self.brain.budget.allow():
            return None
        async with self._locks[chat_id]:
            hist = await p.history(chat_id, self.s.history_messages, before=new[0]["id"])
            turn = Turn(source="discord", chat_label=p.chat_label(chat_id), default_project=p.default_project(chat_id),
                        history=hist, new=[("", "", i["line"]) for i in new], author_is_owner=False,
                        state=persona.state_block(self.hub, sorted(self.s.projects), source="discord", chat_id=chat_id),
                        direct=False, mode="sweep", chat_id=chat_id, said=list(self._said[chat_id]))
            d = await self.brain.respond(turn)
            ids = {i["id"] for i in new}
            target = d.reply_to if d.reply_to in ids else ""
            if d.text:
                await p.send(chat_id, d.text, reply_to=target or None)
                self._said[chat_id].append(d.text)
            if d.react:
                await _quiet(p.react(chat_id, target or new[-1]["id"], d.react))
            log.info("sweep %s: %d new, %s", chat_id, len(new), "spoke" if d.text else ("reacted" if d.react else "silent"))
            return d

    async def tick(self) -> None:
        await self.followup_tick()
        await self.sweep_tick()


async def _quiet(coro) -> None:
    try:
        await coro
    except Exception as e:  # noqa: BLE001
        log.debug("ignored: %s", type(e).__name__)
