"""Sets up features that came with an update and need something from the user (a setting to switch on, a program
to install). Jarvis opens it by itself once after such an update; it can be run again any time:

    Set up new features.bat        or say "set up the new features"
    python new_features.py --all   ask about everything again, also what's already set up

To add one: write a step below and put it in FEATURES. Copies that haven't been asked about it yet will be.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]  # the Jarvis folder
sys.path[:0] = [str(HERE / d) for d in ("core", "features", "installer") if str(HERE / d) not in sys.path]
STATE = HERE / "data" / "new_features.json"
ENV = HERE / ".env"
MAX_REMINDERS = 2


def _state() -> dict:
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(**changes) -> None:
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps({**_state(), **changes}, indent=2), encoding="utf-8")


def set_env(key: str, value: str) -> None:
    """Change one setting in .env and leave every other line as it is."""
    text = ENV.read_text(encoding="utf-8") if ENV.exists() else ""
    line = f"{key}={value}"
    text, n = re.subn(rf"(?m)^{re.escape(key)}\s*=.*$", lambda _: line, text)
    if not n:
        text += ("" if not text or text.endswith("\n") else "\n") + line + "\n"
    ENV.write_text(text, encoding="utf-8")


# ------------------------------------------------------------------ checks --
def _has_nvidia_app() -> bool:
    return (Path(os.getenv("ProgramFiles", r"C:\Program Files")) / "NVIDIA Corporation" / "NVIDIA App").is_dir()


def _separate_tracks() -> bool:
    """The last thing NVIDIA's own log said about the setting."""
    log = Path(os.getenv("LOCALAPPDATA", "")) / "NVIDIA Corporation" / "NVIDIA Overlay" / "console.log"
    try:
        found = re.findall(r'"separateTracks":\s*(true|false)', log.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return False
    return bool(found) and found[-1] == "true"


# ------------------------------------------------------------------- steps --
# Each asks its questions and returns True if Jarvis has to restart for it.
def step_clips(ui) -> bool:
    import gaming

    ui.title("Your voice in game clips")
    ui.say("Jarvis can edit your game clips now. If NVIDIA records your microphone on its own track, he can mute\n"
           "\"Hey Jarvis, clip that\" without muting the game too.")
    if _separate_tracks():
        ui.say("  ✓ NVIDIA already records separate tracks.")
    elif ui.yes("Set that up now? (about a minute)", True):
        ui.say(f"""
  1. Press {ui.BOLD}Alt+Z{ui.RESET} to open the NVIDIA overlay, and click the gear (settings).
  2. Open {ui.BOLD}Audio{ui.RESET}, and set {ui.BOLD}Audio tracks{ui.RESET} to {ui.BOLD}Separate tracks{ui.RESET}.
  3. Check the microphone there is the one you talk into, and its volume isn't at 0.""")
        input("\n  Press Enter when you've done that... ")
        ui.say("  ✓ NVIDIA says it's on." if _separate_tracks() else
               "  I can't see the change in NVIDIA's log. If you did switch it on, you're fine.")
    if not os.path.isfile(gaming.BROADCAST):
        return False
    ui.say("\nYou have NVIDIA Broadcast. If your clips use its microphone, they record silence whenever Broadcast\n"
           "isn't running. Jarvis can start it for you when you open a game.")
    on = ui.yes("Do your clips use the microphone called \"NVIDIA Broadcast\"?", False)
    set_env("BROADCAST_IN_GAMES", "on" if on else "off")
    ui.say("  ✓ Jarvis will keep Broadcast running while you play." if on else "  Okay, Jarvis leaves Broadcast alone.")
    return True


def step_editing(ui) -> bool:
    import editor

    ui.title("Video editing")
    ui.say("Say \"edit my Rocket League clips into a one minute highlight\" and Jarvis makes the video in the\n"
           "background, then tells you when it's ready. Your own videos are never changed.\n"
           "It needs FilmCraft (free) and Claude Code (needs a Claude Pro or Max subscription).")
    if not ui.yes("Set up video editing now?", True):
        return False
    restart = False

    if editor.cli():
        ui.say("  ✓ FilmCraft is installed.")
    else:
        import webbrowser

        ui.say("\nFilmCraft's page is opening. Download it, install it, then come back here.")
        webbrowser.open("https://getartcraft.com")
        input("  Press Enter when it's installed... ")
        if editor.cli():
            ui.say("  ✓ Found it.")
        else:
            path = ui.ask("  I can't find it. Paste the folder you installed it in (or press Enter to skip)").strip('" ')
            exe = Path(path) / "filmcraft-cli.exe" if path else None
            if exe and exe.is_file():
                set_env("FILMCRAFT_CLI", str(exe))
                restart = True
                ui.say("  ✓ Found it.")
            else:
                ui.say("  Still not found, so editing won't work yet. Run this again once FilmCraft is installed.")

    if shutil.which("claude"):
        ui.say("  ✓ Claude Code is installed.")
    elif ui.yes("\nClaude Code isn't installed. Install it and sign in now?", True):
        ui.install_claude()
        restart = True  # so Jarvis sees the new command

    from importlib.util import find_spec

    if find_spec("faster_whisper"):
        ui.say("  ✓ Jarvis can hear what's said in your videos.")
    elif ui.yes("\nLet Jarvis hear what's said in your videos? It finds the good moments and his own name.\n"
                "Free, runs on this PC, about 300 MB", True):
        ui.say("  Installing...")
        done = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check",
                               "faster-whisper"]).returncode == 0
        ui.say("  ✓ Installed. The rest downloads with your first edit." if done else
               "  That didn't work. Check your internet connection and run this again later.")
        restart = restart or done

    folders = "; ".join(str(f) for f in editor.video_folders()) or "nowhere yet"
    ui.say(f"\nJarvis looks for your videos in: {folders}")
    more = ui.ask("If your clips are in another folder, paste it here (or press Enter)").strip('" ')
    if more and Path(more).is_dir():
        old = [str(f) for f in editor.video_folders()]
        set_env("VIDEO_FOLDERS", ";".join(old + [more]))
        restart = True
        ui.say("  ✓ Added.")
    elif more:
        ui.say("  That folder doesn't exist, so I left it as it was.")
    return restart


# name, what to call it out loud, does this PC need it, the step
FEATURES = [
    ("clip_audio", "your voice in game clips", _has_nvidia_app, step_clips),
    ("video_editing", "video editing", lambda: True, step_editing),
]


# -------------------------------------------------------- used by Jarvis --
def pending() -> list[tuple]:
    """What this PC hasn't been asked about yet."""
    done = _state().get("done", [])
    return [f for f in FEATURES if f[0] not in done and f[2]()]


def _names(features: list[tuple]) -> str:
    names = [f[1] for f in features]
    return " and ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)


def news() -> str:
    """For when Jarvis has just started: what to say if there's something to set up he hasn't brought up yet
    ("" if not)."""
    todo = pending()
    if not todo or set(f[0] for f in todo) <= set(_state().get("offered", [])):
        return ""
    import gaming

    when = "will open on your PC when you're done playing" if gaming.running() else "is opening on your PC"
    return (f"There's something new to set up: {_names(todo)}. A window with a few questions {when}. "
            "You can also do it later: just say, set up the new features.")


def offered() -> None:
    _save(offered=sorted({*_state().get("offered", []), *(f[0] for f in pending())}), reminders=0, at=time.time())


def reminder() -> str:
    """For the first wake-up after a start, if the window was closed without answering. Only a couple of times."""
    state, todo = _state(), pending()
    if not todo or state.get("reminders", 0) >= MAX_REMINDERS or time.time() - state.get("at", time.time()) < 3600:
        return ""
    _save(reminders=state.get("reminders", 0) + 1)
    return f"You can still set up {_names(todo)}; say 'set up the new features' whenever you like."


def open_window() -> str:
    """The questions, in a window of their own."""
    import updater

    subprocess.Popen([updater._python(), str(HERE / "jarvis.py"), "features", "--pause"], cwd=HERE,
                     creationflags=0x00000010)  # CREATE_NEW_CONSOLE
    return "I've opened a window with a few questions."


# --------------------------------------------------------------- the window --
def run(everything: bool = False) -> bool:
    """Ask about each new feature. Returns True if Jarvis has to restart."""
    import setup as ui

    if ENV.exists():
        for key, value in ui.read_env().items():
            os.environ.setdefault(key, value)
    todo = [f for f in FEATURES if f[2]()] if everything else pending()
    restart = False
    for name, _, _, step in todo:
        restart = step(ui) or restart
        _save(done=sorted({*_state().get("done", []), name}))  # after each, so closing the window keeps the answers
    return restart


def main() -> None:
    import setup as ui

    everything = "--all" in sys.argv or not pending()
    ui.say(f"{ui.CYAN}{ui.BOLD}\n   J A R V I S   new features{ui.RESET}\n"
           "   A few quick questions. Press Enter to accept the answer in [brackets].")
    if run(everything):
        ui.say("\nRestarting Jarvis so it picks this up...")
        for what in ("stop", "start"):
            subprocess.run([sys.executable, str(HERE / "startup.py"), what])
    ui.say("\nAll done. To change this later, double-click \"Set up new features.bat\".")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nStopped. Double-click \"Set up new features.bat\" to carry on.")
    except Exception as e:
        print(f"\nSomething went wrong: {e}\nDouble-click \"Set up new features.bat\" to try again.")
    if "--pause" in sys.argv:  # Jarvis opened this window: don't let it vanish
        try:
            input("\nPress Enter to close this window. ")
        except (KeyboardInterrupt, EOFError):
            pass
