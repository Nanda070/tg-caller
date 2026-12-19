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
from .lifecycle import safe_stop

log = logging.getLogger("tgcall")

NO_ANSWER, DECLINED, ANSWERED = "no_answer", "declined", "answered"


class Backend:
    """Callbacks the service sets: on_incoming(uid), on_frame(uid, pcm), on_left(uid), on_stream_end(uid)."""

    on_incoming: Callable[[int], Awaitable[None]]
    on_frame: Callable[[int, bytes], None]
    on_left: Callable[[int], None]
    on_stream_end: Callable[[int], None]
    on_text: Callable[[int, int, str], Awaitable[None]] | None = None  # (uid, message_id, text): private text in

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

    async def start(self) -> None:
        from pytgcalls import PyTgCalls, filters
        from pytgcalls.types import ChatUpdate, Device, Direction, StreamEnded, StreamFrames

        self.app = make_client(self.cfg)
        await self.app.start()
        self.calls = calls = PyTgCalls(self.app)

        @calls.on_update(filters.stream_end())
        async def _end(_, u: StreamEnded):
            self.on_stream_end(u.chat_id)

        @calls.on_update(filters.chat_update(ChatUpdate.Status.LEFT_CALL))
        async def _left(_, u: ChatUpdate):
            self.on_left(u.chat_id)

        @calls.on_update(filters.chat_update(ChatUpdate.Status.INCOMING_CALL))
        async def _incoming(_, u: ChatUpdate):
            # never block py-tgcalls' dispatcher: accepting waits for the connection
            asyncio.create_task(self._safe_incoming(u.chat_id))

        @calls.on_update(filters.stream_frame(Direction.INCOMING))
        async def _frames(_, u: StreamFrames):
            if not (u.device & (Device.MICROPHONE | Device.SPEAKER)):
                return
            data = b"".join(f.frame for f in u.frames)
            if data:
                self.on_frame(u.chat_id, data)

        await calls.start()

        # AI Nanda text chat: private text messages to this account (the service keeps only the owner's)
        from pyrogram import filters as pf
        from pyrogram.handlers import MessageHandler

        async def _text(_, m):
            if self.on_text is not None and m.from_user is not None and m.text:
                asyncio.create_task(self.on_text(m.from_user.id, m.id, m.text))

        self.app.add_handler(MessageHandler(_text, pf.private & pf.incoming & pf.text))

    async def _safe_incoming(self, uid: int) -> None:
        try:
            await self.on_incoming(uid)
        except Exception as e:  # noqa: BLE001
            log.warning("incoming handler failed: %s", type(e).__name__)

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
