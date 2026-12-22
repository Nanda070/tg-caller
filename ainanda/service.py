"""`ainanda-serve`: the always-on AI Nanda process (C-Nanda in Discord, Telegram text via tgcall-serve, coordinator hub)."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shlex
import signal
import subprocess
import sys
import time

from .chat import Budget, ChatBrain
from tgcaller import lang

from .config import ROOT, RUN_DIR, Settings, load_settings, setup_logging
from .engine import Engine, Platform
from .hub import Hub, Relay
from .knowledge import Knowledge
from .skills import Skills
from .web import VoiceSearch

log = logging.getLogger("ainanda")
TASK_NAME = "ainanda-serve"
AUTOSTART_COOLDOWN_S = 600


class Service:
    def __init__(self, s: Settings, platforms: dict[str, Platform], brain: ChatBrain | None = None,
                 hub: Hub | None = None, knowledge: Knowledge | None = None):
        self.s = s
        self.k = knowledge or Knowledge(s)
        self.hub = hub or Hub(s, state_file=RUN_DIR / "ainanda-relays.json")
        self.platforms = platforms
        self.skills = Skills(s, self.hub, platforms)
        self.brain = brain or ChatBrain(s, self.k, budget=Budget(s.daily_call_cap), skills=self.skills)
        self.voice_search = VoiceSearch(s, self.brain)
        self.engine = Engine(s, self.brain, self.hub, platforms)
        for p in platforms.values():
            p.engine = self.engine
        self.hub.on_no_coordinator = self._no_coordinator
        self.started = time.time()
        self._launched: dict[str, float] = {}

    def platform(self, name: str) -> Platform:
        p = self.platforms.get(name)
        if p is None:
            raise RuntimeError(f"{name} is not connected")
        return p

    def status(self) -> dict:
        tg = self.platforms.get("telegram")
        return {"ok": True, "uptime_s": round(time.time() - self.started), "model": self.s.chat_model, "voice_model": self.s.voice_model,
                "usage_today": self.brain.budget.data, "daily_call_cap": self.s.daily_call_cap,
                "web": {"on": self.s.web_enabled and not self.brain.web_refused(), "who": self.s.web_who,
                        "searches_today": self.brain.budget.searches(), "per_day": self.s.web_daily},
                "discord": "discord" in self.platforms, "telegram_connected": bool(getattr(tg, "connected", False)),
                "sessions": self.hub.sessions(), "open_relays": len(self.hub.open_relays())}

    async def tick(self) -> None:
        """Every few seconds: transcript activity, dead sessions (their relays re-routed), follow-ups and the
        periodic look at the dev chat."""
        self.hub.refresh_transcripts()
        for r in self.hub.reap():
            await self.hub.route(r)
        self.hub.flush_queued()
        await self.engine.relays_acked(self.hub.take_acked())
        await self.engine.tick()

    async def ticker(self) -> None:
        while True:
            await asyncio.sleep(5)
            try:
                await self.tick()
            except Exception as e:  # noqa: BLE001
                log.warning("tick failed: %s", type(e).__name__)

    async def _no_coordinator(self, project: str, r: Relay) -> None:
        """No live session of the project. 1) any live coordinator opens a new desktop-app session for it;
        2) no coordinator at all: a CLI session in the project folder (autostart). Once per project per 10 min."""
        if r.kind == "info" or r.source == "note":
            return
        if time.time() - self._launched.get(project, 0) < AUTOSTART_COOLDOWN_S:
            return
        p = self.s.projects.get(project)
        if not p or not p.path:
            return
        prompt = start_prompt(project, p.path, r)
        if self.hub.request_start(project, r, prompt, p.path):
            self._launched[project] = time.time()
            return
        if self.s.autostart and launch_coordinator(self.s, project, prompt):
            self._launched[project] = time.time()


def start_prompt(project: str, path: str, r: Relay) -> str:
    """First prompt of a new coordinator session: become a coordinator, then the queued relay arrives by itself."""
    return lang.t("service.start_prompt", project=project, path=path, root=ROOT, id=r.id, author=r.author_name,
                  summary=r.summary.replace(chr(10), "; "))


def launch_coordinator(s: Settings, project: str, task: str) -> bool:
    """Start a Claude Code coordinator session for project in a minimized console (autostart, default off)."""
    p = s.projects.get(project)
    if not p or not p.path or not s.autostart_cmd:
        return False
    if s.autostart_cmd.startswith("claude://"):
        # Claude Desktop deep link: a new Code session in the project folder with the prompt in the composer
        # (the app asks to confirm the folder; the prompt is sent from the app).
        from urllib.parse import quote
        url = s.autostart_cmd.format(project=quote(project, safe=""), task=quote(task, safe=""),
                                     folder=quote(p.path, safe=""))
        log.info("opening a Claude Desktop session for %s", project)
        if os.name == "nt":
            os.startfile(url)  # noqa: S606
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", url], start_new_session=True)
        return True
    cmd = s.autostart_cmd.format(project=project, task=task.replace('"', "'"))
    log.info("starting coordinator for %s", project)
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 7  # SW_SHOWMINNOACTIVE
        subprocess.Popen(f'cmd /c {cmd}', cwd=p.path, startupinfo=si, creationflags=subprocess.CREATE_NEW_CONSOLE)
    else:
        subprocess.Popen(shlex.split(cmd), cwd=p.path, start_new_session=True)
    return True


async def run(verbose: bool = False, no_discord: bool = False, no_telegram: bool = False) -> int:
    from .api import remove_serve_file, start_api
    from .discord_side import DiscordSide
    from .telegram_side import STATE_FILE as TELEGRAM_STATE_FILE, TelegramSide

    setup_logging(verbose)
    s = load_settings()
    if await already_running():
        log.error("ainanda-serve already running")
        return 1
    platforms: dict = {}
    tasks: list[asyncio.Task] = []
    disc = None if no_discord else DiscordSide(s)
    tg = None if no_telegram else TelegramSide(s, state_file=TELEGRAM_STATE_FILE)
    if disc:
        platforms["discord"] = disc
    if tg:
        platforms["telegram"] = tg
    svc = Service(s, platforms)
    runner, port, _ = await start_api(svc)
    log.info("ainanda API on 127.0.0.1:%d (port and token in run/ainanda.json)", port)
    tasks.append(asyncio.create_task(svc.ticker()))
    if tg:
        tasks.append(asyncio.create_task(tg.run()))
    if disc:
        tasks.append(asyncio.create_task(disc.start()))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    try:
        waiter = asyncio.create_task(stop.wait())
        done, _ = await asyncio.wait([waiter, *tasks], return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            if t is not waiter and t.exception():
                log.error("stopping: %s: %s", type(t.exception()).__name__, t.exception())
    finally:
        remove_serve_file()
        for t in tasks:
            t.cancel()
        if disc:
            await disc.close()
        await runner.cleanup()
    return 0


async def already_running() -> bool:
    import json

    import aiohttp

    from .config import SERVE_FILE

    try:
        info = json.loads(SERVE_FILE.read_text(encoding="utf-8"))
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as sess:
            async with sess.get(f"http://127.0.0.1:{info['port']}/status",
                                headers={"Authorization": f"Bearer {info['token']}"}) as r:
                return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _pythonw() -> str:
    exe = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    return str(exe if exe.exists() else sys.executable.replace("python.exe", "pythonw.exe"))


def install_autostart() -> int:
    """Task Scheduler: start at logon of this user, hidden (pythonw has no console), restart is the next logon."""
    cmd = f'"{_pythonw()}" -m ainanda.service'
    r = subprocess.run(["schtasks", "/Create", "/F", "/TN", TASK_NAME, "/SC", "ONLOGON", "/RL", "LIMITED", "/TR", cmd],
                       capture_output=True, text=True)
    print(r.stdout or r.stderr)
    return r.returncode


def uninstall_autostart() -> int:
    r = subprocess.run(["schtasks", "/Delete", "/F", "/TN", TASK_NAME], capture_output=True, text=True)
    print(r.stdout or r.stderr)
    return r.returncode


def main() -> None:
    p = argparse.ArgumentParser(prog="ainanda-serve", description="AI Nanda: Discord bot + Telegram text + coordinator hub")
    p.add_argument("--install-autostart", action="store_true")
    p.add_argument("--uninstall-autostart", action="store_true")
    p.add_argument("--no-discord", action="store_true", help="no Discord (only the coordinator API and Telegram)")
    p.add_argument("--no-telegram", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    if a.install_autostart:
        sys.exit(install_autostart())
    if a.uninstall_autostart:
        sys.exit(uninstall_autostart())
    os.chdir(ROOT)
    try:
        code = asyncio.run(run(a.verbose, a.no_discord, a.no_telegram))
    except KeyboardInterrupt:
        code = 0
    sys.exit(code)


if __name__ == "__main__":
    main()
