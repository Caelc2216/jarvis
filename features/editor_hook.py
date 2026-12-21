"""Claude Code calls this before every FilmCraft tool call in a video edit job (see editor.py).

FilmCraft's tool server can read and write anywhere your account can, so this keeps a job in its lane:
  - It may save, export and write only inside the job's own folder.
  - It may read (import) existing video, audio and image files from your video folders, never change them.
  - A video can only be imported once Claude has looked at it (look_at_clip), so no clip is used unseen.
  - No clicking around FilmCraft's window, and no commands that move, relink or manage media files.
Anything else is refused, with a reason Claude can act on.
"""

import json
import os
import re
import sys
from pathlib import Path

ABS_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|/)")
# Commands that only read the files they're given (importing media, LUTs, captions, graphics).
READS = {"file.import", "file.importImageSequence", "file.importFromMediaBrowser", "file.importAaf",
         "mediaBrowser.list", "mediaBrowser.navigate", "mediaBrowser.select", "mediaBrowser.import",
         "mediaBrowser.openInSource", "mediaBrowser.probe", "graphics.newFromFile", "captions.import",
         "lut.import", "lumetri.setInputLut", "lumetri.setLook", "file.open",
         "clip_notes", "look_at_clip", "listen_closely"}  # Jarvis's own tools (editor_audio.py) only read
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mxf"}
# Never: they move, copy, rename or replace media on disk, or change FilmCraft's own setup.
NEVER = {"file.projectManager", "media.relink", "media.autoRelink", "media.replaceFootage", "media.createProxies",
         "media.attachProxies", "media.reconnectFullRes", "graphics.template.install", "shortcuts.import",
         "labels.importPreset", "presets.import", "export.presets.import", "export.presets.delete",
         "export.presets.save", "shortcuts.export"}


def _paths(value) -> list[str]:
    if isinstance(value, str):
        return [value] if ABS_PATH.match(value.strip()) else []
    if isinstance(value, dict):
        return [p for v in value.values() for p in _paths(v)]
    if isinstance(value, list):
        return [p for v in value for p in _paths(v)]
    return []


def _inside(path: str, folder: Path) -> bool:
    try:
        return Path(path).resolve().is_relative_to(folder)
    except (OSError, ValueError):
        return False


def _unseen(paths: list[str], job: Path) -> list[str]:
    try:
        seen = {os.path.normcase(p) for p in json.loads((job / "looked.json").read_text(encoding="utf-8"))}
    except (FileNotFoundError, ValueError):
        seen = set()
    return [p for p in paths if Path(p).suffix.lower() in VIDEO_EXT
            and os.path.normcase(str(Path(p).resolve())) not in seen]


def check(tool: str, inp: dict, job: Path, sources: list[Path]) -> str | None:
    """None if fine, else why it's refused."""
    name = tool.split("__")[-1]
    if name.startswith("ui_"):
        return "This job works without FilmCraft's window: use command_run and the other engine tools."
    if name == "command_run":
        steps = [{"id": inp.get("id", ""), "params": inp.get("params")}]
    elif name == "command_batch":
        steps = inp.get("steps") or []
    elif name == "media_import":
        steps = [{"id": "file.import", "params": {k: v for k, v in inp.items()}}]
    else:
        steps = [{"id": name, "params": inp}]
    for step in steps:
        cid = str(step.get("id", ""))
        if cid in NEVER:
            return f"{cid} isn't allowed in this job (it changes files or FilmCraft's setup)."
        for p in _paths(step.get("params")):
            if _inside(p, job):
                continue
            readable = cid in READS and Path(p).is_file() and any(_inside(p, s) for s in sources)
            if not readable:
                return (f"{cid} with {p} isn't allowed: save and export only inside {job}, and only import "
                        f"existing files from the video folders.")
        if cid in ("file.import", "file.importFromMediaBrowser", "mediaBrowser.import"):
            if unseen := _unseen(_paths(step.get("params")), job):
                return "Look at these with look_at_clip before importing them: " + "; ".join(unseen[:10])
    return None


def main() -> None:
    data = json.load(sys.stdin)
    job = Path(os.environ.get("JARVIS_EDIT_FOLDER", "")).resolve()
    sources = [Path(s).resolve() for s in os.environ.get("JARVIS_EDIT_SOURCES", "").split(os.pathsep) if s]
    if not os.environ.get("JARVIS_EDIT_FOLDER"):
        why = "No job folder set, so nothing may run."
    else:
        why = check(data.get("tool_name", ""), data.get("tool_input") or {}, job, sources)
    if why:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": why}}))


if __name__ == "__main__":
    main()
