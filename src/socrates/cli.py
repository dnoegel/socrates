"""Command line interface."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from .adapters import clean_env, kill_running
from .context import snapshot
from .config import Registry, load_registry
from .engine import Engine, Session, format_tokens
from . import runner

app = typer.Typer(help="Socrates: let a panel of AI agents research and debate a hard problem. "
                       "Without a command it opens the app.",
                  invoke_without_command=True, add_completion=False)
models_app = typer.Typer(help="Inspect the model registry.", invoke_without_command=True)
app.add_typer(models_app, name="models")
docs_app = typer.Typer(help="Shared document store of a session.")
app.add_typer(docs_app, name="docs")
console = Console()

RegistryOpt = typer.Option(None, "--registry", help="Use another registry file.")
CliOpt = typer.Option(None, "--cli", help="Use another cli profile, e.g. claude=claude-private.")


def parse_cli_profiles(values: list[str] | None) -> dict[str, str]:
    out = {}
    for v in values or []:
        slot, _, profile = v.partition("=")
        if not profile:
            raise typer.BadParameter(f"--cli expects slot=profile, got '{v}'")
        out[slot.strip()] = profile.strip()
    return out


def sessions_dir() -> Path:
    return Path(os.environ.get("SOCRATES_SESSIONS", "sessions")).resolve()


def find_session(name: str | None) -> Session:
    base = sessions_dir()
    if name:
        path = Path(name)
        if not path.exists():
            path = base / name
        if not (path / "state.json").exists():
            raise typer.BadParameter(f"No session at {path}")
        return Session(path)
    candidates = sorted(p for p in base.glob("*") if (p / "state.json").exists())
    if not candidates:
        raise typer.BadParameter(f"No sessions in {base}. Start one with: socrates new \"...\"")
    return Session(candidates[-1])


def show_panel(reg: Registry, panel: list[dict], reasoning: str = "") -> None:
    table = Table(title="Panel")
    for col in ("expert", "model", "via", "cost", "role"):
        table.add_column(col)
    for m in panel:
        e = reg.expert(m["name"])
        table.add_row(e.name, e.model, e.cli, e.cost, m.get("role", ""))
    console.print(table)
    if reasoning:
        console.print(f"[dim]{reasoning}[/]")
    families = [reg.expert(m["name"]).family for m in panel]
    if len(set(families)) < len(families):
        console.print("[yellow]Note: several experts share a model family; they tend to agree too easily.[/]")


def choose_panel(engine: Engine, reg: Registry, experts: str | None, yes: bool) -> None:
    if experts:
        panel = [{"name": n, "role": "general expert"} for n in reg.resolve_panel(experts)]
        reasoning = "Chosen by the user."
    else:
        with engine.live_status():
            panel, reasoning = engine.propose_panel()
    show_panel(reg, panel, reasoning)
    while not yes:
        answer = typer.prompt("Enter to accept, or a preset / comma separated experts", default="",
                              show_default=False).strip()
        if not answer:
            break
        try:
            panel = [{"name": n, "role": "general expert"} for n in reg.resolve_panel(answer)]
        except KeyError as exc:
            console.print(f"[red]{exc}[/]")
            continue
        show_panel(reg, panel)
    engine.set_panel(panel)


def launch_app(session: Path | None = None) -> None:
    from .tui import SocratesApp

    SocratesApp(sessions_dir(), session).run()


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


@app.callback()
def main_callback(ctx: typer.Context):
    if ctx.invoked_subcommand is None:
        if not interactive():
            console.print(ctx.get_help())
            raise typer.Exit()
        launch_app()


@app.command()
def resume(session: Optional[str] = typer.Argument(None, help="Session folder or name (default: the list).")):
    """Open the app on a session (or on the session list) to watch and steer it."""
    launch_app(find_session(session).root if session else None)


def detach_run(s: Session) -> None:
    runner.start(s.root)
    console.print(f"Running in the background. Follow with: tail -f {s.root / runner.LOG}\n"
                  f"Stop with: socrates stop {s.root.name}")


def stopped(engine: Engine) -> None:
    n = kill_running()
    console.print(f"\n[yellow]Stopped[/] ({n} running agent(s) ended). "
                  f"Resume with: socrates run {engine.s.root.name}")
    raise typer.Exit(130)


def run_engine(engine: Engine) -> None:
    lock = runner.claim(engine.s.root)
    if lock is None:
        raise typer.BadParameter("This session is already running. Stop it first with: socrates stop")
    try:
        with engine.live_status():
            solution = engine.run()
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1)
    except KeyboardInterrupt:
        engine.s.state["status"] = "stopped"
        engine.s.save()
        stopped(engine)
    finally:
        runner.release(engine.s.root, lock)
    state = engine.s.state
    console.rule("Done")
    console.print(f"Solution: {solution}")
    console.print(f"Rounds: {state.get('rounds_done')}. Usage {engine.s.usage_line()}")


@app.command()
def new(
    problem: Optional[str] = typer.Argument(None, help="The problem, as text."),
    file: Optional[Path] = typer.Option(None, "--file", "-f", help="Read the problem from a file."),
    experts: Optional[str] = typer.Option(None, "--experts", "-e", help="Preset or comma separated experts."),
    moderator: Optional[str] = typer.Option(None, "--moderator", "-m"),
    max_rounds: Optional[int] = typer.Option(None, "--max-rounds", "-r"),
    budget: Optional[float] = typer.Option(None, "--budget", "-b", help="USD limit for priced calls."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Accept the proposed panel without asking."),
    no_run: bool = typer.Option(False, "--no-run", help="Stop after framing and panel choice."),
    detach: bool = typer.Option(False, "--detach", "-d", help="Run in the background after the panel is set."),
    headless: bool = typer.Option(False, "--headless", help="Plain terminal output instead of the app."),
    context: Optional[list[Path]] = typer.Option(
        None, "--context", "-c",
        help="Existing work to build on: a file, folder or whole project (repeatable). "
             "Without it the panel researches from scratch."),
    cli: Optional[list[str]] = CliOpt,
    registry: Optional[Path] = RegistryOpt,
):
    """Start a new session: frame the problem, pick a panel, run the debate."""
    if file:
        problem = file.read_text()
    if not problem:
        raise typer.BadParameter("Give the problem as text or with --file.")
    for path in context or []:
        if not path.expanduser().exists():
            raise typer.BadParameter(f"Context path does not exist: {path}")
    reg = load_registry(registry)
    st = reg.settings
    settings = {
        "moderator": moderator or st.moderator,
        "max_rounds": max_rounds or st.max_rounds,
        "budget_usd": budget if budget is not None else st.budget_usd,
        "timeout_s": st.timeout_s,
        "research_timeout_s": st.research_timeout_s,
        "parallel": st.parallel,
        "cli_profiles": parse_cli_profiles(cli),
        "registry": str(registry.resolve()) if registry else None,
    }
    reg.use_profiles(settings["cli_profiles"])
    reg.expert(settings["moderator"])
    session = Session.create(sessions_dir(), problem, settings)
    console.print(f"Session: {session.root}")
    if context:
        summary = snapshot(context, session.p("context"))
        session.state["context"] = summary
        session.save()
        skipped = f", {summary['skipped']} skipped (see context/MANIFEST.md)" if summary["skipped"] else ""
        console.print(f"Mode: building on existing work, {summary['files']} files "
                      f"({summary['bytes'] / 1e6:.1f} MB) copied to context/{skipped}")
    else:
        console.print("Mode: research from scratch (no --context given)")
    if not (headless or no_run or detach) and interactive():
        if experts:
            reg.resolve_panel(experts)
            session.state["experts"] = experts
        session.state["auto_panel"] = yes
        session.save()
        runner.start(session.root)
        launch_app(session.root)
        return
    engine = Engine(session, reg, console)
    try:
        with engine.live_status():
            engine.frame()
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1)
    except KeyboardInterrupt:
        stopped(engine)
    console.print(f"[dim]Problem statement: {session.p('problem.md')} (edit it before running if needed)[/]")
    choose_panel(engine, reg, experts, yes)
    if no_run:
        console.print(f"Continue with: socrates run {session.root.name}")
        return
    if detach:
        detach_run(session)
        return
    run_engine(engine)


@app.command()
def run(
    session: Optional[str] = typer.Argument(None, help="Session folder or name (default: latest)."),
    experts: Optional[str] = typer.Option(None, "--experts", "-e", help="Replace the panel (only before research started)."),
    max_rounds: Optional[int] = typer.Option(None, "--max-rounds", "-r"),
    budget: Optional[float] = typer.Option(None, "--budget", "-b"),
    yes: bool = typer.Option(False, "--yes", "-y"),
    detach: bool = typer.Option(False, "--detach", "-d", help="Run in the background after the panel is set."),
    headless: bool = typer.Option(False, "--headless", help="Plain terminal output instead of the app."),
    cli: Optional[list[str]] = CliOpt,
    registry: Optional[Path] = RegistryOpt,
):
    """Run or resume a session. Finished steps are skipped."""
    target = find_session(session)
    app_mode = not (headless or detach) and interactive()
    if runner.is_running(target.root):
        if app_mode:
            launch_app(target.root)
            return
        raise typer.BadParameter("This session is already running in the background. "
                                 "Stop it first with: socrates stop")
    reg = load_registry(registry)
    s = find_session(session)
    if cli:
        s.state["cli_profiles"] = {**(s.state.get("cli_profiles") or {}), **parse_cli_profiles(cli)}
    if max_rounds:
        s.state["max_rounds"] = max_rounds
    if budget is not None:
        s.state["budget_usd"] = budget
    s.save()
    if app_mode:
        if experts:
            if s.p("research").exists():
                raise typer.BadParameter("Research already started; the panel can no longer change.")
            s.state["panel"] = [{"name": n, "role": "general expert"} for n in reg.resolve_panel(experts)]
        if registry:
            s.state["registry"] = str(registry.resolve())
        s.save()
        if s.state.get("status") not in ("done", "awaiting_panel"):
            runner.start(s.root)
        launch_app(s.root)
        return
    engine = Engine(s, reg, console)
    console.print(f"Session: {s.root}")
    with engine.live_status():
        engine.frame()
    if experts or not s.state.get("panel"):
        if s.p("research").exists() and experts:
            raise typer.BadParameter("Research already started; the panel can no longer change.")
        choose_panel(engine, reg, experts, yes)
    else:
        show_panel(reg, s.state["panel"])
    if registry:
        s.state["registry"] = str(registry.resolve())
        s.save()
    if detach:
        detach_run(s)
        return
    run_engine(engine)


@app.command()
def status(session: Optional[str] = typer.Argument(None), registry: Optional[Path] = RegistryOpt):
    """Show the state of a session."""
    s = find_session(session)
    reg = load_registry(registry)
    st = s.state
    console.print(f"[bold]{s.root.name}[/]  status: {st.get('status')}  rounds: {st.get('rounds_done')}"
                  f"/{st.get('max_rounds')}  budget: ${st.get('cost_usd', 0):.2f} of ${st.get('budget_usd')}")
    console.print(s.usage_line())
    console.print("Panel: " + ", ".join(f"{m['name']} ({m.get('role', '')})" for m in st.get("panel", [])))
    if st.get("decision"):
        d = st["decision"]
        verdict = "accepted" if d["accept"] else "best so far"
        console.print(f"Round {d['round']}: {verdict} proposal {d['winner_label']} ({d['winner']}). {d.get('reason', '')}")
    calls = []
    if s.p("transcript.jsonl").exists():
        calls = [json.loads(line) for line in s.p("transcript.jsonl").read_text().splitlines() if line]
    failed = [c for c in calls if not c.get("produced")]
    console.print(f"Agent calls: {len(calls)}, failed: {len(failed)}")
    if calls:
        table = Table(title="Usage per expert")
        for col in ("expert", "calls", "time", "tokens", "cost"):
            table.add_column(col, justify="left" if col in ("expert", "tokens") else "right")
        per: dict[str, dict] = {}
        for c in calls:
            u = per.setdefault(c["expert"], {"calls": 0, "s": 0.0, "cost": None, "notional": None, "missing": 0,
                                             "tok": {"input": 0, "cached": 0, "output": 0, "reasoning": 0}})
            u["calls"] += 1
            u["s"] += c.get("duration_s") or 0
            for key, field in (("cost", "cost_usd"), ("notional", "notional_cost_usd")):
                if c.get(field) is not None:
                    u[key] = (u[key] or 0) + c[field]
            if c.get("cost_usd") is None and c.get("notional_cost_usd") is None:
                u["missing"] += 1
            for k, v in (c.get("tokens") or {}).items():
                u["tok"][k] = u["tok"].get(k, 0) + v
        for name, u in per.items():
            tier = reg.experts[name].cost if name in reg.experts else "unknown"
            if tier == "subscription":
                cost = "subscription"
                if u["notional"]:
                    cost += f" (~${u['notional']:.2f} list)"
            else:
                parts = [f"${u['cost']:.2f}"] if u["cost"] is not None else []
                if u["missing"]:  # e.g. a timeout in an older version lost the price
                    parts.append(f"{u['missing']} call(s) not reported")
                cost = " + ".join(parts) or "not reported"
            tokens = format_tokens(u["tok"]) if any(u["tok"].values()) else "-"
            table.add_row(name, str(u["calls"]), f"{u['s'] / 60:.1f} min", tokens, cost)
        console.print(table)
    for c in failed[-5:]:
        console.print(f"  [red]{c['phase']} {c['expert']}: {c.get('error')}[/]")
    for f in ("problem.md", "library/index.md", "ledger.md", "solution.md"):
        if s.p(f).exists():
            console.print(f"  {s.p(f)}")


@app.command()
def note(text: str, session: Optional[str] = typer.Option(None, "--session", "-s")):
    """Add a note for the panel; agents read it in every later step."""
    s = find_session(session)
    s.add_note(text)
    console.print(f"Added to {s.p('notes.md')}")


@app.command(hidden=True)
def sessions():
    """List sessions (old name of `list`)."""
    base = sessions_dir()
    for p in sorted(base.glob("*")):
        if (p / "state.json").exists():
            st = json.loads((p / "state.json").read_text())
            console.print(f"{p.name}  [dim]{st.get('status')}, ${st.get('cost_usd', 0):.2f}[/]")


@docs_app.command("get")
def docs_get(
    url: str,
    folder: Optional[Path] = typer.Option(None, "--dir", help="Document folder (default: $SOCRATES_DOCS)."),
):
    """Download a document once for the panel and print the path of its text version."""
    from .docs import get_doc

    folder = folder or (Path(os.environ["SOCRATES_DOCS"]) if os.environ.get("SOCRATES_DOCS") else None)
    if folder is None:
        raise typer.BadParameter("No document folder: pass --dir or set SOCRATES_DOCS.")
    entry = get_doc(folder, url)
    if entry.get("status") != "ok":
        typer.echo(f"Could not store {url}: {entry.get('error', entry.get('status'))}", err=True)
        raise typer.Exit(1)
    typer.echo(str(folder / entry["text"]))
    if entry.get("file"):
        typer.echo(f"original: {folder / entry['file']}", err=True)


@docs_app.command("fetch")
def docs_fetch(session: Optional[str] = typer.Argument(None)):
    """Download all library sources of a session that are not stored yet."""
    from .docs import fetch_library_docs

    s = find_session(session)
    ok, tried = fetch_library_docs(s.p("library"))
    console.print(f"{ok} of {tried} new sources stored in {s.p('library', 'docs')}")


@models_app.callback()
def models(ctx: typer.Context, registry: Optional[Path] = RegistryOpt):
    """List experts and presets."""
    if ctx.invoked_subcommand:
        return
    reg = load_registry(registry)
    table = Table(title="Experts")
    for col in ("name", "via", "model", "family", "cost", "strengths"):
        table.add_column(col)
    for e in reg.experts.values():
        binary = reg.cli_for(e).binary
        via = e.cli if binary == e.cli else f"{e.cli} ({binary})"
        table.add_row(e.name, via, e.model, e.family, e.cost, ", ".join(e.strengths))
    console.print(table)
    for name, members in reg.presets.items():
        console.print(f"[bold]{name}[/]: {', '.join(members)}")
    console.print(f"[dim]Moderator: {reg.settings.moderator}. Config: {', '.join(reg.sources)}[/]")


@models_app.command("check")
def models_check(registry: Optional[Path] = RegistryOpt):
    """Check that CLIs are installed and model ids exist (no model calls, no cost)."""
    reg = load_registry(registry)
    problems = 0
    used = {reg.cli_for(e).name for e in reg.experts.values()}
    for name in sorted(used):
        prof = reg.clis[name]
        found = shutil.which(prof.binary)
        console.print(f"cli {name}: {prof.binary} -> {found or '[red]not found[/]'}")
        problems += not found
    opencode_models: set[str] | None = None
    oc = reg.clis.get("opencode")
    if oc and shutil.which(oc.binary):
        out = subprocess.run([oc.binary, "models"], capture_output=True, text=True,
                             env=clean_env(oc.env), stdin=subprocess.DEVNULL, timeout=120)
        opencode_models = set(out.stdout.split())
    codex_cache = Path.home() / ".codex" / "models_cache.json"
    codex_models = None
    if codex_cache.exists():
        try:
            data = json.loads(codex_cache.read_text())
            codex_models = {m.get("slug") for m in data.get("models", [])}
        except (json.JSONDecodeError, AttributeError):
            pass
    for e in reg.experts.values():
        kind = reg.cli_for(e).kind
        known = opencode_models if kind == "opencode" else codex_models if kind == "codex" else None
        if known is None:
            status = "[dim]not checkable[/]"
        elif e.model in known:
            status = "[green]ok[/]"
        else:
            status = "[red]unknown model id[/]"
            problems += 1
        console.print(f"{e.name:16} {e.model:45} {status}")
    if problems:
        raise typer.Exit(1)


@app.command("_runner", hidden=True)
def runner_cmd(session: Path):
    """Internal: body of the background process of a session."""
    raise typer.Exit(runner.serve(session.resolve()))


@app.command()
def stop(session: Optional[str] = typer.Argument(None, help="Session folder or name (default: latest).")):
    """Stop a running session and all its agents."""
    s = find_session(session)
    if runner.stop(s.root):
        console.print(f"Stopped {s.root.name}. Resume with: socrates run {s.root.name}")
    else:
        console.print(f"{s.root.name} is not running.")


@app.command("list")
def list_cmd():
    """List sessions, running ones first."""
    rows = runner.list_sessions(sessions_dir())
    if not rows:
        console.print("No sessions yet.")
        return
    table = Table()
    for col in ("session", "state", "cost", "request"):
        table.add_column(col)
    for r in sorted(rows, key=lambda r: not r["running"]):
        state = f"[green]running[/]" if r["running"] else r["status"]
        table.add_row(r["name"], state, f"${r['cost_usd']:.2f}", r["title"][:60])
    console.print(table)
