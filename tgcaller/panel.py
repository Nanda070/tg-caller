"""`tgcall-panel` / `pythonw -m tgcaller.panel`: a small dark control window with two switches, AI Nanda and Calls.

Status truth is the service's own API: run/ainanda.json and run/serve.json hold port + token, a 300 ms `GET /status`
says whether it is up (no process scanning). A background thread polls both every 1.5 s; the UI thread only draws.
Switching on starts the service detached (it outlives the panel); switching off asks Calls to shut down cleanly
(`--stop`) and ends the AI Nanda process tree (it has no stop endpoint).

    pythonw -m tgcaller.panel                    open the panel (one instance; the second launch just exits)
    python -m tgcaller.panel --install-shortcut  Desktop + Start menu shortcut (with assets/panel.ico)
    python -m tgcaller.panel --remove-shortcut

All texts come from the language pack (`panel.*`). Tkinter only; per-monitor DPI aware.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.request
import zlib
import struct
from dataclasses import dataclass
from pathlib import Path

from . import lang
from .config import ROOT, RUN_DIR

OFF, STARTING, ON, STOPPING, ERROR = "off", "starting", "on", "stopping", "error"
POLL_S = 1.5
PROBE_TIMEOUT_S = 0.3
START_TIMEOUT_S = {"calls": 150.0, "ainanda": 60.0}
STOP_TIMEOUT_S = 30.0
ICON = ROOT / "assets" / "panel.ico"
POS_FILE = RUN_DIR / "panel.json"

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


# ---------------------------------------------------------------- status model (no GUI, testable)

def probe(run_file: Path, timeout: float = PROBE_TIMEOUT_S) -> dict | None:
    """GET /status of the service described by `run_file` ({"port", "token"}); the JSON answer, or None if down."""
    try:
        info = json.loads(Path(run_file).read_text(encoding="utf-8"))
        req = urllib.request.Request(f"http://127.0.0.1:{int(info['port'])}/status",
                                     headers={"Authorization": f"Bearer {info['token']}"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status != 200:
                return None
            data = json.loads(r.read().decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001  (no file, bad json, refused, timeout: all mean "not up")
        return None


@dataclass
class Track:
    """What the panel believes about one service: observed `up` plus the action the user asked for."""
    pending: str | None = None   # "start" | "stop" | None
    since: float = 0.0
    error: str | None = None     # "start" | "stop" | None

    def request(self, action: str, now: float) -> None:
        self.pending, self.since, self.error = action, now, None

    def fail(self, which: str) -> None:
        self.pending, self.error = None, which

    def update(self, up: bool, now: float, start_timeout: float, stop_timeout: float = STOP_TIMEOUT_S) -> str:
        """Fold in one observation, return the state to show."""
        if self.pending == "start":
            if up:
                self.pending = None
            elif now - self.since > start_timeout:
                self.fail("start")
        elif self.pending == "stop":
            if not up:
                self.pending = None
            elif now - self.since > stop_timeout:
                self.fail("stop")
        if up:
            self.error = None if self.error == "start" else self.error
        if self.pending == "start":
            return STARTING
        if self.pending == "stop":
            return STOPPING
        if self.error and (self.error == "start" or up):
            return ERROR
        return ON if up else OFF


def calls_detail(info: dict | None, state: str) -> str:
    if state == ERROR or not info:
        return lang.t("panel.calls.off") if state in (OFF, ERROR) else ""
    c = info.get("call")
    if c:
        age = int(c.get("age_s") or 0)
        return lang.t("panel.calls.in_call", age=f"{age // 60}:{age % 60:02d}")
    return lang.t("panel.calls.ready")


def ainanda_detail(info: dict | None, state: str) -> str:
    if not info:
        return lang.t("panel.ainanda.off") if state in (OFF, ERROR) else ""
    parts = [lang.t("panel.ainanda.discord" if info.get("discord") else "panel.ainanda.no_discord")]
    sess = info.get("sessions")
    if isinstance(sess, (list, dict)):
        parts.append(lang.t("panel.ainanda.coords", n=len(sess)))
    return " · ".join(parts)


def error_text(track: Track) -> str:
    return lang.t("panel.error.stop" if track.error == "stop" else "panel.error.start")


# ---------------------------------------------------------------- starting / stopping processes

def _python(gui: bool) -> str:
    name = "pythonw.exe" if gui else "python.exe"
    exe = ROOT / ".venv" / "Scripts" / name
    return str(exe if exe.exists() else sys.executable.replace("pythonw.exe", name).replace("python.exe", name))


def _spawn(args, *, flags: int = 0, shell_string: bool = False) -> subprocess.Popen:
    """Detached, no window, stdin/out/err not tied to the panel. Tries to break away from a job object first so the
    service survives the panel being closed by a launcher that kills its job."""
    kw = dict(cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
              close_fds=True)
    base = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | flags
    try:
        return subprocess.Popen(args, creationflags=base | CREATE_BREAKAWAY_FROM_JOB, **kw)
    except OSError:
        return subprocess.Popen(args, creationflags=base, **kw)


def start_calls() -> None:
    """Same launch as the "Calls - on" shortcut: wscript runs launch_hidden.vbs, which starts cmd.exe hidden with the
    output redirected (real std handles for the call audio, no window)."""
    out = RUN_DIR / "serve.out"
    RUN_DIR.mkdir(exist_ok=True)
    wscript = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "wscript.exe"
    vbs = ROOT / "tgcaller" / "launch_hidden.vbs"
    _spawn(f'"{wscript}" "{vbs}" "{_python(False)}" "{out}"')


def stop_calls() -> None:
    subprocess.run([_python(True), "-m", "tgcaller.serve", "--stop"], cwd=str(ROOT), creationflags=CREATE_NO_WINDOW,
                   stdin=subprocess.DEVNULL, capture_output=True, timeout=45)


def start_ainanda() -> None:
    _spawn([_python(True), "-m", "ainanda.service"])


def _pid_is_python(pid: int) -> bool:
    r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                       creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL)
    return "python" in (r.stdout or "").lower()


def stop_ainanda() -> None:
    try:
        pid = int(json.loads((RUN_DIR / "ainanda.json").read_text(encoding="utf-8"))["pid"])
    except Exception:  # noqa: BLE001
        return
    if pid and _pid_is_python(pid):
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=CREATE_NO_WINDOW,
                       stdin=subprocess.DEVNULL)


SERVICES = {
    "ainanda": {"file": RUN_DIR / "ainanda.json", "start": start_ainanda, "stop": stop_ainanda,
                "detail": ainanda_detail, "log": ROOT / "ainanda.log", "title": "panel.ainanda"},
    "calls": {"file": RUN_DIR / "serve.json", "start": start_calls, "stop": stop_calls,
              "detail": calls_detail, "log": RUN_DIR / "serve.out", "title": "panel.calls"},
}


# ---------------------------------------------------------------- icon + shortcut (no PIL)

def _png(size: int) -> bytes:
    """A rounded dark square with a green switch, antialiased by 3x3 supersampling."""
    ss = 3
    def sdf_rrect(x, y, cx, cy, hw, hh, r):
        qx, qy = abs(x - cx) - (hw - r), abs(y - cy) - (hh - r)
        return (max(qx, 0) ** 2 + max(qy, 0) ** 2) ** 0.5 + min(max(qx, qy), 0) - r

    n = size
    rows = []
    for py in range(n):
        row = bytearray([0])
        for px in range(n):
            acc = [0.0, 0.0, 0.0, 0.0]
            for sy in range(ss):
                for sx in range(ss):
                    x, y = (px + (sx + .5) / ss) / n, (py + (sy + .5) / ss) / n
                    if sdf_rrect(x, y, .5, .5, .5, .5, .22) > 0:
                        continue
                    col, a = (0x14, 0x17, 0x1d), 1.0
                    if sdf_rrect(x, y, .5, .5, .34, .19, .19) <= 0:       # switch track
                        col = (0x2f, 0xd0, 0x7a)
                        if (x - .655) ** 2 + (y - .5) ** 2 <= .135 ** 2:   # knob
                            col = (0xff, 0xff, 0xff)
                    acc[0] += col[0]; acc[1] += col[1]; acc[2] += col[2]; acc[3] += a
            cnt = ss * ss
            if acc[3] == 0:
                row += bytes((0, 0, 0, 0))
            else:
                row += bytes((int(acc[0] / acc[3]), int(acc[1] / acc[3]), int(acc[2] / acc[3]), int(255 * acc[3] / cnt)))
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def make_icon(path: Path = ICON) -> Path:
    sizes = (16, 32, 48, 256)
    pngs = [_png(s) for s in sizes]
    head = struct.pack("<HHH", 0, 1, len(sizes))
    off = 6 + 16 * len(sizes)
    entries = b""
    for s, d in zip(sizes, pngs):
        entries += struct.pack("<BBBBHHII", s % 256, s % 256, 0, 0, 1, 32, len(d), off)
        off += len(d)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(head + entries + b"".join(pngs))
    return path


_PS_MAKE = r"""
$ErrorActionPreference = 'Stop'
$sh = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('Desktop'))) {
  $p = Join-Path $dir ($env:TGC_NAME + '.lnk')
  $l = $sh.CreateShortcut($p)
  $l.TargetPath = $env:TGC_TARGET
  $l.Arguments = $env:TGC_ARGS
  $l.WorkingDirectory = $env:TGC_DIR
  $l.Description = $env:TGC_DESC
  $l.IconLocation = $env:TGC_ICON
  $l.Save()
  Write-Output $p
}
"""
_PS_REMOVE = r"""
foreach ($dir in @([Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('Desktop'))) {
  $p = Join-Path $dir ($env:TGC_NAME + '.lnk')
  if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p; Write-Output ('removed ' + $p) }
}
"""


def _ps(script: str, env: dict) -> int:
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], env={**os.environ, **env},
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (r.stdout or "") + (r.stderr or "")
    if out.strip():
        print(out.strip())
    return r.returncode


def install_shortcut() -> int:
    if not ICON.exists():
        make_icon()
    return _ps(_PS_MAKE, {"TGC_NAME": lang.t("panel.shortcut"), "TGC_TARGET": _python(True), "TGC_ARGS": "-m tgcaller.panel",
                          "TGC_DIR": str(ROOT), "TGC_DESC": lang.t("panel.shortcut_desc"), "TGC_ICON": str(ICON)})


def remove_shortcut() -> int:
    return _ps(_PS_REMOVE, {"TGC_NAME": lang.t("panel.shortcut")})


# ---------------------------------------------------------------- GUI

BG, CARD, CARD_HI = "#0f1115", "#181b22", "#1e222b"
TXT, MUTED, DIM = "#eef0f4", "#8b93a3", "#555c6b"
GREEN, AMBER, RED, TRACK = "#2fd07a", "#f2b84b", "#ef5b5b", "#323845"
STATE_COLOR = {OFF: DIM, STARTING: AMBER, ON: GREEN, STOPPING: AMBER, ERROR: RED}


def _mix(a: str, b: str, t: float) -> str:
    ra, rb = [int(a[i:i + 2], 16) for i in (1, 3, 5)], [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(ra, rb))


def _dpi_aware() -> None:
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:  # noqa: BLE001
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:  # noqa: BLE001
        pass


def _single_instance():
    import ctypes
    h = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\tgcaller-panel")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return None
    return h


class Panel:
    W, H = 360, 252
    ROW_Y, ROW_H, GAP = 70, 78, 12

    def __init__(self) -> None:
        import tkinter as tk
        from tkinter import font as tkfont
        self.tk = tk
        self.root = tk.Tk()
        r = self.root
        r.withdraw()
        self.s = max(1.0, r.winfo_fpixels("1i") / 96.0)
        r.title(lang.t("panel.app"))
        r.configure(bg=BG)
        r.resizable(False, False)
        try:
            r.iconbitmap(str(ICON if ICON.exists() else make_icon()))
        except Exception:  # noqa: BLE001
            pass
        fam = "Segoe UI Variable Text" if "Segoe UI Variable Text" in tkfont.families() else "Segoe UI"
        self.f_title = (fam, 15, "bold")
        self.f_name = (fam, 12, "bold")
        self.f_state = (fam, 10, "bold")
        self.f_small = (fam, 9)
        w, h = self._px(self.W), self._px(self.H)
        x, y = self._saved_pos(w, h)
        r.geometry(f"{w}x{h}+{x}+{y}")
        self.cv = tk.Canvas(r, width=w, height=h, bg=BG, highlightthickness=0, bd=0)
        self.cv.pack(fill="both", expand=True)
        self.q: queue.Queue = queue.Queue()
        self.tracks = {k: Track() for k in SERVICES}
        self.up = {k: False for k in SERVICES}
        self.info: dict = {k: None for k in SERVICES}
        self.state = {k: OFF for k in SERVICES}
        self.knob = {k: 0.0 for k in SERVICES}
        self.target = {k: 0.0 for k in SERVICES}
        self.busy = {k: False for k in SERVICES}
        self.hover: str | None = None
        self.items: dict = {}
        self._build()
        self._dark_titlebar()
        r.bind("<Escape>", lambda e: self.close())
        r.protocol("WM_DELETE_WINDOW", self.close)
        self.cv.bind("<Button-1>", self._click)
        self.cv.bind("<Motion>", self._motion)
        self.cv.bind("<Leave>", lambda e: self._set_hover(None))
        r.deiconify()
        self._stop = threading.Event()
        threading.Thread(target=self._poll_loop, daemon=True).start()
        r.after(60, self._drain)
        r.after(16, self._animate)

    # geometry helpers
    def _px(self, v: float) -> int:
        return int(round(v * self.s))

    def _saved_pos(self, w: int, h: int) -> tuple[int, int]:
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        try:
            d = json.loads(POS_FILE.read_text(encoding="utf-8"))
            x, y = int(d["x"]), int(d["y"])
            if -w + 80 < x < sw - 80 and 0 <= y < sh - 80:
                return x, y
        except Exception:  # noqa: BLE001
            pass
        return (sw - w) // 2, (sh - h) // 3

    def _dark_titlebar(self) -> None:
        try:
            import ctypes
            self.root.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
            v = ctypes.c_int(1)
            for attr in (20, 19):
                ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), 4)
            c = ctypes.c_int(0x0015110F)  # COLORREF 0x00BBGGRR of BG (#0f1115)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(c), 4)
        except Exception:  # noqa: BLE001
            pass

    # drawing
    def _rrect(self, x0, y0, x1, y1, r, **kw):
        pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1, x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r,
               x0, y0 + r, x0, y0]
        return self.cv.create_polygon(pts, smooth=True, **kw)

    def _row_box(self, i: int) -> tuple[int, int, int, int]:
        p = self._px
        y0 = p(self.ROW_Y + i * (self.ROW_H + self.GAP))
        return p(16), y0, p(self.W - 16), y0 + p(self.ROW_H)

    def _toggle_box(self, i: int) -> tuple[int, int, int, int]:
        x0, y0, x1, y1 = self._row_box(i)
        p = self._px
        cy = (y0 + y1) // 2
        return x1 - p(20 + 56), cy - p(15), x1 - p(20), cy + p(15)

    def _build(self) -> None:
        cv, p = self.cv, self._px
        cv.create_text(p(18), p(30), text=lang.t("panel.app"), fill=TXT, font=self.f_title, anchor="w")
        for i, k in enumerate(SERVICES):
            x0, y0, x1, y1 = self._row_box(i)
            it = {"card": self._rrect(x0, y0, x1, y1, p(14), fill=CARD, outline="")}
            it["name"] = cv.create_text(x0 + p(16), y0 + p(20), text=lang.t(SERVICES[k]["title"]), fill=TXT,
                                        font=self.f_name, anchor="w")
            it["dot"] = cv.create_oval(x0 + p(16), y0 + p(37), x0 + p(24), y0 + p(45), fill=DIM, outline="")
            it["state"] = cv.create_text(x0 + p(31), y0 + p(41), text="", fill=DIM, font=self.f_state, anchor="w")
            it["detail"] = cv.create_text(x0 + p(16), y0 + p(60), text="", fill=MUTED, font=self.f_small, anchor="w")
            it["log"] = cv.create_text(x1 - p(16), y0 + p(60), text=lang.t("panel.log"), fill=DIM, font=self.f_small,
                                       anchor="e")
            tx0, ty0, tx1, ty1 = self._toggle_box(i)
            it["track"] = self._rrect(tx0, ty0, tx1, ty1, (ty1 - ty0) // 2, fill=TRACK, outline="")
            it["knob"] = cv.create_oval(0, 0, 1, 1, fill="#ffffff", outline="")
            self.items[k] = it
            self._place_knob(i, k)
        self._refresh_all()

    def _place_knob(self, i: int, k: str) -> None:
        tx0, ty0, tx1, ty1 = self._toggle_box(i)
        d, m = ty1 - ty0, self._px(3)
        kd = d - 2 * m
        t = self.knob[k]
        kx = tx0 + m + (tx1 - tx0 - d) * t
        self.cv.coords(self.items[k]["knob"], kx, ty0 + m, kx + kd, ty0 + m + kd)
        busy = self.state[k] in (STARTING, STOPPING)
        base = AMBER if busy else (RED if self.state[k] == ERROR else GREEN)
        self.cv.itemconfig(self.items[k]["track"], fill=_mix(TRACK, base, t if not busy else 0.85))

    def _refresh(self, k: str) -> None:
        cv, it, st = self.cv, self.items[k], self.state[k]
        col = STATE_COLOR[st]
        cv.itemconfig(it["dot"], fill=col)
        cv.itemconfig(it["state"], fill=col, text=lang.t(f"panel.state.{st}"))
        if st == ERROR:
            txt = error_text(self.tracks[k])
        else:
            txt = SERVICES[k]["detail"](self.info[k], st)
        cv.itemconfig(it["detail"], text=txt)
        self.target[k] = 1.0 if st in (STARTING, ON) else 0.0

    def _refresh_all(self) -> None:
        for k in SERVICES:
            self._refresh(k)

    # animation
    def _animate(self) -> None:
        moving = False
        for i, k in enumerate(SERVICES):
            d = self.target[k] - self.knob[k]
            if abs(d) > 0.004:
                self.knob[k] += d * 0.32
                moving = True
            else:
                self.knob[k] = self.target[k]
            self._place_knob(i, k)
        self.root.after(14 if moving else 40, self._animate)

    # interaction
    def _hit(self, ev) -> tuple[str | None, str | None]:
        for i, k in enumerate(SERVICES):
            tx0, ty0, tx1, ty1 = self._toggle_box(i)
            pad = self._px(8)
            if tx0 - pad <= ev.x <= tx1 + pad and ty0 - pad <= ev.y <= ty1 + pad:
                return k, "toggle"
            x0, y0, x1, y1 = self._row_box(i)
            if x1 - self._px(70) <= ev.x <= x1 and y0 + self._px(48) <= ev.y <= y1:
                return k, "log"
        return None, None

    def _motion(self, ev) -> None:
        k, what = self._hit(ev)
        self.cv.configure(cursor="hand2" if what else "")
        self._set_hover(k if what == "toggle" else None)

    def _set_hover(self, k: str | None) -> None:
        if k == self.hover:
            return
        self.hover = k
        for key in SERVICES:
            self.cv.itemconfig(self.items[key]["card"], fill=CARD_HI if key == k else CARD)

    def _click(self, ev) -> None:
        k, what = self._hit(ev)
        if what == "log":
            try:
                os.startfile(str(SERVICES[k]["log"]))  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass
        elif what == "toggle" and not self.busy[k]:
            self.toggle(k)

    def toggle(self, k: str) -> None:
        tr = self.tracks[k]
        if self.state[k] in (STARTING, STOPPING):
            return
        turn_on = not self.up[k]
        tr.request("start" if turn_on else "stop", time.time())
        self.state[k] = STARTING if turn_on else STOPPING
        self._refresh(k)
        self.busy[k] = True
        threading.Thread(target=self._act, args=(k, turn_on), daemon=True).start()

    def _act(self, k: str, turn_on: bool) -> None:
        try:
            SERVICES[k]["start" if turn_on else "stop"]()
        except Exception:  # noqa: BLE001
            self.q.put(("fail", k, "start" if turn_on else "stop"))
        finally:
            self.q.put(("idle", k, None))

    # polling
    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            res = {}
            threads = []

            def one(key=None):
                res[key] = probe(SERVICES[key]["file"])
            for key in SERVICES:
                t = threading.Thread(target=one, args=(key,))
                t.start()
                threads.append(t)
            for t in threads:
                t.join()
            self.q.put(("status", res, None))
            self._stop.wait(POLL_S)

    def _drain(self) -> None:
        try:
            while True:
                kind, a, b = self.q.get_nowait()
                if kind == "status":
                    now = time.time()
                    for k, info in a.items():
                        self.up[k] = info is not None
                        self.info[k] = info
                        self.state[k] = self.tracks[k].update(info is not None, now, START_TIMEOUT_S[k])
                        self._refresh(k)
                elif kind == "fail":
                    self.tracks[a].fail(b)
                    self.state[a] = ERROR
                    self._refresh(a)
                elif kind == "idle":
                    self.busy[a] = False
        except queue.Empty:
            pass
        self.root.after(80, self._drain)

    def close(self) -> None:
        self._stop.set()
        try:
            RUN_DIR.mkdir(exist_ok=True)
            POS_FILE.write_text(json.dumps({"x": self.root.winfo_x(), "y": self.root.winfo_y()}), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    ap = argparse.ArgumentParser(prog="tgcall-panel", description="Control panel: AI Nanda and Calls switches")
    ap.add_argument("--install-shortcut", action="store_true", help="create the Desktop + Start menu shortcut")
    ap.add_argument("--remove-shortcut", action="store_true")
    ap.add_argument("--make-icon", action="store_true", help="regenerate assets/panel.ico")
    a = ap.parse_args()
    if a.make_icon:
        print(make_icon())
        return
    if a.install_shortcut:
        sys.exit(install_shortcut())
    if a.remove_shortcut:
        sys.exit(remove_shortcut())
    _dpi_aware()
    if sys.platform == "win32" and _single_instance() is None:
        return
    Panel().run()


if __name__ == "__main__":
    main()
