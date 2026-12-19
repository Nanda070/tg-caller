"""`uv run tgcall-shortcuts --install`: Start menu + desktop shortcuts to switch the call service on and off.

    "Звонки - включить"   pythonw -m tgcaller.serve --resident   (hidden, models stay loaded: fast first reply)
    "Звонки - выключить"  pythonw -m tgcaller.serve --stop       (POST /shutdown, waits until it is gone)

(":" is not allowed in Windows file names, hence " - ".) No autostart: the service runs only when switched on.
Shortcuts are made with the WScript.Shell COM object through PowerShell; paths go in as environment variables,
never pasted into the script text. Without --install it only prints what it would create.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys

from .config import ROOT
from .serve import _pythonw

SHORTCUTS = [
    ("Звонки - включить", "-m tgcaller.serve --resident", "Включить сервис звонков (модели в памяти)", "imageres.dll,101"),
    ("Звонки - выключить", "-m tgcaller.serve --stop", "Выключить сервис звонков", "imageres.dll,100"),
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
    for name, args, desc, icon in SHORTCUTS:
        code |= _ps(_PS_MAKE, {"TGC_NAME": name, "TGC_TARGET": _pythonw(), "TGC_ARGS": args, "TGC_DIR": str(ROOT),
                               "TGC_DESC": desc, "TGC_ICON": icon})
    if code == 0:
        print("Готово. Если раньше ставил автозапуск: uv run tgcall-serve --uninstall-autostart")
    return code


def uninstall() -> int:
    code = 0
    for name, *_ in SHORTCUTS:
        code |= _ps(_PS_REMOVE, {"TGC_NAME": name})
    return code


def main() -> None:
    p = argparse.ArgumentParser(prog="tgcall-shortcuts", description="Ярлыки «Звонки - включить/выключить»")
    p.add_argument("--install", action="store_true", help="создать ярлыки в меню Пуск и на рабочем столе")
    p.add_argument("--uninstall", action="store_true", help="убрать ярлыки")
    a = p.parse_args()
    if a.install:
        sys.exit(install())
    if a.uninstall:
        sys.exit(uninstall())
    for name, args, desc, _ in SHORTCUTS:
        print(f"{name}: {_pythonw()} {args}   (в {ROOT})")
    print("Создать: --install, убрать: --uninstall")


if __name__ == "__main__":
    main()
