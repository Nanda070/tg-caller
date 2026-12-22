"""`sans`: Sans (a community-facing bot), a tool for coordinator sessions only. Not part of AI Nanda:
AI Nanda (ainanda-serve, C-Nanda) never posts as Sans and this module imports nothing from it.
REST only, never a gateway connection, never DMs (they belong to the modmail program on the same token).
Settings: sans.toml (repo root). Token: DISCORD_BOT_TOKEN from the .env file it names.

  sans watch <channel_or_thread_id>... [--every 40] [--quiet-stop 15m] [--backlog N]
      one JSON line per new message (for Claude Code's Monitor tool); exits after the dialog is quiet
  sans post <channel_id> "<text>" [--reply-to ID] [--file PATH ...]   (text "-" = stdin)
  sans edit <channel_id> <message_id> "<text>"
  sans react <channel_id> <message_id> <emoji>
  sans fetch <channel_id> [--limit N]
  sans threads [--parent ID ...]        active forum threads (#feature-request, #unofficial-plugins by default)
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Callable

import os
import tomllib

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
CONFIG = Path(os.getenv("SANS_CONFIG") or ROOT / "sans.toml")
DEFAULTS = {"forums": [], "guild_id": "", "env": "", "bot_id": "", "every_s": 40, "quiet_stop_s": 900}


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG.exists():
        cfg.update(tomllib.loads(CONFIG.read_text(encoding="utf-8-sig")).get("sans", {}))
    return cfg


def token(env_file: str) -> str:
    v = os.getenv("SANS_TOKEN", "").strip()
    if v:
        return v
    if env_file and Path(env_file).exists():
        return (dotenv_values(env_file).get("DISCORD_BOT_TOKEN") or "").strip()
    return ""

API = "https://discord.com/api/v10"
FORUMS: list = []  # forum channel ids to scan by default; set `forums = [...]` in sans.toml
DM_TYPES = {1, 3}


class SansError(Exception):
    pass


def parse_duration(v: str) -> float:
    v = str(v).strip().lower()
    mult = {"s": 1, "m": 60, "h": 3600}
    if v and v[-1] in mult:
        return float(v[:-1]) * mult[v[-1]]
    return float(v)


class Rest:
    def __init__(self, token: str, opener: Callable | None = None, sleep: Callable[[float], None] = time.sleep):
        self.token = token
        self.opener = opener or urllib.request.urlopen
        self.sleep = sleep

    def __call__(self, method: str, path: str, body=None, files: list[str] | None = None):
        headers = {"Authorization": f"Bot {self.token}", "User-Agent": "DiscordBot (local-sans, 1.0)"}
        data = None
        if files:
            boundary = uuid.uuid4().hex
            parts = [f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\n"
                     f"Content-Type: application/json\r\n\r\n{json.dumps(body or {})}\r\n".encode()]
            for i, f in enumerate(files[:10]):
                p = Path(f)
                ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
                parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[{i}]\"; filename=\"{p.name}\"\r\n"
                             f"Content-Type: {ctype}\r\n\r\n".encode() + p.read_bytes() + b"\r\n")
            parts.append(f"--{boundary}--\r\n".encode())
            data = b"".join(parts)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        for _ in range(5):
            req = urllib.request.Request(API + path, data=data, method=method, headers=headers)
            try:
                with self.opener(req, timeout=30) as r:
                    raw = r.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    try:
                        wait = float(json.loads(e.read() or b"{}").get("retry_after", 1))
                    except ValueError:
                        wait = 1.0
                    self.sleep(min(wait, 30) + 0.1)
                    continue
                raise SansError(f"HTTP {e.code} on {method} {path.split('?')[0]}")
            except OSError as e:  # URLError, a timeout, a reset: `watch` reports it and goes on
                raise SansError(f"network: {type(e).__name__} on {method} {path.split('?')[0]}")
        raise SansError("rate limited too long")


class Sans:
    def __init__(self, rest: Callable, guild_id: str, bot_id: str = "", out=None, clock=time.time, sleep=time.sleep):
        self.rest = rest
        self.guild_id = guild_id
        self.bot_id = bot_id
        self.out = out or sys.stdout
        self.clock = clock
        self.sleep = sleep
        self._checked: dict[str, dict] = {}

    def check_channel(self, cid: str) -> dict:
        """Refuse DMs (modmail's) and channels outside the configured guild."""
        if cid not in self._checked:
            ch = self.rest("GET", f"/channels/{cid}") or {}
            if ch.get("type") in DM_TYPES:
                raise SansError("DM channel: Sans' DMs belong to modmail, not touched")
            if self.guild_id and str(ch.get("guild_id", "")) != self.guild_id:
                raise SansError("channel is not in the configured guild")
            self._checked[cid] = ch
        return self._checked[cid]

    @staticmethod
    def line(cid: str, m: dict) -> dict:
        a = m.get("author") or {}
        ref = (m.get("message_reference") or {}).get("message_id")
        return {"channel": cid, "id": m.get("id"), "ts": m.get("timestamp"),
                "author_id": a.get("id"), "author": a.get("global_name") or a.get("username"),
                "bot": bool(a.get("bot")), "reply_to": ref, "text": m.get("content", ""),
                "attachments": [x.get("url") for x in m.get("attachments", [])]}

    def emit(self, d: dict) -> None:
        self.out.write(json.dumps(d, ensure_ascii=False) + "\n")
        self.out.flush()

    def watch(self, cids: list[str], every: float = 40, quiet_stop: float = 900, backlog: int = 0,
              include_self: bool = False, max_s: float = 6 * 3600) -> int:
        last: dict[str, str] = {}
        for cid in cids:
            self.check_channel(cid)
            msgs = self.rest("GET", f"/channels/{cid}/messages?limit={max(1, min(backlog, 50) or 1)}") or []
            last[cid] = msgs[0]["id"] if msgs else "0"
            if backlog:
                for m in reversed(msgs):
                    self.emit(self.line(cid, m))
        t0 = quiet_from = self.clock()
        self.emit({"event": "watching", "channels": cids, "every_s": every, "quiet_stop_s": quiet_stop})
        while True:
            self.sleep(every)
            for cid in cids:
                try:
                    msgs = self.rest("GET", f"/channels/{cid}/messages?after={last[cid]}&limit=100") or []
                except SansError as e:
                    self.emit({"event": "error", "channel": cid, "error": str(e)})
                    continue
                for m in sorted(msgs, key=lambda m: int(m["id"])):
                    last[cid] = m["id"]
                    mine = (m.get("author") or {}).get("id") == self.bot_id
                    if not mine:
                        quiet_from = self.clock()
                    if include_self or not mine:
                        self.emit(self.line(cid, m))
            now = self.clock()
            if now - quiet_from >= quiet_stop:
                self.emit({"event": "quiet_stop", "quiet_s": round(now - quiet_from)})
                return 0
            if now - t0 >= max_s:
                self.emit({"event": "max_time"})
                return 0

    def post(self, cid: str, text: str, reply_to: str | None = None, files: list[str] | None = None) -> list[str]:
        self.check_channel(cid)
        ids = []
        chunks = [text[i:i + 2000] for i in range(0, len(text), 2000)] or [""]
        for i, part in enumerate(chunks):
            body = {"content": part, "allowed_mentions": {"parse": ["users"]}}
            if i == 0 and reply_to:
                body["message_reference"] = {"message_id": reply_to, "fail_if_not_exists": False}
            m = self.rest("POST", f"/channels/{cid}/messages", body, files=files if i == len(chunks) - 1 else None)
            ids.append(m["id"])
        return ids

    def edit(self, cid: str, mid: str, text: str) -> None:
        self.check_channel(cid)
        self.rest("PATCH", f"/channels/{cid}/messages/{mid}", {"content": text[:2000]})

    def react(self, cid: str, mid: str, emoji: str) -> None:
        self.check_channel(cid)
        self.rest("PUT", f"/channels/{cid}/messages/{mid}/reactions/{urllib.parse.quote(emoji)}/@me")

    def fetch(self, cid: str, limit: int = 20) -> list[dict]:
        self.check_channel(cid)
        msgs = self.rest("GET", f"/channels/{cid}/messages?limit={max(1, min(limit, 100))}") or []
        return [self.line(cid, m) for m in reversed(msgs)]

    def threads(self, parents: list[str] | None = None) -> list[dict]:
        parents = parents or [str(x) for x in load_config().get("forums", [])] or FORUMS
        d = self.rest("GET", f"/guilds/{self.guild_id}/threads/active") or {}
        out = []
        for t in d.get("threads", []):
            if str(t.get("parent_id")) in parents:
                out.append({"id": t["id"], "parent_id": t.get("parent_id"), "name": t.get("name"),
                            "messages": t.get("message_count"), "last_message_id": t.get("last_message_id"),
                            "owner_id": t.get("owner_id"), "tags": t.get("applied_tags", [])})
        return out


def build(cfg: dict) -> Sans:
    tok = token(str(cfg.get("env", "")))
    if not tok:
        raise SansError("Sans token missing (env in sans.toml)")
    return Sans(Rest(tok), str(cfg.get("guild_id", "")), str(cfg.get("bot_id", "")))


def main(argv=None) -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    cfg = load_config()
    p = argparse.ArgumentParser(prog="sans", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("watch")
    w.add_argument("ids", nargs="+")
    w.add_argument("--every", default=str(cfg.get("every_s", 40)))
    w.add_argument("--quiet-stop", default=str(cfg.get("quiet_stop_s", 900)))
    w.add_argument("--backlog", type=int, default=0)
    w.add_argument("--include-self", action="store_true")
    w.add_argument("--max", default="6h")
    po = sub.add_parser("post")
    po.add_argument("channel")
    po.add_argument("text")
    po.add_argument("--reply-to")
    po.add_argument("--file", action="append")
    e = sub.add_parser("edit")
    e.add_argument("channel")
    e.add_argument("message")
    e.add_argument("text")
    r = sub.add_parser("react")
    r.add_argument("channel")
    r.add_argument("message")
    r.add_argument("emoji")
    f = sub.add_parser("fetch")
    f.add_argument("channel")
    f.add_argument("--limit", type=int, default=20)
    t = sub.add_parser("threads")
    t.add_argument("--parent", action="append")
    a = p.parse_args(argv)
    try:
        sans = build(cfg)
        if a.cmd == "watch":
            sys.exit(sans.watch(a.ids, parse_duration(a.every), parse_duration(a.quiet_stop), a.backlog,
                                a.include_self, parse_duration(a.max)))
        elif a.cmd == "post":
            text = sys.stdin.read() if a.text == "-" else a.text
            print(json.dumps({"ok": True, "message_ids": sans.post(a.channel, text, a.reply_to, a.file)}))
        elif a.cmd == "edit":
            sans.edit(a.channel, a.message, sys.stdin.read() if a.text == "-" else a.text)
            print(json.dumps({"ok": True}))
        elif a.cmd == "react":
            sans.react(a.channel, a.message, a.emoji)
            print(json.dumps({"ok": True}))
        elif a.cmd == "fetch":
            for m in sans.fetch(a.channel, a.limit):
                print(json.dumps(m, ensure_ascii=False))
        elif a.cmd == "threads":
            for th in sans.threads(a.parent):
                print(json.dumps(th, ensure_ascii=False))
    except SansError as e:
        print(json.dumps({"ok": False, "error": str(e)}), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
