"""Video editing: Jarvis hands a request like "make a 60 second highlight from today's Rocket League clips"
to Claude Code, which edits it in FilmCraft (free, open source) in the background, with no window.

    "edit my last Rocket League clips into a 1 minute highlight with fast cuts" -> starts a job
    (Jarvis says it's on it; you can carry on)
    ... when it's done, Jarvis says so (and DMs you on Discord) and asks if you want to review it
    "yes"                              -> opens the video
    "make the intro shorter"           -> another pass, saved as v2 (v1 stays)
    "open it in FilmCraft"             -> the project, to fine tune by hand
    "how's the edit going?" / "stop the edit"
    "never put menus in my edits"      -> remembered for every edit after this

Claude has to look at a clip before it can use it, and when the video is finished a second, fresh Claude
watches it against what you asked for. Problems go back to be fixed before you hear that it's ready.
(The looking and listening is in editor_library.py and editor_audio.py.)

How it stays safe:
  - Your videos are only read. Everything the job makes goes in its own folder, in Videos\\Jarvis Edits.
  - editor_hook.py checks every FilmCraft step: saving and exporting only inside that folder, importing
    only existing files from your video folders, and nothing that moves or replaces media.
  - Claude Code gets FilmCraft's tools and nothing else (no shell, no files, no internet).
  - It uses your Claude plan through the `claude` command, like the Claude brain (no API key).

Settings (.env): FILMCRAFT_CLI (if it's not in the usual place), VIDEO_FOLDERS (where your clips are,
separated by ;), EDITS_FOLDER, EDITOR_MODEL (default sonnet), EDITOR_MAX_MINUTES (default 45).
"""

import base64
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import editor_library as library
import home

HERE = Path(__file__).parent.resolve()
STATE = home.DATA / "editor_state.json"
PREFERENCES = home.DATA / "editor_preferences.json"
NO_WINDOW = 0x08000000
IN_BACKGROUND = 0x00004000  # below-normal priority, so an edit doesn't slow down a game
MAX_FIXES = 2  # times a finished video goes back to be fixed before the user gets it anyway
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mxf"}
MAX_SOURCES = 80
HOME = Path(os.path.expanduser("~"))

_lock = threading.Lock()
_proc: subprocess.Popen | None = None
_active: str | None = None  # the id of the job being worked on (also between Claude's turns)
_cancelled = False
_heard: list[tuple[float, str, str]] = []  # the user's last messages to Jarvis: (time, where, text)
on_done = None  # set by Jarvis: fn(job) when a job finishes (speak, Discord, ask to review)


# ---------------------------------------------------------------- setup --
def cli() -> str | None:
    """filmcraft-cli.exe: from FILMCRAFT_CLI, the usual install folders, or PATH."""
    candidates = [os.getenv("FILMCRAFT_CLI", "")]
    for base in (os.getenv("ProgramFiles", r"C:\Program Files"), os.getenv("LOCALAPPDATA", "") + r"\Programs"):
        candidates.append(os.path.join(base, "ArtCraft", "FilmCraft", "filmcraft-cli.exe"))
    candidates.append(shutil.which("filmcraft-cli") or "")
    return next((c for c in candidates if c and os.path.isfile(c)), None)


def app() -> str | None:
    c = cli()
    exe = c and os.path.join(os.path.dirname(c), "filmcraft.exe")
    return exe if exe and os.path.isfile(exe) else None


def video_folders() -> list[Path]:
    raw = os.getenv("VIDEO_FOLDERS", "").strip()
    folders = [Path(os.path.expandvars(os.path.expanduser(f.strip()))) for f in raw.split(";") if f.strip()] \
        if raw else [HOME / "Videos"]
    return [f.resolve() for f in folders if f.is_dir()]


def edits_folder() -> Path:
    raw = os.getenv("EDITS_FOLDER", "").strip()
    return Path(os.path.expandvars(os.path.expanduser(raw))) if raw else HOME / "Videos" / "Jarvis Edits"


def sources() -> list[dict]:
    """The newest videos in your video folders (not Jarvis's own edits)."""
    edits = edits_folder().resolve()
    found = []
    for folder in video_folders():
        for p in folder.rglob("*"):
            try:
                if p.suffix.lower() in VIDEO_EXT and p.is_file() and not p.resolve().is_relative_to(edits):
                    st = p.stat()
                    found.append({"path": str(p), "modified": st.st_mtime, "mb": round(st.st_size / 1e6, 1)})
            except OSError:
                continue
    found.sort(key=lambda f: f["modified"], reverse=True)
    return found[:MAX_SOURCES]


# ---------------------------------------------------------------- state --
def _load() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {"jobs": []}


def _save(state: dict) -> None:
    state["jobs"] = state.get("jobs", [])[-30:]
    STATE.write_text(json.dumps(state, indent=1), encoding="utf-8")


def _update(job_id: str, **changes) -> dict:
    with _lock:
        state = _load()
        for j in state["jobs"]:
            if j["id"] == job_id:
                j.update(changes)
                _save(state)
                return j
    return {}


def latest() -> dict | None:
    """The edit worked on most recently (a change to an old one makes it the latest again)."""
    return max(_load().get("jobs", []), key=lambda j: j.get("started", 0), default=None)


def running() -> dict | None:
    return next((j for j in _load().get("jobs", []) if j["id"] == _active), None) if _active else None


def find(title: str = "") -> dict | None:
    """The edit the user means: by its name if they gave one, else the latest."""
    jobs = sorted(_load().get("jobs", []), key=lambda j: j.get("started", 0), reverse=True)
    want = set(re.findall(r"\w+", title.lower())) - {"the", "my", "edit", "video", "one", "a"}
    if not want:
        return jobs[0] if jobs else None

    def score(j):
        have = set(re.findall(r"\w+", j["title"].lower()))
        hits = sum(1 for w in want if difflib.get_close_matches(w, have, 1, 0.8))
        return hits / len(want)

    best = max(jobs, key=score, default=None)  # the newest wins a tie
    return best if best and score(best) >= 0.5 else None


def _which(title: str) -> str:
    names = list(dict.fromkeys(j["title"] for j in reversed(_load().get("jobs", []))))[:5]
    return f"I don't have an edit called {title}. The recent ones are: {', '.join(names) or 'none yet'}."


# ------------------------------------------------- the user's own words --
def heard(text: str, where: str = "here") -> None:
    """Jarvis calls this with every message, so an edit can work from what was really said."""
    text = re.sub(r"^\(Jarvis just .*?\)\s*", "", text.strip())  # Jarvis's own note to the brain
    _heard.append((time.time(), where, text[:1000]))
    del _heard[:-12]


def _said() -> list[str]:
    """The last few minutes of the conversation the request came from (the user's side)."""
    if not _heard:
        return []
    where = _heard[-1][1]
    return [t for at, w, t in _heard if w == where and time.time() - at < 300][-4:]


def preferences() -> list[str]:
    try:
        return json.loads(PREFERENCES.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return []


def remember(preference: str, forget: bool = False) -> str:
    """Something to stick to in every edit ("no menus"), or to stop sticking to."""
    preference = preference.strip()[:200]
    have = preferences()
    if not preference:
        return "Your editing preferences: " + ("; ".join(have) or "none yet") + "."
    close = difflib.get_close_matches(preference.lower(), [p.lower() for p in have], 1, 0.6)
    if forget:
        if not close:
            return "I don't have that preference. " + ("I have: " + "; ".join(have) if have else "There are none yet.")
        have = [p for p in have if p.lower() != close[0]]
    elif preference.lower() not in [p.lower() for p in have]:
        have = (have + [preference])[-20:]
    PREFERENCES.write_text(json.dumps(have, indent=1), encoding="utf-8")
    return "Okay, I won't stick to that anymore." if forget else "Got it, I'll do that in every edit."


# --------------------------------------------------------------- talking --
def _activity(text: str) -> None:
    try:
        import hud

        hud.activity(text[:60])
    except Exception:
        pass


def _slug(text: str) -> str:
    words = re.sub(r"[^\w\s-]", "", text).split()
    skip = {"a", "an", "the", "my", "me", "of", "from", "into", "to", "and", "with", "please", "make", "edit",
            "can", "you", "could", "video", "clips", "clip", "most", "recent", "latest", "second", "seconds",
            "minute", "minutes", "captures", "capture", "gameplay", "some", "few", "between", "best", "quick"}
    keep = [w for w in words if w.lower() not in skip and not w.isdigit()][:4] or ["Edit"]
    return " ".join(keep).title()[:40]


def _describe(name: str, inp: dict) -> str | None:
    """A short line for the display about what the editor is doing."""
    name = name.split("__")[-1]
    if name == "media_import":
        return f"Editing · importing {len(inp.get('paths') or [])} clip(s)"
    if name == "clip_notes":
        return f"Editing · listening to {len(inp.get('paths') or [])} clip(s)"
    if name == "look_at_clip":
        return f"Editing · watching {Path(str(inp.get('path', ''))).stem[:34]}"
    if name == "listen_closely":
        return "Editing · listening closely"
    if name in ("render_frame", "render_preview"):
        return f"Editing · looking at {float(inp.get('seconds') or 0):.0f} s"
    if name == "command_batch":
        return f"Editing · {len(inp.get('steps') or [])} edits"
    if name == "command_run":
        cid = str(inp.get("id", ""))
        words = {"file.exportMedia": "exporting the video", "file.save": "saving the project",
                 "file.saveAs": "saving the project", "timeline.place": "placing a clip",
                 "timeline.razor": "cutting", "edit.rippleDelete": "cutting", "clip.speedDuration": "speed change",
                 "sequence.applyVideoTransition": "adding a transition", "file.newSequence": "new sequence"}
        return "Editing · " + words.get(cid, cid.split(".")[-1])
    return None


# ----------------------------------------------------------------- prompt --
def _words(said: list[str]) -> str:
    if not said:
        return ""
    lines = "\n".join(f'- "{t}"' for t in said)
    return (f"\nWhat the user actually said to Jarvis, word for word, oldest first (speech recognition can mishear, "
            f"and some of it may be about something else). Where it differs from the above, this counts:\n{lines}\n")


def _tastes() -> str:
    have = preferences()
    return "\nThe user's standing preferences for every edit:\n" + "\n".join(f"- {p}" for p in have) + "\n" if have else ""


def _brief(job: dict) -> str:
    found = sources()
    listing = []
    for s, i in zip(found, library.infos(cli(), [s["path"] for s in found])):
        when = time.strftime("%b %d %Y %H:%M", time.localtime(s["modified"]))
        listing.append(f"- [{i['game']}] {i['seconds'] or 0:.0f} s, {i['width']}x{i['height']}, {when}: {s['path']}")
    title = job["title"]
    return f"""You are a video editor working for the user through their assistant, Jarvis. Edit with
FilmCraft through its tools (an engine with no window). Jarvis's version of the request:

"{job['request']}"
{_words(job.get('said') or [])}{_tastes()}
Today is {time.strftime('%A %B %d %Y, %H:%M')}. Their videos, newest first, with the game in brackets ("Screen
Recording" and "Desktop" usually aren't gameplay):
{chr(10).join(listing) or "(none found)"}

Work folder (yours alone): {job['folder']}

1. Work out what they want: which games, dates and clips, what should happen in them, how long, what style.
   "All my clips" means every game in the list, not just one: look at all of each game's clips and use the best
   of each game, even if one game has weaker moments (keep those short). If they didn't say what to pick, they want
   the best moments: goals, saves, kills, wins, close calls, funny or loud reactions. If they gave no length,
   aim for 45-90 seconds.
2. Go through the clips. Run clip_notes on every clip that could fit, all in one call, then look_at_clip on
   each that could be used. Never leave out clips because they're long: the long recordings (about 75 s) are
   where the good moments are. The user saves one right after something good happened, so look first at the
   last 30 seconds, and just before anyone says "clip that". Clips of a few seconds are often accidental.
3. Choose moments you have seen. For each, use look_at_clip on the 10-16 s around it until you know what
   happens and when; the game's own text ("GOAL", "SCORED!", "EPIC SAVE") is the best proof. A loud sound
   alone proves nothing. Never use menus, pause screens, scoreboards, loading or result screens, replay
   controls, desktops, or stretches where nothing happens, unless they asked for them.
4. Cut so that each moment makes sense: start 3-6 s before it, end 1-2 s after it (keep the reaction), and
   never in the middle of a sentence (clip_notes has the times). After a goal, stop before the replay with the
   scorer's card and "press to skip" starts, unless a great reaction runs over it. Put a strong moment first and the best last.
5. Build it: media_import, file.newSequence, timeline.place (command_list with a filter shows commands and
   params). Make the sequence the size most of the clips have, and run clip.fitToFrame with the ids of all
   video clips of another size: otherwise the picture is cropped.
6. Check with sequence_inspect: only what you want, in order, no gaps, no leftovers.
7. Save the project as "{job['folder']}\\{title}.fcproj", then export H.264 MP4 to
   "{job['folder']}\\{title}.mp4". Save and export only inside the work folder. The originals are read-only:
   never move, relink, replace or delete media.

If they gave a length, be within a couple of seconds of it. To remove or silence a sound, keep the picture:
{MUTING}

Someone else will watch the finished video and compare it with the request, so be thorough rather than quick.
Your last message is read out loud: at most three short, plain sentences, under 50 words (no markdown, file
paths, frame counts or apologies), on what's in the video and any choice they should know about."""


MUTING = """split the clip's audio at both edges (timeline.razor), then clip.audioGain on the middle audio piece
only, mode "set", db -96. That keeps the video's length and picture as they were. Only cut video when they ask
for something to be cut out of the picture or for it to be shorter. Find the exact edges with listen_closely.
If the transcript doesn't have the word they mean, it's probably one of the "sounds with no words" close to
where they say it is: mute all of those between the words before and after. Check by using listen_closely on
the exported video.
A clip with separate audio tracks (clip_notes says so) usually has the game, friends and Jarvis on one and the
user's own microphone on the other; FilmCraft puts each on its own audio track. Use listen_closely with track to
hear which one the sound is on, and mute only that one, so the rest plays on: the tracks are linked, so run
clip.link with just the id of that middle piece first (it unlinks it), or audioGain silences them all."""


def _revision_brief(job: dict, changes: str, version: int) -> str:
    title = job["title"]
    return f"""The user watched the edit and wants changes. Jarvis's version:

"{changes}"
{_words(job.get('said') or [])}{_tastes()}
First open the project (file.open "{job['folder']}\\{title}.fcproj"). Do everything they ask, and leave the
rest as it is. If they're unhappy with the moments you picked, choose again: go back through all the clips that
fit, with clip_notes and look_at_clip, and only use moments you've seen happen. Menus, scoreboards and quiet
stretches stay out. Clips whose size differs from the sequence need clip.fitToFrame.

To remove or silence a sound, keep the picture: {MUTING}

Then save the project again under the same name and export to "{job['folder']}\\{title} v{version}.mp4". Earlier
versions stay as they are. End with at most two short plain sentences, under 40 words, on what you changed."""


def _fix_brief(job: dict, problems: list[str], target: Path) -> str:
    return f"""Before the user sees it, someone watched the finished video, and it isn't right yet:

{chr(10).join(f"- {p}" for p in problems)}

Fix these in the same project (use look_at_clip and listen_closely to be sure; if one of them is mistaken,
leave that as it is). Save the project again, and export to "{target}" (that name is free again).
The user hasn't seen the earlier attempt, so end with the same kind of message as before, about the finished
video and not about these fixes."""


# ------------------------------------------------------------------ jobs --
def _forward(action: str, **args) -> str | None:
    """Tools run in a short-lived helper process: jobs must live in the main Jarvis, so pass it on."""
    import hud

    if hud._server is not None:
        return None
    import urllib.request

    try:
        token = hud.TOKEN_FILE.read_text(encoding="utf-8").strip()
        req = urllib.request.Request(f"http://127.0.0.1:{hud.PORT}/editor", method="POST",
                                     data=json.dumps({"action": action, **args}).encode(),
                                     headers={"X-Jarvis-Token": token, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read()).get("text", "")
    except Exception:
        return "Video editing needs Jarvis running in the background, and I can't reach it."


def dispatch(data: dict) -> str:
    """From the display server (/editor): run an action in this, the main, process."""
    action = data.get("action")
    if action == "start":
        return start(str(data.get("request", "")), str(data.get("title", "")))
    if action == "revise":
        return revise(str(data.get("changes", "")), str(data.get("title", "")))
    if action == "stop":
        return stop()
    if action == "review":
        return review(str(data.get("what", "video")), str(data.get("title", "")))
    return status()


def start(request: str, title: str = "") -> str:
    if (fwd := _forward("start", request=request, title=title)) is not None:
        return fwd
    request = request.strip()
    if not request:
        return "What should the edit be?"
    if not cli():
        return ("I can't find FilmCraft. Say 'set up the new features' and I'll help you install it.")
    if not shutil.which("claude"):
        return "Video editing uses Claude Code, and I can't find the claude command."
    if running():
        return f"I'm still working on {running()['title']}. Say stop the edit if you want me to drop it."
    title = re.sub(r'[<>:"/\\|?*]', "", title).strip()[:40] or _slug(request)  # safe as a file name
    base = folder = edits_folder() / f"{time.strftime('%Y-%m-%d %H%M')} {title}"
    n = 1
    while folder.exists():  # the same name twice in a minute
        n += 1
        folder = base.with_name(f"{base.name} ({n})")
    folder.mkdir(parents=True)
    job = {"id": uuid.uuid4().hex[:8], "title": title, "request": request[:2000], "said": _said(), "changes": [], "folder": str(folder),
           "status": "running", "session": str(uuid.uuid4()), "started": time.time(), "version": 1,
           "outputs": [], "summary": ""}
    with _lock:
        state = _load()
        state["jobs"].append(job)
        _save(state)
    _begin(job, lambda: _brief(job), False)
    return f"On it. I'll edit {title} in the background and let you know when it's ready to review."


def revise(changes: str, title: str = "") -> str:
    if (fwd := _forward("revise", changes=changes, title=title)) is not None:
        return fwd
    if busy := running():
        return f"I'm still working on {busy['title']}. Give me a moment."
    job = find(title)
    if not job:
        return _which(title) if title and latest() else "There's no edit to change yet."
    version = int(job.get("version", 1)) + 1
    said = _said()
    job = _update(job["id"], status="running", version=version, started=time.time(), said=said,
                  changes=(job.get("changes") or [])[-9:] + [{"changes": changes[:2000], "said": said}])
    _begin(job, lambda: _revision_brief(job, changes, version), True)
    return f"Got it, working on version {version} of {job['title']}. I'll tell you when it's ready."


def _begin(job: dict, prompt, resume: bool) -> None:
    global _active, _cancelled
    _active, _cancelled = job["id"], False
    threading.Thread(target=_run, args=(job, prompt, resume), daemon=True).start()


def stop() -> str:
    global _cancelled
    if (fwd := _forward("stop")) is not None:
        return fwd
    with _lock:
        if not _active:
            return "I'm not editing anything right now."
        _cancelled = True
        if _proc:
            _proc.kill()
    return "Stopped the edit."


def status() -> str:
    if (fwd := _forward("status")) is not None:
        return fwd
    job = running() or latest()
    if not job:
        return "I haven't edited anything yet."
    if running():
        mins = (time.time() - job["started"]) / 60
        return f"Still working on {job['title']}, {mins:.0f} minutes in. Latest: {job.get('step', 'starting up')}."
    if job["status"] == "done":
        return f"{job['title']} is done. {job.get('summary', '')}".strip()
    return f"The last edit, {job['title']}, {job['status']}: {job.get('summary', '')}".strip()


def review(what: str = "video", title: str = "") -> str:
    """Open the latest video (or the project in FilmCraft)."""
    if (fwd := _forward("review", what=what, title=title)) is not None:
        return fwd
    job = find(title)
    if title and not job and latest():
        return _which(title)
    if not job or not job.get("outputs"):
        return "There's no finished edit to show yet."
    folder = Path(job["folder"])
    if what == "project":
        project = next(iter(sorted(folder.glob("*.fcproj"), key=lambda p: p.stat().st_mtime, reverse=True)), None)
        exe = app()
        if not (project and exe):
            return "I can't find the project file or FilmCraft itself."
        subprocess.Popen([exe, str(project)], cwd=str(folder))
        return f"Opening {job['title']} in FilmCraft."
    if what == "folder":
        os.startfile(str(folder))
        return "Opened the folder."
    os.startfile(job["outputs"][-1])
    return f"Here's {job['title']}. Tell me any changes, or say open it in FilmCraft to tweak it yourself."


def seconds(path: str) -> float | None:
    """A video's real length."""
    return library.info(cli(), path)["seconds"]


def spoken(summary: str, words: int = 50) -> str:
    """The first sentences of a summary, short enough to say out loud."""
    out = []
    for s in re.split(r"(?<=[.!?])\s+", summary.replace("\n", " ").strip()):
        if out and len(" ".join(out + [s]).split()) > words:
            break
        out.append(s)
    return " ".join(out)


def _console_python() -> str:
    """Hooks and tool servers talk over stdin/stdout, which pythonw (no console) doesn't have."""
    py = Path(sys.executable)
    if py.stem.lower() == "pythonw":
        alt = py.with_name("python.exe")
        py = alt if alt.exists() else py
    return str(py)


def _hook_settings() -> str:
    command = f'"{_console_python()}" "{HERE / "editor_hook.py"}"'
    return json.dumps({"hooks": {"PreToolUse": [{
        "matcher": "mcp__filmcraft__.*|mcp__audio__.*", "hooks": [{"type": "command", "command": command, "timeout": 30}]}]}})


def _claude(job: dict, args: list[str], message: str, log) -> tuple[str, str]:
    """One turn of Claude Code: (its last message, what went wrong). Shows and logs each step."""
    global _proc
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}  # the Claude plan, not API billing
    env["JARVIS_EDIT_FOLDER"] = job["folder"]
    env["JARVIS_EDIT_SOURCES"] = os.pathsep.join(str(f) for f in video_folders())
    env["MAX_MCP_OUTPUT_TOKENS"] = "60000"  # notes on many clips at once, and pictures
    cmd = [shutil.which("claude") or "claude", "-p", "--output-format", "stream-json", "--verbose",
           "--model", os.getenv("EDITOR_MODEL", "sonnet"), "--strict-mcp-config", "--tools", "",
           "--setting-sources", "", *args]
    result, error = "", ""
    with _lock:
        if _cancelled:
            return "", "stopped"
        proc = _proc = subprocess.Popen(cmd, cwd=job["folder"], env=env, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                        errors="replace", creationflags=NO_WINDOW | IN_BACKGROUND)
    noise: list[str] = []
    drain = threading.Thread(target=lambda: noise.append(proc.stderr.read() or ""), daemon=True)
    drain.start()  # or a chatty tool server could fill the pipe and hang the job
    try:
        try:
            proc.stdin.write(message)
            proc.stdin.close()
        except OSError:
            pass  # it quit already: stderr says why
        for line in proc.stdout:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            content = (e.get("message") or {}).get("content") or []
            if e.get("type") == "assistant":
                for c in content:
                    if c.get("type") == "tool_use":
                        line_ = _describe(c.get("name", ""), c.get("input") or {})
                        log.write(f"  {c.get('name', '').split('__')[-1]} {json.dumps(c.get('input'))[:600]}\n")
                        if line_:
                            _activity(line_)
                            _update(job["id"], step=line_.split("· ")[-1])
            elif e.get("type") == "user":
                for c in content:
                    if isinstance(c, dict) and c.get("is_error"):
                        log.write(f"    ! {str(c.get('content'))[:300]}\n")
            elif e.get("type") == "result":
                result = (e.get("result") or "").strip()
                if e.get("is_error"):
                    result, error = "", result or "it stopped with an error"
        log.flush()
    finally:
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
        drain.join(5)
        with _lock:
            _proc = None
    if not result and not error:
        error = "".join(noise).strip()[-300:] or "it stopped without an answer"
    return result, error


def _edit_turn(job: dict, prompt: str, resume: bool, log) -> tuple[str, str]:
    mcp = json.dumps({"mcpServers": {
        "filmcraft": {"command": cli(), "args": ["mcp"]},
        "audio": {"command": _console_python(), "args": [str(HERE / "editor_audio.py")],
                  "env": {"JARVIS_EDIT_FOLDER": job["folder"], "FILMCRAFT_CLI": cli(),
                          "JARVIS_EDIT_SOURCES": os.pathsep.join(str(f) for f in video_folders())}}}})
    args = ["--mcp-config", mcp, "--allowedTools", "mcp__filmcraft", "mcp__audio",
            "--disallowedTools", "mcp__filmcraft__ui_click", "mcp__filmcraft__ui_drag", "mcp__filmcraft__ui_key",
            "mcp__filmcraft__ui_type", "mcp__filmcraft__ui_control", "--settings", _hook_settings()]
    args += ["--resume", job["session"]] if resume else ["--session-id", job["session"]]
    return _claude(job, args, prompt, log)


def _check(job: dict, video: Path, summary: str, log) -> list[str] | None:
    """Have a fresh Claude watch the finished video against the request: what's wrong with it ([] if it's
    good), or None if it couldn't be checked."""
    _activity(f"Editing · checking {job['title']}")
    _update(job["id"], step="watching the finished video")
    facts, wrong = "", []
    try:
        line = library.timeline(cli(), Path(job["folder"]) / f"{job['title']}.fcproj")
        wrong = library.mistakes(line)
        facts = "\n".join(f"- {c['at']:.1f}-{c['until']:.1f} s: {c['name']} from {c['from']:.1f} to {c['to']:.1f} s"
                          for c in line["cuts"])
    except Exception as e:
        log.write(f"  (couldn't read the project: {str(e)[:200]})\n")
    try:
        length = library.info(cli(), video)["seconds"] or 0
        frames = library.SHEET_FRAMES * min(4, max(1, round(length / 1.3 / library.SHEET_FRAMES)))
        pages = library.sheets(cli(), video, frames=frames)
        said = library.listen(cli(), video)["speech"]
    except Exception as e:
        log.write(f"  (couldn't watch the video: {str(e)[:200]})\n")
        return wrong or None
    speech = " | ".join(f"{a:.1f}-{b:.1f} {t}" for a, b, t in said or [])[:4000] or "(none found)"
    games: dict[str, int] = {}
    for s in sources():
        games[library.game(s["path"])] = games.get(library.game(s["path"]), 0) + 1
    changes = "".join(f'\nThen, after watching a version, they asked for: "{c["changes"]}"{_words(c.get("said") or [])}'
                      for c in job.get("changes") or [])
    text = f"""You check a video edit before it goes to the user. You didn't make it; be a fair but picky viewer.

They asked for (as their assistant put it): "{job['request']}"
{_words(job.get('first_said') or job.get('said') or [])}{changes}{_tastes()}
The editor says: "{summary}"

The video is {length:.0f} s. The pictures show it from start to end, a frame every {length / frames:.1f} s, each with
its time. The cuts:
{facts or "(unknown)"}
What's said in it: {speech}
Videos they have, by game: {", ".join(f"{g} ({n})" for g, n in games.items())}

What would make this user say "that's not what I asked for"? Check:
- Does it do what they asked: the games, clips, length, style, and every change they asked for? "All my clips"
  or "different games" with only one game in it is a failure.
- Highlights: does each cut show something happening (a goal, save, kill, close call, a reaction in what's
  said)? Name the cuts where nothing does.
- Menus, pause screens, scoreboards, results, loading, replay controls, a desktop or black pictures that they
  didn't ask for (a short dark fade between cuts is fine).
- Sentences chopped off at a cut, and sounds that should be gone but are still in what's said.
Good, not a problem: the few seconds of driving before a goal, "SCORED!" banners and goal explosions, a
teammate's goal, players talking over each other or swearing, odd words (speech recognition mishears game
sound), and silence. Screen recordings and the desktop aren't games. Frames are over a second apart, so the
moment itself can fall between two of them: a banner or a changed score proves it happened.

A problem is serious if this user would send the video back for it: a request not followed (one game when they
asked for all or different ones, when they have several, always counts), several seconds of
menu or results, a cut with clearly nothing in it, a sound they wanted gone. If they gave a rule ("no menus",
"only full replays"), breaking it is serious even for a second, like a scrap of replay at the end of a cut.
Otherwise a second of something isn't serious, and neither is anything you're unsure about. Don't look for things to report: many videos have no serious problem.

Answer with JSON only: {{"problems": [{{"what": "what is wrong, with the time, in one short plain sentence",
"serious": true or false}}, ...]}}, worst first, at most 6, or an empty list."""
    content = [{"type": "text", "text": text}]
    for data, _times in pages:
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                    "data": base64.b64encode(data).decode()}})
    message = json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
    answer, error = _claude(job, ["--input-format", "stream-json", "--no-session-persistence"], message, log)
    try:
        found = json.loads(re.search(r"\{.*\}", answer, re.S).group(0))["problems"]
        minor = [str(p["what"]).strip() for p in found if not p.get("serious")]
        found = [str(p["what"]).strip() for p in found if p.get("serious")][:6]
    except (AttributeError, ValueError, KeyError, TypeError):  # no JSON, or not in that shape
        log.write(f"  (no usable check: {(error or answer)[:200]})\n")
        return wrong or None
    if minor:
        log.write("  (minor: " + "; ".join(minor) + ")\n")
    log.write("  checked: " + ("good to go" if not wrong + found else "; ".join(wrong + found)) + "\n")
    return wrong + found


def _run(job: dict, make_prompt, resume: bool) -> None:
    global _active
    folder = Path(job["folder"])
    log = open(folder / "jarvis-log.txt", "a", encoding="utf-8")
    before = {p.name for p in folder.glob("*.mp4")}
    t0, out_of_time = time.time(), threading.Event()

    def too_long():
        out_of_time.set()
        stop()

    def fresh() -> list[Path]:
        return sorted((p for p in folder.glob("*.mp4") if p.name not in before and not p.name.startswith("draft ")),
                      key=lambda p: p.stat().st_mtime)

    timer = threading.Timer(int(os.getenv("EDITOR_MAX_MINUTES", "45")) * 60, too_long)
    timer.daemon = True
    timer.start()
    result, error, problems, new = "", "", [], []
    try:
        if not resume:
            job = _update(job["id"], first_said=job.get("said") or [], step="going through your clips")
        _activity(f"Editing · {job['title']}")
        prompt = make_prompt()
        log.write(f"\n[{time.strftime('%H:%M:%S')}] {'Changes' if resume else 'Request'}: {prompt}\n\n")
        result, error = _edit_turn(job, prompt, resume, log)
        new = fresh()
        for attempt in range(MAX_FIXES + 1):
            if not new or _cancelled:
                break
            log.write(f"[{time.strftime('%H:%M:%S')}] made {new[-1].name}: {result}\n")
            problems = _check(job, new[-1], result, log)
            if not problems or attempt == MAX_FIXES or _cancelled:
                break
            target = new[-1]
            draft = target.with_name(f"draft {attempt + 1} {target.name}")
            os.replace(target, draft)
            better, error = _edit_turn(job, _fix_brief(job, problems, target), True, log)
            new = fresh()
            if new and not _cancelled:
                result = better or result
                draft.unlink(missing_ok=True)
            else:  # keep what there was
                if not target.exists():
                    os.replace(draft, target)
                new = fresh()
                break
    except Exception as e:
        error = error or f"{type(e).__name__}: {e}"
        log.write(f"  ! {error}\n")
        new = fresh()
    finally:
        timer.cancel()
        with _lock:
            cancelled = _cancelled and not out_of_time.is_set()
    took = time.time() - t0
    outputs = [o for o in job.get("outputs", []) if os.path.exists(o)] + [str(p) for p in new]
    caveat = ""
    if cancelled:
        status_, summary = "was stopped", "Stopped before it finished."
    elif new:
        status_, summary = "done", re.sub(r"[*#`_]", "", result) or "It's ready."
        if problems is None:
            caveat = "I couldn't double-check this one, so give it a careful look."
        elif problems:
            caveat = f"One thing I couldn't get right: {problems[0]}"
        elif out_of_time.is_set():
            caveat = "I ran out of time, so it may not be finished."
    else:
        status_ = "failed"
        summary = ("I ran out of time." if out_of_time.is_set() else
                   "I hit your Claude plan's usage limit." if re.search(r"usage limit|rate limit|quota", error, re.I)
                   else f"It didn't produce a video. {error[:200] or result[:200]}")
    log.write(f"[{time.strftime('%H:%M:%S')}] {status_} in {took / 60:.1f} min. {summary} {caveat}\n")
    log.close()
    length = seconds(outputs[-1]) if new else None
    job = _update(job["id"], status=status_, summary=summary, caveat=caveat, outputs=outputs, finished=time.time(),
                  minutes=round(took / 60, 1), seconds=length)
    _active = None
    _activity(f"Edit {status_} · {job['title']}")
    try:
        import metrics

        metrics.record("edit", seconds=took, ok=status_ == "done")
    except Exception:
        pass
    if on_done and not cancelled:
        try:
            on_done(job)
        except Exception as ex:
            print(f"  (edit notice failed: {ex})")
