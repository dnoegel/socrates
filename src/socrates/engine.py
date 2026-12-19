"""Session workspace and the debate phase engine.

Every step checks whether its output file already exists, so a session can be resumed
after an interruption or a failure simply by running it again."""

from __future__ import annotations

import itertools
import json
import os
import random
import re
import shlex
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Callable

from rich.console import Console, Group
from rich.live import Live
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from . import prompts
from .docs import fetch_library_docs
from .adapters import Adapter, CallResult, Task, kill_running, make_adapter
from .config import Expert, Registry

AdapterFactory = Callable[[Expert, Registry, float], Adapter]

# How agents call the shared document store (same interpreter, so it works under `uv run`).
DOCS_CMD = f"{shlex.quote(sys.executable)} -m socrates docs get"


def default_factory(expert: Expert, registry: Registry, max_budget: float) -> Adapter:
    return make_adapter(expert, registry.cli_for(expert), max_budget)


def slugify(text: str, words: int = 6) -> str:
    tokens = re.findall(r"[a-z0-9]+", text.lower().replace("ä", "ae").replace("ö", "oe")
                        .replace("ü", "ue").replace("ß", "ss"))
    return "-".join(tokens[:words]) or "session"


def _k(n: int) -> str:
    return f"{n / 1_000_000:.1f}M" if n >= 1_000_000 else f"{n / 1000:.0f}k" if n >= 1000 else str(n)


def format_tokens(tokens: dict) -> str:
    """e.g. '85k in (60k cached) / 12k out'"""
    cached = f" ({_k(tokens['cached'])} cached)" if tokens.get("cached") else ""
    return f"{_k(tokens.get('input', 0))} in{cached} / {_k(tokens.get('output', 0))} out"


def nonempty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


class Session:
    def __init__(self, root: Path):
        self.root = root
        self.state_file = root / "state.json"
        self.state: dict = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
        self._lock = threading.Lock()

    @classmethod
    def create(cls, base: Path, request: str, settings: dict) -> "Session":
        stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
        root = base / f"{stamp}-{slugify(request)}"
        n = 2
        while root.exists():
            root = base / f"{stamp}-{slugify(request)}-{n}"
            n += 1
        root.mkdir(parents=True)
        (root / "request.md").write_text(request.strip() + "\n")
        s = cls(root)
        s.state = {"created": datetime.now().isoformat(timespec="seconds"), "status": "new",
                   "cost_usd": 0.0, "panel": [], "rounds_done": 0, "decision": None, **settings}
        s.save()
        return s

    def save(self) -> None:
        with self._lock:
            self.state_file.write_text(json.dumps(self.state, indent=2, ensure_ascii=False))

    def p(self, *parts: str) -> Path:
        return self.root.joinpath(*parts)

    def add_cost(self, cost: float | None) -> None:
        if cost:
            with self._lock:
                self.state["cost_usd"] = round(self.state.get("cost_usd", 0.0) + cost, 6)
        self.save()

    def add_usage(self, tokens: dict | None, notional: float | None) -> None:
        with self._lock:
            u = self.state.setdefault("usage", {"calls": 0, "notional_usd": 0.0,
                                               "tokens": {"input": 0, "cached": 0, "output": 0, "reasoning": 0}})
            u["calls"] += 1
            u["notional_usd"] = round(u["notional_usd"] + (notional or 0), 6)
            for k, v in (tokens or {}).items():
                u["tokens"][k] = u["tokens"].get(k, 0) + v
        self.save()

    def usage_line(self) -> str:
        u = self.state.get("usage") or {}
        line = f"so far: ${self.state.get('cost_usd', 0):.2f} charged"
        if u.get("notional_usd"):
            line += f" (+ ~${u['notional_usd']:.2f} list price on subscriptions)"
        if u.get("tokens") and any(u["tokens"].values()):
            line += f", {format_tokens(u['tokens'])}"
        return line + f", {u.get('calls', 0)} calls"

    def log_call(self, entry: dict) -> None:
        with self._lock:
            with self.p("transcript.jsonl").open("a") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def add_note(self, text: str) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        with self.p("notes.md").open("a") as f:
            f.write(f"\n## Note from the user ({stamp})\n\n{text.strip()}\n")


def load_json(path: Path) -> dict | None:
    """Parse a JSON object defensively; agents sometimes wrap JSON in prose or fences."""
    if not nonempty(path):
        return None
    match = re.search(r"\{.*\}", path.read_text(), re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


@dataclass
class Ranking:
    order: list[str]           # labels, best first
    stats: dict[str, dict]     # label -> wins, comparisons, win_rate, blocking, acceptable, judges
    table: str


def aggregate_rankings(rankings: dict[str, dict], labels: list[str]) -> Ranking:
    """rankings[reviewer] = {"comparisons": [{"pair": [a, b], "winner": a}], "blocking": {a: [...]},
    "acceptable": {a: bool}}. Win rate over pairwise comparisons; ties broken by acceptance,
    then by fewer blocking issues."""
    stats = {lb: {"wins": 0.0, "comparisons": 0, "blocking": [], "acceptable": 0, "judges": 0}
             for lb in labels}
    for data in rankings.values():
        for comp in data.get("comparisons") or []:
            pair = comp.get("pair") or []
            if len(pair) != 2 or not all(p in stats for p in pair) or pair[0] == pair[1]:
                continue
            winner = comp.get("winner")
            for lb in pair:
                stats[lb]["comparisons"] += 1
            if winner in pair:
                stats[winner]["wins"] += 1
            else:  # tie or unusable answer
                for lb in pair:
                    stats[lb]["wins"] += 0.5
        for lb, issues in (data.get("blocking") or {}).items():
            if lb in stats and isinstance(issues, list):
                stats[lb]["blocking"] += [str(i) for i in issues if str(i).strip()]
        for lb, ok in (data.get("acceptable") or {}).items():
            if lb in stats:
                stats[lb]["judges"] += 1
                stats[lb]["acceptable"] += 1 if ok is True or str(ok).lower() == "true" else 0
    for s in stats.values():
        s["win_rate"] = round(s["wins"] / s["comparisons"], 2) if s["comparisons"] else 0.0
    order = sorted(labels, key=lambda lb: (-stats[lb]["win_rate"], -stats[lb]["acceptable"],
                                           len(stats[lb]["blocking"]), lb))
    rows = ["| proposal | win rate | wins / comparisons | acceptable | blocking issues |",
            "|---|---|---|---|---|"]
    for lb in order:
        s = stats[lb]
        rows.append(f"| {lb} | {s['win_rate']:.2f} | {s['wins']:g} / {s['comparisons']} | "
                    f"{s['acceptable']} / {s['judges']} | {len(s['blocking'])} |")
    return Ranking(order, stats, "\n".join(rows))


class Engine:
    def __init__(self, session: Session, registry: Registry, console: Console | None = None,
                 factory: AdapterFactory = default_factory):
        self.s = session
        self.reg = registry
        self.console = console or Console()
        self.factory = factory
        self.running: dict[str, tuple[Task, float]] = {}
        self.queued: list[str] = []  # "name:phase" of jobs waiting for a free slot
        self._last_status: dict[str, str] = {}
        self._running_lock = threading.Lock()
        registry.use_profiles(session.state.get("cli_profiles") or {})

    # ---------------------------------------------------------------- helpers

    @property
    def settings(self) -> dict:
        return self.s.state

    def remaining_budget(self) -> float:
        return self.settings["budget_usd"] - self.s.state.get("cost_usd", 0.0)

    def over_budget(self) -> bool:
        return self.remaining_budget() <= 0

    def role(self, name: str) -> str:
        for m in self.s.state["panel"]:
            if m["name"] == name:
                return m.get("role", "general expert")
        return "general expert"

    def call(self, name: str, task: Task) -> CallResult:
        expert = self.reg.expert(name)
        # Subscription experts (Codex, Claude plan) are not capped in dollars; Claude still
        # reports a notional API price, which is logged but not charged to the budget.
        subscription = expert.cost == "subscription"
        cap = None if subscription else max(1.0, min(10.0, self.remaining_budget()))
        adapter = self.factory(expert, self.reg, cap)
        status_rel = prompts.STATUS_FILE.format(name=name)
        status = task.cwd / status_rel
        status.parent.mkdir(parents=True, exist_ok=True)
        status.unlink(missing_ok=True)
        task = replace(task, prompt=task.prompt + prompts.status_note(status_rel))
        key = f"{name}:{task.phase}"
        with self._running_lock:
            self.running[key] = (task, time.time())
            if key in self.queued:
                self.queued.remove(key)
            self._write_live()
        try:
            result = adapter.run(task, self.settings["timeout_s"])
        finally:
            with self._running_lock:
                self.running.pop(key, None)
                self._write_live()
        fallback = False
        if not nonempty(task.expected) and result.text.strip() and task.expected.suffix == ".md":
            # The agent answered but did not write the file: keep its final message.
            task.expected.parent.mkdir(parents=True, exist_ok=True)
            task.expected.write_text(result.text)
            fallback = True
        if task.fallback and not nonempty(task.fallback) and result.text.strip():
            task.fallback.parent.mkdir(parents=True, exist_ok=True)
            task.fallback.write_text(result.text)
            fallback = True
        produced = nonempty(task.expected)
        charged = None if subscription else result.cost_usd
        self.s.add_cost(charged)
        self.s.add_usage(result.tokens, result.cost_usd if subscription else None)
        self.s.log_call({
            "ts": datetime.now().isoformat(timespec="seconds"), "phase": task.phase,
            "expert": name, "model": expert.model, "cli": expert.cli, "ok": result.ok,
            "produced": produced, "fallback": fallback, "cost_usd": charged,
            "notional_cost_usd": result.cost_usd if subscription else None,
            "duration_s": round(result.duration_s, 1), "tokens": result.tokens,
            "error": result.error,
        })
        cost = f"${charged:.3f}" if charged is not None else "subscription"
        if result.tokens:
            cost += ", " + format_tokens(result.tokens)
        mark = "[green]ok[/]" if produced else f"[red]failed[/] {result.error or 'no output file'}"
        self.console.print(f"  [dim]{time.strftime('%H:%M:%S')}[/] [cyan]{name}[/] {task.phase} "
                           f"{mark} ({result.duration_s:.0f}s, {cost})")
        return result

    # ---------------------------------------------------------------- live status

    def _written_files(self, task: Task, since: float) -> str:
        """Files the agent has written so far: its output files, and in a private folder
        everything new or changed there."""
        seen = {}
        candidates = [task.expected] + ([task.fallback] if task.fallback else [])
        if task.cwd != self.s.root and task.cwd.is_dir():
            inputs = {"request.md", "problem.md", "notes.md"}  # copied in, not written
            candidates += [p for p in task.cwd.iterdir() if p.is_file() and p.name not in inputs]
        for p in candidates:
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime >= since and st.st_size > 0:
                seen[p.name] = st.st_size
        return ", ".join(f"{n} {s / 1024:.1f} KB" for n, s in sorted(seen.items()))

    def _write_live(self) -> None:
        """live.json: what runs and waits right now, for viewers in other processes.
        Call with _running_lock held."""
        data = {"updated": time.time(),
                "running": [{"expert": k.split(":")[0], "phase": t.phase, "started": start,
                             "cwd": str(t.cwd), "expected": str(t.expected)}
                            for k, (t, start) in self.running.items()],
                "queued": [{"expert": k.split(":")[0], "phase": k.split(":", 1)[1]}
                           for k in self.queued]}
        tmp = self.s.p("live.json.tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(self.s.p("live.json"))

    def agent_status(self, name: str, task: Task) -> str:
        """The agent's own one line status; changes are recorded in logs/status.jsonl."""
        try:
            line = (task.cwd / prompts.STATUS_FILE.format(name=name)).read_text().strip()
        except OSError:
            return ""
        line = " ".join(line.split())[:200]
        key = f"{name}:{task.phase}"
        if line and self._last_status.get(key) != line:
            self._last_status[key] = line
            self.s.p("logs").mkdir(exist_ok=True)
            with self.s.p("logs", "status.jsonl").open("a") as f:
                f.write(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"),
                                    "expert": name, "phase": task.phase, "status": line},
                                   ensure_ascii=False) + "\n")
        return line

    def poll_status(self) -> None:
        """Record status changes of all running agents (used when there is no live view)."""
        with self._running_lock:
            items = list(self.running.items())
        for key, (task, _) in items:
            self.agent_status(key.split(":")[0], task)

    def content_summary(self, task: Task) -> str:
        """What the agent has produced so far, from its own files: sources and headings."""
        parts = []
        sources = [task.cwd / "sources.jsonl", task.cwd / "new_sources.jsonl"] \
            if task.cwd != self.s.root else []
        titles = []
        for f in sources:
            try:
                for line in f.read_text().splitlines():
                    try:
                        titles.append(json.loads(line).get("title") or "")
                    except (json.JSONDecodeError, AttributeError):
                        pass
            except OSError:
                pass
        if titles:
            last = titles[-1][:60]
            parts.append(f"{len(titles)} sources" + (f", latest: {last}" if last else ""))
        try:
            heads = [l.lstrip("#").strip() for l in task.expected.read_text().splitlines()
                     if l.startswith("## ")]
        except OSError:
            heads = []
        if heads:
            parts.append("sections: " + " / ".join(h[:30] for h in heads[-4:]))
        return " | ".join(parts)

    def _status(self) -> Group:
        grid = Table.grid(padding=(0, 2))
        with self._running_lock:
            items = sorted(self.running.items(), key=lambda kv: kv[1][1])
        now = time.time()
        for key, (task, start) in items:
            name = key.split(":")[0]
            elapsed = int(now - start)
            files = self._written_files(task, start) or "[dim]working...[/]"
            detail = Text.from_markup(files)
            status = self.agent_status(name, task)
            if status:
                detail.append(f"\n{status}", style="italic")
            summary = self.content_summary(task)
            if summary:
                detail.append(f"\n{summary}", style="dim")
            grid.add_row(Spinner("dots", style="yellow"), f"[cyan]{name}[/]", task.phase,
                         f"{elapsed // 60}:{elapsed % 60:02d}", detail)
        with self._running_lock:
            waiting = list(self.queued)
        for key in waiting:
            name, phase = key.split(":", 1)
            grid.add_row(Text("·", style="dim"), f"[dim]{name}[/]", f"[dim]{phase}[/]", "",
                         "[dim]queued, starts when a slot is free[/]")
        footer = Text(f"  {self.s.usage_line()}", style="dim") if items else Text("")
        return Group(grid, footer)

    @contextmanager
    def live_status(self):
        """Show one line per running agent with elapsed time and files written so far."""
        if not self.console.is_terminal:
            yield
            return
        with Live(get_renderable=self._status, console=self.console, refresh_per_second=2,
                  transient=True):
            yield

    def parallel(self, jobs: list[tuple[str, Task]]) -> None:
        if not jobs:
            return
        pool = ThreadPoolExecutor(max_workers=self.settings["parallel"])
        with self._running_lock:
            self.queued = [f"{name}:{task.phase}" for name, task in jobs]
            self._write_live()
        try:
            futures = [pool.submit(self.call, *job) for job in jobs]
            results = [f.result() for f in futures]
        except KeyboardInterrupt:
            # Stop queued jobs and the running agents, else the pool waits for them.
            pool.shutdown(wait=False, cancel_futures=True)
            kill_running()
            raise
        pool.shutdown()
        cost = sum(r.cost_usd or 0 for r, (n, _) in zip(results, jobs)
                   if self.reg.expert(n).cost != "subscription")
        tokens = {"input": 0, "cached": 0, "output": 0, "reasoning": 0}
        for r in results:
            for k, v in (r.tokens or {}).items():
                tokens[k] = tokens.get(k, 0) + v
        phase = jobs[0][1].phase
        self.console.print(f"  [bold]{phase}[/]: ${cost:.2f} charged, {format_tokens(tokens)}  "
                           f"[dim]| session {self.s.usage_line()}[/]")

    def task(self, phase: str, prompt: str, expected: Path, cwd: Path | None = None,
             tag: str = "", fallback: Path | None = None) -> Task:
        log = self.s.p("logs", f"{phase}{('-' + tag) if tag else ''}.log")
        docs = self.s.p("library", "docs")
        docs.mkdir(parents=True, exist_ok=True)
        env = {"SOCRATES_DOCS": str(docs), "SOCRATES_DOCS_CMD": DOCS_CMD}
        prompt += prompts.docs_tool(DOCS_CMD, str(docs))
        context = self.s.p("context")
        if self.s.state.get("context") and context.is_dir():
            env["SOCRATES_CONTEXT"] = str(context)
            prompt += prompts.context_note(str(context), phase)
        timeout = self.settings.get("research_timeout_s") if phase == "research" else None
        return Task(phase, prompt, cwd or self.s.root, expected, log, fallback, env, timeout)

    def fetch_docs(self) -> None:
        """Download sources from the library that are not stored yet (no agent cost)."""
        if os.environ.get("SOCRATES_NO_DOCS"):
            return
        try:
            ok, tried = fetch_library_docs(self.s.p("library"))
        except Exception as exc:  # a failing download must never stop the debate
            self.console.print(f"  [yellow]document download failed: {exc}[/]")
            return
        if tried:
            self.console.print(f"  [dim]{time.strftime('%H:%M:%S')}[/] documents: {ok} of {tried} "
                               f"sources stored in library/docs/")

    def moderator(self) -> str:
        return self.settings["moderator"]

    def active(self) -> list[str]:
        return [m["name"] for m in self.s.state["panel"]]

    def private(self, name: str) -> Path:
        d = self.s.p("private", name)
        d.mkdir(parents=True, exist_ok=True)
        for f in ("request.md", "problem.md", "notes.md"):
            if self.s.p(f).exists():
                shutil.copy(self.s.p(f), d / f)
        return d

    def require(self, names: list[str], what: str) -> list[str]:
        if len(names) < 2:
            raise RuntimeError(f"Only {len(names)} expert(s) produced {what}; need at least 2. "
                               "Check logs/ and transcript.jsonl, then run again to retry.")
        return names

    # ---------------------------------------------------------------- setup

    def frame(self, ask: bool = False) -> None:
        if nonempty(self.s.p("problem.md")):
            return
        self.console.rule("Framing the problem")
        request = self.s.p("request.md").read_text()
        self.call(self.moderator(), self.task("frame", prompts.frame(request, ask), self.s.p("problem.md")))
        if not nonempty(self.s.p("problem.md")):
            raise RuntimeError("The moderator did not produce problem.md. See logs/frame.log.")
        self.s.state["status"] = "framed"
        self.s.save()

    def reframe(self, answer: str) -> None:
        """Dialogue step before the session starts: add the user's answer to the request and
        let the moderator rewrite problem.md (and its questions)."""
        with self.s.p("request.md").open("a") as f:
            f.write(f"\n\nClarification from the user:\n{answer.strip()}\n")
        for name in ("problem.md", "questions.md"):
            self.s.p(name).unlink(missing_ok=True)
        self.frame(ask=True)

    def questions(self) -> list[str]:
        try:
            text = self.s.p("questions.md").read_text().strip()
        except OSError:
            return []
        if text.lower().strip(" .") in ("none", "keine", ""):
            return []
        return [line.strip() for line in text.splitlines() if line.strip()]

    def propose_panel(self, size_hint: str = "3 to 5") -> tuple[list[dict], str]:
        out = self.s.p("panel.json")
        if not nonempty(out):
            self.console.rule("Choosing the panel")
            summary = "\n".join(e.summary() for e in self.reg.experts.values()
                                if e.name != self.moderator())
            self.call(self.moderator(), self.task("panel", prompts.panel("problem.md", summary, size_hint), out))
        panel, reasoning = [], ""
        try:
            match = re.search(r"\{.*\}", out.read_text(), re.S)
            data = json.loads(match.group(0)) if match else {}
            reasoning = data.get("reasoning", "")
            for m in data.get("experts", []):
                if m.get("name") in self.reg.experts and m["name"] not in [p["name"] for p in panel]:
                    panel.append({"name": m["name"], "role": m.get("role", "general expert")})
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
        if len(panel) < 2:
            fallback = self.reg.presets.get("balanced") or list(self.reg.experts)[:4]
            panel = [{"name": n, "role": "general expert"} for n in fallback]
            reasoning = "Moderator proposal unusable, fell back to the 'balanced' preset."
        return panel, reasoning

    def set_panel(self, panel: list[dict]) -> None:
        for m in panel:
            self.reg.expert(m["name"])
        self.s.state["panel"] = panel
        # Let the whole panel work at once; the setting is a floor, not a cap on the panel.
        self.s.state["parallel"] = max(int(self.s.state.get("parallel", 4)), len(panel))
        self.s.state["status"] = "panel"
        self.s.save()

    # ---------------------------------------------------------------- phases

    def research(self) -> list[str]:
        jobs = []
        for name in self.active():
            if nonempty(self.s.p("research", f"{name}.md")):
                continue
            d = self.private(name)
            jobs.append((name, self.task("research", prompts.research(name, self.role(name)),
                                         d / "research.md", cwd=d, tag=name)))
        if jobs:
            self.console.rule("Phase 1: independent research")
            self.parallel(jobs)
        done = []
        for name in self.active():
            d = self.s.p("private", name)
            if nonempty(d / "research.md") and not nonempty(self.s.p("research", f"{name}.md")):
                self.s.p("research").mkdir(exist_ok=True)
                shutil.copy(d / "research.md", self.s.p("research", f"{name}.md"))
                if (d / "sources.jsonl").exists():
                    shutil.copy(d / "sources.jsonl", self.s.p("research", f"{name}.sources.jsonl"))
            if nonempty(self.s.p("research", f"{name}.md")):
                done.append(name)
        return self.require(done, "research")

    def library(self, researchers: list[str]) -> None:
        index = self.s.p("library", "index.md")
        if nonempty(index):
            return
        self.console.rule("Building the shared library")
        self.s.p("library").mkdir(exist_ok=True)
        files = []
        for name in researchers:
            files.append(f"research/{name}.md")
            if self.s.p("research", f"{name}.sources.jsonl").exists():
                files.append(f"research/{name}.sources.jsonl")
        self.call(self.moderator(), self.task("library", prompts.build_library(files), index))
        if not nonempty(index):
            # Keep going without a curated index: concatenate the raw research.
            index.write_text("# Library (uncurated)\n\n" + "\n\n".join(
                self.s.p(f).read_text() for f in files if f.endswith(".md")))
        lib_sources = self.s.p("library", "sources.jsonl")
        if not nonempty(lib_sources):
            with lib_sources.open("w") as out:
                for f in files:
                    if f.endswith(".jsonl"):
                        out.write(self.s.p(f).read_text())
        self.fetch_docs()

    def propose(self, researchers: list[str]) -> list[str]:
        jobs = []
        for name in researchers:
            if nonempty(self.s.p("proposals", f"v1-{name}.md")):
                continue
            d = self.private(name)
            if (d / "library").exists():
                shutil.rmtree(d / "library")
            shutil.copytree(self.s.p("library"), d / "library", ignore=shutil.ignore_patterns("docs"))
            jobs.append((name, self.task("propose", prompts.propose(name, self.role(name)),
                                         d / "proposal.md", cwd=d, tag=name)))
        if jobs:
            self.console.rule("Phase 2: independent proposals")
            self.parallel(jobs)
        done = []
        self.s.p("proposals").mkdir(exist_ok=True)
        self.s.p("library", "additions").mkdir(parents=True, exist_ok=True)
        for name in researchers:
            d = self.s.p("private", name)
            target = self.s.p("proposals", f"v1-{name}.md")
            if nonempty(d / "proposal.md") and not nonempty(target):
                shutil.copy(d / "proposal.md", target)
                if nonempty(d / "new_sources.jsonl"):
                    shutil.copy(d / "new_sources.jsonl",
                                self.s.p("library", "additions", f"propose-{name}.jsonl"))
            if nonempty(target):
                done.append(name)
        return self.require(done, "a proposal")

    # ---------------------------------------------------------------- review rounds
    #
    # Each round is a small peer review: anonymous reviews, author rebuttals, a pairwise
    # ranking after the rebuttals, and a meta review by the moderator as area chair. If the
    # area chair does not accept a proposal, the best proposals are revised and one expert
    # writes a combined proposal; those compete in the next round.

    def rdir(self, r: int, *parts: str) -> Path:
        return self.s.p("rounds", f"r{r}", *parts)

    def rel(self, path: Path) -> str:
        return str(path.relative_to(self.s.root))

    def round_info(self, r: int) -> dict:
        return self.s.state.setdefault("rounds", {}).get(str(r))

    def open_round(self, r: int, candidates: dict[str, dict]) -> dict:
        """candidates: cid -> {"file": session-relative path, "owner": expert}. Assigns
        shuffled letters and publishes anonymous copies for the reviewers."""
        info = self.round_info(r)
        if info:
            return info
        cids = sorted(candidates)
        random.Random(f"{self.s.root.name}-{r}").shuffle(cids)
        labels = {chr(ord("A") + i): cid for i, cid in enumerate(cids)}
        self.rdir(r, "proposals").mkdir(parents=True, exist_ok=True)
        for label, cid in labels.items():
            shutil.copy(self.s.p(candidates[cid]["file"]), self.rdir(r, "proposals", f"{label}.md"))
        reviewers = {f"reviewer-{i + 1}": name for i, name in enumerate(self.active())}
        info = {"candidates": candidates, "labels": labels, "reviewers": reviewers}
        self.s.state["rounds"][str(r)] = info
        self.s.save()
        return info

    def owned(self, info: dict, expert: str) -> list[str]:
        return [lb for lb, cid in info["labels"].items() if info["candidates"][cid]["owner"] == expert]

    def proposal_files(self, r: int, info: dict) -> list[str]:
        return [self.rel(self.rdir(r, "proposals", f"{lb}.md")) for lb in sorted(info["labels"])]

    def existing(self, paths: list[Path]) -> list[str]:
        return [self.rel(p) for p in paths if nonempty(p)]

    def review_step(self, r: int, info: dict) -> list[str]:
        jobs = []
        meta_prev = self.rdir(r - 1, "meta.md") if r > 1 else None
        for rid, name in info["reviewers"].items():
            out = self.rdir(r, "reviews", f"{rid}.md")
            if nonempty(out):
                continue
            own = self.owned(info, name)
            if len(own) == len(info["labels"]):
                continue  # nothing to review
            out.parent.mkdir(parents=True, exist_ok=True)
            prompt = prompts.review(name, self.role(name), r, self.proposal_files(r, info), own,
                                    self.rel(meta_prev) if meta_prev and nonempty(meta_prev) else None,
                                    self.rel(out), f"library/additions/r{r}-review-{name}.jsonl")
            jobs.append((name, self.task("review", prompt, out, tag=f"r{r}-{name}")))
        if jobs:
            self.console.rule(f"Round {r}: anonymous reviews")
            self.parallel(jobs)
        reviews = self.existing([self.rdir(r, "reviews", f"{rid}.md") for rid in info["reviewers"]])
        if len(reviews) < 1:
            raise RuntimeError(f"Round {r}: no reviews were written. Check logs/, then run again.")
        return reviews

    def rebuttal_step(self, r: int, info: dict, reviews: list[str]) -> list[str]:
        jobs = []
        for label, cid in info["labels"].items():
            out = self.rdir(r, "rebuttals", f"{label}.md")
            if nonempty(out):
                continue
            owner = info["candidates"][cid]["owner"]
            out.parent.mkdir(parents=True, exist_ok=True)
            prompt = prompts.rebuttal(owner, r, label, self.rel(self.rdir(r, "proposals", f"{label}.md")),
                                      reviews, self.rel(out))
            jobs.append((owner, self.task("rebuttal", prompt, out, tag=f"r{r}-{label}")))
        if jobs:
            self.console.rule(f"Round {r}: author rebuttals")
            self.parallel(jobs)
        return self.existing([self.rdir(r, "rebuttals", f"{lb}.md") for lb in sorted(info["labels"])])

    def ranking_step(self, r: int, info: dict, reviews: list[str], rebuttals: list[str]) -> Ranking:
        jobs = []
        for rid, name in info["reviewers"].items():
            out = self.rdir(r, "rankings", f"{rid}.json")
            if load_json(out) is not None:
                continue
            own = self.owned(info, name)
            judged = [lb for lb in sorted(info["labels"]) if lb not in own]
            if not judged:
                continue
            pairs = list(itertools.combinations(judged, 2))
            out.parent.mkdir(parents=True, exist_ok=True)
            prompt = prompts.rank(name, r, self.proposal_files(r, info), own, reviews, rebuttals,
                                  pairs, judged, self.rel(out))
            jobs.append((name, self.task("rank", prompt, out, tag=f"r{r}-{name}")))
        if jobs:
            self.console.rule(f"Round {r}: ranking after rebuttals")
            self.parallel(jobs)
        rankings = {rid: d for rid in info["reviewers"]
                    if (d := load_json(self.rdir(r, "rankings", f"{rid}.json"))) is not None}
        if not rankings:
            raise RuntimeError(f"Round {r}: no usable rankings. Check logs/, then run again.")
        return aggregate_rankings(rankings, sorted(info["labels"]))

    def new_source_files(self, r: int) -> list[str]:
        def fresh(name: str) -> bool:
            return (name.startswith(f"r{r}-") or name.startswith(f"r{r - 1}-revise-")
                    or name.startswith(f"r{r - 1}-combine-") or (r == 1 and name.startswith("propose-")))
        return sorted(self.rel(p) for p in self.s.p("library", "additions").glob("*.jsonl") if fresh(p.name))

    def meta_step(self, r: int, info: dict, reviews: list[str], rebuttals: list[str],
                  ranking: Ranking) -> dict:
        md, js = self.rdir(r, "meta.md"), self.rdir(r, "meta.json")
        if not nonempty(md):
            self.console.rule(f"Round {r}: meta review")
            prompt = prompts.meta_review(r, self.settings["max_rounds"], self.proposal_files(r, info),
                                         reviews, rebuttals, ranking.table, self.new_source_files(r),
                                         self.rel(md), self.rel(js))
            self.call(self.moderator(), self.task("meta", prompt, md, tag=f"r{r}"))
        data = load_json(js) or {}
        top = ranking.order[0]
        winner = data.get("winner") if data.get("winner") in info["labels"] else top
        accept = str(data.get("decision", "")).lower() == "accept"
        if not data:
            # No usable decision: accept the top proposal only if every judge accepts it.
            s = ranking.stats[top]
            accept = bool(s["judges"]) and s["acceptable"] == s["judges"] and not s["blocking"]
        if accept and ranking.stats[winner]["blocking"]:
            accept = False  # an unresolved blocking issue vetoes acceptance
        decision = {"round": r, "accept": accept, "winner_label": winner,
                    "winner": info["labels"][winner],
                    "reason": data.get("reason", "decided by the ranking (no usable meta decision)")}
        return decision

    def evolve_step(self, r: int, info: dict, ranking: Ranking, reviews: list[str]) -> dict:
        """Revise the top proposals and write one combined proposal; returns next candidates."""
        top = ranking.order[:2]
        meta = self.rel(self.rdir(r, "meta.md"))
        jobs, nxt = [], {}
        for label in top:
            cid = info["labels"][label]
            owner = info["candidates"][cid]["owner"]
            out = self.s.p("proposals", f"v{r + 1}-{cid}.md")
            nxt[cid] = {"file": self.rel(out), "owner": owner}
            if nonempty(out):
                continue
            prompt = prompts.revise(owner, self.role(owner), r, label,
                                    self.rel(self.rdir(r, "proposals", f"{label}.md")), reviews,
                                    self.rel(self.rdir(r, "rebuttals", f"{label}.md")), meta,
                                    self.rel(out), f"library/additions/r{r}-revise-{owner}.jsonl")
            jobs.append((owner, self.task("revise", prompt, out, tag=f"r{r}-{label}")))
        # The combined proposal is written by the best-ranked expert who does not own a top proposal.
        top_owners = {info["candidates"][info["labels"][lb]]["owner"] for lb in top}
        combiner = next((info["candidates"][info["labels"][lb]]["owner"] for lb in ranking.order
                         if info["candidates"][info["labels"][lb]]["owner"] not in top_owners), None)
        if combiner is None:
            combiner = next((n for n in self.active() if n not in top_owners), None)
        if combiner and len(info["labels"]) >= 3:
            out = self.s.p("proposals", f"mix-r{r}.md")
            nxt[f"mix-r{r}"] = {"file": self.rel(out), "owner": combiner}
            if not nonempty(out):
                prompt = prompts.combine(combiner, self.role(combiner), r, self.proposal_files(r, info),
                                         reviews, meta, self.rel(out),
                                         f"library/additions/r{r}-combine-{combiner}.jsonl")
                jobs.append((combiner, self.task("combine", prompt, out, tag=f"r{r}")))
        if jobs:
            self.console.rule(f"Round {r}: revise the best and combine")
            self.parallel(jobs)
        # A failed revision keeps the previous version; a failed combination is dropped.
        for cid, c in list(nxt.items()):
            if not nonempty(self.s.p(c["file"])):
                if cid.startswith("mix-"):
                    del nxt[cid]
                else:
                    c["file"] = info["candidates"][cid]["file"]
        return nxt

    def synthesize(self, r: int, info: dict, ranking: Ranking, decision: dict) -> None:
        out = self.s.p("solution.md")
        if nonempty(out):
            return
        self.console.rule("Synthesis")
        winner = decision["winner_label"]
        outcome = (f"proposal {winner} was accepted by the area chair in round {r}" if decision["accept"]
                   else f"no proposal was accepted within the limits; proposal {winner} is the best ranked")
        metas = self.existing([self.rdir(i, "meta.md") for i in range(1, r + 1)])
        self.call(self.moderator(), self.task(
            "synthesis", prompts.synthesize(self.proposal_files(r, info), metas, ranking.table, outcome), out))

    def show_ranking(self, info: dict, ranking: Ranking) -> None:
        table = Table(title="Ranking after rebuttals")
        for col in ("proposal", "author", "win rate", "acceptable", "blocking"):
            table.add_column(col)
        for lb in ranking.order:
            s = ranking.stats[lb]
            cid = info["labels"][lb]
            table.add_row(lb, f"{cid} ({info['candidates'][cid]['owner']})", f"{s['win_rate']:.2f}",
                          f"{s['acceptable']}/{s['judges']}", str(len(s["blocking"])))
        self.console.print(table)

    # ---------------------------------------------------------------- main loop

    def run(self) -> Path:
        if not self.s.state.get("panel"):
            raise RuntimeError("No panel set for this session.")
        if nonempty(self.s.p("solution.md")):
            self.console.print("Session already has solution.md.")
            return self.s.p("solution.md")
        if self.s.p("votes").exists():
            raise RuntimeError("This session was started with an older Socrates version and "
                               "cannot be resumed with the new review rounds.")
        self.s.state["status"] = "running"
        self.s.save()
        researchers = self.research()
        self.library(researchers)
        if self.over_budget() and not self.s.p("proposals").exists():
            raise RuntimeError(f"Budget used up after research (${self.s.state['cost_usd']:.2f}). "
                               "Run again with a higher --budget to continue.")
        authors = self.propose(researchers)

        candidates = {a: {"file": f"proposals/v1-{a}.md", "owner": a} for a in authors}
        max_rounds = self.settings["max_rounds"]
        state = None
        for r in range(1, max_rounds + 1):
            if r > 1 and self.over_budget():
                self.console.print(f"[yellow]Budget reached (${self.s.state['cost_usd']:.2f}).[/]")
                break
            info = self.open_round(r, candidates)
            reviews = self.review_step(r, info)
            rebuttals = self.rebuttal_step(r, info, reviews)
            ranking = self.ranking_step(r, info, reviews, rebuttals)
            self.show_ranking(info, ranking)
            decision = self.meta_step(r, info, reviews, rebuttals, ranking)
            self.fetch_docs()  # sources the meta review merged into the library
            state = (r, info, ranking, decision)
            self.s.state["rounds_done"] = r
            self.s.state["decision"] = decision
            self.s.save()
            if decision["accept"]:
                self.console.print(f"[green]Accepted: proposal {decision['winner_label']} "
                                   f"({decision['winner']}). {decision['reason']}[/]")
                break
            self.console.print(f"[yellow]Continue. Best so far: {decision['winner_label']} "
                               f"({decision['winner']}).[/]")
            if r == max_rounds or self.over_budget():
                break
            candidates = self.evolve_step(r, info, ranking, reviews)

        if state:
            self.synthesize(*state)
        self.s.state["status"] = "done"
        self.s.save()
        return self.s.p("solution.md")
