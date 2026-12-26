"""Persistent call service: owns the Telegram session, runs calls and conversations.

Control API lives in api.py; this module is the logic. Everything Telegram-specific
goes through a Backend (backend.py), so tests can use a fake one.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from . import tts
from .backend import ANSWERED, DECLINED, NO_ANSWER, Backend
from .config import (EXIT_ERROR, EXIT_NO_ANSWER, EXIT_OK, REC_CHANNELS, REC_RATE, RUN_DIR, STATE_FILE, Config,
                     preview)
from . import lang
from .brain import Brain, cut_mark
from .groupcall import CONFERENCE, ENDED, GroupEvent, SpeakerLog, addressed, chat_allowed, mix_frames, owner_event
from .stt import make_service_transcriber
from .turntaking import goodbye, is_filler, is_stop, looks_unfinished, normalize, speech_chunks
from .vad import FRAME_MS, BargeDetector, Segmenter

log = logging.getLogger("tgcall")

FALLBACK_VOICE = "edge:ru-RU-DmitryNeural"
FILLER_AFTER_S = 6.0
BUSY_NOTE_COOLDOWN_S = 60.0
LOST_GRACE_S = 2.0  # a normal hang-up closes the connection too, its own event comes within this
LEAVE_TIMEOUT_S = 10.0  # leaving needs Telegram: without network it must not keep us "in a call"


class Hub:
    """Event fan-out for GET /events (SSE). Keeps a short ring for Last-Event-ID resume."""

    def __init__(self, ring: int = 200):
        self._ring: deque[dict] = deque(maxlen=ring)
        self._subs: set[asyncio.Queue] = set()
        self._n = 0
        self._ts = 0.0

    def publish(self, type_: str, **data) -> dict:
        self._n += 1
        # every event has its own, growing ts: ainanda-serve tells handled ones by it, and the Windows clock ticks
        # every 15.6 ms (two tasks of one reply got the same time and the second was lost)
        self._ts = max(time.time(), self._ts + 1e-6)
        ev = {"id": self._n, "type": type_, "ts": self._ts, **data}
        self._ring.append(ev)
        for q in list(self._subs):
            q.put_nowait(ev)
        return ev

    def subscribe(self, since: int | None = None) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        for ev in self._ring:
            if since is not None and ev["id"] > since:
                q.put_nowait(ev)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)


@dataclass
class Turn:
    """One brain turn. A speculative turn starts on an early transcript (a pause in speech) and is held:
    its sentences/tasks are buffered until the utterance really ends with the same audio (commit), or it is
    cancelled when the owner keeps talking (the brain history is rolled back).

    Once committed it is the call's `active` turn until all its sentences are played. The owner may cut it off
    (barge-in, see Cut) or start talking before anything was played (then it is merged into his next phrase)."""
    text: str
    committed: bool = False
    held: list = field(default_factory=list)  # ("s", sentence) | ("t", task summary)
    gate: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    seq: int = 0
    reply: str = ""
    snap: tuple | None = None  # brain state before this turn
    queued: int = 0  # sentences sent to the speaker
    played: int = 0  # sentences fully played
    spoken: list = field(default_factory=list)  # their text
    streaming: bool = True  # the brain is still writing
    cut: bool = False  # playback stopped by the owner, decision pending (new sentences go to the stash)
    cut_text: str | None = None  # final: the owner cut it off; history gets what he heard
    merged: bool = False  # he went on talking before any audio: dropped, its text goes into his next phrase
    hangup: bool = False  # hang up after the last sentence is played
    drained: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class Item:
    """One thing for the speaker: kind "text" (TTS here), "fut" (TTS task), "file" (ready audio)."""
    kind: str
    payload: object
    dur: float = 0.0
    text: str = ""
    turn: Turn | None = None
    plays: int = 0  # play() calls for it: 1 normally, 2 if a hard cut replayed it
    done: bool = False  # played to its end: never played again


MAX_REPLAYS = 1  # a hard-cut sentence is replayed from its start at most once
ECHO_WINDOW_S = 8.0  # our own voice coming back from his phone: compared with what we said this long ago


@dataclass
class Cut:
    """The owner started talking over the bot. Soft: the current sentence is finished naturally, the rest of the
    reply is stashed until we know what he said. Hard (long speech over it, or "stop"/"wait"): playback stops
    at once. A lone "uh-huh"/noise -> resume (a hard-cut sentence is replayed); real words -> drop the rest, and his
    words (also those said while the bot talked) are answered."""
    turn: Turn | None
    stash: list
    at: float
    partial: str = ""  # the sentence that was stopped mid-way (hard cut)
    task: asyncio.Task | None = None
    playing: "Item | None" = None  # the sentence that was playing when he started (soft: it plays to the end)
    hard: bool = False
    stop_word: bool = False  # he said "stop"/"wait": never resume this reply
    words: bool = False  # the quick transcript of his barge-in has real words: never resume
    echo: bool = False  # the quick transcript is our own voice coming back: not him, no hard stop
    checked_at: float = 0.0  # last quick transcript of the barge window
    soft_task: asyncio.Task | None = None  # soft cut: stop anyway after barge_soft_max_s


@dataclass
class Early:
    """Early transcript of the current utterance taken in a pause; key = (utterance no, voiced frames)."""
    key: tuple
    task: asyncio.Task | None = None
    text: str | None = None
    turn: Turn | None = None
    final: bool = False  # the utterance ended with exactly this audio: keep it


@dataclass
class GroupState:
    """A group voice chat (or a conference call) we are in: who is who, and whether the owner is there."""
    chat_id: int
    title: str
    via: str  # started | invited | conference | api
    speakers: SpeakerLog
    joined_at: float = field(default_factory=time.time)
    owner_present: bool = False
    owner_seen: bool = False
    refresh_at: float = 0.0  # last participant list refresh (unknown speaker)
    pos: float = 0.0  # seconds of call audio received: the clock of `speakers` (frames may come in bursts)
    utt_speaker: dict = field(default_factory=dict)  # utterance key -> "owner" | "other"


@dataclass
class Session:
    uid: int
    direction: str  # incoming | outgoing
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    started: float = field(default_factory=time.time)
    seg: Segmenter = field(default_factory=lambda: Segmenter(REC_RATE, REC_CHANNELS))
    barge: BargeDetector = field(default_factory=lambda: BargeDetector(REC_RATE, REC_CHANNELS))
    brain: Brain | None = None  # fast mode only
    brain_q: asyncio.Queue = field(default_factory=asyncio.Queue)
    lat_mark: tuple | None = None  # (end of speech, end detected) of the utterance being answered
    early: Early | None = None
    brain_busy: bool = False
    listen: bool = True
    speaking: bool = False
    seq: int = 0
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    stream_end: asyncio.Event = field(default_factory=asyncio.Event)
    cut_ev: asyncio.Event = field(default_factory=asyncio.Event)
    say_q: asyncio.Queue = field(default_factory=asyncio.Queue)
    utt_q: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=6))
    tasks: list = field(default_factory=list)
    filler_task: asyncio.Task | None = None
    reason: str = ""
    now: Item | None = None  # playing now
    active: Turn | None = None  # committed turn not fully played yet
    pending_cut: Cut | None = None
    carry: list = field(default_factory=list)  # his earlier words not answered yet (merged / monologue pieces)
    carry_task: asyncio.Task | None = None
    last_reply: str = ""
    bc_utt: int = -1  # utterance where the backchannel "uh-huh" was played
    last_voice: float = 0.0  # last time his voice was heard (segmenter in speech, not quiet)
    loading_said: bool = False
    transcribing: bool = False
    play_t0: float = 0.0  # when the current play() was started
    play_name: str = ""  # its file
    heard: list = field(default_factory=list)  # everything the owner said (transcripts), for the /call result
    said: deque = field(default_factory=lambda: deque(maxlen=12))  # (time, text) we played: echo check
    orders: list = field(default_factory=list)  # /say texts: (text, its Items); not spoken to the end -> sent as text
    group: GroupState | None = None  # direction "group": a group voice chat / conference call


class Service:
    def __init__(self, cfg: Config, backend: Backend, transcriber=None, brain_factory=None):
        self.cfg = cfg
        self.be = backend
        self.tr = transcriber or make_service_transcriber(cfg)
        tts.set_style(cfg.tts_rate, cfg.tts_pitch, cfg.tts_rates)
        self._ac = None  # shared Anthropic client (fast mode)
        self.brain_factory = brain_factory or self._default_brain
        self.fast = bool(cfg.fast_mode)
        self.hub = Hub()
        self.target_id: int | None = None
        self.call: Session | None = None
        self.started = time.time()
        self.busy = False
        self.busy_notify = cfg.busy_notify
        self._last_busy_note = 0.0
        self._call_lock = asyncio.Lock()
        self.warm = False
        self._stt_task: asyncio.Task | None = None
        self._tts_task: asyncio.Task | None = None
        self._unload_task: asyncio.Task | None = None
        self.stop_event = asyncio.Event()  # POST /shutdown
        self._load_state()
        backend.on_incoming = self._on_incoming
        backend.on_frame = self._on_frame
        backend.on_left = self._on_left
        backend.on_stream_end = self._on_stream_end
        backend.on_lost = self._on_lost
        self.team: dict[str, int] = {}  # config [team], resolved at start
        backend.on_text = self._on_text
        backend.on_media = self._on_media
        backend.on_group = self._on_group
        backend.on_group_frames = self._on_group_frames
        backend.on_participant = self._on_participant
        self._group_names = list(cfg.group_names) or [str(n) for n in lang.lst("service.group_names")]

    def _default_brain(self) -> Brain:
        if self._ac is None:
            from .brain import make_client

            self._ac = make_client()
        return Brain(self.cfg.brain_model, self.cfg.brain_max_tokens, self.cfg.brain_history, client=self._ac,
                     gender=self.cfg.gender)

    async def _warm_brain(self) -> None:
        """Open the TLS connection to the API ahead of the first call (free request)."""
        try:
            b = self.brain_factory()
            t0 = time.time()
            await b.client.models.retrieve(self.cfg.brain_model)
            log.info("fast mode: API connection warmed in %.1fs, model %s", time.time() - t0, self.cfg.brain_model)
        except Exception as e:  # noqa: BLE001
            log.warning("fast mode warm-up failed: %s", type(e).__name__)

    # ---- lifecycle ----
    async def start(self) -> None:
        await self.be.start()
        self.target_id = await self.be.resolve(self.cfg.target)
        await self._resolve_team()
        asyncio.create_task(self._prewarm())
        if self.resident and not self.busy:
            asyncio.create_task(self._load_stt())
        if self.fast:
            asyncio.create_task(self._warm_brain())
        log.info("service ready (busy=%s)", self.busy)

    async def _resolve_team(self) -> None:
        """Names of `[team]` -> user ids. One that is not found is left out, the service starts all the same."""
        for name, who in self.cfg.team.items():
            try:
                self.team[name] = who if isinstance(who, int) else await self.be.resolve(str(who).lstrip("@"))
            except Exception as e:  # noqa: BLE001
                log.warning("team: %s not found: %s", name, type(e).__name__)
        if self.cfg.team:
            log.info("team: %s", ", ".join(self.team) or "nobody")

    async def stop(self) -> None:
        if self.call:
            await self.hangup("shutdown")
        await self.be.stop()

    @property
    def resident(self) -> bool:
        """Models stay loaded: models_resident in config (shortcut start), or warmed via /warm."""
        return self.cfg.stt_resident or self.warm

    async def _prewarm(self) -> None:
        phrases = ((lang.t("service.greeting"), 0.5), (lang.t("service.filler"), 0.1), (lang.t("service.backchannel"), 0.02), (lang.t("service.loading"), 0.1))
        if not self.resident and all(tts.phrase_cached(t, self.cfg.voice, ld) for t, ld in phrases):
            log.info("lazy models: they load when a call starts")
            return
        try:
            dt = await tts.warm(self.cfg.voice)
            log.info("TTS voice %s loaded in %.1fs", self.cfg.voice, dt)
        except Exception as e:  # noqa: BLE001
            log.warning("local TTS voice %s failed (%s: %s), using edge-tts",
                        self.cfg.voice, type(e).__name__, str(e)[:120])
            self.cfg.voice = FALLBACK_VOICE
        try:
            await tts.phrase(lang.t("service.greeting"), self.cfg.voice, lead=0.5)
            await tts.phrase(lang.t("service.filler"), self.cfg.voice, lead=0.1)
            await tts.phrase(lang.t("service.backchannel"), self.cfg.voice, lead=0.02)
            await tts.phrase(lang.t("service.loading"), self.cfg.voice, lead=0.1)
        except Exception as e:  # noqa: BLE001
            log.warning("prewarm TTS failed: %s", type(e).__name__)
        if not self.resident and not self.call:
            await asyncio.to_thread(tts.unload_all)  # phrases are on disk now; the model loads with a call

    # ---- models: resident, or loaded for a call and unloaded a bit after it ----
    def _models_up(self) -> None:
        if self._unload_task and not self._unload_task.done():
            self._unload_task.cancel()
        if self._stt_task is None or self._stt_task.done():
            if not self.tr.loaded:
                self._stt_task = asyncio.get_event_loop().create_task(self._load_stt())
        if self._tts_task is None or self._tts_task.done():
            self._tts_task = asyncio.get_event_loop().create_task(self._load_tts())

    async def _load_tts(self) -> None:
        try:
            t0 = time.time()
            await tts.warm(self.cfg.voice)
            if time.time() - t0 > 0.2:
                log.info("TTS loaded in %.1fs", time.time() - t0)
        except Exception as e:  # noqa: BLE001
            log.warning("TTS load failed: %s", type(e).__name__)

    async def _models_ready(self) -> None:
        for t in (self._stt_task, self._tts_task):
            if t is not None and not t.done():
                await asyncio.gather(t, return_exceptions=True)

    def _schedule_unload(self, delay: float | None = None) -> None:
        if self._unload_task and not self._unload_task.done():
            self._unload_task.cancel()
        delay = self.cfg.unload_after_s if delay is None else delay

        async def go():
            await asyncio.sleep(delay)
            if self.call is None and not self.resident:
                await self._models_ready()
                await asyncio.to_thread(self.tr.unload)
                await asyncio.to_thread(tts.unload_all)
                log.info("models unloaded (lazy mode)")
                self.hub.publish("models", loaded=False)

        self._unload_task = asyncio.get_event_loop().create_task(go())

    def set_warm(self, on: bool) -> dict:
        """POST /warm: keep the models loaded (e.g. waiting for an important call), or let them go."""
        self.warm = bool(on)
        if self.warm:
            if not self.busy:
                self._models_up()
        elif self.call is None and not self.resident:
            self._schedule_unload(0)
        self.hub.publish("warm", on=self.warm)
        return {"ok": True, "warm": self.warm, "resident": self.resident}

    async def _load_stt(self) -> None:
        try:
            await asyncio.to_thread(self.tr.load)
        except Exception as e:  # noqa: BLE001
            log.error("STT load failed: %s: %s", type(e).__name__, str(e)[:160])

    def _load_state(self) -> None:
        try:
            st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            self.busy = bool(st.get("busy", False))
        except Exception:  # noqa: BLE001
            pass

    def _save_state(self) -> None:
        RUN_DIR.mkdir(exist_ok=True)
        STATE_FILE.write_text(json.dumps({"busy": self.busy}), encoding="utf-8")

    # ---- status / busy ----
    def status(self) -> dict:
        c = self.call
        return {
            "ok": True, "uptime_s": round(time.time() - self.started), "busy": self.busy,
            "busy_notify": self.busy_notify, "model_loaded": self.tr.loaded,
            "resident": self.resident, "warm": self.warm, "fast_mode": self.fast,
            "stt": getattr(self.tr, "name", self.cfg.stt_model), "voice": self.cfg.voice,
            "group_calls": self.cfg.group_calls,
            "call": None if not c else {
                "id": c.id, "direction": c.direction, "age_s": round(time.time() - c.started, 1),
                "speaking": c.speaking, "listening": c.listen, "utterances": c.seq,
                "barge_in": self.cfg.barge_in,
                **({"group": self._group_status(c)} if c.group else {}),
            },
        }

    @staticmethod
    def _group_status(c: Session) -> dict:
        g = c.group
        return {"chat": g.chat_id, "title": g.title, "via": g.via, "owner_present": g.owner_present,
                "participants": len(set(g.speakers.ssrc_user.values()))}

    def set_busy(self, on: bool, notify: bool | None = None) -> dict:
        was = self.busy
        self.busy = bool(on)
        if notify is not None:
            self.busy_notify = bool(notify)
        self._save_state()
        if self.busy and not was and not self.call:  # gaming: give the VRAM back
            asyncio.get_event_loop().run_in_executor(None, self.tr.unload)
            log.info("busy: STT unloaded")
        elif not self.busy and was and self.resident:
            asyncio.get_event_loop().create_task(self._load_stt())
        self.hub.publish("busy", on=self.busy)
        return {"ok": True, "busy": self.busy, "busy_notify": self.busy_notify}

    # ---- backend callbacks ----
    def _on_frame(self, uid: int, pcm: bytes) -> None:
        c = self.call
        if not c or c.uid != uid or c.group is not None or not c.listen or c.ended.is_set():
            return
        self._hear(c, pcm, pcm)

    def _hear(self, c: Session, pcm: bytes, barge_pcm: bytes) -> None:
        if c.speaking:
            # Telegram does not send our own voice back: anything loud enough here is the owner
            # (in a group call barge_pcm is the owner's stream only, others do not cut the bot)
            if c.barge.push(barge_pcm) and self.cfg.barge_in and c.pending_cut is None:
                self._soft_cut(c)
        self._feed(c, pcm)  # always listening, also while the bot talks: his words are never lost

    def _feed(self, c: Session, pcm: bytes) -> None:
        seg = c.seg
        for utt in seg.push(pcm):
            self._utterance(c, utt, 0.0 if seg.last_cut else seg.silence_frames * FRAME_MS / 1000, seg.last_cut)
        if not seg.in_speech:
            return
        if seg.quiet_s == 0:
            c.last_voice = time.time()
        cut = c.pending_cut
        if cut is not None:
            if (not cut.hard and not cut.echo and c.now is not None and c.now is cut.playing
                    and seg.voiced * FRAME_MS / 1000 >= self.cfg.barge_hard_s):
                self._hard_stop(c, "long speech over the bot")
            # what is he saying over us? quick transcripts every ~0.3 s from 0.3 s of voice: stop words stop
            # the bot at once, any real words mean "don't resume"
            if (seg.voiced * FRAME_MS / 1000 >= 0.3 and time.time() - cut.checked_at >= 0.3
                    and not (cut.hard and cut.words)):
                snap = seg.snapshot(self._barge_frames)
                if snap is not None:
                    cut.checked_at = time.time()
                    asyncio.get_event_loop().create_task(self._barge_check(c, cut, snap))
        a = c.active
        if (a is not None and not a.merged and not a.cut and a.played == 0 and seg.voiced >= self._barge_frames
                and (c.now is None or c.now.turn is a) and not c.speaking):
            self._merge_back(c, a)  # he went on before we said a word: it was a pause, not the end
        early_s = self.cfg.early_stt_s
        if early_s > 0:
            key = (seg.utt_no, seg.voiced)
            e = c.early
            if e and e.key != key and not e.final:
                self._drop_early(c)  # the owner kept talking: that early transcript / speculative turn is stale
                e = None
            if e is None and seg.quiet_s >= early_s:
                # while the bot talks a short "stop" must be heard too: transcribe from 0.12 s of voice
                snap = seg.snapshot(self._barge_frames if c.now is not None else None)
                if snap is not None:
                    c.early = Early(key)
                    c.early.task = asyncio.get_event_loop().create_task(self._early(c, c.early, snap))
            # adaptive end of turn: a finished-looking phrase ends at silence_s, an unfinished one waits
            # for eot_unfinished_s (the segmenter's own silence)
            e = c.early
            if (self._adaptive and seg.quiet_s >= self.cfg.silence_s and e is not None and e.key == key
                    and e.task is not None and e.task.done() and e.text and not looks_unfinished(e.text)):
                q = seg.quiet_s
                utt = seg.end_now()
                if utt is not None:
                    self._utterance(c, utt, q, False)
                return
        bc = self.cfg.backchannel_after_s
        if (bc > 0 and seg.speech_s >= bc and seg.quiet_s >= 0.25 and c.bc_utt != seg.utt_no
                and c.now is None and c.say_q.empty()):
            c.bc_utt = seg.utt_no
            asyncio.get_event_loop().create_task(self._backchannel(c))

    def _utterance(self, c: Session, utt, quiet: float, cut: bool) -> None:
        seg = c.seg
        key = (seg.utt_no, seg.last_voiced)
        if c.early and c.early.key == key:
            c.early.final = True
        if c.group is not None:  # who said it: the speakers' energy over this utterance's audio
            g = c.group
            end = g.pos - quiet
            g.utt_speaker[key] = g.speakers.speaker(end - len(utt) / 16000, end)
        try:
            c.utt_q.put_nowait((utt, time.time(), key, quiet, cut))
        except asyncio.QueueFull:
            log.warning("transcription backlog, dropping an utterance")

    @property
    def _barge_frames(self) -> int:
        return max(1, round(self.cfg.barge_min_s * 1000 / FRAME_MS))

    @property
    def _adaptive(self) -> bool:
        return self.cfg.early_stt_s > 0 and self.cfg.eot_unfinished_s > self.cfg.silence_s

    def _drop_early(self, c: Session) -> None:
        e, c.early = c.early, None
        if not e:
            return
        if e.task and not e.task.done():
            e.task.cancel()
        if e.turn and e.turn.task and not e.turn.task.done():
            e.turn.task.cancel()

    async def _early(self, c: Session, e: Early, audio) -> None:
        """Transcribe the utterance in a pause; in fast mode start the brain on it (held until confirmed)."""
        try:
            text = await asyncio.to_thread(self.tr.transcribe, audio)
        except Exception as ex:  # noqa: BLE001
            log.debug("early transcribe failed: %s", type(ex).__name__)
            e.text = None
            return
        e.text = normalize(text) if text else text
        if e.text and self._is_echo(c, e.text):
            log.info("early transcript is our own voice coming back (%r): ignored", preview(e.text, 30))
            e.text = ""
            return
        if e.text and self.cfg.barge_in and is_stop(e.text) and self._owner_talking(c):
            if c.pending_cut is None and c.now is not None and c.speaking:
                self._soft_cut(c)
            if c.pending_cut is not None:
                c.pending_cut.stop_word = True
                self._hard_stop(c, f"«{preview(e.text, 20)}»")
        if not e.text or c.ended.is_set() or (c.early is not e and not e.final):
            return
        if (c.brain and not c.brain_busy and c.brain_q.empty() and not c.carry and c.pending_cut is None
                and not self._skip_filler(c, e.text) and not looks_unfinished(e.text)):
            e.turn = Turn(e.text)
            e.turn.task = asyncio.create_task(self._turn(c, e.turn))

    @staticmethod
    def _words(text: str) -> list[str]:
        return re.findall(r"\w+", text.lower().replace("ё", "е"))

    def _is_echo(self, c: Session, text: str) -> bool:
        """His phone sends our own voice back (speaker, weak echo cancelling): most words of `text` are words we
        said in the last ECHO_WINDOW_S (or are saying now)."""
        words = self._words(text)
        if len(words) < 2:
            return False
        now = time.time()
        ours = set()
        for t, s in c.said:
            if now - t <= ECHO_WINDOW_S:
                ours.update(self._words(s))
        if c.now is not None and c.now.text:
            ours.update(self._words(c.now.text))
        if not ours:
            return False
        return sum(w in ours for w in words) / len(words) >= 0.7

    def _skip_filler(self, c: Session, text: str) -> bool:
        """A lone "uh-huh"/"yeah" is not answered, unless it answers our question."""
        return is_filler(text) and not c.last_reply.rstrip().endswith("?")

    # ---- barge-in: he talks over the bot ----
    def _soft_cut(self, c: Session, before_play: bool = False) -> None:
        """He started talking over the bot: finish the current sentence like a person would, keep listening,
        hold the rest of the reply. before_play: he is talking when the next sentence is due (it is not started)."""
        it = c.now
        stash = [it] if (it and before_play) else []
        while not c.say_q.empty():
            stash.append(c.say_q.get_nowait())
        turn = it.turn if it else next((x.turn for x in stash if x.turn), None)
        if turn is None and self._looking(c):
            turn = c.active  # right after "let me look": the search goes with it
        if turn is not None:
            turn.cut = True
        cut = c.pending_cut = Cut(turn, stash, time.time(), playing=None if before_play else it)
        if before_play:
            c.speaking = False
        if c.filler_task:
            c.filler_task.cancel()
        cut.task = asyncio.get_event_loop().create_task(self._cut_watch(c, cut))
        if cut.playing is not None and self.cfg.barge_soft_max_s > 0:
            cut.soft_task = asyncio.get_event_loop().create_task(self._soft_deadline(c, cut))
        log.info("barge-in (soft): finishing the chunk (%r) and listening, %d more in stock",
                 preview(it.text if it and not before_play else "", 30), len(stash))
        self.hub.publish("barge_in", call_id=c.id, mode="soft")

    def _hard_stop(self, c: Session, why: str) -> None:
        """Long speech over the bot or a stop word: silence now."""
        cut = c.pending_cut
        if cut is None or cut.hard:
            return
        cut.hard = True
        t0 = time.time()
        it = cut.playing
        if it is not None and c.now is it:
            cut.partial = it.text
            if it.plays <= MAX_REPLAYS:
                cut.stash.insert(0, it)  # if it was only noise, this sentence is said again from its start
            else:
                log.info("hard cut: %r was already replayed, not again", preview(it.text, 30))
                it.done = True
                if it.turn is not None:
                    it.turn.played += 1  # counts as over, so the turn can still drain
            c.cut_ev.set()
            c.speaking = False
            asyncio.get_event_loop().create_task(self._stop_audio(c, t0))
        log.info("barge-in (hard): stopped at once (%s)", why)
        self.hub.publish("barge_in", call_id=c.id, mode="hard", why=why)

    async def _stop_audio(self, c: Session, t0: float) -> None:
        try:
            await self.be.stop_playback(c.uid)
        except Exception as e:  # noqa: BLE001
            log.warning("stop playback failed: %s", type(e).__name__)
        ms = (time.time() - t0) * 1000
        log.info("barge-in: audio stopped %.0f ms after the trigger (+%.2f s of his speech before it)", ms, self.cfg.barge_min_s)
        self.hub.publish("barge_latency", call_id=c.id, stop_ms=round(ms), detect_s=self.cfg.barge_min_s)

    async def _soft_deadline(self, c: Session, cut: Cut) -> None:
        """Soft cut: the current chunk may finish, but never longer than barge_soft_max_s after he started."""
        await asyncio.sleep(self.cfg.barge_soft_max_s)
        if c.pending_cut is cut and not cut.hard and not cut.echo and c.now is not None and c.now is cut.playing:
            self._hard_stop(c, "long chunk, he is talking")

    async def _barge_check(self, c: Session, cut: Cut, audio) -> None:
        try:
            text = await asyncio.to_thread(self.tr.transcribe, audio)
        except Exception:  # noqa: BLE001
            return
        text = normalize(text) if text else ""
        if c.pending_cut is not cut or not text:
            return
        if self._is_echo(c, text):
            if not cut.echo:
                log.info("barge-in was our own voice coming back (%r): not him", preview(text, 30))
            cut.echo = True
            return
        if not self._owner_talking(c):
            return
        if is_stop(text):
            cut.stop_word = True
            self._hard_stop(c, f"«{preview(text, 20)}»")
        if not is_filler(text):
            if not cut.words:
                log.info("words over the bot: %r, not resuming", preview(text, 30))
            cut.words = True

    async def _cut_watch(self, c: Session, cut: Cut) -> None:
        """Nothing came of it: pure noise/breath (no words) and he is quiet >= barge_resume_s -> go on speaking.
        Words (or "stop") but no phrase came out of it -> stay quiet and listen."""
        await asyncio.sleep(0.2)
        while c.pending_cut is cut and not c.ended.is_set():
            quiet = time.time() - c.last_voice >= self.cfg.barge_resume_s
            if quiet and not c.seg.in_speech and c.utt_q.empty() and not c.transcribing:
                if cut.stop_word or cut.words:
                    self._drop_cut(c, cut)
                else:
                    self._resume(c, cut, "noise, no words")
                return
            await asyncio.sleep(0.05)

    def _resume(self, c: Session, cut: Cut, why: str) -> None:
        if c.pending_cut is not cut:
            return
        if cut.words or cut.stop_word:  # he said something real: never talk on over it
            self._drop_cut(c, cut)
            return
        c.pending_cut = None
        if cut.soft_task:
            cut.soft_task.cancel()
        if cut.turn is not None:
            cut.turn.cut = False
        back = [it for it in cut.stash if not it.done]
        for it in back:
            c.say_q.put_nowait(it)
        replay = [it for it in back if it.plays > 0]
        log.info("barge-in but it was %s: resuming the reply (%d queued%s)", why, len(back),
                 f", replaying {preview(replay[0].text, 30)!r}" if replay else "")
        self.hub.publish("barge_resumed", call_id=c.id, why=why)

    def _drop_cut(self, c: Session, cut: Cut) -> None:
        """He really said something: the rest of the reply is dropped; the brain hears what he heard."""
        if c.pending_cut is cut:
            c.pending_cut = None
        for t in (cut.task, cut.soft_task):
            if t and not t.done():
                t.cancel()
        for it in cut.stash:
            it.done = True  # he stopped it himself: over
            if it.kind == "fut" and not it.payload.done():
                it.payload.cancel()
        if c.brain is not None:
            c.brain.unsay([it.text for it in cut.stash])
        t = cut.turn
        if t is None:
            return
        heard = " ".join(t.spoken)
        if cut.playing is not None and not cut.hard and cut.playing.turn is t and cut.playing.text not in t.spoken:
            heard = f"{heard} {cut.playing.text}".strip()  # still playing to its end: he hears it
        mark = cut_mark(cut.partial) if cut.partial else lang.t("brain.cut_unsaid")
        t.cut_text = f"{heard} {mark}".strip()
        t.hangup = False
        t.cut = False
        if t.task is not None and not t.task.done():
            t.task.cancel()  # still writing: _turn records the cut exchange
        elif c.brain is not None:
            c.brain.cut_last(t.cut_text)
        c.last_reply = t.cut_text
        t.drained.set()
        if c.active is t:
            c.active = None
        self.hub.publish("barge_cut", call_id=c.id, heard=heard)

    @staticmethod
    def _looking(c: Session) -> bool:
        """The current reply waits for a web search and nothing of it is playing."""
        return bool(getattr(c.brain, "looking", False) and c.active is not None and not c.active.cut
                    and c.now is None and c.say_q.empty())

    def _merge_back(self, c: Session, a: Turn) -> None:
        a.merged = True
        a.hangup = False
        c.carry.insert(0, a.text)
        if a.task is not None and not a.task.done():
            a.task.cancel()  # _turn rolls the brain back
        elif c.brain is not None and a.snap is not None:
            c.brain.restore(a.snap)
        self._purge_queue(c, a)
        a.drained.set()
        if c.active is a:
            c.active = None
        self._arm_carry(c)
        log.info("he went on before the reply: reply cancelled, phrases merged")
        self.hub.publish("merged", call_id=c.id)

    def _purge_queue(self, c: Session, turn: Turn) -> None:
        keep = []
        while not c.say_q.empty():
            it = c.say_q.get_nowait()
            if it.turn is turn:
                if it.kind == "fut" and not it.payload.done():
                    it.payload.cancel()
            else:
                keep.append(it)
        for it in keep:
            c.say_q.put_nowait(it)

    def _arm_carry(self, c: Session) -> None:
        """His unanswered words (a merged phrase, monologue pieces) are answered once he really stops."""
        if c.carry_task and not c.carry_task.done():
            c.carry_task.cancel()

        async def go():
            await asyncio.sleep(self.cfg.eot_unfinished_s)
            while c.seg.in_speech or not c.utt_q.empty() or c.transcribing:
                await asyncio.sleep(0.05)
            if c.carry and not c.ended.is_set():
                text = " ".join(c.carry)
                c.carry.clear()
                self._submit(c, text, None, None)

        c.carry_task = asyncio.get_event_loop().create_task(go())

    async def _backchannel(self, c: Session) -> None:
        """A long monologue: a quiet "uh-huh" in his pause, we keep listening (no speaking state, no cut)."""
        try:
            wav, _ = await tts.phrase(lang.t("service.backchannel"), self.cfg.voice, lead=0.02)
            if c.ended.is_set() or c.now is not None:
                return
            await self.be.play(c.uid, wav)
            log.info("backchannel in a long monologue")
            self.hub.publish("backchannel", call_id=c.id)
        except Exception as e:  # noqa: BLE001
            log.debug("backchannel failed: %s", type(e).__name__)

    async def _on_text(self, uid: int, message_id: int, text: str) -> None:
        """Owner's text message to the 2nd account -> `tg_text` event (AI Nanda answers it). One of the team ->
        `team_text`, which is only passed on. Others: ignored."""
        if uid != self.target_id:
            self._team_text(uid, message_id, text)
            return
        log.info("owner text: %r", preview(text))
        self.hub.publish("tg_text", message_id=message_id, text=text[:4000])

    async def _on_media(self, uid: int, message_id: int, caption: str) -> None:
        """A photo, file or voice message: told only for the team, without the file itself."""
        if uid != self.target_id:
            self._team_text(uid, message_id, f"[photo, file or voice message, see Telegram] {caption}".strip())

    def _team_text(self, uid: int, message_id: int, text: str) -> None:
        name = next((n for n, i in self.team.items() if i == uid), None)
        if name is None:
            return
        log.info("team text from %s: %r", name, preview(text))
        self.hub.publish("team_text", message_id=message_id, name=name, text=text[:4000])

    def _on_stream_end(self, uid: int) -> None:
        c = self.call
        if c and c.uid == uid:
            if c.now is None:
                log.info("stream end with nothing playing (%s, %.2fs after its play)", c.play_name or "-",
                         time.time() - c.play_t0 if c.play_t0 else -1)
            c.stream_end.set()

    def _on_left(self, uid: int) -> None:
        c = self.call
        if c and c.uid == uid and not c.ended.is_set():
            asyncio.get_event_loop().create_task(self._end(c, "call_closed" if c.group else "remote_hangup"))

    def _on_lost(self, uid: int) -> None:
        c = self.call
        if not c or c.uid != uid or c.ended.is_set():
            return

        async def go():
            await asyncio.sleep(LOST_GRACE_S)
            await self._end(c, "connection_lost")

        asyncio.get_event_loop().create_task(go())

    # ---- group voice chats ----
    def _owner_talking(self, c: Session) -> bool:
        """Private call: always. Group call: the last ~1.5 s of voice is mostly the owner's."""
        if c.group is None:
            return True
        g = c.group
        return g.speakers.speaker(g.pos - 1.5, g.pos) == "owner"

    @staticmethod
    def _has_others_words(c: Session, text: str) -> bool:
        """The turn answers (also) somebody else in a group call: only the owner gives tasks. The mark is put there
        by _handle_utt and stays with the words when phrases are merged."""
        mark = lang.t("brain.group_other", text="\0").split("\0")[0].strip()
        return c.group is not None and bool(mark) and mark in text

    def _on_group_frames(self, chat_id: int, frames: list) -> None:
        c = self.call
        if not c or c.group is None or c.uid != chat_id or not c.listen or c.ended.is_set():
            return
        pcm, energy = mix_frames(frames)
        if not pcm:
            return
        g = c.group
        g.pos += len(pcm) / (2 * REC_RATE)
        g.speakers.add(energy, now=g.pos)
        known = g.speakers.ssrc_user
        if (known or chat_id < 0) and any(s not in known for s in energy) and time.time() - g.refresh_at > 5:
            g.refresh_at = time.time()  # a speaker we do not know yet: reload the participant list
            asyncio.get_event_loop().create_task(self._load_participants(c))
        mine = g.speakers.owner_ssrcs
        if mine:
            own, _ = mix_frames([(s, d) for s, d in frames if s in mine])
            own = own[:len(pcm)].ljust(len(pcm), b"\0")
        else:
            own = pcm
        self._hear(c, pcm, own)

    async def _load_participants(self, c: Session) -> None:
        g = c.group
        try:
            ps = await self.be.group_participants(g.chat_id) or []
        except Exception as e:  # noqa: BLE001
            log.debug("group participants: %s", type(e).__name__)
            return
        g.speakers.ssrc_user = {ssrc: uid for uid, ssrc in ps}
        g.owner_present = any(uid == self.target_id for uid, _ in ps)
        g.owner_seen = g.owner_seen or g.owner_present

    def _on_participant(self, chat_id: int, user_id: int, action: str, ssrc: int) -> None:
        c = self.call
        if not c or c.group is None or c.uid != chat_id or c.ended.is_set():
            return
        g = c.group
        if action in ("left", "kicked"):
            g.speakers.ssrc_user.pop(ssrc, None)
            if user_id == self.target_id:
                g.owner_present = False
                log.info("group call: the owner left, leaving too")
                asyncio.get_event_loop().create_task(self._end(c, "owner_left"))
            elif self.be.me_id is not None and user_id == self.be.me_id:
                asyncio.get_event_loop().create_task(self._end(c, "removed"))
            return
        g.speakers.ssrc_user[ssrc] = user_id
        if user_id == self.target_id:
            g.owner_present = g.owner_seen = True

    async def _group_watch(self, c: Session) -> None:
        """Leave after group_idle_s with nobody talking (and the bot silent)."""
        step = min(5.0, max(0.05, self.cfg.group_idle_s / 4))
        while not c.ended.is_set():
            await asyncio.sleep(step)
            if c.speaking or c.now is not None:
                continue
            last = max(c.last_voice, c.group.joined_at, c.play_t0)
            if time.time() - last >= self.cfg.group_idle_s:
                log.info("group call: nobody talked for %.0fs, leaving", self.cfg.group_idle_s)
                asyncio.get_event_loop().create_task(self._end(c, "idle"))
                return

    async def _on_group(self, ev: GroupEvent) -> None:
        """Voice chat service messages: join when the owner starts one / invites us / rings a conference call."""
        if not self.cfg.group_calls:
            return
        what = owner_event(ev, self.target_id, self.be.me_id, self.cfg.group_chats)
        if what == "leave":
            c = self.call
            if c and c.group and c.uid == ev.chat_id and not c.ended.is_set():
                await self._end(c, "call_closed")
            return
        if what != "join":
            if ev.kind != ENDED:
                log.info("group voice chat event (%s) ignored: not the owner's, or the chat is not allowed", ev.kind)
            return
        log.info("group voice chat: the owner %s, joining", {"started": "started one", "invited": "invited us",
                                                             "conference": "rings a conference call"}.get(ev.kind, ev.kind))
        try:
            await self.join_group(ev.chat_id, via=ev.kind, title=ev.title,
                                  conference=ev.message_id if ev.kind == CONFERENCE else None)
        except ApiError as e:
            log.info("group voice chat not joined: %s", e.message)
            self.hub.publish("group_call_skipped", chat=ev.chat_id, via=ev.kind, reason=e.message)

    async def join_group_api(self, chat) -> dict:
        """POST /group/join {chat}: a session asks to join a chat's group call (id or @username)."""
        if self.target_id is None:
            raise ApiError(503, "service not ready")
        try:
            chat_id, title, username = await self.be.resolve_chat(chat)
        except Exception as e:  # noqa: BLE001
            raise ApiError(404, f"chat not found: {type(e).__name__}")
        if not chat_allowed(GroupEvent("api", chat_id, None, username=username), self.cfg.group_chats):
            raise ApiError(403, "chat not in group_chats")
        if chat_id > 0:
            raise ApiError(400, "not a group chat")
        return await self.join_group(chat_id, via="api", title=title)

    async def join_group(self, chat_id: int, via: str, title: str = "", conference: int | None = None) -> dict:
        if self.target_id is None:
            raise ApiError(503, "service not ready")
        c0 = self.call
        if c0 and c0.group and c0.uid == chat_id and not c0.ended.is_set():
            return {"ok": True, "already": True, "call_id": c0.id, "chat": chat_id}
        if self._call_lock.locked() or self.call:
            raise ApiError(409, "a call is already active")
        if self.busy:
            raise ApiError(409, "busy mode is on")
        g = GroupState(chat_id, title, via, SpeakerLog(self.target_id, keep_s=max(60.0, self.cfg.max_utt_s * 2),
                                                        listed=chat_id < 0))
        c = self._new_session(chat_id, "group", group=g)
        if c.brain is not None and hasattr(c.brain, "set_group_context"):
            c.brain.set_group_context(title)
        self.call = c
        self._models_up()
        self.hub.publish("call_started", call_id=c.id, direction="group", chat=chat_id)
        try:
            text = lang.t("service.group_greeting")
            greet, _ = await tts.phrase(text, self.cfg.voice, lead=0.3)
            c.said.append((time.time(), text))
            await self.be.join_group(chat_id, greet, conference)
            await self.be.start_record(chat_id)
        except Exception as e:  # noqa: BLE001
            log.warning("group call join failed: %s", type(e).__name__)
            await self._end(c, "join_failed")
            raise ApiError(502, f"join failed: {type(e).__name__}")
        await self._load_participants(c)
        c.last_voice = time.time()
        self._run_loops(c)
        c.tasks.append(asyncio.create_task(self._group_watch(c)))
        log.info("group call joined (%s), call %s, owner %s", via, c.id, "there" if g.owner_present else "not seen yet")
        self.hub.publish("group_call_joined", call_id=c.id, chat=chat_id, title=title, via=via,
                         owner_present=g.owner_present)
        return {"ok": True, "call_id": c.id, "chat": chat_id, "owner_present": g.owner_present}

    async def leave_group(self) -> dict:
        c = self.call
        if not c or c.group is None:
            raise ApiError(409, "not in a group call")
        await self._end(c, "api")
        return {"ok": True, "call_id": c.id}

    async def _on_incoming(self, uid: int) -> None:
        if uid != self.target_id:  # strangers: decline silently, leak nothing
            log.info("incoming call from a non-target declined")
            await self.be.decline(uid, busy=False)
            self.hub.publish("incoming_declined", reason="not_target")
            return
        if self.busy or self.call:
            await self.be.decline(uid, busy=True)
            self.hub.publish("incoming_declined", reason="busy" if self.busy else "in_call")
            if self.busy and self.busy_notify and time.time() - self._last_busy_note > BUSY_NOTE_COOLDOWN_S:
                self._last_busy_note = time.time()
                try:
                    await self.be.send_text(uid, self.cfg.busy_text or lang.t("service.busy_text"))
                except Exception as e:  # noqa: BLE001
                    log.warning("busy note failed: %s", type(e).__name__)
            return
        c = self._new_session(uid, "incoming")
        self.call = c
        self._models_up()
        log.info("incoming call accepted, call %s", c.id)
        self.hub.publish("call_started", call_id=c.id, direction="incoming")
        try:
            greet, _ = await tts.phrase(lang.t("service.greeting"), self.cfg.voice, lead=0.5)
            c.said.append((time.time(), lang.t("service.greeting")))
            await self.be.accept_call(uid, greet)
            await self.be.start_record(uid)
        except Exception as e:  # noqa: BLE001
            log.warning("accept failed: %s", type(e).__name__)
            await self._end(c, "accept_failed")
            return
        self._run_loops(c)

    # ---- conversation loops ----
    def _new_session(self, uid: int, direction: str, **kw) -> Session:
        cfg = self.cfg
        silence = cfg.eot_unfinished_s if self._adaptive else cfg.silence_s
        seg = Segmenter(REC_RATE, REC_CHANNELS, silence_s=silence, max_s=cfg.max_utt_s, min_rms=cfg.min_rms)
        barge = BargeDetector(REC_RATE, REC_CHANNELS, min_s=cfg.barge_min_s, min_rms=cfg.barge_min_rms)
        return Session(uid, direction, seg=seg, barge=barge, brain=self.brain_factory() if self.fast else None, **kw)

    def _run_loops(self, c: Session) -> None:
        self._models_up()
        c.tasks += [asyncio.create_task(self._speaker(c)), asyncio.create_task(self._transcriber(c))]
        if c.brain:
            c.tasks.append(asyncio.create_task(self._brain_worker(c)))

    async def _transcriber(self, c: Session) -> None:
        while not c.ended.is_set():
            item = await c.utt_q.get()
            c.transcribing = True
            try:
                await self._handle_utt(c, *item)
            finally:
                c.transcribing = False

    async def _handle_utt(self, c: Session, utt, t_utt: float, key: tuple, quiet: float, cutmax: bool) -> None:
        t_end = t_utt - quiet  # the owner actually stopped talking here
        if not self.tr.loaded or (self._tts_task is not None and not self._tts_task.done()):
            if not c.loading_said:  # light mode, first phrase of the call: models still loading
                c.loading_said = True
                try:
                    wav, _ = await tts.phrase(lang.t("service.loading"), self.cfg.voice, lead=0.1)
                    c.say_q.put_nowait(Item("file", wav, 0.0, lang.t("service.loading")))
                except Exception:  # noqa: BLE001
                    pass
            t_l = time.time()
            await self._models_ready()
            log.info("waited %.1fs for models", time.time() - t_l)
        t0 = time.time()
        e = c.early if c.early and c.early.key == key else None
        text, how = None, "full"
        if e is not None:
            c.early = None
            if e.task and not e.task.done():
                try:
                    await e.task
                except BaseException:  # noqa: BLE001
                    pass
            text, how = e.text, "early"
        elif c.early and c.early.key[0] <= key[0]:
            self._drop_early(c)
        spec = e.turn if e else None

        def drop_spec():
            nonlocal spec
            if spec is not None and spec.task:
                spec.task.cancel()
            spec = None

        if text is None:
            drop_spec()
            try:
                text = await asyncio.to_thread(self.tr.transcribe, utt)
            except Exception as ex:  # noqa: BLE001
                log.warning("transcribe failed: %s", type(ex).__name__)
                text = ""
            text = normalize(text) if text else text
        cut = c.pending_cut
        if text and self._is_echo(c, text):
            log.info("utterance is our own voice coming back (%r): ignored", preview(text, 30))
            text = ""
        if not text or c.ended.is_set():
            drop_spec()
            if cut is not None:
                self._resume(c, cut, "not speech")
            return
        if c.group is not None:
            who = c.group.utt_speaker.pop(key, "owner")
            if who != "owner":
                drop_spec()
                if not addressed(text, self._group_names):
                    if cut is not None:
                        self._resume(c, cut, "someone else talking")
                    log.info("group call: someone else, not to the bot: %r", preview(text, 30))
                    self.hub.publish("group_transcript", call_id=c.id, text=text, speaker="other")
                    return
                log.info("group call: someone else called the bot by name")
                text = lang.t("brain.group_other", text=text)
        filler = is_filler(text)
        if cut is None and not filler and self._looking(c):
            # he talks while the brain silently looks something up: an interruption like any other
            log.info("he spoke during a lookup: dropped")
            cut = c.pending_cut = Cut(c.active, [], time.time(), playing=None)
        if cut is not None and (cut.stop_word or is_stop(text)) and len(text.split()) <= 3:
            drop_spec()
            self._drop_cut(c, cut)  # a bare "stop"/"wait": shut up and listen, nothing to answer
            log.info("\"%s\": stopped, listening", preview(text, 20))
            self.hub.publish("transcript", call_id=c.id, seq=c.seq, text=text, stop=True)
            return
        if cut is not None:
            if filler:
                drop_spec()
                self._resume(c, cut, f"«{text}»")
                self.hub.publish("transcript", call_id=c.id, seq=c.seq, text=text, filler=True)
                return
            self._drop_cut(c, cut)
        if cutmax:  # a long monologue was cut at max_utt_s: keep it, answer when he stops
            drop_spec()
            c.carry.append(text)
            log.info("long monologue: %.0f s piece kept, waiting for the end", len(utt) / 16000)
            self.hub.publish("transcript", call_id=c.id, seq=c.seq, text=text, partial=True)
            self._arm_carry(c)
            return
        had_carry = bool(c.carry)
        if had_carry:
            drop_spec()
            text = " ".join(c.carry + [text])
            c.carry.clear()
            if c.carry_task:
                c.carry_task.cancel()
        unfinished = quiet >= self.cfg.eot_unfinished_s - 0.01 and self._adaptive
        log.info("transcribed (%.1fs audio, %s, pause %.2fs%s, ready %.2fs after end of speech, %.2fs of work)", len(utt) / 16000, how, quiet, ", phrase looked unfinished" if unfinished else "",
                 time.time() - t_end, time.time() - t0)
        if c.brain and filler and not had_carry and self._skip_filler(c, text):
            drop_spec()
            log.info("\"%s\": just a filler, no reply", preview(text, 20))
            self.hub.publish("transcript", call_id=c.id, seq=c.seq, text=text, filler=True)
            return
        self._submit(c, text, (t_end, t_utt), spec, quiet=quiet)

    def _submit(self, c: Session, text: str, marks, spec: Turn | None, quiet: float | None = None) -> None:
        c.seq += 1
        ev = {"audio_s": None} if quiet is None else {"pause_s": round(quiet, 2)}
        c.heard.append(text)
        self.hub.publish("transcript", call_id=c.id, seq=c.seq, text=text, **ev)
        if c.brain:
            bye = bool(self.cfg.hangup_on_goodbye and goodbye(text))
            c.brain_q.put_nowait((c.seq, text, marks, spec, bye))
        else:
            if spec is not None and spec.task:
                spec.task.cancel()
            self._arm_filler(c)

    async def _brain_worker(self, c: Session) -> None:
        """Fast mode: answer by ourselves. Sentences are TTS-ed as they stream in (pipelined with playback).
        A speculative turn started in a pause is committed here if the final transcript is the same audio."""
        while not c.ended.is_set():
            seq, text, marks, turn, bye = await c.brain_q.get()
            c.brain_busy = True
            try:
                if turn is not None and turn.task is not None and not turn.task.done() and turn.text == text:
                    turn.seq = seq
                    turn.hangup = turn.hangup or bye
                    c.lat_mark = marks
                    log.info("brain: speculative turn committed")
                    self._commit(c, turn)
                else:
                    if turn is not None and turn.task is not None:
                        turn.task.cancel()
                        await asyncio.gather(turn.task, return_exceptions=True)
                    turn = Turn(text, committed=True, seq=seq, hangup=bye)
                    turn.gate.set()
                    c.active = turn
                    c.lat_mark = marks
                    turn.task = asyncio.create_task(self._turn(c, turn))
                if bye:
                    log.info("goodbye: %r, hanging up after the reply", preview(text, 40))
                await asyncio.gather(turn.task, return_exceptions=True)
            finally:
                c.brain_busy = False

    async def _turn(self, c: Session, turn: Turn) -> None:
        snap = turn.snap = c.brain.snapshot()
        c.brain.may_dispatch = may_dispatch = not self._has_others_words(c, turn.text)

        async def on_sentence(sent: str) -> None:
            if turn.committed:
                self._enqueue_sentence(c, sent, turn)
            else:
                turn.held.append(("s", sent))

        async def on_task(summary: str, call_back: bool = False) -> None:
            if not may_dispatch:
                log.warning("group call: a task from somebody else, dropped: %r", preview(summary))
            elif turn.committed:
                self._publish_task(c, turn.seq, summary, call_back)
            else:
                turn.held.append(("t", (summary, call_back)))

        async def on_hangup() -> None:
            turn.hangup = True

        try:
            turn.reply = await c.brain.respond(turn.text, on_sentence, on_task, on_hangup)
            await turn.gate.wait()  # speculative: wait for the confirmation (or get cancelled)
        except asyncio.CancelledError:
            c.brain.restore(snap)
            if turn.cut_text is not None:  # cut off while still writing: record what he heard
                c.brain.add_exchange(turn.text, turn.cut_text)
                c.brain.said += turn.spoken
            elif not turn.committed:
                log.info("brain: speculative turn dropped")
            turn.streaming = False
            turn.drained.set()
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("brain failed: %s", type(e).__name__)
            await turn.gate.wait()
            self.hub.publish("error", call_id=c.id, message=f"brain failed: {type(e).__name__}")
            self._enqueue_sentence(c, lang.t("brain.glitch"), turn)
            turn.streaming = False
            self._check_drained(c, turn)
            return
        turn.streaming = False
        self._check_drained(c, turn)
        ft = c.brain.last_first_token_s
        log.info("brain: first token %.2fs, reply %d chars", ft or -1, len(turn.reply))
        if turn.reply:
            self.hub.publish("reply", call_id=c.id, seq=turn.seq, text=turn.reply)
            if turn.cut_text is None:
                c.last_reply = turn.reply
        if turn.hangup:
            await turn.drained.wait()
            if turn.hangup and turn.cut_text is None and not turn.merged and not c.ended.is_set():
                log.info("hanging up after goodbye")
                await asyncio.sleep(0.3)
                asyncio.get_event_loop().create_task(self._end(c, "bot_hangup"))

    def _commit(self, c: Session, turn: Turn) -> None:
        turn.committed = True
        c.active = turn
        for kind, item in turn.held:
            if kind == "s":
                self._enqueue_sentence(c, item, turn)
            else:
                self._publish_task(c, turn.seq, *item)
        turn.held.clear()
        turn.gate.set()

    def _check_drained(self, c: Session, turn: Turn) -> None:
        if not turn.streaming and turn.played >= turn.queued:
            turn.drained.set()
            if c.active is turn:
                c.active = None

    def _publish_task(self, c: Session, seq: int, summary: str, call_back: bool = False) -> None:
        log.info("task for the session: %r%s", preview(summary), " (call back when answered)" if call_back else "")
        if call_back:
            self.hub.publish("task", call_id=c.id, seq=seq, summary=summary, call_back=True)
        else:
            self.hub.publish("task", call_id=c.id, seq=seq, summary=summary)

    def _enqueue_sentence(self, c: Session, text: str, turn: Turn | None = None) -> list[Item]:
        """Start TTS right away; the speaker awaits it in order (next sentence is synthesized while this one plays)."""
        if turn is not None and (turn.merged or turn.cut_text is not None):
            return []
        items = []

        async def synth(text: str):
            t0 = time.time()
            try:
                r = await tts.speech_file(text, self.cfg.voice)
            except Exception as e:  # noqa: BLE001
                if self.cfg.voice == FALLBACK_VOICE:
                    raise
                log.warning("TTS %s failed (%s), edge-tts for this phrase", self.cfg.voice, type(e).__name__)
                r = await tts.speech_file(text, FALLBACK_VOICE)
            log.info("tts ready in %.2fs: %r", time.time() - t0, preview(text, 30))
            return r

        for chunk in speech_chunks(text) or [text]:  # clause-size pieces: the bot can stop between them
            it = Item("fut", asyncio.create_task(synth(chunk)), 0.0, chunk, turn)
            items.append(it)
            if turn is not None:
                turn.queued += 1
            cut = c.pending_cut
            if cut is not None and turn is not None and cut.turn is turn:
                cut.stash.append(it)  # he is talking over this reply right now: keep it until we know
            else:
                c.say_q.put_nowait(it)
        return items

    def _arm_filler(self, c: Session) -> None:
        if c.filler_task:
            c.filler_task.cancel()

        async def go():
            await asyncio.sleep(FILLER_AFTER_S)
            if c.ended.is_set() or c.speaking or not c.say_q.empty():
                return
            wav, _ = await tts.phrase(lang.t("service.filler"), self.cfg.voice, lead=0.1)
            c.say_q.put_nowait(Item("file", wav, 0.0, lang.t("service.filler")))

        c.filler_task = asyncio.create_task(go())

    async def _speaker(self, c: Session) -> None:
        while not c.ended.is_set():
            it = await c.say_q.get()
            c.now = it
            t = it.turn
            cut = False
            try:
                if it.kind == "text":
                    path, dur = await tts.speech_file(it.payload, self.cfg.voice)
                elif it.kind == "fut":
                    path, dur = await it.payload
                else:
                    path = it.payload
                    dur = it.dur or await asyncio.to_thread(tts.duration, path)
                if t is not None and (t.merged or t.cut_text is not None):
                    continue
                if it.done:  # never play a finished sentence twice
                    log.warning("not replaying a finished sentence: %r", preview(it.text, 40))
                    continue
                if c.pending_cut is not None:  # he is talking over us right now: keep it for later
                    c.pending_cut.stash.append(it)
                    continue
                if self.cfg.barge_in and c.seg.in_speech and c.seg.voiced >= self._barge_frames:
                    self._soft_cut(c, before_play=True)  # he is talking right now: never start over him
                    cut = True
                    continue
                if not c.speaking:
                    c.barge.reset()
                    c.barge.noise = c.seg.noise
                c.speaking = True
                c.cut_ev.clear()
                c.stream_end.clear()
                if c.lat_mark is not None:
                    now = time.time()
                    lat, lat_det = now - c.lat_mark[0], now - c.lat_mark[1]
                    c.lat_mark = None
                    log.info("LATENCY end of speech -> first sound: %.2fs (from pause trigger %.2fs)",
                             lat, lat_det)
                    self.hub.publish("latency", call_id=c.id, seconds=round(lat, 2))
                it.plays += 1
                c.play_t0, c.play_name = time.time(), Path(path).name
                c.said.append((c.play_t0, it.text))
                log.info("play %s (%.2fs, %s): %r", c.play_name, dur,
                         "first" if it.plays == 1 else f"replay {it.plays - 1} after a hard cut", preview(it.text, 40))
                await self.be.play(c.uid, path)
                if not c.cut_ev.is_set():
                    ends = [asyncio.ensure_future(c.stream_end.wait()), asyncio.ensure_future(c.cut_ev.wait())]
                    _, pend = await asyncio.wait(ends, timeout=dur + 4, return_when=asyncio.FIRST_COMPLETED)
                    for p in pend:
                        p.cancel()
                if c.cut_ev.is_set():
                    cut = True
                    continue
                el = time.time() - c.play_t0
                if c.stream_end.is_set():
                    log.info("stream end %s after %.2fs (audio %.2fs)", c.play_name, el, dur)
                else:
                    log.warning("no stream end for %s after %.2fs (audio %.2fs): going on", c.play_name, el, dur)
                it.done = True
                if t is not None:
                    t.played += 1
                    t.spoken.append(it.text)
                c.now = None
                try:  # tail; he may still cut in here (then nothing is "partial")
                    await asyncio.wait_for(c.cut_ev.wait(), 0.25)
                    cut = True
                except asyncio.TimeoutError:
                    pass
                if t is not None:
                    self._check_drained(c, t)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("speak failed: %s", type(e).__name__)
                if t is not None and not cut:
                    t.played += 1
                    self._check_drained(c, t)
            finally:
                c.now = None
                if cut or c.say_q.empty() or c.pending_cut is not None:
                    c.speaking = False

    async def say(self, text: str) -> dict:
        c = self.call
        if not c or c.ended.is_set():
            raise ApiError(409, "no active call")
        if c.filler_task:
            c.filler_task.cancel()
        c.orders.append((text, self._enqueue_sentence(c, text)))
        if c.brain:
            c.brain.note(text)
        self.hub.publish("say_queued", call_id=c.id, chars=len(text))
        log.info("queued for speech: %r", preview(text))
        return {"ok": True, "call_id": c.id, "queued": c.say_q.qsize()}

    async def hangup(self, reason: str = "api") -> dict:
        c = self.call
        if not c:
            raise ApiError(409, "no active call")
        await self._end(c, reason)
        return {"ok": True, "call_id": c.id}

    async def _end(self, c: Session, reason: str) -> None:
        if c.ended.is_set():
            return
        c.ended.set()
        c.reason = reason
        for t in (c.filler_task, c.carry_task, c.pending_cut.task if c.pending_cut else None):
            if t:
                t.cancel()
        if reason not in ("remote_hangup", "call_closed", "removed"):
            try:
                await asyncio.wait_for(self.be.leave(c.uid), LEAVE_TIMEOUT_S)
            except asyncio.TimeoutError:
                log.warning("leaving the call: no answer from Telegram in %.0fs", LEAVE_TIMEOUT_S)
        for t in c.tasks:
            t.cancel()
        if self.call is c:
            self.call = None
        dur = round(time.time() - c.started, 1)
        log.info("call ended: %s (%ss)", reason, dur)
        extra = self._call_result(c) if c.direction == "outgoing" and c.listen else {}
        if c.group is not None:
            extra["chat"] = c.group.chat_id
            self.hub.publish("group_call_left", call_id=c.id, chat=c.group.chat_id, reason=reason, duration_s=dur)
        self.hub.publish("call_ended", call_id=c.id, reason=reason, duration_s=dur, utterances=c.seq, **extra)
        c.early = None
        if self.call is None:
            if self.busy:
                self.tr.unload()  # gaming: VRAM back now
            elif not self.resident:
                self._schedule_unload()  # light mode: RAM/VRAM back to baseline a bit after the call
        unsaid = [text for text, items in c.orders if not all(it.done for it in items)]
        if unsaid:  # the session was told "queued": he hung up (or never picked up) before he heard it
            log.info("%d answer(s) not spoken to the end, sent as text", len(unsaid))
            try:
                await asyncio.wait_for(self.send_message("\n\n".join(unsaid)), LEAVE_TIMEOUT_S)
            except Exception as e:  # noqa: BLE001
                log.warning("unspoken answer not sent: %s", type(e).__name__)
        try:  # sentences older than an hour (only outgoing calls did this: incoming ones left theirs forever)
            await asyncio.to_thread(tts.cleanup)
        except OSError:
            pass

    # ---- outgoing ----
    async def start_call(self, text: str, *, repeat: int = 1, voice: str | None = None, timeout: int = 30,
                         listen: bool = False, wait: bool = False, caller: str = "") -> dict:
        if self.target_id is None:
            raise ApiError(503, "service not ready")
        if self._call_lock.locked() or self.call:
            raise ApiError(409, "a call is already active")
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        task = asyncio.create_task(self._outgoing(text, repeat, voice or self.cfg.voice, timeout, listen, fut, caller))
        first = await fut
        if wait:
            return await task
        return first

    async def _outgoing(self, text, repeat, voice, timeout, listen, fut: asyncio.Future, caller: str = "") -> dict:
        async with self._call_lock:
            def early(res: dict):
                if not fut.done():
                    fut.set_result(res)
                return res

            c = None
            try:
                wav, dur = await tts.prepare(text, voice, max(1, repeat))
                if self.call is not None:  # he called (or a group call began) while the speech was made
                    return early({"ok": False, "status": "busy", "exit": EXIT_ERROR, "error": "a call is already active"})
                c = self._new_session(self.target_id, "outgoing", listen=listen)
                self.call = c
                if listen:
                    if c.brain is not None and hasattr(c.brain, "set_call_context"):
                        c.brain.set_call_context(text, caller)  # the opening is the call's purpose
                    self._models_up()
                self.hub.publish("call_started", call_id=c.id, direction="outgoing")
                log.info("calling (timeout %ss) call %s", timeout, c.id)
                res = await self.be.place_call(self.target_id, wav, timeout)
                if res != ANSWERED:
                    await self._end(c, res)
                    return early({"ok": False, "status": res, "exit": EXIT_NO_ANSWER, "call_id": c.id})
                early({"ok": True, "status": "answered", "exit": EXIT_OK, "call_id": c.id})
                if listen:
                    await self.be.start_record(c.uid)
                    self._run_loops(c)
                    await asyncio.wait_for(c.ended.wait(), timeout=3600 * 3)
                else:
                    try:
                        await asyncio.wait_for(c.ended.wait(), timeout=dur + 1.5)
                    except asyncio.TimeoutError:
                        pass
                    if not c.ended.is_set():
                        await asyncio.sleep(1.0)
                        await self._end(c, "done")
                res = {"ok": True, "status": "answered", "exit": EXIT_OK, "call_id": c.id, "reason": c.reason}
                if listen:
                    res.update(self._call_result(c))
                return res
            except ApiError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("call failed: %s: %s", type(e).__name__, e)
                if c:
                    await self._end(c, "error")
                return early({"ok": False, "status": "error", "exit": EXIT_ERROR, "error": type(e).__name__})
            finally:
                tts.cleanup()

    @staticmethod
    def _call_result(c: Session) -> dict:
        """What the owner answered in a call a session started: the brain's recorded answer + his transcribed words."""
        ans = getattr(c.brain, "answer", None) if c.brain else None
        return {"answer": ans, "heard": list(c.heard)}

    async def send_message(self, text: str, to: str = "") -> dict:
        """To the owner, or with `to` to one of the team (config `[team]`), nobody else."""
        if self.target_id is None:
            raise ApiError(503, "service not ready")
        uid = self.team.get(to) if to else self.target_id
        if uid is None:
            raise ApiError(404, f"{to} is not in [team] of config.toml")
        for part in split_message(text):
            await self.be.send_text(uid, part)
        return {"ok": True}


def split_message(text: str, limit: int = 4000) -> list[str]:
    """Telegram takes 4096 characters in one message: longer texts go in pieces, cut at a line or a word."""
    out = []
    while len(text) > limit:
        cut = max(text.rfind("\n", limit // 2, limit), 0) or max(text.rfind(" ", limit // 2, limit), 0) or limit
        out.append(text[:cut])
        text = text[cut:].lstrip()
    return out + [text] if text else out


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message
