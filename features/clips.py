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
NAME = r"(?:jarvis(?:'s)?|jervis|travis|javis)"
LEAD = rf"^\W*(?:(?:hey|ok|okay|yo|oh|bro|dude|quick|quickly|please|{NAME})\W+)*"
TAIL = rf"(?:\W+(?:please|{NAME}|for me|real quick|quick|quickly|now|right now|bro|dude|man|clip (?:that|it|this)))*\W*$"
CLIP_RE = re.compile(LEAD + r"(?:"
                     r"(?:clip|clipped)\s+(?:that|this|it)|clip\s+(?:the\s+)?last\b.*|"
                     r"(?:save|grab|get)\s+(?:a\s+|that\s+|the\s+|this\s+)?(?:clip|replay|instant replay)\b.*|"
                     r"(?:save|grab)\s+(?:that|this)\s+clip|clip)" + TAIL, re.I)

# What speech recognition makes of "clip that" over game sound. Only trusted while a game is running.
MISHEARD_RE = re.compile(LEAD + r"(?:eclipse|eclipsed|clips|klip|clipped|clip|flip|cliff|click|clap|quip)\s+"
                         r"(?:app|that|dat|dad|bat|hat|it|at|this|the)" + TAIL, re.I)
# "Clip that! Oh my god, that was sick": people keep talking. Only right after "Hey Jarvis", while a game runs.
START_RE = re.compile(LEAD + r"(?:eclipse|eclipsed|clips|klip|clipped|clip|flip|cliff|click|clap|quip)\s+"
                      r"(?:app|that|dat|dad|this|it)\b(?!\W*(?:part|bit|section|piece|out|into|from|to|together|video|and|"
                      r"button|link|tab|switch|icon|on|off|up|down|over)\b)", re.I)
SAVED = "Clipped."
_lock = threading.Lock()


def enabled() -> bool:
    return os.getenv("CLIPS", "on").strip().lower() not in ("off", "0", "no", "false")


def is_clip_request(text: str) -> bool:
    if not enabled():
        return False
    if CLIP_RE.match(text or ""):
        return True
    if MISHEARD_RE.match(text or ""):
        import gaming

        return bool(gaming.running())
    return False


def starts_with_clip(text: str) -> bool:
    """"Hey Jarvis, clip that" and then more talk that isn't meant for Jarvis."""
    import gaming

    return bool(enabled() and START_RE.match(text or "") and gaming.running())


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


class _LII(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


MODIFIERS = (0x10, 0x11, 0x12, 0x5B, 0x5C)  # Shift, Ctrl, Alt, both Windows keys


def _keyboard_quiet(idle_s: float = 3.0) -> bool:
    """No key held down, and no typing or mouse use for idle_s: safe to press a hotkey without it
    mixing with the user's own keys (their Ctrl + our Alt+Shift+F10 = something else entirely)."""
    user32 = ctypes.WinDLL("user32")
    if any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in MODIFIERS):
        return False
    info = _LII(cbSize=ctypes.sizeof(_LII))
    if not user32.GetLastInputInfo(ctypes.byref(info)):
        return True
    idle_ms = (ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF
    return idle_ms >= idle_s * 1000


def _wait_until_quiet(max_wait_s: float, idle_s: float = 3.0) -> bool:
    end = time.time() + max_wait_s
    while True:
        if _keyboard_quiet(idle_s):
            return True
        if time.time() >= end:
            return False
        time.sleep(0.25)


def _wait_for(pattern: str, since: tuple[int, int], timeout: float = 4.0) -> re.Match | None:
    end = time.time() + timeout
    while time.time() < end:
        m = re.search(pattern, _log_since(since))
        if m:
            return m
        time.sleep(0.2)
    return None


# ----------------------------------------------------------------- actions --
BUSY = "you were typing"
PROTECTED = "something on screen is copy-protected (like a streaming video in Chrome), so NVIDIA can't record it"


def ensure_on(background: bool = False) -> str:
    """Switch Instant Replay on if it's off. Returns 'on' (already), 'turned on', or why it couldn't.
    background: the keep-it-on check, which only presses keys while the user isn't typing."""
    with _lock:
        if not _nvidia_running():
            return "NVIDIA's overlay isn't running"
        if replay_on():
            return "on"
        if not _wait_until_quiet(60 if background else 2, idle_s=3 if background else 0.3):
            return BUSY
        for attempt in range(2):  # if the state was unknown and this switched it off, the second press fixes it
            if attempt:
                time.sleep(1.5)  # NVIDIA ignores the hotkey if it comes again too soon
                if not _keyboard_quiet(0.3):
                    return BUSY
            since = _log_pos()
            _press(_hotkey("IRToggleHKey", DEFAULT_TOGGLE))
            m = _wait_for(r"DVR Active = (true|false)", since)
            if not m:
                return "NVIDIA didn't respond to the Instant Replay hotkey"
            if m.group(1) == "true":
                # NVIDIA switches it straight back off if it can't record the screen
                if _wait_for(r"PROTECTED_CONTENT|DVR Active = false", since, timeout=3):
                    return PROTECTED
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
        _wait_until_quiet(2, idle_s=0)  # not while Ctrl/Alt/Shift/Win is held: it would change the hotkey
        since = _log_pos()
        _press(_hotkey("DVRHKey", DEFAULT_SAVE))
        m = _wait_for(r"cmd: \(IR_SAVE\)[\s\S]*?Final output filename: \[([^\]]+)\]", since)
    if m:
        print(f"  (clip saved: {m.group(1)})")
        return SAVED
    if replay_on() is False:
        state = ensure_on()
        if state == "turned on":
            return "Instant Replay was off, so there was nothing to clip. I've turned it on, so the next one will work."
        return f"I couldn't clip that: {state}."
    return "I pressed the clip hotkey, but NVIDIA didn't save anything."


def reconnect(max_wait_s: float = 300) -> str:
    """Switch Instant Replay off and on, so it picks up a microphone that appeared after it started (until then
    it records silence). This empties the replay buffer. Returns 'reconnected', 'off' (it wasn't on, so there's
    nothing to do), or why it couldn't."""
    if not enabled() or not _nvidia_running() or not replay_on():
        return "off"
    if not _wait_until_quiet(max_wait_s, idle_s=1.5):  # not under the lock: "clip that" must still work meanwhile
        return BUSY
    with _lock:  # held for both presses, so the keep-it-on check can't switch it on in between
        if not replay_on():
            return "off"
        since = _log_pos()
        _press(_hotkey("IRToggleHKey", DEFAULT_TOGGLE))
        if not _wait_for(r"DVR Active = false", since):
            return "NVIDIA didn't respond to the Instant Replay hotkey"
        time.sleep(1.5)  # NVIDIA ignores the hotkey if it comes again too soon
    state = ensure_on()  # checks the state before it presses anything
    if state == BUSY:
        state = ensure_on(background=True)
    return "reconnected" if state in ("on", "turned on") else state


def watch(every_s: int = 120) -> None:
    """Background thread: keep Instant Replay switched on."""
    if not enabled() or os.getenv("CLIPS_KEEP_ON", "on").strip().lower() in ("off", "0", "no", "false"):
        return
    last, wait = "", every_s
    while True:
        try:
            state = ensure_on(background=True)
            if state != last and state not in ("on", "turned on", BUSY):
                print(f"  (can't keep Instant Replay on: {state})")
            # Don't keep pressing keys for nothing: when NVIDIA can't record, try less and less often
            # (up to once an hour) until it works again.
            wait = min(wait * 2, 3600) if state == PROTECTED else every_s
            last = state
        except Exception as e:
            print(f"  (Instant Replay check failed: {e})")
        time.sleep(wait)
