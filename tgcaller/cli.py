from __future__ import annotations

import argparse
import asyncio
import sys

from . import tts
from .lifecycle import safe_stop
from .caller import CallError, place_call, resolve_target
from .control import Control
from .config import (EXIT_CONFIG, EXIT_ERROR, EXIT_NO_ANSWER, EXIT_NOT_LOGGED_IN, EXIT_OK, ROOT, SESSION_NAME,
                     ConfigError, load_config, make_client, preview, setup_logging)


def parse(argv):
    p = argparse.ArgumentParser(prog="tgcall", description="Outgoing Telegram call with TTS")
    p.add_argument("text", help="text to speak")
    p.add_argument("--repeat", type=int, default=1, help="how many times to speak it (default 1)")
    p.add_argument("--voice", help="TTS voice (default: tts_voice from config)")
    p.add_argument("--timeout", type=int, default=30, help="seconds to wait for an answer (30)")
    p.add_argument("--text-only", action="store_true", help="do not call, send a text message")
    p.add_argument("--dry-run", action="store_true", help="only TTS and a config check, no Telegram")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


async def run(a) -> int:
    log = setup_logging(a.verbose)
    try:
        cfg = load_config(need_api=not a.dry_run)
    except ConfigError as e:
        log.error("%s", e)
        return EXIT_CONFIG
    tts.set_style(cfg.tts_rate, cfg.tts_pitch)
    voice = a.voice or cfg.voice
    repeat = max(1, a.repeat)
    log.info("Start: voice=%s repeat=%d timeout=%ds text=%r", voice, repeat, a.timeout, preview(a.text))

    if a.dry_run:
        path, dur = await tts.prepare(a.text, voice, repeat)
        log.info("DRY-RUN ok. target=%s, session=%s, audio: %s (%.1f s)", cfg.target or "(not set)",
                 "present" if (ROOT / f"{SESSION_NAME}.session").exists() else "missing (run tgcall-login)", path, dur)
        return EXIT_OK

    ctl = await Control.discover()
    if ctl:  # service owns the session: go through its API
        return await via_service(ctl, a, voice, repeat, log)

    if not (ROOT / f"{SESSION_NAME}.session").exists():
        log.error("Not logged in. Run: uv run tgcall-login")
        return EXIT_NOT_LOGGED_IN

    app = make_client(cfg)
    try:
        await app.start()
    except Exception as e:  # noqa: BLE001
        log.error("Could not connect (invalid session, or used by another process?): %s", type(e).__name__)
        return EXIT_NOT_LOGGED_IN
    try:
        uid = await resolve_target(app, cfg.target)
        if a.text_only:
            await app.send_message(uid, a.text)
            log.info("Message sent")
            return EXIT_OK
        audio, dur = await tts.prepare(a.text, voice, repeat)
        try:
            return await place_call(app, uid, audio, dur, a.timeout)
        finally:
            tts.cleanup()
    except CallError as e:
        log.error("%s", e)
        return e.code
    finally:
        await safe_stop(app)


async def via_service(ctl, a, voice, repeat, log) -> int:
    log.info("Using the running service")
    if a.text_only:
        r = await ctl.request("POST", "/message", {"text": a.text})
        log.info("Message sent" if r.get("ok") else "Error: %s", r.get("error"))
        return EXIT_OK if r.get("ok") else EXIT_ERROR
    r = await ctl.request("POST", "/call", {"text": a.text, "repeat": repeat, "voice": voice, "timeout": a.timeout,
                                            "wait": True})
    if r.get("ok"):
        log.info("Call finished")
        return EXIT_OK
    if r.get("status") in ("no_answer", "declined"):
        log.info("No answer / declined: %s", r["status"])
        return EXIT_NO_ANSWER
    log.error("Service error: %s", r.get("error") or r.get("status"))
    return r.get("exit", EXIT_ERROR)


def main() -> None:
    a = parse(sys.argv[1:])
    try:
        code = asyncio.run(run(a))
    except KeyboardInterrupt:
        code = EXIT_ERROR
    except Exception as e:  # noqa: BLE001
        setup_logging().error("Error: %s: %s", type(e).__name__, e)
        code = EXIT_ERROR
    sys.exit(code)


if __name__ == "__main__":
    main()
