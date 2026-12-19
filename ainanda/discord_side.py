"""C-Nanda's Discord connection (discord.py gateway). The only process that may use the C-Nanda token.

Intents: guilds, guild + DM messages, message content. No members intent (privileged): membership for the
"can view general dev chat" check comes from the message's Member object or a REST fetch_member, cached 10 min
and dropped on role / channel / member updates.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from pathlib import Path

import discord

from .chat import humanize
from tgcaller import lang

from .config import Settings, preview, secret
from .engine import Engine, Msg
from .gate import Gate, Incoming

log = logging.getLogger("ainanda")

VIEW_TTL_S = 600
MAX_LEN = 2000


def chunk(text: str, limit: int = MAX_LEN) -> list[str]:
    out = []
    t = text
    while len(t) > limit:
        cut = t.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = t.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = t.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        out.append(t[:cut])
        t = t[cut:].lstrip("\n")
    if t:
        out.append(t)
    return out


class DiscordSide:
    name = "discord"

    def __init__(self, s: Settings):
        self.s = s
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.dm_messages = True
        intents.message_content = True
        self.client = discord.Client(intents=intents, max_messages=2000)
        self.engine: Engine | None = None
        self.gate = Gate(s, self.can_view, self.dev_guild_id)
        self._view: dict[str, tuple[float, bool]] = {}
        self._sent: deque[int] = deque(maxlen=500)
        self._hist: dict[str, deque] = {}
        self.ready = asyncio.Event()
        self._wire()

    # ---------- lifecycle ----------
    async def start(self) -> None:
        token = secret(self.s.discord_env, "DISCORD_BOT_TOKEN")
        if not token:
            raise RuntimeError("DISCORD_BOT_TOKEN missing (discord_env in ainanda.toml)")
        await self.client.start(token, reconnect=True)

    async def close(self) -> None:
        await self.client.close()

    def _wire(self) -> None:
        c = self.client

        @c.event
        async def on_ready():
            log.info("discord: logged in as %s", c.user)
            self.ready.set()

        @c.event
        async def on_message(m: discord.Message):
            try:
                await self._on_message(m)
            except Exception as e:  # noqa: BLE001
                log.warning("on_message failed: %s: %s", type(e).__name__, e)

        @c.event
        async def on_guild_role_update(before, after):
            self._view.clear()

        @c.event
        async def on_guild_channel_update(before, after):
            if str(after.id) == self.s.gate_channel:
                self._view.clear()

        @c.event
        async def on_member_update(before, after):  # only with the members intent; TTL covers the rest
            self._view.pop(str(after.id), None)

        @c.event
        async def on_member_remove(member):
            self._view.pop(str(member.id), None)

    # ---------- access ----------
    def dev_guild_id(self) -> str:
        ch = self.client.get_channel(int(self.s.gate_channel))
        return str(ch.guild.id) if ch is not None and getattr(ch, "guild", None) else ""

    async def can_view(self, user_id: str, member: discord.Member | None = None) -> bool:
        hit = self._view.get(user_id)
        if hit and time.time() - hit[0] < VIEW_TTL_S:
            return hit[1]
        ch = self.client.get_channel(int(self.s.gate_channel))
        ok = False
        if ch is not None:
            g = ch.guild
            try:
                mem = member if member is not None and member.guild.id == g.id else g.get_member(int(user_id))
                if mem is None:
                    mem = await g.fetch_member(int(user_id))
                ok = ch.permissions_for(mem).view_channel
            except discord.NotFound:
                ok = False
            except discord.HTTPException as e:
                log.warning("fetch_member failed: %s", e.status)
                return False
        self._view[user_id] = (time.time(), ok)
        return ok

    # ---------- inbound ----------
    def _line(self, m: discord.Message) -> str:
        t = " ".join((m.content or "").split())[:300]
        if m.attachments:
            t += lang.t("chat.attach", n=len(m.attachments))
        return f"[{m.created_at.astimezone().strftime('%H:%M')}] {m.author.display_name}: {t}"

    async def _on_message(self, m: discord.Message) -> None:
        ch = m.channel
        cid = str(ch.id)
        is_dm = isinstance(ch, discord.DMChannel)
        parent = str(getattr(ch, "parent_id", "") or "") if isinstance(ch, discord.Thread) else ""
        if (parent or cid) in self.s.public_channels:
            return
        if cid in self._hist:
            self._hist[cid].append((m.id, self._line(m)))
        if m.author.id == self.client.user.id:
            return
        bot_id = self.client.user.id
        reply_to_bot = False
        ref = m.reference
        if ref and ref.message_id:
            if ref.message_id in self._sent:
                reply_to_bot = True
            elif isinstance(ref.resolved, discord.Message):
                reply_to_bot = ref.resolved.author.id == bot_id
        if isinstance(m.author, discord.Member):  # warm the access cache from the message itself
            if str(m.guild.id) == self.dev_guild_id():
                await self.can_view(str(m.author.id), member=m.author)
        inc = Incoming(author_id=str(m.author.id), author_is_bot=m.author.bot, is_dm=is_dm, channel_id=cid,
                       parent_id=parent, guild_id=str(m.guild.id) if m.guild else "",
                       mentions_bot=any(u.id == bot_id for u in m.mentions), reply_to_bot=reply_to_bot,
                       text=m.content or "")
        v = await self.gate.check(inc)
        if not v.deliver:
            return
        text = (m.content or "").replace(f"<@{bot_id}>", "").replace(f"<@!{bot_id}>", "").strip()
        log.info("discord <- %s in %s: %r", m.author.display_name, cid, preview(text))
        await self.engine.incoming(Msg("discord", cid, str(m.id), str(m.author.id), m.author.display_name, text,
                                       author_is_bot=m.author.bot, reply_to=str(ref.message_id) if ref and ref.message_id else "",
                                       attachments=len(m.attachments)))

    # ---------- Platform interface ----------
    async def _channel(self, chat_id: str):
        ch = self.client.get_channel(int(chat_id))
        if ch is None:
            try:
                ch = await self.client.fetch_channel(int(chat_id))
            except discord.HTTPException:
                ch = self.client.get_partial_messageable(int(chat_id))
        return ch

    async def _guard(self, chat_id: str):
        ch = await self._channel(chat_id)
        parent = str(getattr(ch, "parent_id", "") or "")
        if chat_id in self.s.public_channels or parent in self.s.public_channels:
            raise PermissionError("public public community channel: C-Nanda does not post there (Sans' area)")
        return ch

    async def send(self, chat_id: str, text: str, reply_to: str | None = None, files: list[str] | None = None) -> list[str]:
        ch = await self._guard(chat_id)
        text = humanize(text)
        parts = chunk(text) or [""]
        ids = []
        for i, part in enumerate(parts):
            kw = {}
            if i == 0 and reply_to:
                kw["reference"] = discord.MessageReference(message_id=int(reply_to), channel_id=int(chat_id),
                                                           fail_if_not_exists=False)
                kw["mention_author"] = False
            if i == len(parts) - 1 and files:
                kw["files"] = [discord.File(f, filename=Path(f).name) for f in files[:10]]
            msg = await ch.send(part or None, allowed_mentions=discord.AllowedMentions(everyone=False, roles=False,
                                                                                         users=True), **kw)
            self._sent.append(msg.id)
            ids.append(str(msg.id))
        return ids

    async def react(self, chat_id: str, message_id: str, emoji: str) -> None:
        ch = await self._guard(chat_id)
        await ch.get_partial_message(int(message_id)).add_reaction(emoji)

    async def unreact(self, chat_id: str, message_id: str, emoji: str) -> None:
        ch = await self._channel(chat_id)
        await ch.get_partial_message(int(message_id)).remove_reaction(emoji, self.client.user)

    async def edit(self, chat_id: str, message_id: str, text: str) -> None:
        ch = await self._guard(chat_id)
        await ch.get_partial_message(int(message_id)).edit(content=humanize(text)[:MAX_LEN])

    async def fetch(self, chat_id: str, limit: int = 20) -> list[dict]:
        ch = await self._guard(chat_id)
        out = []
        async for m in ch.history(limit=max(1, min(limit, 100))):
            out.append({"id": str(m.id), "author": m.author.display_name, "author_id": str(m.author.id),
                        "ts": m.created_at.isoformat(), "text": m.content,
                        "attachments": [a.url for a in m.attachments],
                        "reply_to": str(m.reference.message_id) if m.reference and m.reference.message_id else None})
        return list(reversed(out))

    @contextlib.asynccontextmanager
    async def typing(self, chat_id: str):
        ch = await self._channel(chat_id)
        try:
            async with ch.typing():
                yield
        except discord.HTTPException:
            yield

    async def history(self, chat_id: str, limit: int, before: str | None = None) -> list[str]:
        """Recent lines before `before` (the burst being answered). Seeded once by REST, then kept from the gateway."""
        if chat_id not in self._hist:
            ch = await self._channel(chat_id)
            buf: deque = deque(maxlen=max(limit, 50))
            try:
                async for m in ch.history(limit=limit + 10):
                    buf.appendleft((m.id, self._line(m)))
            except discord.HTTPException:
                pass
            self._hist[chat_id] = buf
        b = int(before) if before else None
        lines = [line for mid, line in self._hist[chat_id] if b is None or mid < b]
        return lines[-limit:]

    def chat_label(self, chat_id: str) -> str:
        ch = self.client.get_channel(int(chat_id))
        if ch is None:
            return f"Discord {chat_id}"
        if isinstance(ch, discord.DMChannel):
            return lang.t("chat.label.discord_dm", name=ch.recipient.display_name if ch.recipient else "?")
        guild = getattr(getattr(ch, "guild", None), "name", "")
        return f"Discord #{ch.name} ({guild})"

    def default_project(self, chat_id: str) -> str:
        ch = self.client.get_channel(int(chat_id))
        key = str(getattr(ch, "parent_id", "") or chat_id) if isinstance(ch, discord.Thread) else chat_id
        return self.s.channel_projects.get(key, self.s.default_project)
