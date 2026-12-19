"""`uv run tgcall-shortcuts --install`: Start menu + desktop shortcuts to switch the call service on and off.

    "Calls - on"   wscript tgcaller/launch_hidden.vbs python.exe run\\serve.out   (no window at all, models stay loaded)
                  = hidden cmd /c "python -m tgcaller.serve --resident > run\\serve.out 2>&1"
    "Calls - off"  pythonw -m tgcaller.serve --stop       (POST /shutdown, waits until it is gone)

"on" goes through cmd.exe with the output redirected, started hidden by wscript (a cmd shortcut keeps an empty
console window on screen even when minimized): the service needs valid std handles (ntgcalls' ffmpeg child
inherits them; started under pythonw the calls had no outgoing audio). tgcaller.serve also redirects them itself.
The shortcut names and descriptions come from the language pack (keys `shortcuts.*`).
(":" is not allowed in Windows file names, hence " - ".) No autostart: the service runs only when switched on.
Shortcuts are made with the WScript.Shell COM object through PowerShell; paths go in as environment variables,
never pasted into the script text. Without --install it only prints what it would create.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from . import lang
from .config import ROOT, RUN_DIR
from .serve import _pythonw

def _python() -> str:
    exe = ROOT / ".venv" / "Scripts" / "python.exe"
    return str(exe if exe.exists() else sys.executable)


VBS = ROOT / "tgcaller" / "launch_hidden.vbs"


def on_command() -> tuple[str, str]:
    """(target, arguments) of "Calls - on": wscript running launch_hidden.vbs, which starts cmd.exe (window style 0)
    with the service's stdout/stderr redirected to run/serve.out."""
    out = RUN_DIR / "serve.out"
    wscript = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "wscript.exe"
    return str(wscript), f'"{VBS}" "{_python()}" "{out}"'


def shortcuts() -> list[tuple[str, str, str, str, str]]:
    """(name, target, arguments, description, icon)"""
    on_target, on_args = on_command()
    return [
        (lang.t("shortcuts.on"), on_target, on_args, lang.t("shortcuts.on_desc"), "imageres.dll,101"),
        (lang.t("shortcuts.off"), _pythonw(), "-m tgcaller.serve --stop", lang.t("shortcuts.off_desc"), "imageres.dll,100"),
    ]

_PS_MAKE = r"""
$ErrorActionPreference = 'Stop'
$sh = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('Desktop'))) {
  $l = $sh.CreateShortcut((Join-Path $dir ($env:TGC_NAME + '.lnk')))
  $l.TargetPath = $env:TGC_TARGET
  $l.Arguments = $env:TGC_ARGS
  $l.WorkingDirectory = $env:TGC_DIR
  $l.Description = $env:TGC_DESC
  $l.IconLocation = (Join-Path $env:SystemRoot 'System32\') + $env:TGC_ICON
  $l.WindowStyle = 7
  $l.Save()
  Write-Output (Join-Path $dir ($env:TGC_NAME + '.lnk'))
}
"""

_PS_REMOVE = r"""
foreach ($dir in @([Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('Desktop'))) {
  $p = Join-Path $dir ($env:TGC_NAME + '.lnk')
  if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p; Write-Output ('removed ' + $p) }
}
"""


def _ps(script: str, env: dict) -> int:
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                       env={**os.environ, **env}, capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (r.stdout or "") + (r.stderr or "")
    if out.strip():
        print(out.strip())
    return r.returncode


def install() -> int:
    code = 0
    for name, target, args, desc, icon in shortcuts():
        code |= _ps(_PS_MAKE, {"TGC_NAME": name, "TGC_TARGET": target, "TGC_ARGS": args, "TGC_DIR": str(ROOT),
                               "TGC_DESC": desc, "TGC_ICON": icon})
    if code == 0:
        print("Done. If you installed autostart earlier: uv run tgcall-serve --uninstall-autostart")
    return code


def uninstall() -> int:
    code = 0
    for name, *_ in shortcuts():
        code |= _ps(_PS_REMOVE, {"TGC_NAME": name})
    return code


def main() -> None:
    p = argparse.ArgumentParser(prog="tgcall-shortcuts", description="Start menu / desktop shortcuts that switch the call service on and off")
    p.add_argument("--install", action="store_true", help="create the shortcuts in the Start menu and on the desktop")
    p.add_argument("--uninstall", action="store_true", help="remove the shortcuts")
    a = p.parse_args()
    if a.install:
        sys.exit(install())
    if a.uninstall:
        sys.exit(uninstall())
    for name, target, args, desc, _ in shortcuts():
        print(f"{name}: {target} {args}   (in {ROOT})")
    print("Create: --install, remove: --uninstall")


if __name__ == "__main__":
    main()
