import asyncio
import json
from pathlib import Path

import pytest
import yaml

from socrates import runner, view
from socrates.adapters import FakeAdapter
from socrates.config import load_registry
from socrates.engine import Engine, Session
from socrates.tui import Framing, Home, PanelChoice, SessionScreen, SocratesApp

from test_engine import REGISTRY


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    reg_path = tmp_path / "reg.yaml"
    reg_path.write_text(yaml.safe_dump(REGISTRY))
    monkeypatch.setenv("SOCRATES_REGISTRY", str(reg_path))
    monkeypatch.setenv("SOCRATES_NO_DOCS", "1")
    return tmp_path


def finished_session(base: Path) -> Session:
    s = Session.create(base, "Wie lösen wir X?", {"moderator": "mod", "max_rounds": 1, "budget_usd": 1.0,
                                                  "timeout_s": 10, "research_timeout_s": 20, "parallel": 4})
    eng = Engine(s, load_registry())
    eng.frame()
    eng.set_panel([{"name": n, "role": "r"} for n in ("a", "b", "c")])
    eng.run()
    return s


async def wait_for(pilot, pred, timeout=20.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if pred():
            return True
        await pilot.pause(0.1)
    return False


def test_view_reads_finished_session(env):
    s = finished_session(env / "sessions")
    v = view.load(s.root)
    assert v.status == "done" and v.solution and {a.name for a in v.agents} == {"a", "b", "c", "mod"}
    entries, _ = view.catalogue(s.root)
    assert {e.url for e in entries} >= {"https://example.org/a", "https://example.org/b"}


def test_session_screen_shows_agents_library_and_solution(env):
    s = finished_session(env / "sessions")

    async def scenario():
        app = SocratesApp(env / "sessions", s.root)
        async with app.run_test(size=(160, 45)) as pilot:
            await pilot.pause(0.5)
            screen = app.screen
            assert isinstance(screen, SessionScreen)
            assert set(screen.labels) == {"__feed__", "a", "b", "c", "mod"}
            assert "finished research" in str(screen.query_one("#activity").render())
            await pilot.press("down")
            await pilot.pause(0.3)
            assert screen.selected == "a" and "problem.md" not in str(screen.shown[0])
            await pilot.press("c")
            assert not screen.query_one("#catalogue").display
            assert "sources" in str(screen.query_one("#sources").render())
            await pilot.press("s")
            await pilot.pause(0.2)
            assert screen.show_solution
            await pilot.press("l")
            await pilot.pause(0.2)
            assert isinstance(app.screen, Home)

    asyncio.run(scenario())


def test_framing_dialogue_then_panel_then_run(env):
    async def scenario():
        app = SocratesApp(env / "sessions")
        async with app.run_test(size=(160, 45)) as pilot:
            await pilot.pause(0.2)
            app.screen.query_one("#problem").value = "Wie lösen wir X?"
            app.screen.query_one("#problem").focus()
            await pilot.press("enter")
            assert await wait_for(pilot, lambda: isinstance(app.screen, Framing))
            framing = app.screen
            assert await wait_for(pilot, lambda: framing.session is not None and not framing.busy
                                  and framing.session.p("problem.md").exists())
            framing.query_one("#reply").value = "Fokus auf Kosten"
            framing.query_one("#reply").focus()
            await pilot.press("enter")
            await pilot.pause(0.2)
            assert await wait_for(pilot, lambda: not framing.busy)
            assert "Fokus auf Kosten" in framing.session.p("request.md").read_text()
            root = framing.session.root
            await pilot.press("ctrl+s")
            assert await wait_for(pilot, lambda: isinstance(app.screen, PanelChoice), timeout=30)
            await pilot.pause(0.3)
            await pilot.press("enter")
            assert await wait_for(pilot, lambda: (root / "solution.md").exists(), timeout=40)
            assert await wait_for(pilot, lambda: not runner.is_running(root))
            assert json.loads((root / "state.json").read_text())["status"] == "done"

    asyncio.run(scenario())
