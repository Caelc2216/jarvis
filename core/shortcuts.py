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


def _to_front(wait_s: float = 5.0) -> bool:
    """Put the display in front of everything. Windows only lets the program the user just clicked do this
    (not the Jarvis running in the background), so the shortcut does it itself."""
    import ctypes
    from ctypes import wintypes as wt

    import hud

    u = ctypes.WinDLL("user32")
    u.GetForegroundWindow.restype = wt.HWND
    u.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.c_void_p]
    for f in (u.ShowWindow, u.BringWindowToTop, u.SetForegroundWindow, u.IsWindowVisible, u.SetWindowPos):
        f.argtypes = [wt.HWND] + ([ctypes.c_int] if f is u.ShowWindow else [])
    u.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]

    end = time.time() + wait_s
    hwnd = None
    while time.time() < end:  # Jarvis shows it a moment after being asked
        hwnd = hud._find_hud()
        if hwnd and u.IsWindowVisible(hwnd):
            break
        time.sleep(0.1)
    if not hwnd:
        return False
    u.ShowWindow(hwnd, 9)  # SW_RESTORE
    fg = u.GetForegroundWindow()
    me = ctypes.windll.kernel32.GetCurrentThreadId()
    other = u.GetWindowThreadProcessId(fg, None) if fg else 0
    attached = bool(other and other != me and u.AttachThreadInput(me, other, True))
    try:
        # Briefly on top of everything, then back to how the user set it, so it lands in front either way.
        u.SetWindowPos(hwnd, wt.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002)  # HWND_TOPMOST, no move/size
        if os.getenv("HUD_ON_TOP", "on").lower() not in ("on", "1", "true", "yes"):
            u.SetWindowPos(hwnd, wt.HWND(-2), 0, 0, 0, 0, 0x0001 | 0x0002)  # HWND_NOTOPMOST
        u.BringWindowToTop(hwnd)
        u.SetForegroundWindow(hwnd)
    finally:
        if attached:
            u.AttachThreadInput(me, other, False)
    return u.GetForegroundWindow() == hwnd


def open_ui() -> None:
    """What the shortcut runs: show the display, starting Jarvis first if needed."""
    import ctypes

    ctypes.windll.user32.AllowSetForegroundWindow(-1)  # ASFW_ANY: let Jarvis bring its window forward too
    try:
        from dotenv import load_dotenv

        load_dotenv(home.ENV)  # HUD_ON_TOP
    except Exception:
        pass
    if _show():
        _to_front()
        return
    sys.path.insert(0, str(ROOT))
    import startup

    if not startup._running():
        startup.start()
    for _ in range(60):  # Jarvis takes a few seconds to load
        time.sleep(1)
        if _show():
            _to_front(15)
            return


if __name__ == "__main__":
    print(ensure())
