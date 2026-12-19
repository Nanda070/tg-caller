"""`uv run tgcall-serve`: persistent service (one owner of the session file)."""
from __future__ import annotations

import argparse
import asyncio
import os
import signal
import subprocess
import sys

from .config import (EXIT_CONFIG, EXIT_ERROR, EXIT_NOT_LOGGED_IN, EXIT_OK, ROOT, RUN_DIR, SESSION_NAME, ConfigError,
                     load_config, setup_logging)

TASK_NAME = "tgcall-serve"


def _pythonw() -> str:
    exe = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    return str(exe if exe.exists() else sys.executable.replace("python.exe", "pythonw.exe"))


def ensure_std_handles() -> bool:
    """pythonw has no console: sys.stdout/stderr are None and the process std handles are invalid. ntgcalls starts
    ffmpeg as a child that inherits them, and with invalid ones it produced no outgoing audio. Point fd 0/1/2 at
    NUL / run/serve.out (os.dup2 + SetStdHandle) and give the process a hidden console, as cmd.exe would, before
    py-tgcalls starts.
    Returns True if something was redirected."""
    changed = False
    try:
        if (sys.stdout is None or sys.stderr is None) and sys.platform == "win32":
            import ctypes

            k32 = ctypes.windll.kernel32
            k32.GetConsoleWindow.restype = ctypes.c_void_p
            if not k32.GetConsoleWindow() and k32.AllocConsole():  # like cmd.exe gives: children inherit a console
                hwnd = k32.GetConsoleWindow()
                if hwnd:
                    ctypes.windll.user32.ShowWindow(ctypes.c_void_p(hwnd), 0)  # SW_HIDE
        if sys.stdin is None:
            os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
            sys.stdin = open(0, "r", closefd=False)
            changed = True
        if sys.stdout is None or sys.stderr is None:
            RUN_DIR.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(RUN_DIR / "serve.out"), os.O_WRONLY | os.O_CREAT | os.O_APPEND)
            os.dup2(fd, 1)
            os.dup2(fd, 2)
            if fd > 2:
                os.close(fd)
            if sys.stdout is None:
                sys.stdout = open(1, "w", encoding="utf-8", errors="replace", buffering=1, closefd=False)
            if sys.stderr is None:
                sys.stderr = open(2, "w", encoding="utf-8", errors="replace", buffering=1, closefd=False)
            changed = True
        if changed and sys.platform == "win32":  # the CRT does not always update the Win32 handles children inherit
            import ctypes
            import msvcrt

            k32 = ctypes.windll.kernel32
            k32.SetStdHandle.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
            for fd, which in ((0, -10), (1, -11), (2, -12)):
                k32.SetStdHandle(ctypes.c_uint32(which & 0xFFFFFFFF), msvcrt.get_osfhandle(fd))
    except OSError:
        pass
    return changed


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
        print("not running")
        return EXIT_OK
    await ctl.request("POST", "/shutdown", {}, timeout=5)
    for _ in range(100):
        await asyncio.sleep(0.2)
        if read_serve_info() is None or not await Control.discover():
            print("stopped")
            return EXIT_OK
    print("did not stop in 20 s")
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
        log.error("Not logged in. Run: uv run tgcall-login")
        return EXIT_NOT_LOGGED_IN
    if await Control.discover():
        log.error("Service already running")
        return EXIT_ERROR
    install_loop_handler()
    svc = Service(cfg, PyTgBackend(cfg), brain_factory=_ainanda_brain(cfg, log))
    try:
        await svc.start()
    except Exception as e:  # noqa: BLE001
        log.error("Could not connect (session in use?): %s", type(e).__name__)
        return EXIT_NOT_LOGGED_IN
    runner, port, _ = await start_api(svc)
    log.info("API on 127.0.0.1:%d (port and token in run/serve.json)", port)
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
    p = argparse.ArgumentParser(prog="tgcall-serve", description="Persistent call service")
    p.add_argument("--install-autostart", action="store_true", help="start at Windows login (Task Scheduler)")
    p.add_argument("--uninstall-autostart", action="store_true")
    p.add_argument("--resident", action="store_true", help="keep models in memory (fast first reply)")
    p.add_argument("--lazy", action="store_true", help="load models at call start and unload them after")
    p.add_argument("--stop", action="store_true", help="stop the running service")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    if not (a.stop or a.install_autostart or a.uninstall_autostart):
        ensure_std_handles()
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
