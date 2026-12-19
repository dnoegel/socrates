"""The Socrates app: start sessions in a dialogue with the moderator, watch and steer running
sessions, switch between them. Runs happen in background processes (runner.py); the app only
reads the session folders and writes small control files, so closing it never stops a run."""

from __future__ import annotations

import io
import re
import time
from pathlib import Path

from rich.console import Console
from rich.markup import escape
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import DataTable, Footer, Input, Label, ListItem, ListView, Markdown, RichLog, Static

from . import runner, view
from .config import Registry, load_registry
from .context import snapshot
from .engine import Engine, Session

STATE_STYLE = {"running": "green", "queued": "yellow", "failed": "red", "idle": "dim"}
SESSION_STYLE = {"running": "green", "awaiting_panel": "yellow", "done": "cyan", "failed": "red",
                 "stopped": "magenta", "interrupted": "magenta"}
MAX_DOC_CHARS = 60_000
FEED = "__feed__"  # list entry for the panel-wide activity feed


def m(markup: str) -> Text:
    """Rich markup as Text. Spaces right after a closing tag are moved inside it, because the
    widgets drop whitespace that directly follows a styled span."""
    return Text.from_markup(re.sub(r"(\[/[^\]]*\])( +)", r"\2\1", markup))


def registry_for(root: Path) -> Registry:
    state = view._json(root / "state.json", {})
    path = state.get("registry")
    return load_registry(Path(path) if path else None)


# ------------------------------------------------------------------ small dialogs


class AskText(ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, prompt: str, placeholder: str = ""):
        super().__init__()
        self.prompt, self.placeholder = prompt, placeholder

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.prompt)
            yield Input(placeholder=self.placeholder)

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class Confirm(ModalScreen[bool]):
    BINDINGS = [Binding("y", "yes", "Yes"), Binding("n,escape", "no", "No")]

    def __init__(self, question: str):
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.question)
            yield Label(m("[dim]y = yes, n = no[/]"))

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


class PanelChoice(ModalScreen[list[dict] | None]):
    """Confirm or replace the moderator's panel proposal."""

    BINDINGS = [Binding("escape", "cancel", "Later")]

    def __init__(self, proposal: dict, reg: Registry):
        super().__init__()
        self.proposal, self.reg = proposal, reg

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog wide"):
            yield Label(m("[b]Proposed panel[/]"))
            table = DataTable(show_cursor=False)
            table.add_columns("expert", "model", "via", "cost", "role")
            for member in self.proposal.get("panel", []):
                e = self.reg.experts.get(member["name"])
                table.add_row(member["name"], e.model if e else "?", e.cli if e else "?",
                              e.cost if e else "?", member.get("role", ""))
            yield table
            if self.proposal.get("reasoning"):
                yield Label(m(f"[dim]{escape(self.proposal['reasoning'])}[/]"))
            yield Label("Enter accepts. Or type a preset or comma separated experts:")
            yield Input(placeholder=", ".join(sorted(self.reg.presets)))
            yield Label("", id="error")

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        answer = event.value.strip()
        if not answer:
            self.dismiss(self.proposal.get("panel", []))
            return
        try:
            names = self.reg.resolve_panel(answer)
        except KeyError as exc:
            self.query_one("#error", Label).update(m(f"[red]{escape(str(exc))}[/]"))
            return
        roles = {m["name"]: m.get("role", "") for m in self.proposal.get("panel", [])}
        self.dismiss([{"name": n, "role": roles.get(n) or "general expert"} for n in names])

    def action_cancel(self) -> None:
        self.dismiss(None)


# ------------------------------------------------------------------ home


class Home(Screen):
    BINDINGS = [Binding("q", "app.quit", "Quit"), Binding("n", "focus_new", "New session"),
                Binding("tab", "focus_next", "Next field", show=False)]

    def compose(self) -> ComposeResult:
        yield Static(m("[b]Socrates[/]  a panel of AI agents researches and debates a hard problem"),
                     id="title")
        yield Label(m("Sessions  [dim](Enter opens, running ones keep running when you quit)[/]"))
        yield DataTable(id="sessions", cursor_type="row")
        yield Label(m("New session  [dim](describe the problem; the moderator will help sharpen it)[/]"))
        yield Input(placeholder="What do you want the panel to work on?", id="problem")
        yield Input(placeholder="Optional: existing work to build on, comma separated paths "
                                "(empty = research from scratch)", id="context")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#sessions", DataTable)
        table.add_columns("session", "state", "cost", "request")
        self.refresh_sessions()
        self.set_interval(3, self.refresh_sessions)
        if not table.row_count:
            self.query_one("#problem", Input).focus()

    def refresh_sessions(self) -> None:
        table = self.query_one("#sessions", DataTable)
        rows = view_sessions(self.app.sessions_dir)
        current = None
        if table.row_count and table.cursor_row is not None:
            try:
                current = table.coordinate_to_cell_key((table.cursor_row, 0)).row_key.value
            except Exception:
                current = None
        table.clear()
        for r in rows:
            label = "running" if r["running"] else r["status"]
            style = SESSION_STYLE.get(label, "")
            table.add_row(r["name"], m(f"[{style}]{label}[/]") if style else label,
                          f"${r['cost_usd']:.2f}", escape(r["title"][:70]), key=str(r["path"]))
        if current:
            try:
                table.move_cursor(row=table.get_row_index(current))
            except Exception:
                pass

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.app.open_session(Path(event.row_key.value))

    def action_focus_new(self) -> None:
        self.query_one("#problem", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        problem = self.query_one("#problem", Input).value.strip()
        if event.input.id == "context":
            self.query_one("#problem", Input).focus()
            return
        if not problem:
            return
        paths = [Path(p.strip()).expanduser() for p in
                 self.query_one("#context", Input).value.split(",") if p.strip()]
        missing = [str(p) for p in paths if not p.exists()]
        if missing:
            self.notify(f"Context path not found: {', '.join(missing)}", severity="error")
            return
        self.query_one("#problem", Input).value = ""
        self.query_one("#context", Input).value = ""
        self.app.push_screen(Framing(problem, paths))


def view_sessions(base: Path) -> list[dict]:
    rows = runner.list_sessions(base) if base.exists() else []
    return sorted(rows, key=lambda r: (not r["running"], r["status"] != "awaiting_panel"))


# ------------------------------------------------------------------ framing dialogue


class Framing(Screen):
    """Sharpen the problem with the moderator before anything starts."""

    BINDINGS = [Binding("ctrl+s", "start", "Start session"),
                Binding("escape", "back", "Back (keeps the draft)")]

    def __init__(self, problem: str, context: list[Path]):
        super().__init__()
        self.problem, self.context = problem, context
        self.session: Session | None = None
        self.busy = False

    def compose(self) -> ComposeResult:
        with Horizontal():
            with Vertical(id="chat"):
                yield RichLog(id="log", wrap=True, markup=True)
                yield Input(placeholder="Answer the questions or add details, Enter sends", id="reply")
                yield Label(m("Panel and limits  [dim](empty = defaults; ctrl+s starts)[/]"))
                with Horizontal(id="options"):
                    yield Input(placeholder="experts or preset (empty: moderator proposes)", id="experts")
                    yield Input(placeholder="rounds", id="rounds")
                    yield Input(placeholder="budget $", id="budget")
            with VerticalScroll(id="draft"):
                yield Markdown("*The moderator is drafting the problem statement...*", id="problem_md")
        yield Footer()

    def on_mount(self) -> None:
        log = self.query_one("#log", RichLog)
        log.write(f"[b]You:[/] {escape(self.problem)}")
        if self.context:
            log.write(f"[dim]Context: {escape(', '.join(map(str, self.context)))}[/]")
        log.write("[dim]Moderator is drafting the problem statement...[/]")
        self.query_one("#reply", Input).focus()
        self.create_and_frame()

    @work(thread=True, exclusive=True)
    def create_and_frame(self) -> None:
        self.busy = True
        app: SocratesApp = self.app  # type: ignore[assignment]
        reg = load_registry()
        st = reg.settings
        settings = {"moderator": st.moderator, "max_rounds": st.max_rounds, "budget_usd": st.budget_usd,
                    "timeout_s": st.timeout_s, "research_timeout_s": st.research_timeout_s,
                    "parallel": st.parallel, "cli_profiles": {}, "registry": None}
        session = Session.create(app.sessions_dir, self.problem, settings)
        if self.context:
            session.state["context"] = snapshot(self.context, session.p("context"))
            session.save()
        self.session = session
        self._frame(lambda engine: engine.frame(ask=True))

    @work(thread=True, exclusive=True)
    def reframe(self, answer: str) -> None:
        self.busy = True
        self._frame(lambda engine: engine.reframe(answer))

    def _frame(self, step) -> None:
        engine = Engine(self.session, registry_for(self.session.root), Console(file=io.StringIO()))
        try:
            step(engine)
            questions = engine.questions()
            problem = self.session.p("problem.md").read_text() if self.session.p("problem.md").exists() else ""
            self.app.call_from_thread(self.show_draft, problem, questions, self.session.usage_line())
        except Exception as exc:
            self.app.call_from_thread(self.query_one("#log", RichLog).write, f"[red]{escape(str(exc))}[/]")
        finally:
            self.busy = False

    def show_draft(self, problem: str, questions: list[str], usage: str) -> None:
        self.query_one("#problem_md", Markdown).update(problem or "*No draft was written. See logs/frame.log.*")
        log = self.query_one("#log", RichLog)
        if questions:
            log.write("[b]Moderator:[/] Before the panel starts, a few questions:")
            for q in questions:
                log.write(f"  {escape(q)}")
        else:
            log.write("[b]Moderator:[/] The draft is on the right. Nothing important seems unclear.")
        log.write(f"[dim]Answer to refine it, or press ctrl+s to start. Draft: "
                  f"{self.session.p('problem.md')} ({usage})[/]")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "reply" or not event.value.strip():
            return
        if self.busy or self.session is None:
            self.notify("The moderator is still writing, one moment.")
            return
        answer = event.value.strip()
        event.input.value = ""
        log = self.query_one("#log", RichLog)
        log.write(f"[b]You:[/] {escape(answer)}")
        log.write("[dim]Moderator is revising the problem statement...[/]")
        self.reframe(answer)

    def action_start(self) -> None:
        if self.busy or self.session is None or not self.session.p("problem.md").exists():
            self.notify("Wait until the draft is ready.")
            return
        s = Session(self.session.root)
        experts = self.query_one("#experts", Input).value.strip()
        rounds = self.query_one("#rounds", Input).value.strip()
        budget = self.query_one("#budget", Input).value.strip()
        try:
            if experts:
                registry_for(s.root).resolve_panel(experts)
                s.state["experts"] = experts
            if rounds:
                s.state["max_rounds"] = int(rounds)
            if budget:
                s.state["budget_usd"] = float(budget)
        except (KeyError, ValueError) as exc:
            self.notify(f"Invalid option: {exc}", severity="error")
            return
        s.state["status"] = "framed"
        s.save()
        runner.start(s.root)
        self.app.switch_screen(SessionScreen(s.root))

    def action_back(self) -> None:
        if self.session:
            self.notify(f"Draft kept in {self.session.root.name}; open it from the list to continue.")
        self.app.pop_screen()


# ------------------------------------------------------------------ session


class SessionScreen(Screen):
    BINDINGS = [
        Binding("n", "note", "Note to agents"),
        Binding("x", "stop", "Stop run"),
        Binding("r", "resume", "Resume"),
        Binding("s", "solution", "Solution"),
        Binding("f", "feed", "Feed"),
        Binding("c", "library", "Library on/off"),
        Binding("l,escape", "sessions", "Sessions"),
        Binding("q", "app.quit", "Quit (run continues)"),
    ]

    def __init__(self, root: Path):
        super().__init__()
        self.root = root
        self.selected: str | None = None
        self.show_solution = False
        self.shown: tuple | None = None
        self.labels: dict[str, Label] = {}
        self.asked_panel = False

    def compose(self) -> ComposeResult:
        yield Static("", id="header")
        with Horizontal():
            yield ListView(id="agents")
            with VerticalScroll(id="middle"):
                yield Static("", id="doc_title")
                yield Static("", id="activity")
                yield Markdown("", id="doc")
            with VerticalScroll(id="catalogue"):
                yield Static("", id="sources")
        yield Footer()

    def on_mount(self) -> None:
        self.refresh_view()
        self.set_interval(2, self.refresh_view)
        self.query_one("#agents", ListView).focus()

    def refresh_view(self) -> None:
        v = view.load(self.root)
        self.v = v
        state = "running" if v.running else v.status
        style = SESSION_STYLE.get(state, "")
        rounds = f"  round {v.rounds_done}/{v.max_rounds}" if v.rounds_done else ""
        phase = f"  {escape(v.phase)}" if v.phase != state else ""
        self.query_one("#header", Static).update(m(
            f"[b]{escape(v.name)}[/]  [{style}]{state}[/]{phase}{rounds}  "
            f"{view.fmt_elapsed(v.elapsed)}  ${v.cost_usd:.2f} of ${v.budget_usd:.0f}\n"
            f"[dim]{escape(v.title)}[/]"
            + (f"\n[red]{escape(v.error)}[/]" if v.error else "")))
        self.update_agents(v)
        self.update_document(v)
        self.update_catalogue()
        if v.panel_proposal and not v.running and not self.asked_panel:
            self.asked_panel = True
            self.app.push_screen(PanelChoice(v.panel_proposal, registry_for(self.root)), self.panel_chosen)

    def agent_text(self, a: view.AgentView) -> str:
        style = STATE_STYLE.get(a.state, "")
        when = f" {view.fmt_elapsed(a.elapsed)}" if a.state == "running" else ""
        src = f"  {a.sources} src" if a.sources else ""
        mark = "[green]●[/] " if a.state == "running" else "  "
        return f"{mark}[b]{escape(a.name)}[/]\n  [{style}]{a.state}[/] {escape(a.phase)}{when}{src}"

    def update_agents(self, v: view.SessionView) -> None:
        lv = self.query_one("#agents", ListView)
        names = [FEED] + [a.name for a in v.agents]
        if names != list(self.labels):
            self.labels = {FEED: Label(m("[b]Panel feed[/]\n  [dim]what everyone is doing[/]"))}
            lv.clear()
            lv.append(ListItem(self.labels[FEED], name=FEED))
            for a in v.agents:
                label = Label(m(self.agent_text(a)))
                self.labels[a.name] = label
                lv.append(ListItem(label, name=a.name))
            if self.selected is None:
                self.selected = FEED
            lv.index = names.index(self.selected) if self.selected in names else 0
        else:
            for a in v.agents:
                self.labels[a.name].update(m(self.agent_text(a)))

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if event.item is not None and event.item.name:
            self.selected = event.item.name
            self.show_solution = False
            self.update_document(self.v)

    def update_document(self, v: view.SessionView) -> None:
        activity = self.query_one("#activity", Static)
        if self.show_solution and v.solution:
            self.show_file(v.solution)
            self.query_one("#doc_title", Static).update(m("[b]Solution[/]  [dim]solution.md[/]"))
            activity.update("")
            return
        if self.selected == FEED or self.selected is None:
            self.query_one("#doc_title", Static).update(
                m("[b]Panel feed[/]  [dim]status lines and finished steps, newest first[/]"))
            lines = []
            for item in view.feed(self.root):
                style = {"done": "green", "failed": "red"}.get(item.kind, "")
                text = f"[{style}]{escape(item.text)}[/]" if style else escape(item.text)
                lines.append(f"[dim]{item.ts[11:16]}[/] [b]{escape(item.expert)}[/]  {text}")
            activity.update(m("\n".join(lines) or "[dim]Nothing yet.[/]"))
            self.show_file(None)
            return
        agent = next((a for a in v.agents if a.name == self.selected), None)
        if agent is None:
            return
        role = "" if agent.role in ("", "general expert") else f"  [dim]{escape(agent.role)}[/]"
        self.query_one("#doc_title", Static).update(m(f"[b]{escape(agent.name)}[/]{role}"))
        parts = []
        if agent.status:
            parts.append(f"[b i]{escape(agent.status)}[/]")
        if agent.history:
            parts.append("\n".join(f"[dim]{t}[/] {escape(s)}" for t, s in reversed(agent.history[:-1]))
                         if len(agent.history) > 1 else "")
        where = (f"[dim]writing {escape(str(agent.file.relative_to(self.root)))}[/]" if agent.file
                 else "[dim]nothing written yet[/]")
        parts.append(where)
        activity.update(m("\n".join(p for p in parts if p)))
        self.show_file(agent.file)

    def show_file(self, path: Path | None) -> None:
        try:
            mtime = path.stat().st_mtime if path else 0
        except OSError:
            mtime = 0
        key = (path, mtime)
        if key != self.shown:
            self.shown = key
            text = path.read_text(errors="replace") if path else ""
            if len(text) > MAX_DOC_CHARS:
                text = text[:MAX_DOC_CHARS] + "\n\n*(truncated in this view)*"
            self.query_one("#doc", Markdown).update(text)

    def update_catalogue(self) -> None:
        entries, docs = view.catalogue(self.root)
        lines = [f"[b]Library[/]  {len(entries)} sources, {docs} stored"]
        for e in entries[:60]:
            mark = f"[green]{len(e.finders)}x[/]" if len(e.finders) > 1 else "  "
            lines.append(f"{mark} {escape(e.title[:42])}")
        self.query_one("#sources", Static).update(m("\n".join(lines)))

    # actions

    def panel_chosen(self, panel: list[dict] | None) -> None:
        if not panel:
            self.notify("Panel not confirmed yet. Press r to choose it later.")
            return
        s = Session(self.root)
        s.state["panel"] = panel
        s.state["parallel"] = max(int(s.state.get("parallel", 4)), len(panel))
        s.state["status"] = "panel"
        s.state.pop("panel_proposal", None)
        s.save()
        self.start_runner("Panel confirmed, research starts.")

    @work(thread=True)
    def start_runner(self, message: str) -> None:
        # The runner that asked for input may still be shutting down; wait for its lock.
        for _ in range(100):
            if not runner.is_running(self.root):
                break
            time.sleep(0.1)
        started = runner.start(self.root)
        self.app.call_from_thread(self.notify, message if started else "Could not start: still running.")

    def action_note(self) -> None:
        def done(text: str | None) -> None:
            if text:
                Session(self.root).add_note(text)
                self.notify("Note added; agents read it in their next step.")
        self.app.push_screen(AskText("Note to all agents (read in every later step):"), done)

    def action_stop(self) -> None:
        if not runner.is_running(self.root):
            self.notify("This session is not running.")
            return

        def done(yes: bool) -> None:
            if yes:
                self.stop_run()
        self.app.push_screen(Confirm("Stop this run and all its agents? Resume later with r."), done)

    @work(thread=True)
    def stop_run(self) -> None:
        runner.stop(self.root)
        self.app.call_from_thread(self.notify, "Stopped.")

    def action_resume(self) -> None:
        v = view.load(self.root)
        if v.running:
            self.notify("Already running.")
        elif v.status == "awaiting_panel" and v.panel_proposal:
            self.app.push_screen(PanelChoice(v.panel_proposal, registry_for(self.root)), self.panel_chosen)
        elif v.status == "done":
            self.notify("This session is finished.")
        else:
            self.start_runner("Resumed; finished steps are skipped.")

    def action_solution(self) -> None:
        if not self.v.solution:
            self.notify("No solution yet.")
            return
        self.show_solution = not self.show_solution
        self.update_document(self.v)

    def action_feed(self) -> None:
        self.selected, self.show_solution = FEED, False
        self.query_one("#agents", ListView).index = 0
        self.update_document(self.v)

    def action_library(self) -> None:
        cat = self.query_one("#catalogue")
        cat.display = not cat.display

    def action_sessions(self) -> None:
        self.app.switch_screen(Home())


# ------------------------------------------------------------------ app


class SocratesApp(App):
    TITLE = "Socrates"
    CSS = """
    #title { padding: 0 1; height: 1; }
    #sessions { height: 1fr; }
    Input { margin: 0 0 0 0; }
    #header { height: auto; padding: 0 1; background: $boost; }
    #agents { width: 30; border-right: solid $primary-background; }
    #agents ListItem { padding: 0 1; height: auto; }
    #middle { width: 1fr; padding: 0 1; }
    #activity { margin: 0 0 1 0; }
    #catalogue { width: 46; padding: 0 1; border-left: solid $primary-background; }
    #chat { width: 1fr; }
    #log { height: 1fr; border: round $primary-background; }
    #options { height: 3; }
    #options Input { width: 1fr; }
    #draft { width: 1fr; padding: 0 1; border-left: solid $primary-background; }
    .dialog { width: 80; height: auto; padding: 1 2; border: thick $primary; background: $surface; }
    .wide { width: 110; }
    ModalScreen { align: center middle; }
    """

    def __init__(self, sessions_dir: Path, session: Path | None = None):
        super().__init__()
        self.sessions_dir = sessions_dir
        self.start_session = session

    def on_mount(self) -> None:
        self.push_screen(Home())
        if self.start_session:
            self.push_screen(SessionScreen(self.start_session))

    def open_session(self, root: Path) -> None:
        self.switch_screen(SessionScreen(root))
