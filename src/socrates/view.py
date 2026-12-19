"""Read model for the app: everything is derived from files in the session folder, so any
number of viewers can attach to a session that runs in another process."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import runner
from .prompts import STATUS_FILE


def _json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return default


def _jsonl(path: Path) -> list[dict]:
    out = []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


@dataclass
class AgentView:
    name: str
    role: str
    state: str = "idle"  # running, queued, idle, failed
    phase: str = ""
    elapsed: int = 0
    status: str = ""
    history: list[tuple[str, str]] = field(default_factory=list)
    file: Path | None = None
    sources: int = 0
    calls: int = 0


@dataclass
class SessionView:
    root: Path
    name: str
    title: str
    status: str
    running: bool
    phase: str
    elapsed: int
    cost_usd: float
    budget_usd: float
    usage: str
    rounds_done: int
    max_rounds: int
    error: str
    agents: list[AgentView]
    panel_proposal: dict | None
    solution: Path | None


PHASE_NAMES = {"frame": "framing", "panel": "choosing the panel", "research": "research",
               "library": "building the library", "propose": "proposals", "review": "reviews",
               "rebuttal": "rebuttals", "rank": "ranking", "meta": "meta review",
               "revise": "revisions", "combine": "combined proposal", "synthesis": "synthesis"}


INPUTS = {"request.md", "problem.md", "notes.md"}  # copied into agent folders, not their work


def _own_files(folder: Path) -> list[Path]:
    return [f for f in folder.glob("*.md") if f.name not in INPUTS]


def _newest(paths) -> Path | None:
    best, best_m = None, -1.0
    for p in paths:
        try:
            m = p.stat().st_mtime
        except OSError:
            continue
        if p.is_file() and p.stat().st_size > 0 and m > best_m:
            best, best_m = p, m
    return best


def _count_sources(cwd: Path) -> int:
    return sum(len(_jsonl(cwd / f)) for f in ("sources.jsonl", "new_sources.jsonl"))


def _last_output(root: Path, name: str, moderator: bool) -> Path | None:
    if moderator:
        cands = [root / "problem.md", root / "library" / "index.md", root / "solution.md"]
        cands += list(root.glob("rounds/r*/meta.md"))
    else:
        cands = [root / "research" / f"{name}.md"]
        cands += list(root.glob(f"proposals/*-{name}.md"))
        cands += list(root.glob(f"rounds/r*/reviews/*{name}*"))
        cands += _own_files(root / "private" / name)
    return _newest(cands)


def load(root: Path) -> SessionView:
    state = _json(root / "state.json", {})
    info = runner.session_info(root)
    running = info["running"]
    live = _json(root / "live.json", {}) if running else {}
    now = time.time()
    calls = _jsonl(root / "transcript.jsonl")
    history = _jsonl(root / "logs" / "status.jsonl")
    moderator = state.get("moderator", "")

    members = [(m["name"], m.get("role", "")) for m in state.get("panel") or []]
    if moderator:
        members.append((moderator, "moderator"))
    agents = {n: AgentView(name=n, role=r) for n, r in members}
    for c in calls:
        a = agents.get(c.get("expert"))
        if a:
            a.calls += 1
            a.state = "idle" if c.get("produced", c.get("ok")) else "failed"
            a.phase = c.get("phase", "")
    for h in history:
        a = agents.get(h.get("expert"))
        if a:
            a.history.append((h.get("ts", "")[11:16], h.get("status", "")))
    for a in agents.values():
        a.history = a.history[-8:]
        a.file = _last_output(root, a.name, a.role == "moderator")
        if a.history:
            a.status = a.history[-1][1]
        priv = root / "private" / a.name
        if priv.is_dir():
            a.sources = _count_sources(priv)
        elif (root / "research" / f"{a.name}.sources.jsonl").exists():
            a.sources = len(_jsonl(root / "research" / f"{a.name}.sources.jsonl"))
    phases = []
    for r in live.get("running", []):
        a = agents.setdefault(r["expert"], AgentView(name=r["expert"], role=""))
        a.state, a.phase = "running", r["phase"]
        a.elapsed = int(now - r.get("started", now))
        cwd = Path(r["cwd"])
        try:
            a.status = " ".join((cwd / STATUS_FILE.format(name=a.name)).read_text().split())[:200]
        except OSError:
            pass
        expected = Path(r["expected"])
        if expected.exists() and expected.stat().st_size:
            a.file = expected
        elif cwd != root:
            a.file = _newest(_own_files(cwd)) or a.file
        if cwd != root:
            a.sources = _count_sources(cwd)
        phases.append(r["phase"])
    for q in live.get("queued", []):
        a = agents.get(q["expert"])
        if a and a.state != "running":
            a.state, a.phase = "queued", q["phase"]
            phases.append(q["phase"])

    status = info["status"]
    if phases:
        phase = PHASE_NAMES.get(phases[0], phases[0])
    else:
        phase = {"awaiting_panel": "waiting for your panel choice", "done": "finished",
                 "stopped": "stopped", "failed": "failed", "interrupted": "interrupted",
                 "framed": "framed", "new": "new"}.get(status, status)
    try:
        created = datetime.fromisoformat(state.get("created", "")).timestamp()
    except ValueError:
        created = now
    try:
        end = now if running else (root / "state.json").stat().st_mtime
    except OSError:
        end = now
    session_usage = ""
    try:
        from .engine import Session
        session_usage = Session(root).usage_line()
    except Exception:
        pass
    solution = root / "solution.md"
    return SessionView(
        root=root, name=root.name, title=info["title"], status=status, running=running,
        phase=phase, elapsed=int(max(0, end - created)), cost_usd=state.get("cost_usd", 0.0),
        budget_usd=state.get("budget_usd", 0.0), usage=session_usage,
        rounds_done=state.get("rounds_done", 0), max_rounds=state.get("max_rounds", 0),
        error=state.get("error", ""), agents=list(agents.values()),
        panel_proposal=state.get("panel_proposal") if status == "awaiting_panel" else None,
        solution=solution if solution.exists() and solution.stat().st_size else None)


@dataclass
class CatalogueEntry:
    url: str
    title: str
    finders: list[str]
    relevance: str


def catalogue(root: Path) -> tuple[list[CatalogueEntry], int]:
    """All sources the panel has read, those found by several experts first, plus the number
    of documents in the shared store."""
    files = list(root.glob("private/*/sources.jsonl")) + list(root.glob("private/*/new_sources.jsonl"))
    files += list(root.glob("research/*.sources.jsonl")) + [root / "library" / "sources.jsonl"]
    files += list(root.glob("library/additions/*.jsonl"))
    entries: dict[str, CatalogueEntry] = {}
    for f in files:
        default_finder = f.parent.name if f.parent.parent.name == "private" else ""
        for s in _jsonl(f):
            url = s.get("url")
            if not isinstance(url, str):
                continue
            e = entries.setdefault(url, CatalogueEntry(url, s.get("title") or url, [],
                                                       str(s.get("relevance", ""))))
            finder = s.get("found_by") or default_finder
            if finder and finder not in e.finders:
                e.finders.append(finder)
            if not e.title or e.title == url:
                e.title = s.get("title") or url
    docs = sum(1 for d in _jsonl(root / "library" / "docs" / "index.jsonl") if d.get("status") == "ok")
    rank = {"high": 0, "medium": 1, "low": 2}
    ordered = sorted(entries.values(), key=lambda e: (-len(e.finders), rank.get(e.relevance.lower(), 3)))
    return ordered, docs


def fmt_elapsed(seconds: int) -> str:
    h, rest = divmod(max(0, seconds), 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


@dataclass
class FeedItem:
    ts: str
    expert: str
    text: str
    kind: str  # status, done, failed


def feed(root: Path, limit: int = 80) -> list[FeedItem]:
    """What the panel has been doing, newest first: status lines and finished calls."""
    items = [FeedItem(h.get("ts", ""), h.get("expert", ""), h.get("status", ""), "status")
             for h in _jsonl(root / "logs" / "status.jsonl")]
    for c in _jsonl(root / "transcript.jsonl"):
        ok = c.get("produced", c.get("ok"))
        cost = c.get("cost_usd")
        price = f", ${cost:.2f}" if cost else ""
        minutes = round((c.get("duration_s") or 0) / 60)
        text = (f"finished {c.get('phase', '')} ({minutes} min{price})" if ok
                else f"failed {c.get('phase', '')}: {c.get('error') or 'no output'}")
        items.append(FeedItem(c.get("ts", ""), c.get("expert", ""), text, "done" if ok else "failed"))
    items.sort(key=lambda i: i.ts, reverse=True)
    return items[:limit]
