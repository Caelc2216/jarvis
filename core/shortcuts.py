"""A "Jarvis" shortcut on the desktop and in the Start menu, with Jarvis's orb icon.

Clicking it opens Jarvis's on-screen display, starting Jarvis first if it isn't running.
Jarvis adds the shortcuts by itself once. If you delete one, it stays deleted
(delete data/shortcuts.json to have them made again).
"""

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import home

ROOT = Path(__file__).resolve().parent.parent
MADE = home.DATA / "shortcuts.json"  # which shortcuts Jarvis has already made
PLACES = {"desktop": "Desktop", "start menu": "Programs"}  # .NET special-folder names


def _pythonw() -> str:
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


def ensure() -> list[str]:
    """Make any shortcut Jarvis hasn't made before. Returns where it made new ones."""
    try:
        made = json.loads(MADE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        made = {}
    todo = [p for p in PLACES if not made.get(p)]
    if not todo:
        return []
    import icon

    ico = icon.ensure()
    # The desktop may be redirected (e.g. into OneDrive), so ask Windows where it is.
    ps = ("$sh=New-Object -ComObject WScript.Shell; foreach ($f in $env:PLACES.Split(',')) {"
          " $lnk=Join-Path ([Environment]::GetFolderPath($f)) 'Jarvis.lnk';"
          " $s=$sh.CreateShortcut($lnk); $s.TargetPath=$env:TGT; $s.Arguments=$env:ARGS;"
          " $s.WorkingDirectory=$env:WD; $s.Description='Open Jarvis';"
          " if ($env:ICO) { $s.IconLocation=$env:ICO + ',0' }; $s.Save(); Write-Output $f }")
    env = {**os.environ, "PLACES": ",".join(PLACES[p] for p in todo), "TGT": _pythonw(),
           "ARGS": f'"{ROOT / "jarvis.py"}" open', "WD": str(ROOT), "ICO": str(ico) if ico else ""}
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                         env=env, timeout=30, creationflags=0x08000000)
    done = [p for p in todo if PLACES[p] in out.stdout.split()]
    if done:
        made.update({p: True for p in done})
        MADE.write_text(json.dumps(made), encoding="utf-8")
        print(f"  (added a Jarvis shortcut: {', '.join(done)})")
    if out.returncode and out.stderr.strip():
        print(f"  (couldn't add the Jarvis shortcut: {out.stderr.strip().splitlines()[-1]})")
    return done


def _show() -> bool:
    """Ask the running Jarvis to bring up its display."""
    import hud

    try:
        token = hud.TOKEN_FILE.read_text(encoding="utf-8").strip()
        req = urllib.request.Request(f"http://127.0.0.1:{hud.PORT}/show", data=b"{}", method="POST",
                                     headers={"X-Jarvis-Token": token, "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=2).close()
        return True
    except Exception:
        return False


def open_ui() -> None:
    """What the shortcut runs: show the display, starting Jarvis first if needed."""
    if _show():
        return
    sys.path.insert(0, str(ROOT))
    import startup

    if not startup._running():
        startup.start()
    for _ in range(60):  # Jarvis takes a few seconds to load
        time.sleep(1)
        if _show():
            return


if __name__ == "__main__":
    print(ensure())
