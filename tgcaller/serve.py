"""`uv run tgcall-serve`: persistent service (one owner of the session file)."""
from __future__ import annotations

import argparse
import asyncio
import os
import signal
import subprocess
import sys

from .config import (EXIT_CONFIG, EXIT_ERROR, EXIT_NOT_LOGGED_IN, EXIT_OK, ROOT, SESSION_NAME, ConfigError,
                     load_config, setup_logging)

TASK_NAME = "tgcall-serve"


def _pythonw() -> str:
    exe = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    return str(exe if exe.exists() else sys.executable.replace("python.exe", "pythonw.exe"))


def install_autostart() -> int:
    """Windows Task Scheduler: run at logon of this user, hidden (pythonw has no console)."""
    cmd = f'"{_pythonw()}" -m tgcaller.serve'
    # working dir is irrelevant: paths derive from the package location (ROOT)
    r = subprocess.run(["schtasks", "/Create", "/F", "/TN", TASK_NAME, "/SC", "ONLOGON", "/RL", "LIMITED", "/TR", cmd],
                       capture_output=True, text=True)
    print(r.stdout or r.stderr)
    return r.returncode


def uninstall_autostart() -> int:
    r = subprocess.run(["schtasks", "/Delete", "/F", "/TN", TASK_NAME], capture_output=True, text=True)
    print(r.stdout or r.stderr)
    return r.returncode


async def stop_service() -> int:
    """Ask a running service to shut down cleanly (POST /shutdown), wait until it is gone."""
    from .control import Control, read_serve_info

    ctl = await Control.discover()
    if not ctl:
        print("сервис не запущен / not running")
        return EXIT_OK
    await ctl.request("POST", "/shutdown", {}, timeout=5)
    for _ in range(100):
        await asyncio.sleep(0.2)
        if read_serve_info() is None or not await Control.discover():
            print("сервис остановлен / stopped")
            return EXIT_OK
    print("сервис не остановился за 20 с / did not stop in 20 s")
    return EXIT_ERROR


def _ainanda_brain(cfg, log):
    """Fast mode with AI Nanda's shared persona and relays (ainanda/voice.py); None = tgcaller's own brain.
    Off with AINANDA_VOICE=0. Each turn falls back to the own prompt while ainanda-serve is not running."""
    if not cfg.fast_mode or os.getenv("AINANDA_VOICE", "1") == "0":
        return None
    try:
        from ainanda.voice import voice_brain_factory

        return voice_brain_factory(cfg)
    except Exception as e:  # noqa: BLE001
        log.warning("ainanda voice brain unavailable: %s", type(e).__name__)
        return None


async def run_service(verbose: bool = False, resident: bool | None = None) -> int:
    from .api import remove_serve_file, start_api
    from .backend import PyTgBackend
    from .control import Control
    from .lifecycle import install_loop_handler
    from .service import Service

    log = setup_logging(verbose)
    try:
        cfg = load_config()
    except ConfigError as e:
        log.error("%s", e)
        return EXIT_CONFIG
    if resident is not None:
        cfg.stt_resident = resident
    if not (ROOT / f"{SESSION_NAME}.session").exists():
        log.error("Нет входа. Сначала: uv run tgcall-login")
        return EXIT_NOT_LOGGED_IN
    if await Control.discover():
        log.error("Сервис уже запущен / service already running")
        return EXIT_ERROR
    install_loop_handler()
    svc = Service(cfg, PyTgBackend(cfg), brain_factory=_ainanda_brain(cfg, log))
    try:
        await svc.start()
    except Exception as e:  # noqa: BLE001
        log.error("Не удалось подключиться (сессия занята?): %s", type(e).__name__)
        return EXIT_NOT_LOGGED_IN
    runner, port, _ = await start_api(svc)
    log.info("API на 127.0.0.1:%d (порт и токен в run/serve.json)", port)
    stop = svc.stop_event
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows: fall back to KeyboardInterrupt below
            pass
    try:
        await stop.wait()
    finally:
        remove_serve_file()
        await runner.cleanup()
        await svc.stop()
    return EXIT_OK


def main() -> None:
    p = argparse.ArgumentParser(prog="tgcall-serve", description="Постоянный сервис звонков / persistent call service")
    p.add_argument("--install-autostart", action="store_true", help="запуск при входе в Windows (Планировщик заданий)")
    p.add_argument("--uninstall-autostart", action="store_true")
    p.add_argument("--resident", action="store_true", help="модели всегда в памяти (быстрый первый ответ)")
    p.add_argument("--lazy", action="store_true", help="модели грузятся при звонке и выгружаются после")
    p.add_argument("--stop", action="store_true", help="остановить запущенный сервис")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    if a.stop:
        sys.exit(asyncio.run(stop_service()))
    if a.install_autostart:
        sys.exit(install_autostart())
    if a.uninstall_autostart:
        sys.exit(uninstall_autostart())
    try:
        code = asyncio.run(run_service(a.verbose, True if a.resident else False if a.lazy else None))
    except KeyboardInterrupt:
        code = EXIT_OK
    sys.exit(code)


if __name__ == "__main__":
    main()
