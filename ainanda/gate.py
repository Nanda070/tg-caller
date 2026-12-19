"""Who may talk to AI Nanda in Discord, and when a message is addressed to it. Pure logic (tested offline).

Owner's rule (2026-12-19): everyone who can VIEW the dev server's general dev chat may talk to AI Nanda, in that
channel, in the other dev-server channels they can see, and in DMs. Tasks still only from the owner (chat.py).
Mention rules come from the Discord plugin's access.json (per channel requireMention, threads inherit the parent;
mentionPatterns), default: mention required in guild channels, never in DMs.
The PhoeCord public user channels are never read (Sans' area).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from .config import Settings


@dataclass
class Incoming:
    author_id: str
    author_is_bot: bool
    is_dm: bool
    channel_id: str
    parent_id: str = ""        # thread parent, if the channel is a thread
    guild_id: str = ""
    mentions_bot: bool = False
    reply_to_bot: bool = False
    text: str = ""


@dataclass
class Verdict:
    deliver: bool
    reason: str = ""


def load_access(path: str) -> dict:
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


class Gate:
    def __init__(self, s: Settings, can_view: Callable[[str], Awaitable[bool]], dev_guild_id: Callable[[], str],
                 access: Callable[[], dict] | None = None):
        self.s = s
        self.can_view = can_view
        self.dev_guild_id = dev_guild_id
        self.access = access or (lambda: load_access(s.access_file))

    async def check(self, m: Incoming) -> Verdict:
        if m.author_id == self.s.bot_id:
            return Verdict(False, "self")
        key = m.parent_id or m.channel_id
        if key in self.s.public_channels or m.channel_id in self.s.public_channels:
            return Verdict(False, "public channel")
        acc = self.access()
        if m.is_dm:
            if acc.get("dmPolicy") == "disabled":
                return Verdict(False, "dm disabled")
            if m.author_id in acc.get("allowFrom", []) or await self.can_view(m.author_id):
                return Verdict(True, "dm")
            return Verdict(False, "dm: no dev access")
        groups = acc.get("groups", {}) or {}
        policy = groups.get(key)
        in_dev = bool(m.guild_id) and m.guild_id == self.dev_guild_id()
        if policy is None and not in_dev:
            return Verdict(False, "channel not served")
        allow = (policy or {}).get("allowFrom") or []
        if not (m.author_id in allow or await self.can_view(m.author_id)):
            return Verdict(False, "no dev access")
        require = (policy or {}).get("requireMention", True)
        if require and not (m.mentions_bot or m.reply_to_bot or self._pattern(acc, m.text)):
            return Verdict(False, "not mentioned")
        return Verdict(True, "channel")

    @staticmethod
    def _pattern(acc: dict, text: str) -> bool:
        for p in acc.get("mentionPatterns", []) or []:
            try:
                if re.search(p, text or "", re.I):
                    return True
            except re.error:
                pass
        return False
