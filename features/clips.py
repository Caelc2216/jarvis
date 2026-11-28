"""Game clips with NVIDIA Instant Replay: keep it switched on, and save a clip when you say "clip that".

Works with the NVIDIA app (or GeForce Experience) by pressing its own hotkeys, read from its settings, so
it keeps working if you change them there. Whether Instant Replay is on is read from NVIDIA's capture log
(it writes "DVR Active = true/false" every time it changes), so Jarvis never toggles it off by mistake.

Settings in .env:  CLIPS=off turns all of this off.   CLIPS_KEEP_ON=off stops the "keep it on" check.
"""

import ctypes
import os
import re
import threading
import time
from ctypes import wintypes
from pathlib import Path

LOG = Path(os.getenv("PROGRAMDATA", r"C:\ProgramData")) / "NVIDIA Corporation" / "ShadowPlay" / "CaptureCore.log"
OLD_LOG = LOG.with_suffix(".old")  # NVIDIA renames the log to this when it gets big (about 1 MB) and starts afresh
REG = r"Software\NVIDIA Corporation\Global\ShadowPlay\NVSPCAPS"
DEFAULT_SAVE = [0x12, 0x79]           # Alt+F10, NVIDIA's default
DEFAULT_TOGGLE = [0x12, 0x10, 0x79]   # Alt+Shift+F10

# "clip that", "clip it", "Jarvis clip that", "save that clip", "clip the last 30 seconds", "save a replay"
CLIP_RE = re.compile(r"^\W*(?:(?:hey|ok|okay)\W+)?(?:jarvis\W+)?(?:please\W+)?(?:"
                     r"(?:clip|clipped)\s+(?:that|this|it)|clip\s+(?:the\s+)?last\b.*|"
                     r"(?:save|grab|get)\s+(?:a\s+|that\s+|the\s+|this\s+)?(?:clip|replay|instant replay)\b.*|"
                     r"(?:save|grab)\s+(?:that|this)\s+clip|clip)\W*(?:please|jarvis)?\W*$", re.I)

_lock = threading.Lock()


def enabled() -> bool:
    return os.getenv("CLIPS", "on").strip().lower() not in ("off", "0", "no", "false")


def is_clip_request(text: str) -> bool:
    return enabled() and bool(CLIP_RE.match(text or ""))


# ------------------------------------------------------------------ NVIDIA --
def _nvidia_running() -> bool:
    """The overlay is what listens for the hotkeys."""
    try:
        import psutil

        return any((p.info["name"] or "").lower() == "nvidia overlay.exe" for p in psutil.process_iter(["name"]))
    except Exception:
        return False


def _hotkey(name: str, default: list[int]) -> list[int]:
    """A hotkey from NVIDIA's settings: <name>Count, then <name>0, <name>1... each a virtual-key code."""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG) as k:
            def dword(value_name):
                raw = winreg.QueryValueEx(k, value_name)[0]
                return int.from_bytes(raw[:4], "little") if isinstance(raw, bytes) else int(raw)

            keys = [dword(f"{name}{i}") for i in range(dword(f"{name}Count"))]
        return keys if keys and all(0 < v < 256 for v in keys) else default
    except OSError:
        return default


def _tail(path: Path, most: int = 4_000_000) -> bytes:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - most))
            return f.read()
    except OSError:
        return b""


def replay_on() -> bool | None:
    """Is Instant Replay on? From the last "DVR Active = ..." NVIDIA wrote (in the log, or the one before it
    if the log was just started afresh). None if it hasn't said."""
    for path in (LOG, OLD_LOG):
        data = _tail(path)
        i = data.rfind(b"DVR Active = ")
        if i >= 0:
            return data[i + 13:i + 17] == b"true"
    return None


def _log_pos() -> tuple[int, int]:
    """Where the log ends now: (which file it is, its size)."""
    try:
        st = LOG.stat()
        return st.st_ino, st.st_size
    except OSError:
        return 0, 0


def _log_since(pos: tuple[int, int]) -> str:
    """What NVIDIA has written since pos, even if it started a new log file in between."""
    ino, size = pos
    out = b""
    try:
        st = LOG.stat()
    except OSError:
        return ""
    if st.st_ino != ino or st.st_size < size:  # started afresh: the rest of the old file, then all of the new
        try:
            if OLD_LOG.stat().st_ino == ino:
                with open(OLD_LOG, "rb") as f:
                    f.seek(size)
                    out = f.read()
        except OSError:
            pass
        size = 0
    try:
        with open(LOG, "rb") as f:
            f.seek(size)
            out += f.read()
    except OSError:
        pass
    return out.decode("utf-8", "replace")


# --------------------------------------------------------------- keyboard --
class _KI(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _MI(ctypes.Structure):  # only here so the union is the right size
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _U(ctypes.Union):
    _fields_ = [("ki", _KI), ("mi", _MI)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def _press(keys: list[int]) -> None:
    """Hold the keys down in order, then let go in reverse (like a person pressing Alt+F10)."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    def send(vk, up):
        i = _INPUT(type=1, u=_U(ki=_KI(wVk=vk, wScan=user32.MapVirtualKeyW(vk, 0), dwFlags=2 if up else 0)))
        user32.SendInput(1, ctypes.byref(i), ctypes.sizeof(_INPUT))
        time.sleep(0.03)

    for vk in keys:
        send(vk, False)
    time.sleep(0.05)
    for vk in reversed(keys):
        send(vk, True)


def _wait_for(pattern: str, since: tuple[int, int], timeout: float = 4.0) -> re.Match | None:
    end = time.time() + timeout
    while time.time() < end:
        m = re.search(pattern, _log_since(since))
        if m:
            return m
        time.sleep(0.2)
    return None


# ----------------------------------------------------------------- actions --
def ensure_on() -> str:
    """Switch Instant Replay on if it's off. Returns 'on' (already), 'turned on', or why it couldn't."""
    with _lock:
        if not _nvidia_running():
            return "NVIDIA's overlay isn't running"
        if replay_on():
            return "on"
        for attempt in range(2):  # if the state was unknown and this switched it off, the second press fixes it
            if attempt:
                time.sleep(1.5)  # NVIDIA ignores the hotkey if it comes again too soon
            since = _log_pos()
            _press(_hotkey("IRToggleHKey", DEFAULT_TOGGLE))
            m = _wait_for(r"DVR Active = (true|false)", since)
            if not m:
                return "NVIDIA didn't respond to the Instant Replay hotkey"
            if m.group(1) == "true":
                print("  (turned NVIDIA Instant Replay on)")
                return "turned on"
        return "couldn't switch Instant Replay on"


def save() -> str:
    """Save the last stretch of gameplay. Returns what to tell the user."""
    if not enabled():
        return "Clipping is turned off in my settings."
    if not _nvidia_running():
        return "I can't clip right now: the NVIDIA app's overlay isn't running."
    # Always try the save hotkey first: it does nothing harmful if Instant Replay is off, whereas guessing
    # wrong about the state and pressing the on/off hotkey would switch it off and lose the recording.
    with _lock:
        since = _log_pos()
        _press(_hotkey("DVRHKey", DEFAULT_SAVE))
        m = _wait_for(r"cmd: \(IR_SAVE\)[\s\S]*?Final output filename: \[([^\]]+)\]", since)
    if m:
        print(f"  (clip saved: {m.group(1)})")
        return "Clipped."
    if replay_on() is False:
        state = ensure_on()
        if state == "turned on":
            return "Instant Replay was off, so there was nothing to clip. I've turned it on, so the next one will work."
        return f"I couldn't clip that: {state}."
    return "I pressed the clip hotkey, but NVIDIA didn't save anything."


def watch(every_s: int = 120) -> None:
    """Background thread: keep Instant Replay switched on."""
    if not enabled() or os.getenv("CLIPS_KEEP_ON", "on").strip().lower() in ("off", "0", "no", "false"):
        return
    last = ""
    while True:
        try:
            state = ensure_on()
            if state != last and state not in ("on", "turned on"):
                print(f"  (can't keep Instant Replay on: {state})")
            last = state
        except Exception as e:
            print(f"  (Instant Replay check failed: {e})")
        time.sleep(every_s)
