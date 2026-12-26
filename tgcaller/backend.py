"""Telegram side of the service: Pyrogram + py-tgcalls behind a small interface.

The service logic (service.py) only talks to this interface, so it can be tested
with a fake backend and no Telegram connection.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Awaitable, Callable

from .config import REC_CHANNELS, REC_RATE, Config, make_client
from .groupcall import GroupEvent, parse_service_message
from .lifecycle import safe_stop

log = logging.getLogger("tgcall")

NO_ANSWER, DECLINED, ANSWERED = "no_answer", "declined", "answered"


class Backend:
    """Callbacks the service sets: on_incoming(uid), on_frame(uid, pcm), on_left(uid), on_stream_end(uid).

    Group voice chats: on_group(GroupEvent) for voice chat service messages (started / ended / invited / conference
    invite), on_group_frames(chat_id, [(ssrc, pcm), ...]) for the audio of a group call we are in (one stream per
    speaker), on_participant(chat_id, user_id, action, ssrc) for joins/leaves (action: joined|left|kicked|updated)."""

    on_incoming: Callable[[int], Awaitable[None]]
    on_frame: Callable[[int, bytes], None]
    on_left: Callable[[int], None]
    on_stream_end: Callable[[int], None]
    on_lost: Callable[[int], None] | None = None  # the audio connection is gone (network), nobody hung up
    on_text: Callable[[int, int, str], Awaitable[None]] | None = None  # (uid, message_id, text): private text in
    on_media: Callable[[int, int, str], Awaitable[None]] | None = None  # (uid, message_id, caption): photo, file, voice
    on_group: Callable[[GroupEvent], Awaitable[None]] | None = None
    on_group_frames: Callable[[int, list], None] | None = None
    on_participant: Callable[[int, int, str, int], None] | None = None
    me_id: int | None = None  # this account's user id (known after start)

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def resolve(self, target: str) -> int: ...
    async def place_call(self, uid: int, wav: Path, timeout: int) -> str: ...
    async def accept_call(self, uid: int, wav: Path) -> None: ...
    async def start_record(self, uid: int) -> None: ...
    async def play(self, uid: int, audio: Path) -> None: ...
    async def stop_playback(self, uid: int) -> None: ...  # barge-in: silence now, the call stays open
    async def leave(self, uid: int) -> None: ...
    async def decline(self, uid: int, busy: bool) -> None: ...
    async def send_text(self, uid: int, text: str) -> None: ...
    async def resolve_chat(self, target: str | int) -> tuple[int, str, str]: ...  # (chat_id, title, username)
    async def join_group(self, chat_id: int, wav: Path, conference: int | None = None) -> None: ...
    async def group_participants(self, chat_id: int) -> list[tuple[int, int]]: ...  # [(user_id, ssrc)]


def quick_stream(path: Path):
    """A MediaStream for our own local audio files without py-tgcalls' probing.

    MediaStream.check_stream() runs ffprobe (video + audio) and `ffmpeg -h full` on every play(): 0.25-0.8 s
    before each sentence starts. Our files are always local audio, so we build the same ffmpeg command it
    would build and skip the probes (video ignored)."""
    from pytgcalls.types import MediaStream

    class _Quick(MediaStream):
        async def check_stream(self):  # noqa: D401 - nothing to probe
            return None

    return _Quick(str(path), audio_path=str(path), video_flags=MediaStream.Flags.IGNORE)


class PyTgBackend(Backend):
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.app = None
        self.calls = None
        self._paused: set[int] = set()
        self._groups: set[int] = set()  # chats whose audio goes to on_group_frames (group calls, conferences)

    async def start(self) -> None:
        from pytgcalls import PyTgCalls, filters
        from pytgcalls.types import ChatUpdate, Device, Direction, StreamEnded, StreamFrames, UpdatedGroupCallParticipant

        self.app = make_client(self.cfg)
        await self.app.start()
        self.calls = calls = PyTgCalls(self.app)
        self._watch_connection(calls)

        @calls.on_update(filters.stream_end())
        async def _end(_, u: StreamEnded):
            self.on_stream_end(u.chat_id)

        @calls.on_update(filters.chat_update(ChatUpdate.Status.LEFT_CALL))
        async def _left(_, u: ChatUpdate):
            self._groups.discard(u.chat_id)
            self.on_left(u.chat_id)

        @calls.on_update(filters.chat_update(ChatUpdate.Status.INCOMING_CALL))
        async def _incoming(_, u: ChatUpdate):
            # never block py-tgcalls' dispatcher: accepting waits for the connection
            asyncio.create_task(self._safe_incoming(u.chat_id))

        @calls.on_update(filters.stream_frame(Direction.INCOMING))
        async def _frames(_, u: StreamFrames):
            if not (u.device & (Device.MICROPHONE | Device.SPEAKER)):
                return
            if u.chat_id in self._groups and self.on_group_frames is not None:
                self.on_group_frames(u.chat_id, [(f.ssrc, f.frame) for f in u.frames])
                return
            data = b"".join(f.frame for f in u.frames)
            if data:
                self.on_frame(u.chat_id, data)

        @calls.on_update(filters.call_participant())
        async def _participant(_, u: UpdatedGroupCallParticipant):
            if self.on_participant is not None:
                p = u.participant
                self.on_participant(u.chat_id, p.user_id, str(getattr(u.action, "name", u.action)).lower(), p.source)

        await calls.start()
        self.me_id = getattr(getattr(self.app, "me", None), "id", None)
        if self.me_id is None:
            try:
                self.me_id = (await self.app.get_me()).id
            except Exception as e:  # noqa: BLE001
                log.warning("get_me failed: %s (group call invites will not be recognised)", type(e).__name__)

        # group voice chats: service messages "voice chat started / ended", "X invited Y to the voice chat",
        # conference call invites. A separate handler group: py-tgcalls' own raw handler keeps running.
        from pyrogram.handlers import RawUpdateHandler
        from pyrogram.raw.types import UpdateNewChannelMessage, UpdateNewMessage

        async def _raw(_, update, users, chats):
            if self.on_group is None or not isinstance(update, (UpdateNewMessage, UpdateNewChannelMessage)):
                return
            try:
                ev = parse_service_message(update.message, chats)
            except Exception as e:  # noqa: BLE001
                log.debug("group event parse failed: %s", type(e).__name__)
                return
            if ev is not None:
                asyncio.create_task(self._safe_group(ev))

        self.app.add_handler(RawUpdateHandler(_raw), group=7)

        # AI Nanda text chat: private text messages to this account (the service keeps only the owner's)
        from pyrogram import filters as pf
        from pyrogram.handlers import MessageHandler

        async def _text(_, m):
            if self.on_text is None or m.from_user is None:
                return
            if m.text:
                asyncio.create_task(self.on_text(m.from_user.id, m.id, m.text))
            elif m.media and self.on_media is not None:
                asyncio.create_task(self.on_media(m.from_user.id, m.id, m.caption or ""))

        self.app.add_handler(MessageHandler(_text, pf.private & pf.incoming))

    def _watch_connection(self, calls) -> None:
        """py-tgcalls tells its users nothing when the connection of a running call fails, and its own cleanup of a
        private call dies there (discard_call() without `is_missed`): we would stay "in a call" until a restart."""
        own = calls._handle_connection_changed

        async def changed(chat_id, info):
            connecting = chat_id in calls._wait_connect  # still dialling: play() itself fails then
            try:
                await own(chat_id, info)
            except Exception as e:  # noqa: BLE001
                log.debug("py-tgcalls connection handler: %s", type(e).__name__)
            state = getattr(info.state, "name", "")
            if not connecting and state in ("FAILED", "TIMEOUT", "CLOSED") and self.on_lost is not None:
                log.info("call connection: %s", state.lower())
                self.on_lost(chat_id)

        calls._handle_connection_changed = changed

    async def _safe_incoming(self, uid: int) -> None:
        try:
            await self.on_incoming(uid)
        except Exception as e:  # noqa: BLE001
            log.warning("incoming handler failed: %s", type(e).__name__)

    async def _safe_group(self, ev: GroupEvent) -> None:
        try:
            await self.on_group(ev)
        except Exception as e:  # noqa: BLE001
            log.warning("group event handler failed: %s", type(e).__name__)

    async def stop(self) -> None:
        if self.app is not None:
            await safe_stop(self.app)

    async def resolve(self, target: str) -> int:
        return (await self.app.get_users(target)).id

    async def place_call(self, uid: int, wav: Path, timeout: int) -> str:
        from pytgcalls.exceptions import CallBusy, CallDeclined, TimedOutAnswer
        from pytgcalls.types import CallConfig

        try:
            await self.calls.play(uid, quick_stream(wav), CallConfig(timeout=timeout))
        except TimedOutAnswer:
            return NO_ANSWER
        except (CallDeclined, CallBusy):
            return DECLINED
        return ANSWERED

    async def accept_call(self, uid: int, wav: Path) -> None:
        from pytgcalls.types import CallConfig

        # for an incoming call play() sends AcceptCall and completes the key exchange
        await self.calls.play(uid, quick_stream(wav), CallConfig(timeout=30))

    async def start_record(self, uid: int) -> None:
        from pytgcalls.types import RecordStream
        from pytgcalls.types.raw import AudioParameters

        # audio=True -> MediaSource.EXTERNAL: raw s16le frames come as StreamFrames updates
        await self.calls.record(uid, RecordStream(audio=True, audio_parameters=AudioParameters(REC_RATE, REC_CHANNELS)))

    async def play(self, uid: int, audio: Path) -> None:
        await self.calls.play(uid, quick_stream(audio))
        if uid in self._paused:  # stopped by pause() (fallback): the new source must run
            self._paused.discard(uid)
            try:
                await self.calls.resume(uid)
            except Exception as e:  # noqa: BLE001
                log.debug("resume: %s", type(e).__name__)

    async def stop_playback(self, uid: int) -> None:
        """Owner talks over the bot: drop the audio source (ntgcalls stops its ffmpeg reader), keep the call.
        play(uid, None) swaps the call's sources for none; if that fails, pause() the stream."""
        try:
            await asyncio.wait_for(self.calls.play(uid, None), timeout=0.5)
            return
        except Exception as e:  # noqa: BLE001
            log.debug("stop via play(None) failed: %s, pausing", type(e).__name__)
        try:
            await self.calls.pause(uid)
            self._paused.add(uid)
        except Exception as e:  # noqa: BLE001
            log.warning("stop playback failed: %s", type(e).__name__)

    async def leave(self, uid: int) -> None:
        self._groups.discard(uid)
        try:
            await self.calls.leave_call(uid)
        except Exception as e:  # noqa: BLE001
            log.debug("leave_call: %s", type(e).__name__)

    async def decline(self, uid: int, busy: bool) -> None:
        from pyrogram.raw.functions.phone import DiscardCall
        from pyrogram.raw.types import PhoneCallDiscardReasonBusy, PhoneCallDiscardReasonMissed

        self.calls._p2p_configs.pop(uid, None)
        peer = await self.app_bridge().get_input_call(uid)
        if peer is None:
            return
        reason = PhoneCallDiscardReasonBusy() if busy else PhoneCallDiscardReasonMissed()
        await self.app.invoke(DiscardCall(peer=peer, duration=0, reason=reason, connection_id=0, video=False))

    def app_bridge(self):
        return self.calls._app  # py-tgcalls' BridgedClient (holds the phone-call cache)

    async def send_text(self, uid: int, text: str) -> None:
        await self.app.send_message(uid, text)

    async def resolve_chat(self, target: str | int) -> tuple[int, str, str]:
        if isinstance(target, str) and target.lstrip("-").isdigit():
            target = int(target)
        chat = await self.app.get_chat(target)
        return chat.id, chat.title or "", chat.username or ""

    async def join_group(self, chat_id: int, wav: Path, conference: int | None = None) -> None:
        """Join the chat's group call (never starts one) or, with `conference` (the invite message id), the
        conference call a user invited us to in a private chat. The greeting plays as the first source."""
        from pytgcalls.types import CallConfig, GroupCallConfig

        self._groups.add(chat_id)
        try:
            if conference:
                await self.calls.play(chat_id, quick_stream(wav), CallConfig(timeout=30, conference=conference))
            else:
                await self.calls.play(chat_id, quick_stream(wav), GroupCallConfig(auto_start=False))
        except BaseException:
            self._groups.discard(chat_id)
            raise

    async def group_participants(self, chat_id: int) -> list[tuple[int, int]]:
        if chat_id > 0:
            return []  # conference calls: py-tgcalls has no participant list for them
        ps = await self.calls.get_participants(chat_id) or []
        return [(p.user_id, p.source) for p in ps]
