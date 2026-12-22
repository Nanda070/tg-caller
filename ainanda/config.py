"""Settings for the AI Nanda service. Non-secret values: ainanda.toml. Secrets: read from the .env files it names.

Nothing here logs a secret. `secret()` reads one key from one .env file on demand.
"""
from __future__ import annotations

import logging
import os
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

from tgcaller.config import rotate_log

from . import lang_defaults  # noqa: F401  (registers the English language defaults)

ROOT = Path(__file__).resolve().parent.parent
RUN_DIR = ROOT / "run"
SERVE_FILE = RUN_DIR / "ainanda.json"
STATE_DIR = Path(os.getenv("AINANDA_STATE_DIR") or Path.home() / ".claude" / "channels" / "ainanda")
CHANNEL_SERVE_FILE = STATE_DIR / "serve.json"  # where the Claude Code plugin (ainanda-channel) looks
TGCALL_SERVE_FILE = Path(os.getenv("TGCALL_STATE_DIR") or Path.home() / ".claude" / "channels" / "tgcall") / "serve.json"
LOG_FILE = ROOT / "ainanda.log"
CONFIG_FILE = Path(os.getenv("AINANDA_CONFIG") or ROOT / "ainanda.toml")


@dataclass
class Project:
    name: str
    path: str = ""
    repo: str = ""
    about: str = ""
    aliases: list = field(default_factory=list)   # words in a task that point to this project


@dataclass
class Settings:
    chat_model: str = "claude-sonnet-5-5"   # Discord / Telegram text brain
    voice_model: str = "claude-haiku-5-5"   # phone calls (speed first); served to tgcall-serve via /voice/static
    chat_effort: str = "low"                # output_config.effort for the chat brain (low = fastest)
    max_tokens: int = 2048                  # per model call; Sonnet's thinking counts toward it
    max_tool_steps: int = 3                 # read-tool rounds (sessions, history, memory) per turn before it must answer
    memory_paths: list = field(default_factory=list)   # files, dirs or globs of *.md the bot may search (memory_lookup)
    sweep_interval_s: float = 900           # read sweep_channels on its own this often (0 = off)
    sweep_channels: list = field(default_factory=list)  # default: [gate_channel]
    nudge_after_s: float = 600              # owner's relay silent this long -> one honest status line
    max_nudges: int = 3
    history_messages: int = 30
    debounce_s: float = 2.0
    daily_call_cap: int = 600
    typing: bool = True
    see_images: bool = True                 # pictures in Discord messages go to the chat model (base64), view_image tool
    owner_id: str = ""
    bot_id: str = ""
    gate_channel: str = ""
    default_project: str = ""
    anthropic_env: str = ""
    discord_env: str = ""
    access_file: str = ""
    agent_md: str = ""
    projects: dict[str, Project] = field(default_factory=dict)
    channel_projects: dict[str, str] = field(default_factory=dict)
    public_channels: list[str] = field(default_factory=list)
    bot_reply_limit: int = 4
    dead_after_s: float = 45
    idle_skip_s: float = 86400
    working_window_s: float = 120
    autostart: bool = True
    autostart_cmd: str = 'claude --permission-mode auto -n {project}-coordinator "{task}"'
    web_enabled: bool = True                # [ainanda.web]: search the web for general questions
    web_who: str = "everyone"               # everyone | owner (who may cause a search; sweeps never do)
    web_per_answer: int = 3                 # searches in one text answer (a call: at most 2)
    web_daily: int = 100                    # searches per day, text + calls ($10 per 1000)
    web_fetch: bool = False                 # also open a page whose link is in the chat or in the results
    web_city: str = ""                      # where "here" is for local results (all optional)
    web_country: str = ""                   # two-letter code
    web_timezone: str = ""
    tg_enabled: bool = True
    tg_route_voice_tasks: bool = True
    tg_project: str = ""

    @property
    def model(self) -> str:  # old name, still read by status() and older callers
        return self.chat_model

    def guess_project(self, text: str, default: str = "") -> str:
        """Project named in a task text (name or alias, case-insensitive); default if none or ambiguous."""
        t = (text or "").lower()
        hits = [p.name for p in self.projects.values() if any(a and a in t for a in [p.name.lower(), *p.aliases])]
        return hits[0] if len(hits) == 1 else (default or self.default_project)

    def project_for_cwd(self, cwd: str) -> str:
        """Longest configured project path that contains cwd; else the folder name."""
        c = _norm(cwd)
        best, blen = "", -1
        for p in self.projects.values():
            pp = _norm(p.path)
            if pp and (c == pp or c.startswith(pp + "/")) and len(pp) > blen:
                best, blen = p.name, len(pp)
        if best:
            return best
        tail = c.rstrip("/").rsplit("/", 1)[-1]
        # worktrees like my-app-foo or tg-caller-ainanda belong to their base project
        for p in sorted(self.projects.values(), key=lambda p: -len(p.name)):
            if tail.lower().startswith(p.name.lower()):
                return p.name
        return tail or "unknown"


def _norm(p: str) -> str:
    return p.replace("\\", "/").rstrip("/").lower()


def load_settings(path: Path | None = None) -> Settings:
    f = path or CONFIG_FILE
    if not f.exists():
        logging.getLogger("ainanda").warning(
            "%s not found: copy ainanda.example.toml to ainanda.toml and fill in your ids (owner_id, bot_id, gate_channel...)", f)
    raw = tomllib.loads(f.read_text(encoding="utf-8-sig")) if f.exists() else {}
    a = raw.get("ainanda", {})
    if a.get("lang_pack"):  # language pack (persona/prompt texts), see tgcaller/lang.py; default: env/config.toml/English
        from tgcaller import lang
        lang.configure(str(a["lang_pack"]))
    s = Settings()
    if "model" in a and "chat_model" not in a:
        s.chat_model = str(a["model"])  # old key
    for k in ("chat_model", "voice_model", "chat_effort", "max_tool_steps", "sweep_interval_s", "nudge_after_s",
              "max_nudges", "max_tokens", "history_messages", "debounce_s", "daily_call_cap", "typing", "see_images", "owner_id", "bot_id",
              "gate_channel", "default_project", "anthropic_env", "discord_env", "access_file", "agent_md"):
        if k in a:
            setattr(s, k, type(getattr(s, k))(a[k]))
    s.memory_paths = [str(x) for x in a.get("memory_paths", [])]
    s.sweep_channels = [str(x) for x in a.get("sweep_channels", [])]
    s.projects = {n: Project(n, **{k: str(v) for k, v in d.items() if k in ("path", "repo", "about")},
                             aliases=[str(x).lower() for x in d.get("aliases", [])])
                  for n, d in a.get("projects", {}).items()}
    s.channel_projects = {str(k): str(v) for k, v in a.get("channel_projects", {}).items()}
    d = a.get("discord", {})
    s.public_channels = [str(x) for x in d.get("public_channels", [])]
    s.bot_reply_limit = int(d.get("bot_reply_limit", s.bot_reply_limit))
    w = a.get("web", {})
    s.web_enabled = bool(w.get("enabled", s.web_enabled))
    s.web_who = "owner" if str(w.get("who", s.web_who)).lower() == "owner" else "everyone"
    s.web_per_answer = int(w.get("per_answer", s.web_per_answer))
    s.web_daily = int(w.get("per_day", s.web_daily))
    s.web_fetch = bool(w.get("fetch", s.web_fetch))
    s.web_city, s.web_country, s.web_timezone = (str(w.get(k, "")) for k in ("city", "country", "timezone"))
    c = a.get("coordinators", {})
    s.dead_after_s = float(c.get("dead_after_s", s.dead_after_s))
    s.idle_skip_s = float(c.get("idle_skip_s", s.idle_skip_s))
    s.working_window_s = float(c.get("working_window_s", s.working_window_s))
    s.autostart = bool(c.get("autostart", True))
    s.autostart_cmd = str(c.get("autostart_cmd", s.autostart_cmd))
    t = a.get("telegram", {})
    s.tg_enabled = bool(t.get("enabled", True))
    s.tg_route_voice_tasks = bool(t.get("route_voice_tasks", True))
    s.tg_project = str(t.get("project", s.default_project))
    return s


def secret(env_file: str, key: str) -> str:
    """One value from one .env file (or the process env). Never logged."""
    v = os.getenv(key, "").strip()
    if v:
        return v
    if env_file and Path(env_file).exists():
        return (dotenv_values(env_file).get(key) or "").strip()
    return ""


def setup_logging(verbose: bool = False) -> logging.Logger:
    log = logging.getLogger("ainanda")
    if not log.handlers:
        log.setLevel(logging.DEBUG)
        rotate_log(LOG_FILE)
        fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        fh.setLevel(logging.INFO)
        log.addHandler(fh)
        if sys.stderr is not None:
            sh = logging.StreamHandler()
            sh.setFormatter(logging.Formatter("%(message)s"))
            sh.setLevel(logging.DEBUG if verbose else logging.INFO)
            log.addHandler(sh)
        logging.getLogger("discord").setLevel(logging.WARNING)
    return log


def preview(text: str, n: int = 60) -> str:
    t = " ".join((text or "").split())
    return t[:n] + ("..." if len(t) > n else "")
