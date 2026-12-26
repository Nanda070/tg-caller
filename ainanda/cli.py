"""`ainanda`: coordinator commands for any Claude Code session (desktop app included), no channel plugin needed.

  ainanda listen [--project P]     register this session as a coordinator and print one JSON line per event
                                   (relay / followup / peer). Run it under the Monitor tool: each line becomes a
                                   notification. Re-running it (Monitor expired) re-attaches to the same record.
  ainanda reply <relay_id> "<text>" [--style voice] [--progress] [--urgent] [--file PATH]...
  ainanda post <chat_id|telegram|telegram:NAME> "<text>" [--reply-to ID] [--file PATH]...
  ainanda react <chat_id> <message_id> <emoji>
  ainanda edit <chat_id> <message_id> "<text>"
  ainanda fetch <chat_id> [--limit N]
  ainanda sessions | relays | status
  ainanda send <session_id|project> "<text>"
  ainanda handover <relay_id> <session_id|project> [--note "..."]

Text "-" = read from stdin (multi-line answers). Session identity: CLAUDE_CODE_SESSION_ID (set by Claude Code in
tool shells) and the parent claude process; the same values let the SessionStart/UserPromptSubmit/Stop hooks
mark this session busy/idle (docs/ainanda.md).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .config import CHANNEL_SERVE_FILE, SERVE_FILE, load_settings


class CliError(Exception):
    pass


def serve_info() -> dict:
    for f in (CHANNEL_SERVE_FILE, SERVE_FILE):
        try:
            d = json.loads(Path(f).read_text(encoding="utf-8"))
            if d.get("port") and d.get("token"):
                return d
        except Exception:  # noqa: BLE001
            continue
    raise CliError("ainanda-serve is not running (no serve.json). Start it: uv run ainanda-serve")


def call(method: str, path: str, body: dict | None = None, timeout: float = 30):
    info = serve_info()
    req = urllib.request.Request(f"http://127.0.0.1:{info['port']}{path}", method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {info['token']}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read() or b"{}").get("error", "")
        except ValueError:
            msg = ""
        raise CliError(f"HTTP {e.code}: {msg}")
    except urllib.error.URLError:
        raise CliError("ainanda-serve is not reachable (stale serve.json?)")
    except OSError as e:  # TimeoutError while waiting for the answer, or the connection broke
        raise CliError(f"no answer from ainanda-serve ({type(e).__name__}, {timeout:.0f} s limit); "
                       "the request may have gone through: check before you repeat it")


def claude_pid() -> int:
    """The claude process this session runs in: CLAUDE_PID, else a walk up the process table (Windows: one CIM query)."""
    v = os.getenv("CLAUDE_PID", "")
    if v.isdigit():
        return int(v)
    try:
        if os.name == "nt":
            out = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                                  "Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId)|$($_.ParentProcessId)|$($_.Name)\" }"],
                                 capture_output=True, text=True, timeout=15, creationflags=0x08000000).stdout
            rows = [l.split("|") for l in out.splitlines() if l.count("|") >= 2]
            table = {int(a): (int(b), c.strip()) for a, b, c, *_ in rows if a.isdigit() and b.isdigit()}
        else:
            out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,comm="], capture_output=True, text=True, timeout=5).stdout
            table = {}
            for l in out.splitlines():
                p = l.split(None, 2)
                if len(p) == 3:
                    table[int(p[0])] = (int(p[1]), p[2].rsplit("/", 1)[-1])
    except Exception:  # noqa: BLE001
        return 0
    pid = os.getpid()
    for _ in range(25):
        if pid not in table:
            return 0
        ppid, name = table[pid]
        if name.lower() in ("claude", "claude.exe"):
            return pid
        pid = ppid
    return 0


class Identity:
    def __init__(self, project: str = "", session: str = ""):
        s = load_settings()
        self.cwd = os.getcwd()
        self.project_fixed = bool(project)
        self.project = project or s.project_for_cwd(self.cwd)
        self.session_id = session or os.getenv("CLAUDE_CODE_SESSION_ID", "")
        self._cpid: int | None = None

    @property
    def claude_pid(self) -> int:
        if self._cpid is None:
            self._cpid = claude_pid()
        return self._cpid

    @property
    def key(self) -> str:
        if self.session_id:
            return f"{self.project}-{self.session_id[:8]}"
        return f"{self.project}-pid{self.claude_pid or os.getppid()}"


def _event_line(ev: dict) -> dict | None:
    t = ev.get("type")
    if t == "hello":
        return {"event": "listening", "coord_id": ev.get("coord_id"), "project": ev.get("project"),
                "other_sessions": ev.get("other_sessions", [])}
    if t == "relay":
        return {"event": "relay", "relay_id": ev["id"], "kind": ev.get("kind"), "user": ev.get("author_name"),
                "user_id": ev.get("author_id"), "is_owner": bool(ev.get("is_owner")),
                "where": ev.get("channel_name") or ev.get("source"), "project": ev.get("project"),
                "source": ev.get("source"), "chat_id": ev.get("chat_id"), "message_id": ev.get("message_id"),
                "text": ev.get("text"), "summary": ev.get("summary"), "followups": ev.get("followups") or [],
                "answer": f"ainanda reply {ev['id']} \"...\"",
                **({"note": "from a voice call: the answer is spoken into the call if it is still live (short plain "
                            "speech, no markdown/links), else sent as a Telegram text; --urgent also calls back"}
                   if ev.get("source") == "telegram_voice" else {})}
    if t == "start_session":
        return {"event": "start_session", "project": ev.get("project"), "path": ev.get("path"),
                "relay_id": ev.get("relay_id"), "for": ev.get("author_name"), "summary": ev.get("summary"),
                "prompt": ev.get("prompt"),
                "do": "no session of this project is open: start a NEW Claude desktop-app session in `path` with "
                      "`prompt` as its first message (start_session tool), then carry on with your own work"}
    if t == "followup":
        return {"event": "followup", "relay_id": ev.get("relay_id"), "user": ev.get("author_name"),
                "is_owner": bool(ev.get("is_owner")), "text": ev.get("text")}
    if t == "peer":
        return {"event": "peer", "from": ev.get("from"), "from_project": ev.get("from_project"), "text": ev.get("text"),
                "answer": f"ainanda send {ev.get('from')} \"...\""}
    if t == "team":
        return {"event": "team", "from": ev.get("from"), "via": ev.get("via"), "text": ev.get("text"),
                "note": ev.get("note"), "answer": f"ainanda post telegram:{ev.get('from')} \"...\""}
    return None


def emit(d: dict, out=None) -> None:
    out = out or sys.stdout
    out.write(json.dumps(d, ensure_ascii=False) + "\n")
    out.flush()


def listen(ident: Identity, out=None, max_s: float = 0, retry_s: float = 3.0) -> int:
    """Hold the SSE connection (= this session is live), print events, ack relays. Reconnects forever."""
    q = urllib.parse.urlencode({
        "project": ident.project if ident.project_fixed else "", "cwd": ident.cwd, "started": str(time.time()),
        "pid": str(os.getpid()), "claude_pid": str(ident.claude_pid), "session_id": ident.session_id,
        "key": ident.key, "name": "listen"})
    t0 = time.time()
    down = False
    while True:
        try:
            info = serve_info()
            req = urllib.request.Request(f"http://127.0.0.1:{info['port']}/coord/events?{q}",
                                         headers={"Authorization": f"Bearer {info['token']}"})
            with urllib.request.urlopen(req, timeout=60) as r:
                if down:
                    emit({"event": "reconnected"}, out)
                down = False
                data: list[str] = []
                for raw in r:
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if line.startswith("data: "):
                        data.append(line[6:])
                    elif line == "" and data:
                        ev = json.loads("\n".join(data))
                        data = []
                        d = _event_line(ev)
                        if d:
                            emit(d, out)
                        if ev.get("type") == "relay":
                            try:
                                call("POST", "/coord/ack", {"coord_id": ident.key, "relay_ids": [ev["id"]]}, timeout=5)
                            except CliError:
                                pass
                    if max_s and time.time() - t0 > max_s:
                        return 0
        except (CliError, urllib.error.URLError, OSError, TimeoutError) as e:
            if not down:
                emit({"event": "service_down", "error": str(e)[:120], "retrying_every_s": retry_s}, out)
                down = True
        except KeyboardInterrupt:
            return 0
        if max_s and time.time() - t0 > max_s:
            return 0
        time.sleep(retry_s)


def _text(v: str) -> str:
    return sys.stdin.read() if v == "-" else v


def main(argv=None) -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    p = argparse.ArgumentParser(prog="ainanda", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--project", default="", help="project of this session (default: from the current folder)")
    p.add_argument("--session", default="", help="Claude session id (default: CLAUDE_CODE_SESSION_ID)")
    sub = p.add_subparsers(dest="cmd", required=True)
    li = sub.add_parser("listen")
    li.add_argument("--max", type=float, default=0, help="stop after N seconds (0 = never)")
    r = sub.add_parser("reply")
    r.add_argument("relay_id")
    r.add_argument("text")
    r.add_argument("--style", choices=["verbatim", "voice"], default="verbatim")
    r.add_argument("--progress", action="store_true", help="progress note: the relay stays open")
    r.add_argument("--file", action="append")
    r.add_argument("--urgent", action="store_true", help="relay from a call that ended: also call the owner back")
    po = sub.add_parser("post")
    po.add_argument("chat_id")
    po.add_argument("text")
    po.add_argument("--reply-to")
    po.add_argument("--file", action="append")
    re_ = sub.add_parser("react")
    re_.add_argument("chat_id")
    re_.add_argument("message_id")
    re_.add_argument("emoji")
    ed = sub.add_parser("edit")
    ed.add_argument("chat_id")
    ed.add_argument("message_id")
    ed.add_argument("text")
    fe = sub.add_parser("fetch")
    fe.add_argument("chat_id")
    fe.add_argument("--limit", type=int, default=20)
    sub.add_parser("sessions")
    sub.add_parser("relays")
    sub.add_parser("status")
    se = sub.add_parser("send")
    se.add_argument("to")
    se.add_argument("text")
    ho = sub.add_parser("handover")
    ho.add_argument("relay_id")
    ho.add_argument("to")
    ho.add_argument("--note", default="")
    # --project/--session work after the command too (`ainanda listen --project x`);
    # SUPPRESS keeps a value given before the command when it is not repeated after it.
    for sp in sub.choices.values():
        sp.add_argument("--project", default=argparse.SUPPRESS, help="same as --project before the command")
        sp.add_argument("--session", default=argparse.SUPPRESS, help="same as --session before the command")
    a = p.parse_args(argv)
    ident = Identity(a.project, a.session)
    cid = ident.key
    try:
        if a.cmd == "listen":
            sys.exit(listen(ident, max_s=a.max))
        files = [str(Path(f).resolve()) for f in (getattr(a, "file", None) or [])] or None
        if a.cmd == "reply":
            out = call("POST", "/coord/reply", {"coord_id": cid, "relay_id": a.relay_id, "text": _text(a.text),
                                                "style": a.style, "final": not a.progress, "files": files,
                                                "urgent": a.urgent})
        elif a.cmd == "post":
            out = call("POST", "/coord/post", {"coord_id": cid, "chat_id": a.chat_id, "text": _text(a.text),
                                               "reply_to": a.reply_to, "files": files})
        elif a.cmd == "react":
            out = call("POST", "/coord/react", {"coord_id": cid, "chat_id": a.chat_id, "message_id": a.message_id, "emoji": a.emoji})
        elif a.cmd == "edit":
            out = call("POST", "/coord/edit", {"coord_id": cid, "chat_id": a.chat_id, "message_id": a.message_id, "text": _text(a.text)})
        elif a.cmd == "fetch":
            out = call("POST", "/coord/fetch", {"coord_id": cid, "chat_id": a.chat_id, "limit": a.limit})
        elif a.cmd == "sessions":
            out = call("GET", "/sessions")
            out["you"] = cid
        elif a.cmd == "relays":
            out = call("GET", "/relays")
        elif a.cmd == "status":
            out = call("GET", "/status")
            out["you"] = cid
        elif a.cmd == "send":
            out = call("POST", "/coord/send", {"coord_id": cid, "to": a.to, "text": _text(a.text)})
        else:
            out = call("POST", "/coord/handover", {"coord_id": cid, "relay_id": a.relay_id, "to": a.to, "note": a.note})
        print(json.dumps(out, ensure_ascii=False, indent=1))
    except CliError as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
