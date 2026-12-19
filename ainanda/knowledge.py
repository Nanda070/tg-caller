"""What AI Nanda knows without asking a session: persona file, people, project summaries, task owners, open PRs.

`static_text()` changes only when the source files change, so it sits under a prompt-cache breakpoint.
`dynamic_text()` (open PRs / issues from `gh`, refreshed every 10 min) goes after the breakpoint.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path

from .config import Settings

log = logging.getLogger("ainanda")

GH_TTL_S = 600
_ROW = re.compile(r"^\|\s*\*\*(P\.\d+)\*\*\s*\|(.*)\|\s*$")


def _read(path: str | Path, limit: int | None = None) -> str:
    try:
        t = Path(path).read_text(encoding="utf-8-sig")
    except OSError:
        return ""
    return t if limit is None else t[:limit]


def _strip_md(t: str) -> str:
    t = re.sub(r"<!--.*?-->", "", t, flags=re.S)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)       # images
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)    # links -> text
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def phase2_tasks(readme: str) -> str:
    """Compact 'P.N Plugin - owner - release - status' lines from the phase-2 task table."""
    out = []
    for line in readme.splitlines():
        m = _ROW.match(line.strip())
        if not m:
            continue
        cols = [c.strip() for c in m.group(2).split("|")]
        # | Task | Plugin | What is left | Where | Owner | Release | From | Status |
        if len(cols) >= 7:
            plugin, owner, release, status = cols[0], cols[3], cols[4], cols[6]
            out.append(f"{m.group(1)} {plugin} - {owner} - {release} - {status}")
    return "\n".join(out)


class Knowledge:
    def __init__(self, s: Settings, run_gh: bool = True):
        self.s = s
        self.run_gh = run_gh
        self._static = ""
        self._static_key: tuple = ()
        self._dynamic = ""
        self._gh_at = 0.0
        self._gh_lock = asyncio.Lock()

    def _sources(self) -> list[Path]:
        srcs = [Path(self.s.agent_md)]
        for p in self.s.projects.values():
            if p.path:
                srcs += [Path(p.path) / "README.md", Path(p.path) / "docs" / "phase-2-plugins" / "README.md"]
        return srcs

    def static_text(self) -> str:
        key = tuple(_mtime(p) for p in self._sources())
        if key != self._static_key or not self._static:
            self._static_key = key
            self._static = self._build_static()
        return self._static

    def _build_static(self) -> str:
        parts = []
        agent = _read(self.s.agent_md)
        if agent:
            parts.append("## Файл персоны AI Nanda (AGENT.md: люди, каналы, голос)\n" + agent.strip())
        for p in self.s.projects.values():
            block = [f"## Проект {p.name}" + (f" (repo {p.repo})" if p.repo else ""), p.about]
            readme = _strip_md(_read(Path(p.path) / "README.md", 4000)) if p.path else ""
            if readme:
                block.append("README (начало):\n" + readme)
            tasks = phase2_tasks(_read(Path(p.path) / "docs" / "phase-2-plugins" / "README.md")) if p.path else ""
            if tasks:
                block.append("Задачи фазы 2 (задача, плагин, владелец, релиз, статус):\n" + tasks)
            parts.append("\n".join(x for x in block if x))
        return "\n\n".join(parts)

    async def dynamic_text(self) -> str:
        if not self.run_gh:
            return self._dynamic
        async with self._gh_lock:
            if time.time() - self._gh_at > GH_TTL_S:
                self._gh_at = time.time()
                try:
                    self._dynamic = await self._gh_snapshot()
                except Exception as e:  # noqa: BLE001
                    log.warning("gh snapshot failed: %s", type(e).__name__)
        return self._dynamic

    async def _gh_snapshot(self) -> str:
        lines = [time.strftime("## Открытые PR и issues (снимок %H:%M)")]
        for p in self.s.projects.values():
            if not p.repo:
                continue
            for kind in ("pr", "issue"):
                data = await _gh(["gh", kind, "list", "-R", p.repo, "--state", "open", "--limit", "15",
                                  "--json", "number,title,author"])
                if data is None:
                    continue
                items = "; ".join(f"#{d['number']} {d['title'][:70]} ({(d.get('author') or {}).get('login', '?')})"
                                  for d in data)
                lines.append(f"{p.repo} {kind}s open ({len(data)}{'+' if len(data) >= 15 else ''}): {items or 'нет'}")
        return "\n".join(lines)


def _mtime(p: Path) -> float:
    try:
        return os.path.getmtime(p)
    except OSError:
        return 0.0


async def _gh(args: list[str]):
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                                                creationflags=_NO_WINDOW)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    except asyncio.TimeoutError:
        proc.kill()
        return None
    if proc.returncode != 0:
        return None
    return json.loads(out.decode("utf-8", "replace") or "[]")


_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
