"""Place an outgoing private call and play audio into it."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from .config import EXIT_ERROR, EXIT_NO_ANSWER, EXIT_OK

log = logging.getLogger("tgcall")


class CallError(Exception):
    def __init__(self, msg: str, code: int = EXIT_ERROR):
        super().__init__(msg)
        self.code = code


async def resolve_target(app, target: str) -> int:
    try:
        user = await app.get_users(target)
    except Exception as e:  # noqa: BLE001
        raise CallError(
            f"Cannot resolve @{target}: {type(e).__name__}. "
            "Add the main account to the second account's contacts, or write to it first."
        ) from e
    return user.id


async def place_call(app, user_id: int, audio: Path, audio_len: float, timeout: int) -> int:
    from pytgcalls import PyTgCalls, filters
    from pytgcalls.exceptions import CallDeclined, TimedOutAnswer
    from pytgcalls.types import CallConfig, ChatUpdate, MediaStream, StreamEnded

    calls = PyTgCalls(app)
    ended = asyncio.Event()
    hung_up = asyncio.Event()

    @calls.on_update(filters.stream_end())
    async def _on_end(_, update: StreamEnded):
        if update.chat_id == user_id:
            ended.set()

    @calls.on_update(filters.chat_update(ChatUpdate.Status.LEFT_CALL))
    async def _on_left(_, update: ChatUpdate):
        if update.chat_id == user_id:
            hung_up.set()

    await calls.start()
    try:
        log.info("Calling (timeout %ss)...", timeout)
        try:
            await calls.play(user_id, MediaStream(str(audio)), CallConfig(timeout=timeout))
        except TimedOutAnswer:
            log.info("No answer")
            return EXIT_NO_ANSWER
        except CallDeclined:
            log.info("Call declined")
            return EXIT_NO_ANSWER
        except Exception as e:  # noqa: BLE001
            raise CallError(f"Call failed: {type(e).__name__}: {e}") from e

        log.info("Answered, speaking for ~%.0f s", audio_len)
        waiters = [asyncio.create_task(ended.wait()), asyncio.create_task(hung_up.wait())]
        done, pending = await asyncio.wait(waiters, timeout=audio_len + 15, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        if hung_up.is_set():
            log.info("Callee hung up")
        else:
            await asyncio.sleep(1.0)  # let the tail of the audio play out
            try:
                await calls.leave_call(user_id)
            except Exception as e:  # noqa: BLE001
                log.warning("leave_call: %s", type(e).__name__)
        log.info("Call finished")
        return EXIT_OK
    finally:
        try:
            if user_id in await calls._binding.calls():  # safety: never leave a call open
                await calls.leave_call(user_id)
        except Exception:  # noqa: BLE001
            pass
