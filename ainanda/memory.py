"""What AI Nanda remembers about people, rules and decisions: a keyword search over Markdown files.

Sources are the `memory_paths` from ainanda.toml (files, folders of *.md, or globs), e.g. the owner's Claude Code
memory folder and the projects' decision ledgers. Read at runtime and re-read when a file changes. Lines that look
like secrets (tokens, keys, passwords, .env assignments) are dropped before anything reaches the model.
"""
from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass
from pathlib import Path

MAX_FILE_BYTES = 400_000
MAX_FILES = 400
CHUNK_CHARS = 900

SECRET_RE = re.compile(
    r"(sk-ant-[\w-]+|ghp_\w+|github_pat_\w+|xox[abp]-[\w-]+|AKIA[0-9A-Z]{16}|"
    r"[MN][\w-]{23,25}\.[\w-]{6}\.[\w-]{27,}|"                      # Discord bot token shape
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\b[A-Z][A-Z0-9_]*(TOKEN|SECRET|KEY|PASSWORD|PASSWD|API_HASH)\s*=|"
    r"\b(password|passwd|api[_ ]?key|secret|token)\s*[:=]\s*\S{6,})",
    re.I)
WORD_RE = re.compile(r"[\w.#-]{2,}", re.U)


def clean(text: str) -> str:
    """Drop every line that looks like it carries a secret."""
    return "\n".join(line for line in text.splitlines() if not SECRET_RE.search(line))


@dataclass
class Chunk:
    source: str
    text: str
    words: frozenset


def _expand(paths: list[str]) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        p = os.path.expanduser(p)
        hits = glob.glob(p, recursive=True) if any(ch in p for ch in "*?[") else [p]
        for h in hits:
            hp = Path(h)
            if hp.is_dir():
                out += sorted(x for x in hp.rglob("*.md") if x.is_file())
            elif hp.is_file():
                out.append(hp)
    seen, uniq = set(), []
    for f in out:
        if f.name.lower() in (".env",) or f.suffix.lower() in (".env", ".key", ".pem"):
            continue
        k = str(f.resolve()).lower()
        if k not in seen:
            seen.add(k)
            uniq.append(f)
    return uniq[:MAX_FILES]


def _words(text: str) -> frozenset:
    return frozenset(w.lower().strip(".-") for w in WORD_RE.findall(text))


def _chunks(source: str, text: str) -> list[Chunk]:
    """Split by headings and blank lines, then pack paragraphs up to CHUNK_CHARS; a heading starts a chunk."""
    text = re.sub(r"\A---\n.*?\n---\n", lambda m: m.group(0) if "description:" in m.group(0) else "", text, flags=re.S)
    paras = [p.strip() for p in re.split(r"\n\s*\n|(?=^#{1,4} )", text, flags=re.M) if p and p.strip()]
    out, cur = [], ""
    for p in paras:
        if cur and (len(cur) + len(p) > CHUNK_CHARS or p.startswith("#")):
            out.append(cur)
            cur = ""
        cur = (cur + "\n\n" + p).strip() if cur else p[:CHUNK_CHARS * 2]
    if cur:
        out.append(cur)
    return [Chunk(source, c, _words(c + " " + source)) for c in out]


class Memory:
    def __init__(self, paths: list[str]):
        self.paths = list(paths or [])
        self._files: dict[str, tuple[float, list[Chunk]]] = {}

    def _load(self) -> list[Chunk]:
        chunks: list[Chunk] = []
        alive = set()
        for f in _expand(self.paths):
            key = str(f)
            alive.add(key)
            try:
                m = f.stat().st_mtime
                if key not in self._files or self._files[key][0] != m:
                    raw = f.read_bytes()[:MAX_FILE_BYTES].decode("utf-8", "replace")
                    name = f.stem if f.stem.lower() not in ("ledger", "readme", "memory") else f"{f.parent.parent.name}/{f.stem}"
                    self._files[key] = (m, _chunks(name, clean(raw)))
            except OSError:
                continue
            chunks += self._files[key][1]
        for k in [k for k in self._files if k not in alive]:
            del self._files[k]
        return chunks

    def lookup(self, query: str, limit: int = 6, max_chars: int = 3500) -> str:
        """Best-matching passages for the query, with their source; '' when nothing matches."""
        q = {w for w in _words(query) if len(w) > 2 or w.isdigit()}
        if not q:
            return ""
        scored = []
        for c in self._load():
            hit = 0.0
            for w in q:
                if w in c.words:
                    hit += 1.0
                elif len(w) >= 5 and any(x.startswith(w[:5]) for x in c.words):  # Russian endings, plurals
                    hit += 0.5
            if hit:
                scored.append((hit / (1 + len(c.text) / 3000), c))
        scored.sort(key=lambda x: -x[0])
        out, total = [], 0
        for _, c in scored[:limit]:
            block = f"[{c.source}]\n{c.text}"
            if total + len(block) > max_chars:
                block = block[: max(0, max_chars - total)]
            if not block:
                break
            out.append(block)
            total += len(block)
        return "\n\n".join(out)
