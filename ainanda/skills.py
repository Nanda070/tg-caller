"""Read-only tools the chat brain may call inside one turn: live sessions, real chat history, memory.

Nothing here changes anything; every answer comes from the hub's own state, the platform's message history or
the configured memory files. When something is unknown the tool says so, so the model has no reason to guess.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from tgcaller import lang

from .config import Settings, preview
from .memory import Memory, clean

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger("ainanda")

READ_TOOLS = ("sessions_status", "read_channel", "read_thread", "memory_lookup", "view_image")


def tool_defs() -> list[dict]:
    return [
        {
            "name": "sessions_status",
            "description": lang.t("skills.sessions_desc"),
            "input_schema": {"type": "object", "properties": {
                "project": {"type": "string", "description": lang.t("skills.sessions_project")}},
                "additionalProperties": False},
        },
        {
            "name": "read_channel",
            "description": lang.t("skills.read_desc"),
            "input_schema": {"type": "object", "properties": {
                "channel": {"type": "string", "description": lang.t("skills.read_channel")},
                "limit": {"type": "integer", "description": "1-50, default 20"},
                "before": {"type": "string", "description": lang.t("skills.read_before")}},
                "required": ["channel"], "additionalProperties": False},
        },
        {
            "name": "read_thread",
            "description": lang.t("skills.thread_desc"),
            "input_schema": {"type": "object", "properties": {
                "thread": {"type": "string", "description": lang.t("skills.thread_arg")},
                "limit": {"type": "integer", "description": "1-50, default 30"}},
                "required": ["thread"], "additionalProperties": False},
        },
        {
            "name": "view_image",
            "description": lang.t("skills.image_desc"),
            "input_schema": {"type": "object", "properties": {
                "message_id": {"type": "string", "description": lang.t("skills.image_message")},
                "channel": {"type": "string", "description": lang.t("skills.read_channel")}},
                "required": ["message_id"], "additionalProperties": False},
        },
        {
            "name": "memory_lookup",
            "description": lang.t("skills.memory_desc"),
            "input_schema": {"type": "object", "properties": {
                "query": {"type": "string", "description": lang.t("skills.memory_query")}},
                "required": ["query"], "additionalProperties": False},
        },
    ]


def _age(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 90:
        return f"{sec}s"
    if sec < 5400:
        return f"{sec // 60}m"
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"


class Skills:
    def __init__(self, s: Settings, hub: "Hub", platforms: dict, memory: Memory | None = None):
        self.s = s
        self.hub = hub
        self.platforms = platforms
        self.memory = memory or Memory(s.memory_paths)

    async def run(self, name: str, inp: dict, *, source: str = "", chat_id: str = "") -> str | list:
        try:
            if name == "sessions_status":
                return self.sessions_status(str(inp.get("project") or ""))
            if name == "read_channel":
                return await self.read(str(inp.get("channel") or chat_id), inp.get("limit") or 20,
                                       str(inp.get("before") or "") or None, source=source, chat_id=chat_id)
            if name == "read_thread":
                return await self.read(str(inp.get("thread") or ""), inp.get("limit") or 30, None,
                                       source=source, chat_id=chat_id, thread=True)
            if name == "view_image":
                return await self.view_image(str(inp.get("message_id") or "").strip().lstrip("#"),
                                             str(inp.get("channel") or ""), source=source, chat_id=chat_id)
            if name == "memory_lookup":
                q = str(inp.get("query") or "")
                return self.memory.lookup(q) or lang.t("skills.memory_none", query=q)
        except PermissionError as e:
            return lang.t("skills.denied", why=str(e))
        except Exception as e:  # noqa: BLE001
            log.warning("tool %s failed: %s: %s", name, type(e).__name__, e)
            return lang.t("skills.failed", name=name)
        return lang.t("skills.unknown", name=name)

    # ---------- sessions ----------
    def sessions_status(self, project: str = "") -> str:
        """Every live coordinator per project (busy/idle, title, last prompt, PR) and the open relays it holds."""
        now = self.hub.now()
        self.hub.refresh_transcripts()
        projects = [project] if project else sorted(set(self.s.projects) | {c.project for c in self.hub.live()})
        lines = [lang.t("skills.sessions_header")]
        for p in projects:
            coords = sorted(self.hub.live(p), key=lambda c: -c.last_active)
            queued = [r for r in self.hub.relays.values() if r.project == p and r.status == "queued"]
            if not coords:
                lines.append(lang.t("skills.no_session", project=p))
            active = self.hub.pick(p)
            for c in coords:
                state = lang.t("skills.busy") if c.in_turn(now) else (lang.t("skills.working") if c.working(now, self.s)
                                                              else lang.t("skills.idle", ago=_age(now - c.last_active)))
                if c.connections == 0:
                    state += lang.t("skills.reconnecting")
                bits = [f"- {p}: {c.id}" + (f" «{c.title}»" if c.title else "") + f" - {state}"
                        + (lang.t("skills.routed_here") if active and active.id == c.id else "")]
                if c.last_prompt:
                    bits.append(lang.t("skills.last_prompt", text=preview(c.last_prompt, 140)))
                if c.pr:
                    bits.append(f"  PR {c.pr}")
                for r in sorted((r for r in self.hub.relays.values() if r.coord_id == c.id
                                 and r.status in ("assigned",)), key=lambda r: r.created):
                    bits.append(self._relay_line(r, now))
                lines.append("\n".join(bits))
            for r in queued:
                lines.append(self._relay_line(r, now))
        recent = [r for r in self.hub.relays.values() if r.status == "answered" and now - r.created < 6 * 3600]
        for r in sorted(recent, key=lambda r: -r.created)[:5]:
            lines.append(self._relay_line(r, now))
        lines.append(lang.t("skills.sessions_note"))
        return "\n".join(lines)

    def _relay_line(self, r, now: float) -> str:
        if r.status == "queued":
            st = lang.t("skills.r_queued")
        elif r.status == "answered":
            st = lang.t("skills.r_answered", text=preview(r.answers[-1] if r.answers else "", 140))
        elif r.answers:
            st = lang.t("skills.r_progress", text=preview(r.answers[-1], 120))
        elif r.acked:
            st = lang.t("skills.r_acked")
        else:
            st = lang.t("skills.r_sent")
        return (f"  {r.id} [{r.kind}] {lang.t('skills.from')} {r.author_name}, {_age(now - r.created)} "
                f"{lang.t('skills.ago')}: {preview(r.summary.replace(chr(10), ' '), 110)} -> {st}")

    # ---------- pictures ----------
    async def view_image(self, message_id: str, channel: str, *, source: str, chat_id: str) -> str | list:
        """The pictures of one Discord message as image blocks (a tool_result may carry them)."""
        d = self.platforms.get("discord")
        if d is None or not hasattr(d, "images") or not self.s.see_images:
            return lang.t("skills.no_discord")
        here = channel in ("", "here", "this", "current")
        ref = chat_id if here and source == "discord" else channel
        if not ref:
            return lang.t("skills.no_discord")
        blocks, line = await d.images(ref, message_id, current=chat_id if source == "discord" else "")
        if not blocks:
            return lang.t("skills.image_none", line=preview(line, 200))
        return [{"type": "text", "text": lang.t("skills.image_header", line=preview(line, 200))}] + blocks

    # ---------- history ----------
    async def read(self, ref: str, limit, before: str | None, *, source: str, chat_id: str, thread: bool = False) -> str:
        d = self.platforms.get("discord")
        here = ref in ("", "here", "this", "current", chat_id)
        if here and source and source != "discord":   # this Telegram chat: its own short history
            p = self.platforms.get(source)
            lines = await p.history(chat_id, int(limit or 20)) if p else []
            return "\n".join(lines) or lang.t("skills.read_empty")
        if here:
            ref = chat_id
        if d is None or not hasattr(d, "read"):
            return lang.t("skills.no_discord")
        limit = max(1, min(int(limit or 20), 50))
        lines, label, more = await d.read(ref, limit, before, thread=thread, current=chat_id if source == "discord" else "")
        if not lines:
            return lang.t("skills.read_empty_in", label=label)
        head = lang.t("skills.read_header", label=label, n=len(lines))
        tail = lang.t("skills.read_more", before=more) if more else lang.t("skills.read_start")
        return clean(head + "\n" + "\n".join(lines) + "\n" + tail)
