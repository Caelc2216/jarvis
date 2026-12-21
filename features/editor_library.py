"""Eyes and ears for video edits: what's in a clip, as pictures and text Claude can use.

  info(path)                    length, size and which game it is
  sheet(path, start, end)       a contact sheet: frames across the clip, each stamped with its time
  levels(path), words(path)     how loud it is over time, and what's said
  timeline(project)             what's really in a finished FilmCraft project (used to check the edit)

What it learns about a clip is kept in data/clip_index, so the next edit doesn't start from nothing.
FilmCraft does the decoding; your videos are only ever read.
"""

import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import threading
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

import home

TICKS = 254016000000  # FilmCraft's time unit, per second
NO_WINDOW = 0x08000000
INDEX = home.DATA / "clip_index"
STEP = 0.5            # seconds per loudness reading
SHEET_FRAMES = 16     # per picture: 4 x 4, still readable
_DATED = re.compile(r"^(.*?)[ _-]*\d{4}[.-]\d\d[.-]\d\d")
_model = None
_model_lock = threading.Lock()


# ------------------------------------------------------------- FilmCraft --
def run(cli: str, steps: list[tuple[str, dict]], timeout: int = 300) -> list[dict]:
    """Run FilmCraft commands in order in a throwaway project; one result per command."""
    fd, script = tempfile.mkstemp(suffix=".jsonl", prefix="jarvis-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps({"id": i, "params": p}) for i, p in steps))
        r = subprocess.run([cli, "run", script], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, creationflags=NO_WINDOW)
    finally:
        Path(script).unlink(missing_ok=True)
    out = []
    for line in r.stdout.splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    if not out:
        raise RuntimeError(f"FilmCraft didn't answer: {(r.stderr or r.stdout)[-300:]}")
    return out


def _open(path) -> list[tuple[str, dict]]:
    return [("file.import", {"paths": [str(path)]}), ("file.newSequence", {"name": "look", "fromItem": 1})]


# ----------------------------------------------------------------- cache --
def key(path) -> str:
    p = Path(path)
    return hashlib.sha1(f"{p.resolve()}|{p.stat().st_mtime}".encode()).hexdigest()[:16]


def _cached(path, what: str, make):
    """make() once per clip: the answer is kept until the file changes."""
    f = INDEX / f"{key(path)}.{what}.json"
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        pass
    value = make()
    INDEX.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(f".{os.getpid()}-{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(value), encoding="utf-8")
    os.replace(tmp, f)
    return value


# ------------------------------------------------------------- the basics --
def game(path) -> str:
    """'Rocket League 2026.12.05 - 23.42.27.103.DVR.mp4' -> 'Rocket League'."""
    m = _DATED.match(Path(path).stem)
    name = re.sub(r"\(.*?\)", "", m.group(1) if m else "").strip(" -_")
    return name or "Other"


def info(cli: str, path) -> dict:
    def probe():
        r = subprocess.run([cli, "probe", str(path)], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60, creationflags=NO_WINDOW)
        d = json.loads(r.stdout)
        v = d.get("video") or {}
        return {"seconds": round(d["duration"] / TICKS, 1), "width": v.get("width"), "height": v.get("height"),
                "sound": bool(d.get("audio_streams")), "tracks": len(d.get("audio_streams") or [])}

    try:
        return {**_cached(path, "info", probe), "game": game(path)}
    except Exception:
        return {"seconds": None, "width": None, "height": None, "sound": False, "game": game(path)}


def infos(cli: str, paths: list) -> list[dict]:
    with ThreadPoolExecutor(6) as pool:
        return list(pool.map(lambda p: info(cli, p), paths))


# ------------------------------------------------------------------ eyes --
def sheets(cli: str, path, start: float = 0, end: float | None = None,
           frames: int = SHEET_FRAMES) -> list[tuple[bytes, list[float]]]:
    """Contact sheets (JPEG bytes, the times shown): frames spread evenly from start to end."""
    from PIL import Image, ImageDraw

    length = info(cli, path)["seconds"] or 0
    start = max(0.0, float(start))
    end = min(float(end), length) if end else length
    if end - start < 0.05:
        raise ValueError(f"Nothing there: the clip is {length} s long.")
    gap = (end - start) / frames
    times = [round(start + gap * (i + 0.5), 2) for i in range(frames)]
    out = []
    with tempfile.TemporaryDirectory(prefix="jarvis-look-") as tmp:
        files = [os.path.join(tmp, f"{i}.jpg") for i in range(frames)]
        run(cli, _open(path) + [("file.exportFrame", {"path": f, "format": "jpeg", "time": int(t * TICKS)})
                                for f, t in zip(files, times)])
        for i in range(0, frames, SHEET_FRAMES):
            part = [(f, t) for f, t in zip(files[i:i + SHEET_FRAMES], times[i:i + SHEET_FRAMES])
                    if os.path.exists(f)]
            if not part:
                continue
            w, h = 384, 216
            page = Image.new("RGB", (4 * w, -(-len(part) // 4) * h))
            draw = ImageDraw.Draw(page)
            for n, (f, t) in enumerate(part):
                x, y = (n % 4) * w, (n // 4) * h
                with Image.open(f) as im:
                    im = im.convert("RGB")
                    im.thumbnail((w, h))
                    page.paste(im, (x + (w - im.width) // 2, y + (h - im.height) // 2))
                draw.rectangle((x, y + h - 22, x + 74, y + h), fill=(0, 0, 0))
                draw.text((x + 5, y + h - 21), f"{t:.1f} s", fill=(255, 230, 0), font_size=17)
            buf = io.BytesIO()
            page.save(buf, "JPEG", quality=80)
            out.append((buf.getvalue(), [t for _, t in part]))
    if not out:
        raise RuntimeError("Couldn't get pictures out of that clip.")
    return out


# ------------------------------------------------------------------ ears --
def samples(cli: str, path, track: int = 0) -> tuple[np.ndarray, int]:
    """The clip's sound, mono, -1..1. track: only that audio track (1, 2...) of a clip that has several."""
    count = info(cli, path).get("tracks", 1)
    if track > max(count, 1):
        raise ValueError(f"That clip has {count} audio track(s).")
    only = [("timeline.setTrack", {"track": f"A{n}", "muted": True}) for n in range(1, count + 1) if track and n != track]
    with tempfile.TemporaryDirectory(prefix="jarvis-listen-") as tmp:
        wav = os.path.join(tmp, "a.wav")
        done = run(cli, _open(path) + only + [("file.exportMedia", {"path": wav, "format": "wav"})], timeout=600)
        if not os.path.exists(wav):
            raise RuntimeError(f"Couldn't get the sound out of that file: {str(done[-1])[:200]}")
        with wave.open(wav) as w:
            sr, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
            raw = w.readframes(w.getnframes())
    if width not in (2, 4):
        raise RuntimeError(f"Unexpected sound format ({width * 8}-bit).")
    a = np.frombuffer(raw, dtype=np.int16 if width == 2 else np.int32).astype(np.float32)
    return a.reshape(-1, ch).mean(axis=1) / float(2 ** (8 * width - 1)), sr


def loudness(a: np.ndarray, sr: int, step: float) -> list[float]:
    win = max(1, int(sr * step))
    n = len(a) // win
    if not n:
        return []
    rms = np.sqrt(np.mean(a[: n * win].reshape(n, win) ** 2, axis=1))
    return [round(float(x), 1) for x in 20 * np.log10(np.maximum(rms, 1e-6))]


def speech(a: np.ndarray, sr: int, language: str = "", close: bool = False) -> list[list] | None:
    """[[start, end, text]...] or None if speech-to-text isn't installed. close: every word on its own,
    without skipping stretches that don't look like speech (finds short ones like "Yes?")."""
    global _model
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return None
    if sr != 16000:  # what Whisper wants
        a = np.interp(np.arange(0, len(a), sr / 16000), np.arange(len(a)), a).astype(np.float32)
    with _model_lock:
        if _model is None:
            _model = WhisperModel(os.environ.get("EDITOR_WHISPER", "base"), device="cpu", compute_type="int8",
                                  cpu_threads=4, num_workers=2, download_root=str(home.DATA / "models"))
    segments, _ = _model.transcribe(a, language=language or None, vad_filter=not close, word_timestamps=True)
    out = []
    for s in segments:
        if close:
            out += [[round(float(w.start), 2), round(float(w.end), 2), w.word.strip()] for w in s.words or []]
        elif s.text.strip():
            # The words' own times: a segment's can stretch over a minute of silence.
            ws = s.words or [s]
            out.append([round(float(ws[0].start), 1), round(float(ws[-1].end), 1), s.text.strip()])
    return out


def listen(cli: str, path) -> dict:
    """{"levels": dB every STEP seconds, "speech": [[start, end, text]] or None}, kept for next time."""
    def make():
        a, sr = samples(cli, path)
        return {"levels": loudness(a, sr, STEP), "speech": speech(a, sr)}

    heard = _cached(path, "sound", make)
    if heard["speech"] is None:  # speech-to-text may have been installed since
        a, sr = samples(cli, path)
        heard["speech"] = speech(a, sr)
    return heard


def loud_moments(levels: list[float], top: int = 8) -> list[tuple[float, float]]:
    """(time, dB above the clip's normal level) of its loudest moments, at least 2 s apart, in order."""
    if not levels or max(levels) < -60:
        return []
    db = np.array(levels)
    normal = float(np.median(db))
    picks: list[int] = []
    for i in np.argsort(db)[::-1]:
        if db[i] < normal + 6 or len(picks) >= top:
            break
        if all(abs(i - j) * STEP >= 2 for j in picks):
            picks.append(int(i))
    return [(i * STEP, float(db[i] - normal)) for i in sorted(picks)]


# ------------------------------------------------------- finished projects --
def _number(value) -> list[float]:
    """FilmCraft's 'Vec2(Vec2 { x: 1280.0, y: 720.0 })' or 'Float(75.0)' -> numbers."""
    return [float(n) for n in re.findall(r"(?<![A-Za-z\d])-?\d+(?:\.\d+)?", str(value))]


def timeline(cli: str, project) -> dict:
    """What's in a saved project: {"seconds", "width", "height", "cuts": [{name, at, until, from, to, crop}]}.
    crop is how much of the picture's width or height falls outside the frame (0.25 = a quarter)."""
    last = run(cli, [("file.open", {"path": str(project)}), ("sequence.inspect", {})], timeout=60)[-1]
    if not last.get("ok"):
        raise RuntimeError(f"Couldn't read the project: {last.get('error')}")
    seq = last["result"]
    w, h = seq["settings"]["width"], seq["settings"]["height"]
    cuts = []
    for number, track in enumerate(seq.get("video") or []):
        if not track.get("enabled", True):
            continue
        for c in track.get("items") or []:
            if "sourceIn" not in c or not c.get("enabled", True):
                continue
            crop = 0.0
            motion = next((e["params"] for e in c.get("effects") or [] if e.get("effect") == "motion"), None)
            if motion:
                anchor, scale = _number(motion["anchor"]["value"]), _number(motion["scale"]["value"])
                if len(anchor) == 2 and len(scale) == 1 and all(anchor) and scale[0]:
                    shown = [size / (2 * a * scale[0] / 100) for size, a in zip((w, h), anchor)]
                    crop = round(max(0.0, 1 - min(shown)), 2)
            cuts.append({"name": c.get("name", "?"), "track": number + 1,
                         "at": round(c["start"] / TICKS, 2), "until": round(c["end"] / TICKS, 2),
                         "from": round(c["sourceIn"] / TICKS, 2), "to": round(c["sourceOut"] / TICKS, 2),
                         "crop": crop})
    cuts.sort(key=lambda c: (c["at"], c["track"]))
    return {"seconds": round(seq["duration"] / TICKS, 2), "width": w, "height": h, "cuts": cuts}


def mistakes(line: dict) -> list[str]:
    """Things that are wrong whatever the request was: cropped pictures, black gaps, the same footage twice."""
    out = []
    main = [c for c in line["cuts"]]
    cropped = [c for c in main if c["crop"] > 0.03]
    if cropped:
        out.append(f"{len(cropped)} of {len(main)} clips are cropped (up to {max(c['crop'] for c in cropped):.0%} of the "
                   f"picture is outside the frame), first at {cropped[0]['at']:.1f} s. Use clip.fitToFrame.")
    covered = 0.0
    for c in main:
        if c["at"] - covered > 0.05:
            out.append(f"There's a black gap from {covered:.1f} to {c['at']:.1f} s.")
        covered = max(covered, c["until"])
    for i, a in enumerate(main):
        for b in main[i + 1:]:
            same = min(a["to"], b["to"]) - max(a["from"], b["from"])
            if a["name"] == b["name"] and same > 1 and a["track"] == b["track"]:
                out.append(f"The same {same:.1f} s of {a['name']} plays twice, at {a['at']:.1f} and {b['at']:.1f} s.")
    return out[:6]
