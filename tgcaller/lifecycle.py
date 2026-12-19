"""Orderly shutdown of the Telegram client.

Pyrogram dispatches updates as background tasks. If the client (and its sqlite
storage) is closed while such a task is still running, asyncio prints
"Task exception was never retrieved ... ProgrammingError: Cannot operate on a
closed database". Fix: leave calls first, let in-flight handlers drain, stop the
client, and silence that one known race in the loop exception handler.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3

log = logging.getLogger("tgcall")


def _is_closed_db(exc: BaseException | None) -> bool:
    return isinstance(exc, sqlite3.ProgrammingError) and "closed database" in str(exc).lower()


def install_loop_handler(loop: asyncio.AbstractEventLoop | None = None) -> None:
    loop = loop or asyncio.get_running_loop()
    default = loop.get_exception_handler()

    def handler(lp, ctx):
        if _is_closed_db(ctx.get("exception")):
            log.debug("ignored late update after storage close")
            return
        if default:
            default(lp, ctx)
        else:
            lp.default_exception_handler(ctx)

    loop.set_exception_handler(handler)


async def drain_tasks(settle: float = 0.6, timeout: float = 3.0) -> None:
    """Give in-flight update handlers a moment to finish (never waits for ourselves)."""
    await asyncio.sleep(settle)
    me = asyncio.current_task()
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        pending = [t for t in asyncio.all_tasks() if t is not me and not t.done()
                   and "handle_update" in repr(t.get_coro())]
        if not pending:
            return
        await asyncio.sleep(0.2)


async def safe_stop(app) -> None:
    """Stop the Pyrogram client after pending update handling has settled."""
    install_loop_handler()
    await drain_tasks()
    try:
        await app.stop()
    except Exception as e:  # noqa: BLE001
        log.debug("app.stop: %s", type(e).__name__)
    await asyncio.sleep(0.3)  # late tasks hit the (silenced) closed-db race, not stderr
