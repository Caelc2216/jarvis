"""Is a game running? Jarvis keeps his small replies ("Yes?", "Clipped.") on the display then, so his voice
doesn't end up in your game clips. Real answers are still spoken.

A game is a program Windows itself has recognized as one (the Game Bar's list), or one in a Steam, Epic, Xbox
or Riot games folder. Settings (.env):
  QUIET_IN_GAMES=off        always say every reply
  BROADCAST_IN_GAMES=on     start NVIDIA Broadcast when a game is running. For when your clips use the Broadcast
                            microphone: without the app running, it records silence instead of your voice. Also
                            restarts Instant Replay when Broadcast starts, so it picks that microphone up.
"""

import ctypes
import ctypes.wintypes as wt
import os
import re
import subprocess
import time
import winreg

GAME_FOLDERS = re.compile(r"\\(steamapps\\common|epic games|xboxgames|riot games)\\", re.I)
# On the list or in those folders, but not games.
NOT_GAMES = re.compile(r"\\(epic games\\launcher|epic games\\epic online services|xboxgames\\gamesave|"
                       r"steamapps\\common\\(steamvr|wallpaper_engine|steamworks shared|soundpad))\\|"
                       r"\\(duet|client|riotclient\w*|obs64|discord|chrome|msedge|firefox)\.exe$", re.I)
_STORE = r"System\GameConfigStore\Children"


def _known_games() -> set[str]:
    """Paths of the programs Windows has recognized as games."""
    found = set()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _STORE) as children:
            for i in range(winreg.QueryInfoKey(children)[0]):
                try:
                    with winreg.OpenKey(children, winreg.EnumKey(children, i)) as k:
                        found.add(str(winreg.QueryValueEx(k, "MatchedExeFullPath")[0]).lower())
                except OSError:
                    continue
    except OSError:
        pass
    return found


def is_game(path: str, known: set[str]) -> bool:
    return bool(path) and not NOT_GAMES.search(path) and (path.lower() in known or bool(GAME_FOLDERS.search(path)))


def _window_programs() -> set[str]:
    """The program behind every visible window."""
    user32, kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    pids = set()

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def each(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            pids.add(pid.value)
        return True

    user32.EnumWindows(each, 0)
    paths = set()
    for pid in pids:
        h = kernel32.OpenProcess(0x1000, False, pid)  # only enough access to read its path
        if not h:
            continue
        try:
            buf, size = ctypes.create_unicode_buffer(1024), wt.DWORD(1024)
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                paths.add(buf.value)
        finally:
            kernel32.CloseHandle(h)
    return paths


_seen = {"game": "", "at": 0.0}  # the last game found, and when


def _alive(program: str) -> bool:
    import psutil

    return any((p.info["name"] or "").lower() == program.lower() for p in psutil.process_iter(["name"]))


def running() -> str:
    """The running game's program ("RocketLeague.exe"), or ""."""
    try:
        known = _known_games()
        game = next((os.path.basename(p) for p in _window_programs() if is_game(p, known)), "")
        if game:
            _seen.update(game=game, at=time.time())
        elif _seen["game"] and time.time() - _seen["at"] < 30 and _alive(_seen["game"]):
            return _seen["game"]  # a game's window can be missing for a moment, like while it changes screens
        return game
    except Exception as e:
        print(f"  (couldn't check for a game: {e})")
        return ""


def quiet() -> bool:
    """Should small replies stay silent right now?"""
    return os.getenv("QUIET_IN_GAMES", "on").strip().lower() not in ("off", "0", "no", "false") and bool(running())


# ------------------------------------------------------- NVIDIA Broadcast --
BROADCAST = os.path.join(os.getenv("ProgramFiles", r"C:\Program Files"), "NVIDIA Corporation", "NVIDIA Broadcast",
                         "NVIDIA Broadcast.exe")
CHECK_S = 10


def broadcast_running() -> bool:
    import psutil

    return any((p.info["name"] or "").lower() == "nvidia broadcast.exe" for p in psutil.process_iter(["name"]))


def start_broadcast() -> None:
    # The same way Windows starts it at sign-in: no window, so it doesn't take you out of the game.
    subprocess.Popen([BROADCAST, "--process-start-args", "--launch-hidden"], cwd=os.path.dirname(BROADCAST),
                     creationflags=0x00000008 | 0x00000200)  # on its own: it stays when Jarvis restarts


def broadcast_started() -> float:
    """When the running Broadcast was started (0 if it isn't running)."""
    import psutil

    times = [p.info["create_time"] for p in psutil.process_iter(["name", "create_time"])
             if (p.info["name"] or "").lower() == "nvidia broadcast.exe" and p.info["create_time"]]
    return min(times, default=0)


def check(before: str) -> str:
    """One look: starts Broadcast if a game has just been opened without it. Returns the running game. Only once
    per game, so if you close Broadcast while playing, it stays closed."""
    game = running()
    if game and not before and not broadcast_running():
        start_broadcast()
        print(f"  (started NVIDIA Broadcast for {game}, so your microphone is in your clips)")
    return game


def _broadcast_mic() -> str:
    """Windows' id for the Broadcast microphone, or ''."""
    root = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Capture"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root) as devices:
        for i in range(winreg.QueryInfoKey(devices)[0]):
            guid = winreg.EnumKey(devices, i)
            try:
                with winreg.OpenKey(devices, guid) as d, winreg.OpenKey(d, "Properties") as props:
                    active = winreg.QueryValueEx(d, "DeviceState")[0] & 0xF == 1
                    name = winreg.QueryValueEx(props, "{b3f8fa53-0004-438e-9003-51a46e139bfc},6")[0]
            except OSError:
                continue
            if active and name == "NVIDIA Broadcast":
                return "{0.0.1.00000000}." + guid
    return ""


def _volume(device: str):
    """Windows' volume control for a sound device (IAudioEndpointVolume)."""
    import comtypes
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

    ptr, call = ctypes.POINTER, lambda name, *args: COMMETHOD([], HRESULT, name, *args)

    class Volume(IUnknown):
        _iid_ = GUID("{5CDF2C82-841E-4546-9722-0CF74078229A}")
        _methods_ = [call("RegisterControlChangeNotify"), call("UnregisterControlChangeNotify"),
                     call("GetChannelCount"), call("SetMasterVolumeLevel"),
                     call("SetMasterVolumeLevelScalar", (["in"], ctypes.c_float), (["in"], ctypes.c_void_p)),
                     call("GetMasterVolumeLevel"),
                     call("GetMasterVolumeLevelScalar", (["out"], ptr(ctypes.c_float)))]

    class Device(IUnknown):
        _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
        _methods_ = [call("Activate", (["in"], ptr(GUID)), (["in"], wt.DWORD), (["in"], ctypes.c_void_p),
                          (["out"], ptr(ptr(IUnknown))))]

    class Devices(IUnknown):
        _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        _methods_ = [call("EnumAudioEndpoints"), call("GetDefaultAudioEndpoint"),
                     call("GetDevice", (["in"], ctypes.c_wchar_p), (["out"], ptr(ptr(Device))))]

    comtypes.CoInitialize()  # each thread needs it
    found = comtypes.CoCreateInstance(GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"), Devices, comtypes.CLSCTX_ALL)
    return found.GetDevice(device).Activate(Volume._iid_, comtypes.CLSCTX_ALL, None).QueryInterface(Volume)


def fix_volume() -> None:
    """The Broadcast microphone can sit at 0% after Broadcast starts. Any other volume is left as you set it."""
    device = _broadcast_mic()
    if not device:
        return
    volume = _volume(device)
    if volume.GetMasterVolumeLevelScalar() < 0.01:
        volume.SetMasterVolumeLevelScalar(1.0, None)
        print("  (the NVIDIA Broadcast microphone was at 0% volume; turned it up to 100%)")


def connect_mic(since: tuple[int, int]) -> None:
    """Broadcast has just started, which makes its microphone go away and come back. Instant Replay doesn't notice
    it's back and would record silence, so restart it."""
    import clips

    clips._wait_for(r"Microphone Added", since, timeout=30)
    time.sleep(3)
    try:
        fix_volume()
    except Exception as e:
        print(f"  (couldn't check the Broadcast microphone's volume: {e})")
    state = clips.reconnect()
    if state == "reconnected":
        print("  (restarted Instant Replay so it picks up the NVIDIA Broadcast microphone)")
    elif state != "off":
        print(f"  (your voice may be missing from clips: couldn't restart Instant Replay: {state})")


def watch() -> None:
    """In the background for as long as Jarvis runs."""
    if os.getenv("BROADCAST_IN_GAMES", "off").strip().lower() not in ("on", "1", "yes", "true"):
        return
    if not os.path.isfile(BROADCAST):
        print("  (BROADCAST_IN_GAMES is on, but NVIDIA Broadcast isn't installed)")
        return
    import clips

    game, started, log = "", broadcast_started(), clips._log_pos()
    while True:
        try:
            game = check(game)
            now = broadcast_started()
            if now and now != started:  # started by Jarvis, a routine or you
                connect_mic(log)
            started, log = now, clips._log_pos()
        except Exception as e:
            print(f"  (NVIDIA Broadcast check failed: {e})")
            time.sleep(60)
        time.sleep(CHECK_S)
