"""Background runner: every session runs in its own detached process, so closing a terminal
or the app never stops it, and any number of viewers can attach.

Files in the session folder:
- runner.lock  held (flock) by the runner for its whole life: the source of truth for "running"
- runner.pid   pid of the runner, for stopping it
- runner.log   everything the runner prints

The runner stops when it needs input (status "awaiting_panel", with the moderator's proposal
in state["panel_proposal"]); confirming the panel and starting it again continues the
session. SIGTERM stops the run and all its agents (status "stopped")."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

from rich.console import Console

LOCK, PID, LOG = "runner.lock", "runner.pid", "runner.log"


def is_running(root: Path) -> bool:
    lock = root / LOCK
    if not lock.exists():
        return False
    with lock.open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
    return False


def runner_pid(root: Path) -> int | None:
    try:
        return int((root / PID).read_text().strip())
    except (OSError, ValueError):
        return None


def start(root: Path, cwd: Path | None = None) -> bool:
    """Start the runner for a session in the background. Returns False if it already runs."""
    if is_running(root):
        return False
    with (root / LOG).open("a") as log:
        log.write(f"\n--- start {datetime.now().isoformat(timespec='seconds')} ---\n")
        log.flush()
        subprocess.Popen([sys.executable, "-m", "socrates", "_runner", str(root)],
                         cwd=cwd or Path.cwd(), stdin=subprocess.DEVNULL, stdout=log,
                         stderr=subprocess.STDOUT, start_new_session=True)
    # Wait until the runner holds its lock, so callers can rely on is_running().
    for _ in range(50):
        if is_running(root):
            break
        time.sleep(0.1)
    return True


def stop(root: Path, wait_s: float = 15.0) -> bool:
    """Stop a running session and its agents. Returns True if it was running."""
    pid = runner_pid(root)
    if not is_running(root) or pid is None:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    deadline = time.monotonic() + wait_s
    while is_running(root) and time.monotonic() < deadline:
        time.sleep(0.2)
    return True


def claim(root: Path):
    """Take the session lock for this process (background or foreground run) and make
    SIGTERM stop the run cleanly. Returns the lock handle, or None if another process runs
    the session."""
    from .adapters import kill_running

    lock = (root / LOCK).open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return None
    (root / PID).write_text(str(os.getpid()))

    def on_term(signum, frame):
        kill_running()
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, on_term)
    return lock


def release(root: Path, lock) -> None:
    (root / PID).unlink(missing_ok=True)
    fcntl.flock(lock, fcntl.LOCK_UN)
    lock.close()


def session_info(root: Path) -> dict:
    try:
        state = json.loads((root / "state.json").read_text())
    except (OSError, json.JSONDecodeError):
        state = {}
    try:
        title = next((line.strip() for line in (root / "request.md").read_text().splitlines()
                      if line.strip()), "")
    except OSError:
        title = ""
    running = is_running(root)
    status = state.get("status", "unknown")
    if not running and status in ("running", "framed", "panel", "new"):
        status = "interrupted"  # was working when the runner ended without finishing
    return {"name": root.name, "path": root, "status": status, "running": running,
            "cost_usd": state.get("cost_usd", 0.0), "created": state.get("created", ""),
            "rounds_done": state.get("rounds_done", 0), "title": title[:120]}


def list_sessions(base: Path) -> list[dict]:
    roots = [p for p in base.glob("*") if (p / "state.json").exists()]
    return [session_info(p) for p in sorted(roots, key=lambda p: p.name, reverse=True)]


def serve(root: Path) -> int:
    """Body of the background process (`socrates _runner <session>`)."""
    from .adapters import kill_running
    from .config import load_registry
    from .engine import Engine, Session

    lock = claim(root)
    if lock is None:
        print("Another runner already works on this session.")
        return 1
    session = Session(root)
    registry = session.state.get("registry")
    reg = load_registry(Path(registry) if registry else None)
    console = Console(force_terminal=False, width=120, log_path=False)
    engine = Engine(session, reg, console)

    done = threading.Event()

    def record_status():  # no live view here, so poll the agents' status lines ourselves
        while not done.wait(5):
            engine.poll_status()

    threading.Thread(target=record_status, daemon=True).start()
    code = 0
    try:
        engine.frame()
        if not session.state.get("panel"):
            experts = session.state.get("experts")
            if experts:
                engine.set_panel([{"name": n, "role": "general expert"}
                                  for n in reg.resolve_panel(experts)])
            else:
                panel, reasoning = engine.propose_panel()
                if session.state.get("auto_panel"):
                    engine.set_panel(panel)
                    solution = engine.run()
                    console.print(f"Done: {solution}")
                    return 0
                session.state["panel_proposal"] = {"panel": panel, "reasoning": reasoning}
                session.state["status"] = "awaiting_panel"
                session.save()
                console.print("Waiting for the panel to be confirmed.")
                return 0
        session.state.pop("error", None)
        solution = engine.run()
        console.print(f"Done: {solution}")
    except KeyboardInterrupt:
        kill_running()
        session.state["status"] = "stopped"
        session.save()
        console.print("Stopped.")
        code = 130
    except Exception as exc:  # keep the reason where viewers can see it
        traceback.print_exc()
        session.state["status"] = "failed"
        session.state["error"] = str(exc)
        session.save()
        code = 1
    finally:
        done.set()
        release(root, lock)
    return code
