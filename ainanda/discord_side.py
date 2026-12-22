"""C-Nanda's Discord connection (discord.py gateway). The only process that may use the C-Nanda token.

Intents: guilds, guild + DM messages, message content. No members intent (privileged): membership for the
"can view general dev chat" check comes from the message's Member object or a REST fetch_member, cached 10 min
and dropped on role / channel / member updates.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import re
import time
from collections import deque
from pathlib import Path

import aiohttp
import discord

from .chat import humanize
from tgcaller import lang

from .config import Settings, preview, secret
from .engine import Engine, Msg
from .gate import Gate, Incoming, load_access

log = logging.getLogger("ainanda")

VIEW_TTL_S = 600
NET_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError, asyncio.TimeoutError)
LOGIN_RETRY_S = (5.0, 60.0)     # first and longest pause
MAX_LEN = 2000
IMAGE_TYPES = {"image/png": "image/png", "image/jpeg": "image/jpeg", "image/jpg": "image/jpeg",
               "image/gif": "image/gif", "image/webp": "image/webp"}
IMAGE_EXT = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
IMAGE_MAX_BYTES = 3_700_000   # the API takes 5 MB of base64 per image
IMAGES_PER_MESSAGE = 4


def image_type(a) -> str:
    """The API media type of an attachment that is a picture the model can look at, else ''."""
    ct = (getattr(a, "content_type", "") or "").split(";")[0].strip().lower()
    if ct in IMAGE_TYPES:
        return IMAGE_TYPES[ct]
    return IMAGE_EXT.get(Path(getattr(a, "filename", "") or "").suffix.lower(), "")


def sniff_image(data: bytes) -> str:
    """The type the bytes really have: Discord says image/webp for some PNGs, and the API refuses the whole request."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


async def image_blocks(attachments) -> list[dict]:
    """The message's pictures as API image blocks (base64), at most IMAGES_PER_MESSAGE, none over the size cap."""
    out = []
    for a in attachments or []:
        mt = image_type(a)
        if not mt or (getattr(a, "size", 0) or 0) > IMAGE_MAX_BYTES:
            continue
        try:
            data = await a.read()
        except Exception as e:  # noqa: BLE001  (also a dropped connection: the text is still worth an answer)
            log.warning("image %s not read: %s", getattr(a, "filename", "?"), e)
            continue
        out.append({"type": "image", "source": {"type": "base64", "media_type": sniff_image(data) or mt,
                                                "data": base64.b64encode(data).decode()}})
        if len(out) >= IMAGES_PER_MESSAGE:
            break
    return out


def render_extras(m) -> str:
    """Attachments (file names), embeds (titles), stickers: what a person sees besides the text."""
    bits = []
    files = [getattr(a, "filename", "") or "file" for a in (getattr(m, "attachments", None) or [])]
    if files:
        bits.append(lang.t("chat.render.files", names=", ".join(files[:6]) + (" …" if len(files) > 6 else "")))
    for e in (getattr(m, "embeds", None) or [])[:3]:
        t = " ".join(str(getattr(e, "title", "") or getattr(e, "description", "") or getattr(e, "url", "") or "").split())
        kind = getattr(e, "type", "") or ""
        if t or kind:
            bits.append(lang.t("chat.render.embed", text=(t[:100] or kind)))
    st = [getattr(x, "name", "") for x in (getattr(m, "stickers", None) or [])]
    if st:
        bits.append(lang.t("chat.render.sticker", names=", ".join(st)))
    return (" " + " ".join(bits)) if bits else ""


def render(m, bot_id: int = 0) -> str:
    """One history line: '[19.12 17:46] ken (id) ↪ AI Nanda: text [files: a.png] [embed: ...] #msgid'."""
    when = m.created_at.astimezone().strftime("%d.%m %H:%M")
    a = m.author
    who = lang.t("chat.render.you") if bot_id and a.id == bot_id else f"{a.display_name} ({a.id}{', bot' if a.bot else ''})"
    ref = getattr(m, "reference", None)
    to = ""
    if ref is not None and getattr(ref, "message_id", None):
        res = getattr(ref, "resolved", None)
        name = getattr(getattr(res, "author", None), "display_name", "") if res is not None else ""
        if res is not None and bot_id and getattr(getattr(res, "author", None), "id", 0) == bot_id:
            name = "AI Nanda"
        to = f" ↪ {name or '#' + str(ref.message_id)}"
    t = " ".join((m.content or "").split())
    if len(t) > 500:
        t = t[:500] + "…"
    return f"[{when}] {who}{to}: {t}{render_extras(m)} #{m.id}"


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
        # discord.py reconnects by itself only after the first login: at logon the network may not be up yet, and an
        # error here would end the whole service
        delay = LOGIN_RETRY_S[0]
        while True:
            try:
                await self.client.login(token)
                break
            except discord.LoginFailure:
                raise
            except NET_ERRORS as e:
                log.warning("discord: login failed (%s), again in %.0fs", type(e).__name__, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, LOGIN_RETRY_S[1])
        await self.client.connect(reconnect=True)

    async def close(self) -> None:
        await self.client.close()

    def _wire(self) -> None:
        c = self.client

        @c.event
        async def on_ready():
            log.info("discord: logged in as %s", c.user)
            self._hist.clear()   # a new session (sleep, long network loss) has a gap: read the channels again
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
        return render(m, self.client.user.id if self.client.user else 0)

    def _entry(self, m: discord.Message) -> tuple:
        return (m.id, str(m.author.id), bool(m.author.bot), self._line(m))

    async def _on_message(self, m: discord.Message) -> None:
        ch = m.channel
        cid = str(ch.id)
        is_dm = isinstance(ch, discord.DMChannel)
        parent = str(getattr(ch, "parent_id", "") or "") if isinstance(ch, discord.Thread) else ""
        if (parent or cid) in self.s.public_channels:
            return
        if cid in self._hist:
            self._hist[cid].append(self._entry(m))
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
        extra = render_extras(m)
        images = await image_blocks(m.attachments) if self.s.see_images else []
        await self.engine.incoming(Msg("discord", cid, str(m.id), str(m.author.id), m.author.display_name,
                                       (text + extra).strip() if extra else text,
                                       author_is_bot=m.author.bot, reply_to=str(ref.message_id) if ref and ref.message_id else "",
                                       direct=is_dm or inc.mentions_bot or reply_to_bot, images=images))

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
            raise PermissionError("public community channel: C-Nanda does not post there (Sans' area)")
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
                        "embeds": [e.title or e.description or e.url or "" for e in m.embeds],
                        "stickers": [st.name for st in getattr(m, "stickers", [])],
                        "reply_to": str(m.reference.message_id) if m.reference and m.reference.message_id else None})
        return list(reversed(out))

    # ---------- reading for the brain (read_channel / read_thread) ----------
    def _readable(self, ch, current: str) -> bool:
        cid = str(getattr(ch, "id", ""))
        parent = str(getattr(ch, "parent_id", "") or "")
        if cid in self.s.public_channels or parent in self.s.public_channels:
            raise PermissionError("public community channel (Sans' area)")
        if cid == current:
            return True
        if isinstance(ch, discord.DMChannel) or getattr(ch, "guild", None) is None:
            raise PermissionError("someone else's DMs")
        groups = (load_access(self.s.access_file).get("groups") or {})
        return str(ch.guild.id) == self.dev_guild_id() or cid in groups or parent in groups

    async def _resolve(self, ref: str, thread: bool):
        """A channel/thread by id, <#id>, link or name (dev server first)."""
        r = (ref or "").strip()
        m = re.search(r"(\d{15,22})\D*$", r)
        if m:
            return await self._channel(m.group(1))
        name = r.lstrip("#").strip().lower().replace(" ", "-")
        guilds = [g for g in self.client.guilds if str(g.id) == self.dev_guild_id()] + \
                 [g for g in self.client.guilds if str(g.id) != self.dev_guild_id()]
        for g in guilds:
            pool = list(g.threads) if thread else list(g.text_channels) + list(g.threads)
            if thread and not any(t.name.lower().replace(" ", "-") == name for t in pool):
                try:
                    pool += await g.active_threads()
                except discord.HTTPException:
                    pass
            for c in pool:
                if c.name.lower().replace(" ", "-") == name:
                    return c
            for c in pool:
                if name and name in c.name.lower().replace(" ", "-"):
                    return c
        raise LookupError(f"no channel or thread named {ref!r}")

    async def read(self, ref: str, limit: int, before: str | None, thread: bool = False,
                   current: str = "") -> tuple[list[str], str, str]:
        """(lines oldest first, label, id to pass as `before` for older messages or '')."""
        try:
            ch = await self._resolve(ref, thread)
        except LookupError as e:
            return [], str(e), ""
        if not self._readable(ch, current):
            raise PermissionError("not a dev-server channel")
        kw = {"limit": limit + 1}
        if before and before.isdigit():
            kw["before"] = discord.Object(id=int(before))
        msgs = [m async for m in ch.history(**kw)]
        more = str(msgs[limit - 1].id) if len(msgs) > limit else ""
        msgs = list(reversed(msgs[:limit]))
        return [self._line(m) for m in msgs], self.chat_label(str(ch.id)), more

    async def images(self, ref: str, message_id: str, current: str = "") -> tuple[list[dict], str]:
        """(image blocks, line describing the message) of one message, for the view_image tool."""
        try:
            ch = await self._resolve(ref or current, False)
        except LookupError as e:
            return [], str(e)
        if not self._readable(ch, current):
            raise PermissionError("not a dev-server channel")
        try:
            m = await ch.fetch_message(int(message_id))
        except (ValueError, discord.NotFound):
            return [], f"no message {message_id} in {self.chat_label(str(ch.id))}"
        return await image_blocks(m.attachments), self._line(m)

    async def since(self, chat_id: str, after: str | None, limit: int = 60) -> list[dict]:
        """Messages after `after` (oldest first) for the periodic look at a channel."""
        await self.history(chat_id, 1)  # seeds the gateway-fed buffer
        a = int(after) if after else None
        return [{"id": str(mid), "author_id": aid, "is_bot": bot, "line": line}
                for mid, aid, bot, line in self._hist.get(chat_id, ()) if a is None or mid > a][-limit:]

    @contextlib.asynccontextmanager
    async def typing(self, chat_id: str):
        t = None
        try:
            t = (await self._channel(chat_id)).typing()
            await t.__aenter__()
        except NET_ERRORS:
            t = None   # only decoration
        try:
            yield
        finally:
            if t is not None:
                await t.__aexit__(None, None, None)

    async def history(self, chat_id: str, limit: int, before: str | None = None) -> list[str]:
        """Recent lines before `before` (the burst being answered). Seeded once by REST, then kept from the gateway."""
        if chat_id not in self._hist:
            buf: deque = deque(maxlen=max(limit, 80))
            try:
                ch = await self._channel(chat_id)
                async for m in ch.history(limit=max(limit, 30) + 10):
                    buf.appendleft(self._entry(m))
            except NET_ERRORS as e:
                log.warning("history of %s not read: %s", chat_id, type(e).__name__)
                return []   # not kept: the next message tries again
            self._hist[chat_id] = buf
        b = int(before) if before else None
        lines = [line for mid, _, _, line in self._hist[chat_id] if b is None or mid < b]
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
