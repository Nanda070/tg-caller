"""Group voice chats: the parts that need no live Telegram connection.

- `parse_service_message`: a raw Telegram service message -> GroupEvent (voice chat started / ended, someone
  was invited to it, an incoming conference call), or None.
- `owner_event`: the owner gate and the group allowlist (which events the service acts on).
- `mix_frames`: incoming group-call audio (one stream per speaker, keyed by ssrc) -> one mono stream + per-ssrc
  energy, so the service can tell who spoke an utterance (`SpeakerLog`).
- `addressed`: did a non-owner call the bot by name?

The Telegram side (backend.py) feeds these; the service (service.py) acts on them.
"""
from __future__ import annotations

import re
import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np

STARTED, ENDED, INVITED, CONFERENCE = "started", "ended", "invited", "conference"


@dataclass
class GroupEvent:
    kind: str  # started | ended | invited | conference
    chat_id: int  # group/supergroup: negative Bot-API style id; conference: the private chat (the inviter's id)
    from_id: int | None  # who did it (None: anonymous admin / channel)
    invited: tuple = ()  # invited: user ids
    message_id: int = 0  # conference: the invite message (py-tgcalls joins with it)
    title: str = ""
    username: str = ""


def _peer_id(peer) -> int | None:
    """Raw Peer -> Bot-API style id (users > 0, basic groups -N, channels/supergroups -100N)."""
    name = type(peer).__name__
    if name == "PeerUser":
        return peer.user_id
    if name == "PeerChat":
        return -peer.chat_id
    if name == "PeerChannel":
        return -1000000000000 - peer.channel_id
    return None


def _user_id(peer) -> int | None:
    return peer.user_id if type(peer).__name__ == "PeerUser" else None


def parse_service_message(msg, chats: dict | None = None) -> GroupEvent | None:
    """A raw `MessageService` (from UpdateNewMessage / UpdateNewChannelMessage) -> GroupEvent, or None."""
    if type(msg).__name__ != "MessageService":
        return None
    action = msg.action
    kind = type(action).__name__
    chat_id = _peer_id(msg.peer_id)
    if chat_id is None:
        return None
    sender = _user_id(msg.from_id) if getattr(msg, "from_id", None) is not None else None
    if sender is None and chat_id > 0 and not getattr(msg, "out", False):
        sender = chat_id  # private chat: the peer is the sender of an incoming message
    title = username = ""
    if chats:
        raw_id = getattr(msg.peer_id, "channel_id", None) or getattr(msg.peer_id, "chat_id", None)
        ch = chats.get(raw_id)
        if ch is not None:
            title = getattr(ch, "title", "") or ""
            username = getattr(ch, "username", "") or ""
    base = dict(chat_id=chat_id, from_id=sender, title=title, username=username, message_id=msg.id)
    if kind == "MessageActionGroupCall":
        if chat_id > 0:
            return None
        return GroupEvent(ENDED if action.duration is not None else STARTED, **base)
    if kind == "MessageActionInviteToGroupCall":
        if chat_id > 0:
            return None
        return GroupEvent(INVITED, invited=tuple(action.users or ()), **base)
    if kind == "MessageActionConferenceCall":
        if chat_id < 0 or getattr(msg, "out", False) or action.missed or action.duration:
            return None  # only a live invite someone sent us in a private chat
        return GroupEvent(CONFERENCE, **base)
    return None


def chat_allowed(ev: GroupEvent, allow: list) -> bool:
    """Allowlist from config (group_chats): ids or usernames. Empty = any group."""
    if not allow:
        return True
    keys = {str(ev.chat_id)}
    if ev.username:
        keys.add(ev.username.lower().lstrip("@"))
    return any(str(a).strip().lower().lstrip("@") in keys for a in allow)


def owner_event(ev: GroupEvent, owner_id: int | None, me_id: int | None, allow: list) -> str | None:
    """What the service should do with an event: "join", "leave" or None (ignore). Only the owner's actions count:
    he started a voice chat, invited this account into one, or sent us a conference call invite."""
    if owner_id is None:
        return None
    if ev.kind == ENDED:
        return "leave"
    if ev.from_id != owner_id:
        return None
    if ev.kind == CONFERENCE:
        return "join"  # a private chat with the owner: no group allowlist
    if not chat_allowed(ev, allow):
        return None
    if ev.kind == STARTED:
        return "join"
    if ev.kind == INVITED and me_id is not None and me_id in ev.invited:
        return "join"
    return None


def mix_frames(frames) -> tuple[bytes, dict[int, float]]:
    """[(ssrc, s16le mono pcm), ...] -> (mixed pcm, {ssrc: sum of squares}). Each speaker's chunks are joined in
    order, then the speakers are summed sample by sample (clipped)."""
    per: dict[int, list[bytes]] = {}
    for ssrc, data in frames:
        if data:
            per.setdefault(ssrc, []).append(data)
    if not per:
        return b"", {}
    arrs = {}
    for s, chunks in per.items():
        buf = b"".join(chunks)
        arrs[s] = np.frombuffer(buf[: len(buf) // 2 * 2], dtype="<i2")
    energy = {s: float(np.square(a.astype(np.float64)).sum()) for s, a in arrs.items()}
    if len(arrs) == 1:
        (a,) = arrs.values()
        return a.tobytes(), energy
    n = max(len(a) for a in arrs.values())
    acc = np.zeros(n, dtype=np.int32)
    for a in arrs.values():
        acc[: len(a)] += a
    return np.clip(acc, -32768, 32767).astype("<i2").tobytes(), energy


@dataclass
class SpeakerLog:
    """Who was talking when: per-ssrc energy over the last `keep_s` seconds. `ssrc_user` maps ssrc -> user id
    (from the participant list); `owner` is the owner's id."""
    owner: int | None
    keep_s: float = 60.0
    ssrc_user: dict = field(default_factory=dict)
    listed: bool = False  # this call has a participant list (groups): somebody who is not known as the owner is not him
    _log: deque = field(default_factory=deque)  # (time, ssrc, energy)

    def add(self, energy: dict[int, float], now: float | None = None) -> None:
        now = time.time() if now is None else now
        for s, e in energy.items():
            if e > 0:
                self._log.append((now, s, e))
        while self._log and now - self._log[0][0] > self.keep_s:
            self._log.popleft()

    @property
    def owner_ssrcs(self) -> set:
        return {s for s, u in self.ssrc_user.items() if u == self.owner}

    def speaker(self, t0: float, t1: float) -> str:
        """"owner" or "other" for the audio between t0 and t1. A conference call has no participant list: everyone is
        taken for the owner there, the bot simply answers what it hears."""
        mine = self.owner_ssrcs
        if not mine:
            return "other" if self.listed else "owner"
        tot: dict[int, float] = {}
        for t, s, e in self._log:
            if t0 - 0.05 <= t <= t1 + 0.05:
                tot[s] = tot.get(s, 0.0) + e
        total = sum(tot.values())
        if total <= 0:
            return "owner"
        return "owner" if sum(e for s, e in tot.items() if s in mine) / total >= 0.5 else "other"


def _norm(s: str) -> str:
    return " ".join(re.findall(r"\w+", s.lower().replace("ё", "е")))


def addressed(text: str, names) -> bool:
    """A non-owner's phrase is answered only if it names the bot (any of `names`, case and punctuation ignored)."""
    t = f" {_norm(text)} "
    return any(n and f" {_norm(n)} " in t for n in names)
