"""Tidy up after Claude Code: end its helper programs once the session that started them is gone.

Each Claude Code session (the Claude app, VS Code, a terminal, or Jarvis's own brain and code mode)
starts helpers: plugin servers such as the Discord plugin (bun ... server.ts) and MCP servers such as
Jarvis's mcp_server.py. They're meant to stop with the session, but on Windows they're often left
running when it closes, each holding on to memory (one was found using 740 MB four days later).

A helper is ended only when no Claude Code / Codex program is among its parents any more, so the ones
belonging to sessions that are still open are left alone. Same for a headless `claude` whose parent
has closed (e.g. a brain request that timed out).
"""

import os
import threading
import time
from pathlib import Path

PLUGINS = str(Path.home() / ".claude" / "plugins").lower()
JARVIS_MCP = str(Path(__file__).with_name("mcp_server.py")).lower()  # only Jarvis's own, not other projects'
OWNERS = ("claude", "codex")  # program names that own helpers
MIN_AGE_S = 120  # never touch anything this new (it may still be starting up)


def _name(p) -> str:
    try:
        return (p.name() or "").lower()
    except Exception:
        return ""


def _cmd(p) -> str:
    try:
        return " ".join(p.cmdline()).lower().replace("/", "\\")
    except Exception:
        return ""


def _is_helper(p) -> bool:
    """A plugin or MCP server started by Claude Code."""
    cmd = _cmd(p)
    if PLUGINS in cmd or JARVIS_MCP in cmd:
        return True
    if _name(p).startswith(("bun", "node")):
        try:
            return p.cwd().lower().startswith(PLUGINS)
        except Exception:
            return False
    return False


def _is_claude_cli(p) -> bool:
    """Claude Code's own program (not the Claude desktop app, which lives in WindowsApps)."""
    if not _name(p).startswith("claude"):
        return False
    try:
        return "windowsapps" not in (p.exe() or "").lower()
    except Exception:
        return False


def _owned(p) -> bool:
    """Is a Claude Code / Codex program (still running) among its parents?"""
    try:
        cur = p.parent()  # psutil checks the start time, so a reused process id doesn't count
        for _ in range(10):
            if cur is None:
                return False
            if _name(cur).startswith(OWNERS):
                return True
            cur = cur.parent()
    except Exception:
        return True  # can't tell: leave it
    return True


def _orphaned(p) -> bool:
    try:
        return p.parent() is None
    except Exception:
        return False


def find():
    """Leftover processes to end (the top of each leftover group; its children go with it)."""
    import psutil

    now, found = time.time(), []
    for p in psutil.process_iter():
        try:
            if p.pid == os.getpid() or now - p.create_time() < MIN_AGE_S:
                continue
        except Exception:
            continue
        if (_is_helper(p) and not _owned(p)) or (_is_claude_cli(p) and _orphaned(p)):
            found.append(p)
    ids = {p.pid for p in found}
    return [p for p in found if not _ancestor_in(p, ids)]  # children are ended with their parent


def _ancestor_in(p, ids) -> bool:
    try:
        return any(a.pid in ids for a in p.parents())
    except Exception:
        return False


def end_all() -> tuple[int, float]:
    """End the leftovers. Returns (how many programs, MB freed)."""
    import psutil

    count, freed = 0, 0.0
    for top in find():
        try:
            group = [top] + top.children(recursive=True)
        except psutil.Error:
            continue
        for p in group:
            try:
                freed += p.memory_info().rss / 1e6
                p.kill()
                count += 1
            except psutil.Error:
                pass
        psutil.wait_procs(group, timeout=3)
    return count, freed


def sweep() -> None:
    try:
        count, mb = end_all()
        if count:
            print(f"  (closed {count} leftover Claude helper programs, freeing about {mb:.0f} MB)")
    except Exception as e:
        print(f"  (couldn't check for leftover Claude helpers: {e})")


def watch(every_s: int = 600) -> None:
    """Background thread: tidy up now, then every 10 minutes."""
    while True:
        sweep()
        time.sleep(every_s)


def sweep_soon(delay_s: float = 5) -> None:
    """Tidy up shortly (after something that used Claude Code finishes)."""
    t = threading.Timer(delay_s, sweep)
    t.daemon = True
    t.start()
