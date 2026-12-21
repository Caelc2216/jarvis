"""The editing Claude's eyes and ears: tools that turn clips into pictures and text it can use.

  clip_notes(paths)               for many clips at once: loud moments and what's said
  look_at_clip(path, start, end)  a contact sheet of the clip, with times
  listen_closely(path, start, end) a few seconds in fine detail: every word, and loudness every 0.1 s

An MCP server that edit jobs start (see editor.py; the work is in editor_library.py). It only reads
videos, from your video folders or the job's folder. It writes down which clips were looked at (looked.json
in the job's folder), because editor_hook.py won't let a clip into an edit unseen.
"""

import json
import os
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent / "core")]

from mcp.server.mcpserver import Image, MCPServer  # noqa: E402

import editor_library as library  # noqa: E402

JOB = Path(os.environ.get("JARVIS_EDIT_FOLDER", ".")).resolve()
SOURCES = [Path(s).resolve() for s in os.environ.get("JARVIS_EDIT_SOURCES", "").split(os.pathsep) if s]
CLI = os.environ.get("FILMCRAFT_CLI", "")
LONG = 600  # seconds: longer recordings are only transcribed when asked for alone
_looked_lock = threading.Lock()

mcp = MCPServer("audio", log_level="ERROR")


def _allowed(path: str) -> Path:
    p = Path(path).resolve()
    if not p.is_file():
        raise ValueError(f"No such file: {path}")
    if not any(p.is_relative_to(f) for f in [JOB, *SOURCES]):
        raise ValueError("Only videos from the user's video folders or this job's folder can be read.")
    return p


def _replies(src: Path, after: float) -> list[tuple[float, float, str]]:
    """Jarvis's short answers ("Yes?", "Clipped.") in the 8 seconds after he's spoken to. In a longer stretch the
    transcript blends them into what's said next, so this listens to one second at a time."""
    a, sr = library.samples(CLI, src)
    found: list[tuple[float, float, str]] = []
    t = after
    while t < min(after + 8, len(a) / sr - 0.4):
        for x, y, w in library.speech(a[int(t * sr):int((t + 1) * sr)], sr, "en", close=True) or []:
            if re.fullmatch(r"yes|clipped", w.strip(" .,!?").lower()):
                x, y = t + x, t + y
                if found and x < found[-1][1] + 0.3:
                    found[-1] = (max(found[-1][0], x), max(found[-1][1], y), found[-1][2])
                else:
                    found.append((x, y, w.strip(" .,!")))
        t += 0.4
    return found


def _note(src: Path, alone: bool) -> str:
    about = library.info(CLI, src)
    head = f"{src.name} ({about['game']}, {about['seconds'] or 0:.0f} s)"
    if not about["sound"]:
        return f"{head}: no sound."
    if (about["seconds"] or 0) > LONG and not alone:
        return f"{head}: long recording, ask for it on its own."
    try:
        heard = library.listen(CLI, src)
    except Exception as e:
        return f"{head}: couldn't listen to it ({str(e)[:120]})."
    if about.get("tracks", 1) > 1:
        head += f", {about['tracks']} separate audio tracks"
    loud = ", ".join(f"{t:.1f} s (+{d:.0f} dB)" for t, d in library.loud_moments(heard["levels"]))
    lines = [f"{head}\n  loud: {loud or 'nothing stands out'}"]
    if heard["speech"] is None:
        lines.append("  speech: speech-to-text isn't installed on this PC")
    elif not heard["speech"]:
        lines.append("  speech: none found")
    else:
        lines.append("  speech: " + " | ".join(f"{a:.1f}-{b:.1f} {t}" for a, b, t in heard["speech"])[:3000])
        for a, b, t in heard["speech"]:
            if re.search(r"\bjarvis\b", t, re.I):
                replies = _replies(src, b)
                lines.append(f"  >> Jarvis (the assistant) is spoken to at {a:.1f}-{b:.1f} s. " + (
                    "His spoken reply is probably " + ", ".join(f"\"{w}\" at {x:.2f}-{y:.2f} s" for x, y, w in replies)
                    + " (the user's friends may be talking around it)" if replies else
                    "No reply of his was found, but listen_closely to the 8 seconds after it to be sure"))
            if re.search(r"\bclip (that|it|this)\b", t, re.I):
                lines.append(f"  >> someone says \"clip that\" at {a:.1f} s: the play they mean is just before it")
    return "\n".join(lines)


def clip_notes(paths: list[str]) -> str:
    """Notes on clips, many at once (pass every clip that could fit the request): which game, how long, the
    loud moments (goals, explosions, shouting) and what's said, with times in seconds into the file. Hints on
    where to look, not proof of what happened: check with look_at_clip."""
    found = [_allowed(p) for p in paths[:60]]
    with ThreadPoolExecutor(3) as pool:
        return "\n".join(pool.map(lambda p: _note(p, len(found) == 1), found))


def look_at_clip(path: str, start: float = 0, end: float = 0) -> list:
    """See a clip: 16 frames spread from start to end (seconds; leave both out for the whole clip), each with
    its time in the corner. Look at the whole clip first, then again at 10-16 s around a moment to see
    exactly what happens and where to cut. A clip can only be imported after you've looked at it."""
    src = _allowed(path)
    pages = library.sheets(CLI, src, start, end or None)
    with _looked_lock:
        f = JOB / "looked.json"
        try:
            seen = json.loads(f.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            seen = {}
        times = pages[0][1]
        seen.setdefault(str(src), []).append([times[0], times[-1]])
        f.write_text(json.dumps(seen, indent=1), encoding="utf-8")
    return [f"{src.name}, {times[0]:.1f} to {times[-1]:.1f} s", *(Image(data=p, format="jpeg") for p, _ in pages)]


def listen_closely(path: str, start: float, end: float, track: int = 0) -> str:
    """Up to 20 seconds of a clip in fine detail: every word with exact times (also very short ones the normal
    transcript misses, like "Yes?") and the loudness every 0.1 s. Use it to find the exact edges of a sound
    to mute or cut. In noisy stretches some words may be misheard. track: for a clip with more than one audio
    track, listen to just that one (1, 2...)."""
    src = _allowed(path)
    start = max(0.0, float(start))
    end = min(float(end), start + 20)
    a, sr = library.samples(CLI, src, int(track))
    part = a[int(start * sr):int(end * sr)]
    if len(part) < sr * 0.2:
        return "That's too short, or past the end of the clip."
    words = library.speech(part, sr, close=True)
    levels = library.loudness(part, sr, 0.1)
    rows = [f"  {start + i * 0.1:.1f} s: " + " ".join(f"{v:.0f}" for v in levels[i:i + 10])
            for i in range(0, len(levels), 10)]
    # Short sounds between the words: possibly a word the transcript missed.
    quiet = float(np.percentile(levels, 25))
    bumps, i = [], 0
    while i < len(levels):
        j = i
        while j < len(levels) and levels[j] > quiet + 5:
            j += 1
        if j > i:
            a0, b0 = i * 0.1, j * 0.1
            if not any(x < b0 and y > a0 for x, y, _t in words or []):
                bumps.append(f"{start + a0:.1f}-{start + b0:.1f}")
        i = j + 1
    said = ("speech-to-text isn't installed" if words is None else
            " | ".join(f"{start + x:.2f}-{start + y:.2f} {t}" for x, y, t in words) or "none found")
    return "\n".join([f"{src.name}, {start:.1f}-{end:.1f} s", f"words: {said}",
                      f"sounds with no words (s): {', '.join(bumps) or 'none'}",
                      "loudness in dB, ten readings of 0.1 s per line:", *rows])


for tool in (clip_notes, look_at_clip, listen_closely):
    mcp.add_tool(tool, name=tool.__name__, description=tool.__doc__)

if __name__ == "__main__":
    mcp.run()
