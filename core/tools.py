"""Things Jarvis can actually do.

Each tool does one narrow job. None of them can run arbitrary commands,
delete files, or reach anything not listed here. To add a tool, write a
function and add an entry to TOOLS at the bottom.
"""

import ctypes
import datetime as dt
import json
import os
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import home

import requests

from music import list_playlists, music_control, now_playing, play_music, play_playlist
from windows_control import list_windows, window_action
from apps import forget_nickname, rescan_apps, search_apps
from routines import add_to_routine, create_routine, delete_routine, list_routines, remove_from_routine

HERE = Path(__file__).parent
MEMORY_FILE = home.DATA / "memory.json"
LIGHTS_FILE = home.DATA / "devices.json"  # made by `python -m tinytuya wizard`
TIMERS_FILE = home.DATA / "timers.json"

# Apps Jarvis may open by name. Add your own: name -> URI, URL or program.
APPS = {
    "apple music": "shell:AppsFolder\\AppleInc.AppleMusicWin_nzyj5cx40ttqa!App",
    "spotify": "spotify:",
    "chrome": "https://www.google.com",
    "youtube": "https://www.youtube.com",
    "gmail": "https://mail.google.com",
    "calendar": "https://calendar.google.com",
    "claude": "https://claude.ai",
    "chatgpt": "https://chatgpt.com",
    "discord": "discord:",
    "calculator": "calc.exe",
    "notepad": "notepad.exe",
    "file explorer": "explorer.exe",
    "settings": "ms-settings:",
}


# ------------------------------------------------------------- basics --
def get_time() -> str:
    return dt.datetime.now().strftime("%A, %B %d %Y, %I:%M %p")


def get_weather(location: str) -> str:
    geo = requests.get(
        "https://geocoding-api.open-meteo.com/v1/search",
        params={"name": location, "count": 1}, timeout=10,
    ).json()
    if not geo.get("results"):
        return f"Couldn't find a place called {location}."
    place = geo["results"][0]
    wx = requests.get(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": place["latitude"], "longitude": place["longitude"],
            "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m",
            "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            "temperature_unit": "fahrenheit", "wind_speed_unit": "mph",
            "forecast_days": 2, "timezone": "auto",
        }, timeout=10,
    ).json()
    return json.dumps({"place": f"{place['name']}, {place.get('admin1', '')}",
                       "current": wx.get("current"), "daily": wx.get("daily")})


# ------------------------------------------------------------ computer --
def open_app(name: str) -> str:
    """Open anything: a nickname, a built-in shortcut (gmail, youtube...), or any installed app/game."""
    import apps

    key = name.lower().strip().removeprefix("the ").removeprefix("my ").strip()
    key = apps.aliases().get(key, key)
    target = APPS.get(key.lower())
    if target:
        os.startfile(target)
        return f"Opened {key}."
    return apps.open_installed(key)


def learn_nickname(nickname: str, app_name: str) -> str:
    import apps

    if app_name.lower().strip() in APPS:  # e.g. "my email" -> gmail
        al = apps.aliases()
        al[nickname.lower().strip().removeprefix("the ").removeprefix("my ").strip()] = app_name.lower().strip()
        apps.ALIASES.write_text(json.dumps(al, indent=2), encoding="utf-8")
        return f"Got it: '{nickname}' now means {app_name}."
    return apps.learn_nickname(nickname, app_name)


def open_website(url: str) -> str:
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    if urllib.parse.urlparse(url).scheme not in ("http", "https"):
        return "I can only open web addresses."
    os.startfile(url)
    return f"Opened {url}."


def search_youtube(query: str) -> str:
    os.startfile("https://www.youtube.com/results?search_query=" + urllib.parse.quote(query))
    return f"Searching YouTube for {query}."


def spotify_search(query: str) -> str:
    os.startfile("spotify:search:" + urllib.parse.quote(query))
    return f"Opened Spotify search for {query}. The user may need to press play."


_KEYS = {
    "play_pause": 0xB3, "next": 0xB0, "previous": 0xB1,
    "volume_up": 0xAF, "volume_down": 0xAE, "mute": 0xAD,
}


def media_control(action: str, steps: int = 1) -> str:
    key = _KEYS.get(action)
    if key is None:
        return f"Unknown action. Use one of: {', '.join(_KEYS)}."
    steps = max(1, min(int(steps), 50)) if action.startswith("volume") else 1
    for _ in range(steps):  # each volume step is about 2%
        ctypes.windll.user32.keybd_event(key, 0, 0, 0)
        ctypes.windll.user32.keybd_event(key, 0, 2, 0)
    return f"Done: {action}" + (f" x{steps}" if steps > 1 else "")


def set_timer(minutes: float, label: str = "timer") -> str:
    # Timers go in a file that jarvis.py watches, so they still fire when a tool
    # runs inside a short-lived Claude Code or Codex process.
    due = time.time() + max(1, float(minutes) * 60)
    with _timer_lock:
        timers = _load_timers()
        timers.append({"due": due, "label": label})
        TIMERS_FILE.write_text(json.dumps(timers), encoding="utf-8")
    return f"Timer set for {minutes:g} minutes ({label})."


_timer_lock = threading.Lock()


def _load_timers() -> list[dict]:
    try:
        return json.loads(TIMERS_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def pop_due_timers() -> list[str]:
    """Called by jarvis.py: return labels of timers that are done and remove them."""
    with _timer_lock:
        timers = _load_timers()
        now = time.time()
        due = [t["label"] for t in timers if t["due"] <= now]
        if due:
            TIMERS_FILE.write_text(json.dumps([t for t in timers if t["due"] > now]), encoding="utf-8")
        return due


# -------------------------------------------------------------- memory --
def load_memory() -> list[str]:
    try:
        return json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def remember(fact: str) -> str:
    facts = load_memory()
    if fact not in facts:
        facts.append(fact)
        MEMORY_FILE.write_text(json.dumps(facts, indent=2), encoding="utf-8")
    return "Saved."


def forget(fact_contains: str) -> str:
    facts = load_memory()
    kept = [f for f in facts if fact_contains.lower() not in f.lower()]
    MEMORY_FILE.write_text(json.dumps(kept, indent=2), encoding="utf-8")
    return f"Forgot {len(facts) - len(kept)} item(s)."


# -------------------------------------------------------------- lights --
COLORS = {
    "red": (255, 0, 0), "orange": (255, 120, 0), "yellow": (255, 210, 0),
    "green": (0, 255, 0), "blue": (0, 60, 255), "purple": (140, 0, 255),
    "pink": (255, 60, 150), "cyan": (0, 255, 255), "white": (255, 255, 255),
}


def _bulbs(name: str):
    import tinytuya

    if not LIGHTS_FILE.exists():
        raise RuntimeError("Lights aren't set up yet. Run: python -m tinytuya wizard")
    devices = json.loads(LIGHTS_FILE.read_text(encoding="utf-8"))
    name = name.lower().strip()
    picked = [d for d in devices if name in ("all", "everything", "lights")
              or name in d.get("name", "").lower()]
    if not picked:
        raise RuntimeError("No light matches that name. Lights: "
                           + ", ".join(d.get("name", "?") for d in devices))
    for d in picked:
        if d.get("ip") and d.get("version"):
            bulb = tinytuya.BulbDevice(d["id"], address=d["ip"], local_key=d["key"],
                                       version=float(d["version"]))
        else:  # not seen on Wi-Fi during setup: find it (and its version) now
            bulb = tinytuya.BulbDevice(d["id"], address="Auto", local_key=d["key"])
        bulb.set_socketTimeout(3)
        yield d.get("name", d["id"]), bulb


def control_lights(name: str, action: str, value: str = "") -> str:
    results = []
    for label, bulb in _bulbs(name):
        if action == "on":
            r = bulb.turn_on()
        elif action == "off":
            r = bulb.turn_off()
        elif action == "brightness":
            r = bulb.set_brightness_percentage(max(1, min(int(float(value)), 100)))
        elif action == "color":
            rgb = COLORS.get(value.lower())
            if rgb is None:
                return f"I know these colors: {', '.join(COLORS)}."
            r = bulb.set_white_percentage(100, 50) if value.lower() == "white" else bulb.set_colour(*rgb)
        else:
            return "Action must be on, off, brightness or color."
        ok = not (isinstance(r, dict) and r.get("Error"))
        results.append(f"{label}: {'ok' if ok else r.get('Error')}")
    return "; ".join(results)


def list_lights() -> str:
    if not LIGHTS_FILE.exists():
        return "Lights aren't set up yet."
    return ", ".join(d.get("name", "?") for d in json.loads(LIGHTS_FILE.read_text(encoding="utf-8")))


# ---------------------------------------------------------------- updates --
def check_for_updates() -> str:
    import updater

    return updater.check()


def update_jarvis() -> str:
    import updater

    if not updater.update_available():
        status = updater.check()
        if not updater.update_available():
            return status
    return updater.start_update_in_background()


def set_up_new_features() -> str:
    import new_features

    return new_features.open_window()


def jarvis_version() -> str:
    import updater

    return f"Jarvis version {updater.local()['version']}."


def jarvis_stats(hours: float = 24) -> str:
    import metrics

    return metrics.summary(hours)


def set_input_mode(mode: str, read_aloud: bool | None = None) -> str:
    import hud

    mode = (mode or "").lower().strip()
    if mode not in ("voice", "text"):
        return "Mode must be 'voice' or 'text'."
    return hud.set_input(mode, read_aloud)


def edit_video(request: str, title: str = "") -> str:
    import editor

    return editor.start(request, title)


def revise_video_edit(changes: str, title: str = "") -> str:
    import editor

    return editor.revise(changes, title)


def video_edit_preference(preference: str = "", forget: bool = False) -> str:
    import editor

    return editor.remember(preference, forget)


def video_edit_status() -> str:
    import editor

    return editor.status()


def review_video_edit(open_what: str = "video", title: str = "") -> str:
    import editor

    return editor.review(open_what, title)


def stop_video_edit() -> str:
    import editor

    return editor.stop()


def start_coding(project: str, new_session: bool = False, tool: str = "") -> str:
    import coder

    return coder.start_coding(project, new_session, tool)


def stop_coding() -> str:
    import coder

    return coder.stop_coding()


def show_claude_code() -> str:
    import coder

    return coder.show_live() if coder.active() else "Code mode isn't on, so there's nothing running to show."


def open_claude_terminal(project: str, tool: str = "") -> str:
    import coder

    return coder.open_claude_terminal(project, tool)


def clip_that() -> str:
    import clips

    return clips.save()


def instant_replay_status() -> str:
    import clips

    state = clips.ensure_on()
    return {"on": "NVIDIA Instant Replay is on.", "turned on": "Instant Replay was off; I've turned it on."}.get(
        state, f"Instant Replay isn't on: {state}.")


# --------------------------------------------------------------- registry --
def _s(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


TOOLS = [
    (get_time, "Get the current local date and time.", _s({}, [])),
    (get_weather, "Current weather and today/tomorrow forecast for a place (Fahrenheit).",
     _s({"location": {"type": "string", "description": "City name, e.g. Austin"}}, ["location"])),
    (open_app, "Open any installed app or game (Start menu, Steam, Store apps, desktop shortcuts), a nickname "
     "the user taught you, or one of these sites: " + ", ".join(APPS) + ". If it says it's unsure or can't "
     "find it, ask the user, then save their answer with learn_nickname so you know next time.",
     _s({"name": {"type": "string"}}, ["name"])),
    (learn_nickname, "Remember that a word or phrase the user uses means a specific app, e.g. "
     "'the game' = 'Rocket League' or 'my email' = 'gmail'. Use the app's real name.",
     _s({"nickname": {"type": "string"}, "app_name": {"type": "string"}}, ["nickname", "app_name"])),
    (forget_nickname, "Forget a nickname the user taught you.",
     _s({"nickname": {"type": "string"}}, ["nickname"])),
    (search_apps, "Search the user's installed apps and games by name (to answer 'do I have X?' or "
     "to find the exact name).", _s({"query": {"type": "string"}}, ["query"])),
    (rescan_apps, "Re-scan the PC for installed apps and games (after the user installs something).",
     _s({}, [])),
    # Keeping Jarvis itself up to date
    (check_for_updates, "Check whether a newer version of Jarvis is available.", _s({}, [])),
    (update_jarvis, "Download and install the newest Jarvis, then restart. Only when the user asks you to "
     "update. Their settings and everything you've learned are kept.", _s({}, [])),
    (set_up_new_features, "Open the window with setup questions for features that came with an update (video "
     "editing, the user's voice in game clips). Use when they ask to set up the new features, or one of these.",
     _s({}, [])),
    (jarvis_version, "Say which version of Jarvis this is.", _s({}, [])),
    (jarvis_stats, "How fast Jarvis has been answering and how much CPU/memory it (and the local brain) uses. "
     "Summarise the key numbers briefly when speaking.",
     _s({"hours": {"type": "number", "description": "How far back, default 24"}}, [])),
    (set_input_mode, "Switch between voice mode (wake word and microphone) and text mode (the user types on "
     "the on-screen display; the microphone turns off). read_aloud: in text mode, also speak replies.",
     _s({"mode": {"type": "string", "enum": ["voice", "text"]},
         "read_aloud": {"type": "boolean", "description": "Text mode only; leave out to keep the current choice"}},
        ["mode"])),
    (edit_video, "Start editing a video in the background with FilmCraft (takes minutes; Jarvis tells the user "
     "when it's ready). Use for any request to edit, cut, trim or make a highlight, montage or clip from their "
     "videos or game captures. First make sure you know which games or clips, and roughly how long or what kind of "
     "video: if they left either open, ask ONE short question covering what's missing (like 'All your games or "
     "just Rocket League, and about how long?') and call this once they've answered. Don't ask if they said it "
     "already, or told you to decide. request: everything they said about the edit, answers included, in their "
     "own words; don't add wishes of your own. Say only that you've started; don't promise details.",
     _s({"request": {"type": "string"},
         "title": {"type": "string", "description": "a short name for it, 2-4 words, e.g. 'Rocket League Goals'"}},
        ["request", "title"])),
    (revise_video_edit, "Changes to a finished video edit after the user reviewed it ('make the intro shorter', "
     "'add a title', 'use the other goal'). Makes a new version and keeps the old one. If what they say would "
     "also go for other edits ('no menus'), save it with video_edit_preference too.",
     _s({"changes": {"type": "string", "description": "the changes, in the user's own words, without adding to "
                     "them: 'remove the audio' isn't 'cut that part out'"},
         "title": {"type": "string", "description": "which edit, if they name one; leave out for the latest"}},
        ["changes"])),
    (video_edit_preference, "Remember how the user likes all their video edits ('never show menus', 'only big "
     "goals and saves'), or forget one. With no preference: lists them. Only for things meant for every edit.",
     _s({"preference": {"type": "string"}, "forget": {"type": "boolean"}}, [])),
    (video_edit_status, "How the current or latest video edit is going.", _s({}, [])),
    (review_video_edit, "Show the latest finished video edit: open_what 'video' plays it, 'project' opens it in "
     "FilmCraft to adjust by hand, 'folder' opens its folder.",
     _s({"open_what": {"type": "string", "enum": ["video", "project", "folder"]},
         "title": {"type": "string", "description": "which edit, if they name one; leave out for the latest"}}, [])),
    (stop_video_edit, "Stop the video edit that's in progress.", _s({}, [])),
    (start_coding, "Turn on code mode: from now on what the user says is passed to Claude Code or Codex, which "
     "edits code in that project folder (it opens in VS Code, with a live view of the work). Use this whenever "
     "the user wants to code, or to open / start / use Claude Code or Codex (a 'session' or 'terminal') in a "
     "project, or to switch code mode to another project. project: the project's name as the user said it, or a "
     "folder path. new_session: true for a fresh conversation. tool: 'codex' or 'claude' if they named one.",
     _s({"project": {"type": "string"}, "new_session": {"type": "boolean"},
         "tool": {"type": "string", "enum": ["claude", "codex", ""]}}, ["project"])),
    (stop_coding, "Turn code mode off.", _s({}, [])),
    (show_claude_code, "In code mode: open the live view window showing what Claude Code is doing.", _s({}, [])),
    (open_claude_terminal, "Only when the user says they want to type into Claude Code or Codex THEMSELVES: open "
     "a plain interactive terminal session in a project folder. Jarvis can't pass anything into it. For "
     "'open a Codex session', 'start Claude Code on X' etc., use start_coding instead. tool: 'codex' or 'claude'.",
     _s({"project": {"type": "string"}, "tool": {"type": "string", "enum": ["claude", "codex", ""]}},
        ["project"])),
    (clip_that, "Save a clip of the last stretch of gameplay with NVIDIA Instant Replay ('clip that', "
     "'save a clip', 'grab a replay of that'). Say only the short result.", _s({}, [])),
    (instant_replay_status, "Check NVIDIA Instant Replay is on (turns it on if it's off).", _s({}, [])),
    # Routines the user builds by talking
    (create_routine, "Create (or replace) a routine: a name the user says to open several apps at once, "
     "e.g. name 'homework', apps ['Google Docs', 'Spotify']. Website addresses can go in apps_to_open too "
     "(full URLs, each opens in its own Chrome window), so put specific pages in the routine itself. "
     "Confirm the app list with the user first.",
     _s({"name": {"type": "string"}, "apps_to_open": {"type": "array", "items": {"type": "string"}},
         "keywords": {"type": "array", "items": {"type": "string"},
                      "description": "other words that should also start it"}}, ["name", "apps_to_open"])),
    (add_to_routine, "Add one app, or one website address (opens in its own Chrome window), to an existing routine.",
     _s({"name": {"type": "string"}, "app_name": {"type": "string"}}, ["name", "app_name"])),
    (remove_from_routine, "Remove one app from an existing routine.",
     _s({"name": {"type": "string"}, "app_name": {"type": "string"}}, ["name", "app_name"])),
    (delete_routine, "Delete a routine. Only when the user clearly asks to delete it.",
     _s({"name": {"type": "string"}}, ["name"])),
    (list_routines, "List the user's routines and what each one opens.", _s({}, [])),
    (open_website, "Open a website in the browser.",
     _s({"url": {"type": "string"}}, ["url"])),
    (search_youtube, "Search YouTube in the browser.",
     _s({"query": {"type": "string"}}, ["query"])),
    (spotify_search, "Open Spotify search. Only use this when the user specifically says Spotify; "
     "otherwise use play_music (Apple Music).",
     _s({"query": {"type": "string"}}, ["query"])),
    (media_control, "Control media playback and system volume. Each volume step is about 2 percent.",
     _s({"action": {"type": "string", "enum": list(_KEYS)},
         "steps": {"type": "integer", "description": "Volume steps, default 1"}}, ["action"])),
    (set_timer, "Set a spoken timer or reminder.",
     _s({"minutes": {"type": "number"}, "label": {"type": "string"}}, ["minutes"])),
    (remember, "Save a lasting fact about the user (name, preferences, routines).",
     _s({"fact": {"type": "string"}}, ["fact"])),
    (forget, "Delete saved facts containing this text.",
     _s({"fact_contains": {"type": "string"}}, ["fact_contains"])),
    (control_lights, "Control the user's smart lights. name is a light name, part of one, or 'all'. "
     "For brightness, value is 1-100. For color, value is a color name: " + ", ".join(COLORS),
     _s({"name": {"type": "string"}, "action": {"type": "string", "enum": ["on", "off", "brightness", "color"]},
         "value": {"type": "string"}}, ["name", "action"])),
    (list_lights, "List the names of the user's smart lights.", _s({}, [])),
    # Windows on the user's screens
    (list_windows, "List the windows that are open right now (app and title).", _s({}, [])),
    (window_action, "Close, minimize, maximize, restore or focus windows. target is an app name "
     "('chrome', 'vs code', 'discord', 'steam', 'apple music'), words from a window's title, or a routine "
     "name ('school', 'games') to act on everything that routine opened. Closing is like clicking X, so "
     "apps can still ask to save. If unsure which window the user means, call list_windows first.",
     _s({"target": {"type": "string"},
         "action": {"type": "string", "enum": ["close", "minimize", "maximize", "restore", "focus"]}},
        ["target", "action"])),
    # Apple Music (the user's main music app)
    (play_music, "Play music on Apple Music. kind='song' for a specific song, 'album' for an album, "
     "'artist' to just play an artist. Put the artist in the query when you know it.",
     _s({"query": {"type": "string", "description": "e.g. 'Here Comes the Sun Beatles'"},
         "kind": {"type": "string", "enum": ["song", "album", "artist"]}}, ["query", "kind"])),
    (play_playlist, "Play one of the user's own Apple Music playlists by name.",
     _s({"name": {"type": "string"}}, ["name"])),
    (list_playlists, "List the user's Apple Music playlists.", _s({}, [])),
    (now_playing, "Say what song is playing right now (title, artist, album).", _s({}, [])),
    (music_control, "Play, pause, skip to next or go to previous track in the music app.",
     _s({"action": {"type": "string", "enum": ["play", "pause", "next", "previous"]}}, ["action"])),
]
FUNCTIONS = {f.__name__: f for f, _, _ in TOOLS}


def log_activity(name: str, args: dict) -> None:
    """Show a short line in the HUD's activity log."""
    try:
        import hud

        detail = next((str(v) for v in args.values() if isinstance(v, str) and v), "")
        hud.activity(name.replace("_", " ").capitalize() + (f" · {detail[:40]}" if detail else ""))
    except Exception:
        pass


def run_tool(name: str, args: dict) -> str:
    fn = FUNCTIONS.get(name)
    if fn is None:
        return f"Unknown tool {name}."
    print(f"  [tool] {name}({', '.join(f'{k}={v!r}' for k, v in args.items())})", file=sys.stderr)
    log_activity(name, args)
    try:
        return str(fn(**args))
    except Exception as e:
        return f"Error: {e}"
