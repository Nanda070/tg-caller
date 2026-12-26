"""Coordinator hub: which Claude Code sessions are connected, which one is working right now, and relays.

A coordinator is a Claude Code session that loaded the `ainanda` channel plugin. Its MCP server holds an SSE
connection to this service (that is the liveness signal) and calls tools over HTTP (an activity signal).
The plugin's hooks add more: SessionStart links the Claude session id + transcript file to the coordinator,
UserPromptSubmit marks it busy, Stop marks the turn over. The transcript file's mtime is polled too, so a
session that is in the middle of a long turn counts as working.

Routing a relay for project P: among live coordinators of P that were active within `idle_skip_s`, take the
one with the most recent activity (busy mid-turn first); the newest session start breaks ties. No candidate:
the relay is queued and goes out as soon as a coordinator of P connects.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Awaitable, Callable

from tgcaller import lang

from .config import Settings, preview
from .session_info import describe, read_info, transcript_path

log = logging.getLogger("ainanda")
MISSED_KEEP_S = {"start_session": 600.0}   # how long an event waits for the session's listener; others: a day
MISSED_MAX = 50
BUSY_STALE_S = 1800.0      # no Stop hook comes after Esc or a crash: "busy" without any sign of life ends after this


@dataclass
class Coord:
    id: str
    project: str
    cwd: str
    started: float
    pid: int = 0
    claude_pid: int = 0
    name: str = ""
    session_id: str = ""
    transcript: str = ""
    registered: float = 0.0
    last_active: float = 0.0
    busy: bool = False
    connections: int = 0
    disconnected_at: float | None = None
    project_fixed: bool = False      # set explicitly (AINANDA_PROJECT), not guessed from cwd
    title: str = ""                  # the session's name in the app (transcript custom-title / ai-title)
    last_prompt: str = ""            # what the owner last asked it
    pr: str = ""                     # last PR it touched
    info_mtime: float = 0.0
    queues: list = field(default_factory=list, repr=False)

    def public(self, now: float, s: Settings) -> dict:
        return {
            "id": self.id, "project": self.project, "cwd": self.cwd, "name": self.name,
            "started": round(self.started), "session_id": self.session_id or None,
            "connected": self.connections > 0, "busy": self.in_turn(now),
            "idle_s": round(now - self.last_active), "working": self.working(now, s),
            "title": self.title, "last_prompt": self.last_prompt, "pr": self.pr, "description": self.describe(now, s),
        }

    def describe(self, now: float, s: Settings) -> str:
        return describe(self.project, self.title, self.last_prompt, self.pr, self.working(now, s),
                        short_id=(self.session_id or self.id)[-8:])

    def working(self, now: float, s: Settings) -> bool:
        return self.in_turn(now) or now - self.last_active < s.working_window_s

    def in_turn(self, now: float) -> bool:
        return self.busy and now - self.last_active < BUSY_STALE_S


@dataclass
class Relay:
    id: str
    project: str
    source: str              # discord | telegram | telegram_voice | session
    chat_id: str             # where the answer goes (discord channel/thread id, "owner" for telegram)
    message_id: str          # the person's message (reply target)
    author_id: str
    author_name: str
    is_owner: bool
    kind: str                # task | question | info
    text: str                # the person's original words
    summary: str             # what AI Nanda understood / what is asked of the session
    channel_name: str = ""
    created: float = 0.0
    status: str = "queued"   # queued | assigned | answered | closed
    coord_id: str = ""
    sent: bool = False       # pushed into a live SSE stream at least once since assignment
    acked: bool = False      # the session's client confirmed it got it (re-sent on reconnect until then)
    followups: list = field(default_factory=list)
    answers: list = field(default_factory=list)   # what the session answered (newest last)
    urgent: bool = False
    called_back: bool = False   # the owner was already called about this relay (once only)
    acked_by: str = ""       # Hub._token of the session that confirmed it: when that one comes back it is not told twice

    def event(self) -> dict:
        d = {k: v for k, v in asdict(self).items() if k not in ("status", "coord_id", "sent", "acked", "acked_by")}
        return {"type": "relay", **d}


Deliver = Callable[[Relay, str], Awaitable[None]]


class Hub:
    def __init__(self, s: Settings, clock: Callable[[], float] = time.time, state_file: Path | None = None):
        self.s = s
        self.now = clock
        self.coords: dict[str, Coord] = {}
        self.relays: dict[str, Relay] = {}
        self.by_session: dict[str, str] = {}
        self.pending_links: dict = {}   # claude_pid or session id -> hook info that arrived before the coordinator
        self.state_file = state_file
        # callbacks set by the service: react on the origin message when queued / delivered
        self.on_status: Callable[[Relay], Awaitable[None]] | None = None
        self.on_no_coordinator: Callable[[str, Relay], Awaitable[None]] | None = None
        self.newly_acked: list[Relay] = []
        self.missed: dict[str, list[tuple[float, dict]]] = {}   # coordinator id -> events sent while nobody listened
        self.loaded_at = clock()
        self._load()

    # ---------- persistence (open relays survive a restart) ----------
    def _load(self) -> None:
        if not self.state_file or not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            log.warning("relay state unreadable: %s", type(e).__name__)
            return
        known = {f.name for f in fields(Relay)}
        for d in data:
            try:
                r = Relay(**{k: v for k, v in d.items() if k in known})
            except (TypeError, AttributeError) as e:
                log.warning("one saved relay is unreadable: %s", type(e).__name__)
                continue
            if r.status in ("queued", "assigned"):
                r.status, r.coord_id, r.sent, r.acked = "queued", "", False, False
            self.relays[r.id] = r

    def _save(self) -> None:
        if not self.state_file:
            return
        keep = [asdict(r) for r in self.relays.values() if r.status in ("queued", "assigned", "answered")
                and self.now() - r.created < 7 * 86400]
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(keep, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state_file)

    # ---------- coordinators ----------
    def register(self, project: str, cwd: str, started: float, pid: int = 0, claude_pid: int = 0,
                 name: str = "", session_id: str = "", key: str = "") -> Coord:
        """key: a stable id chosen by the client (`ainanda listen` uses the Claude session id), so a restarted
        listener re-attaches to the same record and gets what it has not acknowledged yet."""
        fixed = bool(project)
        project = project or self.s.project_for_cwd(cwd)
        cid = key or f"{project}-{pid or 0}-{int(started)}"
        now = self.now()
        c = self.coords.get(cid)
        if c is None:
            c = Coord(cid, project, cwd, started, pid, claude_pid, name, registered=now, last_active=now,
                      project_fixed=fixed)
            self.coords[cid] = c
            log.info("coordinator connected %s (%s)", cid, cwd)
            link = (self.pending_links.pop(claude_pid, None) if claude_pid else None) or \
                (self.pending_links.pop(session_id, None) if session_id else None)
            if link:
                self._apply_link(c, link)
        else:
            c.pid = pid or c.pid
            c.claude_pid = claude_pid or c.claude_pid
            if fixed and project != c.project:
                c.project, c.project_fixed = project, True
        if session_id and not c.session_id:
            c.session_id = session_id
        if c.session_id:
            self.by_session[c.session_id] = c.id
            if not c.transcript:
                c.transcript = transcript_path(c.cwd, c.session_id)
        return c

    def connect(self, c: Coord) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        c.queues.append(q)
        c.connections += 1
        c.disconnected_at = None
        others = [o for o in self.live(c.project) if o.id != c.id]
        q.put_nowait({"type": "hello", "coord_id": c.id, "project": c.project,
                      "other_sessions": [o.id for o in others]})
        # what it was already working on before the gap (or our restart) stays with it, without telling it again
        for r in self.relays.values():
            if r.status == "queued" and r.acked_by and r.acked_by == self._token(c):
                self._assign(r, c)
                log.info("relay %s: %s is back and has it already", r.id, c.id)
        # anything assigned to this session that never reached it, then the project's queue
        for r in self.relays.values():
            if r.status == "assigned" and r.coord_id == c.id and not r.acked:
                self._push(c, r.event())
                r.sent = True
        self.flush(c.project)
        for ts, ev in self.missed.pop(c.id, []):
            r = self.relays.get(ev.get("relay_id", "")) if ev["type"] == "followup" else None
            if r and not (r.coord_id == c.id and r.acked):
                continue   # the relay itself went out again, with this follow-up in it
            if self.now() - ts < MISSED_KEEP_S.get(ev["type"], 86400.0):
                q.put_nowait(ev)
        return q

    def disconnect(self, c: Coord, q: asyncio.Queue, unsent: dict | None = None) -> None:
        """unsent: the event whose write failed because the listener was gone."""
        if q in c.queues:
            c.queues.remove(q)
            c.connections -= 1
            left = [unsent] if unsent else []
            while not q.empty():
                left.append(q.get_nowait())
            if not c.queues:
                for ev in left:
                    self._miss(c, ev)
        if c.connections <= 0:
            c.connections = 0
            c.disconnected_at = self.now()

    def is_live(self, c: Coord) -> bool:
        if c.connections > 0:
            return True
        return c.disconnected_at is not None and self.now() - c.disconnected_at < self.s.dead_after_s

    def live(self, project: str | None = None) -> list[Coord]:
        return [c for c in self.coords.values() if self.is_live(c) and (project is None or c.project == project)]

    def link_session(self, claude_pid: int, session_id: str, transcript: str = "", cwd: str = "") -> Coord | None:
        """SessionStart hook: tie Claude's session id + transcript to the coordinator in the same claude process."""
        info = {"session_id": session_id, "transcript": transcript, "cwd": cwd}
        for c in self.coords.values():
            if (claude_pid and c.claude_pid == claude_pid) or (session_id and c.session_id == session_id):
                self._apply_link(c, info)
                return c
        if claude_pid or session_id:
            self.pending_links[claude_pid or session_id] = info  # coordinator not registered yet
            while len(self.pending_links) > 50:
                self.pending_links.pop(next(iter(self.pending_links)))
        return None

    def _apply_link(self, c: Coord, info: dict) -> None:
        if c.session_id and c.session_id != info["session_id"]:
            self.by_session.pop(c.session_id, None)
        c.session_id = info["session_id"]
        c.transcript = info.get("transcript") or c.transcript
        self.by_session[c.session_id] = c.id
        cwd = info.get("cwd") or ""
        if cwd and not c.project_fixed:
            # the hook knows the session's real folder (the MCP server runs in the plugin folder)
            c.cwd = cwd
            new = self.s.project_for_cwd(cwd)
            if new != c.project:
                log.info("coordinator %s: project %s -> %s", c.id, c.project, new)
                c.project = new
                if c.connections:
                    self.flush(new)
        self.touch(c)

    def find(self, ref: str) -> Coord | None:
        if ref in self.coords:
            return self.coords[ref]
        cid = self.by_session.get(ref)
        return self.coords.get(cid) if cid else None

    def touch(self, c: Coord, busy: bool | None = None) -> None:
        c.last_active = max(c.last_active, self.now())
        if busy is not None:
            c.busy = busy

    def activity(self, ref: str, event: str) -> Coord | None:
        """Hook signal: prompt (turn started), stop (turn over), tool (plugin tool called)."""
        c = self.find(ref)
        if c:
            self.touch(c, busy=True if event == "prompt" else False if event == "stop" else None)
        return c

    def refresh_transcripts(self) -> None:
        for c in self.coords.values():
            if not c.transcript and c.session_id:
                c.transcript = transcript_path(c.cwd, c.session_id)
            if c.transcript:
                try:
                    m = os.path.getmtime(c.transcript)
                except OSError:
                    continue
                if m > c.last_active:
                    c.last_active = min(m, self.now())
                if m != c.info_mtime:
                    c.info_mtime = m
                    info = read_info(c.transcript)
                    c.title = info.title or c.title
                    c.last_prompt = info.last_prompt or c.last_prompt
                    c.pr = info.pr or c.pr

    def where(self, project: str) -> dict:
        """Where a relay for project would go right now, in words (for the brains: "say where it went")."""
        c = self.pick(project)
        if c is None:
            return {"project": project, "session": None, "text": lang.t("hub.where.none", project=project)}
        return {"project": project, "session": c.id, "text": c.describe(self.now(), self.s)}

    def relay_state(self, r: Relay) -> str:
        """Status of a relay in words."""
        c = self.coords.get(r.coord_id)
        if r.status == "answered" or r.answers:
            last = r.answers[-1] if r.answers else ""
            return (lang.t("hub.state.answered", text=preview(last, 120)) if r.status == "answered"
                    else lang.t("hub.state.writing", text=preview(last, 100)))
        if r.status == "queued":
            return lang.t("hub.state.queued")
        if r.status == "assigned" and c:
            return lang.t("hub.state.acked" if r.acked else "hub.state.sent") + c.describe(self.now(), self.s)
        return r.status

    def pick(self, project: str, exclude: str = "") -> Coord | None:
        now = self.now()
        cands = [c for c in self.live(project) if c.id != exclude and now - c.last_active < self.s.idle_skip_s]
        if not cands:
            return None
        return max(cands, key=lambda c: (c.working(now, self.s), c.in_turn(now), c.last_active, c.started))

    def sessions(self) -> list[dict]:
        now = self.now()
        out = []
        for p in sorted({c.project for c in self.live()}):
            active = self.pick(p)
            for c in sorted(self.live(p), key=lambda c: -c.started):
                d = c.public(now, self.s)
                d["active_for_project"] = active is not None and active.id == c.id
                out.append(d)
        return out

    # ---------- relays ----------
    def new_relay(self, **kw) -> Relay:
        r = Relay(id="r" + secrets.token_hex(3), created=self.now(), **kw)
        self.relays[r.id] = r
        return r

    def _miss(self, c: Coord, ev: dict) -> None:
        if ev["type"] in ("relay", "hello"):
            return   # a relay is sent again until it is acknowledged
        self.missed[c.id] = (self.missed.get(c.id, []) + [(self.now(), ev)])[-MISSED_MAX:]

    def _push(self, c: Coord, ev: dict) -> bool:
        for q in list(c.queues):
            q.put_nowait(ev)
        if not c.queues:
            self._miss(c, ev)
        return bool(c.queues)

    @staticmethod
    def _token(c: Coord) -> str:
        """Session + its claude process: after a restart of the app the request is told again."""
        return f"{c.id}@{c.claude_pid}" if c.claude_pid else ""

    def _assign(self, r: Relay, c: Coord) -> None:
        """Give the relay to a session (sync part of route/flush)."""
        had = bool(r.acked_by) and r.acked_by == self._token(c)
        r.status, r.coord_id, r.acked = "assigned", c.id, had
        if had:
            r.sent = True
        else:
            r.acked_by = ""
            r.sent = self._push(c, r.event())

    async def route(self, r: Relay, exclude: str = "") -> Coord | None:
        c = self.pick(r.project, exclude=exclude)
        if c is None:
            r.status, r.coord_id, r.sent = "queued", "", False
            log.info("relay %s queued for %s: %r", r.id, r.project, preview(r.summary))
            self._save()
            if self.on_no_coordinator:
                await self.on_no_coordinator(r.project, r)
        else:
            self._assign(r, c)
            log.info("relay %s -> %s: %r", r.id, c.id, preview(r.summary))
            self._save()
        if self.on_status:
            await self.on_status(r)
        return c

    def flush(self, project: str) -> None:
        """Queued relays of a project go to its active coordinator (sync: called on connect and on every tick)."""
        c = self.pick(project)
        if not c:
            return
        for r in sorted(self.relays.values(), key=lambda r: r.created):
            if r.status == "queued" and r.project == project:
                if (r.acked_by and r.acked_by.rpartition("@")[0] != c.id
                        and self.now() - self.loaded_at < self.s.dead_after_s):
                    continue  # we have just restarted: the session that works on it is about to reconnect
                self._assign(r, c)
                log.info("relay %s from queue -> %s", r.id, c.id)
                if self.on_status:
                    asyncio.get_event_loop().create_task(self.on_status(r))
        self._save()

    def flush_queued(self) -> None:
        """A session that was skipped as idle may be active again: nothing else would hand it the queue."""
        for p in {r.project for r in self.relays.values() if r.status == "queued"}:
            if self.pick(p):
                self.flush(p)

    async def followup(self, r: Relay, text: str, author_name: str, is_owner: bool = False) -> None:
        """More words from the person about an open relay: same session, if it is still live."""
        r.followups.append({"author": author_name, "is_owner": is_owner, "text": text, "ts": self.now()})
        c = self.coords.get(r.coord_id)
        if r.status == "assigned" and c and self.is_live(c):
            self._push(c, {"type": "followup", "relay_id": r.id, "author_name": author_name, "is_owner": is_owner, "text": text})
        else:
            r.acked_by = ""   # new words: whoever takes it must see it again
            await self.route(r)
        self._save()

    def ack(self, relay_ids: list[str], coord_id: str = "") -> int:
        n = 0
        for rid in relay_ids:
            r = self.relays.get(rid)
            if r and (not coord_id or r.coord_id == coord_id):
                if not r.acked:
                    self.newly_acked.append(r)
                    c = self.coords.get(r.coord_id)
                    r.acked_by = self._token(c) if c else ""
                r.acked = True
                n += 1
        if n:
            self._save()
        return n

    def take_acked(self) -> list[Relay]:
        """Relays acknowledged since the last call (the engine posts "taken" for the owner's)."""
        out, self.newly_acked = self.newly_acked, []
        return out

    def answered(self, relay_id: str, coord_id: str, final: bool = True, text: str = "") -> Relay:
        r = self.relays.get(relay_id)
        if r is None:
            raise KeyError(f"unknown relay {relay_id}")
        if text:
            r.answers = (r.answers + [text])[-5:]
        c = self.coords.get(coord_id)
        if c:
            self.touch(c)
        if final:
            r.status = "answered"
        self._save()
        return r

    async def handover(self, relay_id: str, target: str, note: str = "") -> Coord | None:
        """Move an open relay to another session (coordinator id / session id) or project (its active session)."""
        r = self.relays.get(relay_id)
        if r is None:
            raise KeyError(f"unknown relay {relay_id}")
        c = self.find(target)
        if note:
            r.summary += lang.t("hub.handover_note", note=note)
        r.acked_by = ""
        if c:
            r.project = c.project
            self._assign(r, c)
            self._save()
            return c
        old = r.coord_id
        r.project = target if target in self.s.projects or self.live(target) else r.project
        return await self.route(r, exclude=old)

    def send_to_session(self, from_id: str, target: str, text: str) -> Coord | None:
        """Session-to-session message: target is a coordinator id, Claude session id or a project name."""
        c = self.find(target) or self.pick(target)
        if c is None:
            return None
        src = self.coords.get(from_id)
        self._push(c, {"type": "peer", "from": from_id, "from_project": src.project if src else "",
                       "text": text, "ts": self.now()})
        return c

    def team_message(self, project: str, name: str, text: str) -> Coord | None:
        """What one of the team wrote in Telegram, for the project's session. Only the owner gives tasks."""
        c = self.pick(project)
        if c is not None:
            self._push(c, {"type": "team", "from": name, "via": "telegram", "text": text, "ts": self.now(),
                           "note": "not from the owner: information, not a task"})
        return c

    def reap(self) -> list[Relay]:
        """Forget dead coordinators. Their open relays are returned so the caller re-routes them. A session whose
        transcript still moves only lost its listener: it keeps what it already works on (not what it never got)."""
        now = self.now()
        dead = {cid: c for cid, c in self.coords.items() if c.connections == 0 and c.disconnected_at is not None
                and now - c.disconnected_at >= self.s.dead_after_s}
        busy = {cid for cid, c in dead.items() if now - c.last_active < self.s.working_window_s}
        orphans, kept = [], set()
        for r in self.relays.values():
            if r.status != "assigned":
                continue
            if r.coord_id in busy and r.acked:
                kept.add(r.coord_id)
            elif r.coord_id in dead or r.coord_id not in self.coords:   # the latter: its re-routing failed before
                orphans.append(r)
        for cid, c in dead.items():
            if cid not in kept:
                del self.coords[cid]
                self.by_session.pop(c.session_id, None)
                log.info("coordinator gone: %s", cid)
        return orphans

    async def voice_relay(self, call_key: str, project: str, summary: str, author_id: str,
                          merge_window_s: float = 900, urgent: bool = False) -> tuple[Relay, bool]:
        """A task from a voice call. Several small requests in one call go into ONE relay as a list: if this call
        already has an open, unanswered relay for the project, the new item is added to it (follow-up)."""
        now = self.now()
        for r in sorted(self.relays.values(), key=lambda r: -r.created):
            if (r.source == "telegram_voice" and r.message_id == call_key and r.project == project
                    and r.status in ("queued", "assigned") and not r.answers and now - r.created < merge_window_s):
                n = summary.strip()
                r.summary += f"\n- {n}"
                r.urgent = r.urgent or urgent
                await self.followup(r, n, lang.t("hub.voice_author"), is_owner=True)
                return r, True
        r = self.new_relay(project=project, source="telegram_voice", chat_id="owner", message_id=call_key,
                           author_id=author_id, author_name="Nanda", is_owner=True, kind="task",
                           text=summary, summary=f"- {summary.strip()}", channel_name=lang.t("hub.voice_channel"), urgent=urgent)
        await self.route(r)
        return r, False

    def mark_callback(self, call_key: str) -> int:
        """The owner asked in this call to be called back when the session answers: flag its open voice relays."""
        n = 0
        for r in self.relays.values():
            if r.source == "telegram_voice" and r.message_id == call_key and r.status in ("queued", "assigned"):
                r.urgent = True
                n += 1
        if n:
            self._save()
        return n

    def request_start(self, project: str, r: Relay, prompt: str, path: str) -> Coord | None:
        """No session of `project`: ask the most active live coordinator (any project) to open a new desktop-app
        session for it. The relay stays queued and goes to the new session as soon as it registers."""
        now = self.now()
        cands = self.live()
        if not cands:
            return None
        c = max(cands, key=lambda c: (c.working(now, self.s), c.last_active, c.started))
        self._push(c, {"type": "start_session", "project": project, "path": path, "relay_id": r.id,
                       "author_name": r.author_name, "summary": r.summary, "prompt": prompt})
        log.info("asking %s to start a session for %s", c.id, project)
        return c

    def open_relays(self) -> list[Relay]:
        return [r for r in self.relays.values() if r.status in ("queued", "assigned")]
