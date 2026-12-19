import json
from pathlib import Path

import pytest
import yaml

import socrates.engine as engine_mod
from socrates.adapters import CallResult, ClaudeAdapter, CodexAdapter, FakeAdapter, OpenCodeAdapter, Task, clean_env
from socrates.config import CliProfile, load_registry
from socrates.docs import html_to_text, normalize_url
from socrates.engine import Engine, Session, aggregate_rankings, load_json

REGISTRY = {
    "defaults": {"moderator": "mod", "max_rounds": 3, "budget_usd": 1, "parallel": 4},
    "clis": {"fake": {}},
    "presets": {"balanced": ["a", "b", "c"]},
    "experts": {
        n: {"cli": "fake", "model": f"m-{n}", "family": f"f-{n}", "cost": "low", "strengths": ["x"]}
        for n in ("mod", "a", "b", "c")
    },
}


@pytest.fixture
def reg(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no socrates.local.yaml here
    monkeypatch.setattr(engine_mod, "fetch_library_docs", lambda library: (0, 0))  # no network
    path = tmp_path / "reg.yaml"
    path.write_text(yaml.safe_dump(REGISTRY))
    return load_registry(path)


def make_session(tmp_path, reg, **over):
    settings = {"moderator": "mod", "max_rounds": 3, "budget_usd": 1.0, "timeout_s": 10,
                "research_timeout_s": 20, "parallel": 4, **over}
    return Session.create(tmp_path / "sessions", "Wie lösen wir X?", settings)


def calls(s):
    return [json.loads(l) for l in (s.root / "transcript.jsonl").read_text().splitlines()]


def start(tmp_path, reg, factory=None, panel=("a", "b", "c"), **over):
    s = make_session(tmp_path, reg, **over)
    eng = Engine(s, reg, factory=factory) if factory else Engine(s, reg)
    eng.frame()
    eng.set_panel([{"name": n, "role": "r"} for n in panel])
    return s, eng


def test_full_run_accepts_in_first_round(tmp_path, reg):
    s, eng = start(tmp_path, reg)
    eng.run()
    assert (s.root / "solution.md").read_text()
    info = s.state["rounds"]["1"]
    assert sorted(info["labels"]) == ["A", "B", "C"]
    assert sorted(info["labels"].values()) == ["a", "b", "c"]
    for lb in "ABC":
        assert (s.root / "rounds" / "r1" / "proposals" / f"{lb}.md").exists()
        assert (s.root / "rounds" / "r1" / "rebuttals" / f"{lb}.md").exists()
    for rid in info["reviewers"]:
        assert (s.root / "rounds" / "r1" / "reviews" / f"{rid}.md").exists()
        assert load_json(s.root / "rounds" / "r1" / "rankings" / f"{rid}.json")
    assert s.state["decision"]["accept"] is True
    assert s.state["decision"]["winner_label"] == "A"  # fake ranks alphabetically
    phases = [c["phase"] for c in calls(s)]
    # frame, 3 research, library, 3 propose, 3 review, 3 rebuttal, 3 rank, meta, synthesis
    assert phases.count("review") == 3 and phases.count("rebuttal") == 3 and phases.count("rank") == 3
    assert len(phases) == 19


def test_reviewers_never_judge_their_own_proposal(tmp_path, reg):
    seen = []

    class Spy(FakeAdapter):
        def run(self, task, timeout_s):
            if task.phase == "rank":
                seen.append((self.expert.name, task.prompt))
            return super().run(task, timeout_s)

    s, eng = start(tmp_path, reg, factory=lambda e, r, b: Spy(e, r.cli_for(e)))
    eng.run()
    labels = s.state["rounds"]["1"]["labels"]
    for name, prompt in seen:
        own = [lb for lb, cid in labels.items() if cid == name][0]
        line = [l for l in prompt.splitlines() if l.startswith("LABELS_TO_JUDGE:")][0]
        judged = [x.strip() for x in line.split(":", 1)[1].split(",")]
        assert own not in judged and len(judged) == 2
        assert f'expert "{name}"' in prompt


def test_rejected_round_revises_top_two_and_combines(tmp_path, reg):
    class Picky(FakeAdapter):
        """Round 1: nothing is acceptable. Later rounds: everything is."""

        def run(self, task, timeout_s):
            res = super().run(task, timeout_s)
            if task.phase == "rank" and "Round 1:" in task.prompt:
                data = json.loads(task.expected.read_text())
                data["acceptable"] = {k: False for k in data["acceptable"]}
                task.expected.write_text(json.dumps(data))
            return res

    s, eng = start(tmp_path, reg, factory=lambda e, r, b: Picky(e, r.cli_for(e)))
    eng.run()
    r1, r2 = s.state["rounds"]["1"], s.state["rounds"]["2"]
    top = [r1["labels"][lb] for lb in ("A", "B")]
    assert sorted(r2["candidates"]) == sorted(top + ["mix-r1"])
    mix_owner = r2["candidates"]["mix-r1"]["owner"]
    assert mix_owner not in top  # combined by an expert whose proposal did not make the cut
    for cid in top:
        assert (s.root / "proposals" / f"v2-{cid}.md").exists()
    assert s.state["rounds_done"] == 2 and s.state["decision"]["accept"]
    assert "revise" in [c["phase"] for c in calls(s)] and "combine" in [c["phase"] for c in calls(s)]


def test_resume_skips_finished_steps(tmp_path, reg):
    s, eng = start(tmp_path, reg, panel=("a", "b"))
    eng.run()
    n = len(calls(s))
    (s.root / "solution.md").unlink()
    Engine(Session(s.root), reg).run()
    assert len(calls(s)) == n + 1


def test_failing_expert_is_tolerated(tmp_path, reg):
    class Broken(FakeAdapter):
        def run(self, task, timeout_s):
            if self.expert.name == "c":
                return CallResult(False, "", None, 0.0, "boom")
            return super().run(task, timeout_s)

    s, eng = start(tmp_path, reg, factory=lambda e, r, b: Broken(e, r.cli_for(e)))
    eng.run()
    assert not (s.root / "proposals" / "v1-c.md").exists()
    assert (s.root / "solution.md").exists()


def test_research_gets_longer_timeout_and_docs_tool(tmp_path, reg):
    s, eng = start(tmp_path, reg)
    t = eng.task("research", "x", s.root / "o.md")
    assert t.timeout_s == 20 and "docs get" in t.prompt
    assert t.env["SOCRATES_DOCS"].endswith("library/docs")
    assert eng.task("review", "x", s.root / "o.md").timeout_s is None


def test_aggregate_rankings_win_rate_and_veto():
    rankings = {
        "r1": {"comparisons": [{"pair": ["A", "B"], "winner": "A"}, {"pair": ["A", "C"], "winner": "C"},
                               {"pair": ["B", "C"], "winner": "C"}],
               "blocking": {"C": ["breaks under load"]}, "acceptable": {"A": True, "C": False}},
        "r2": {"comparisons": [{"pair": ["A", "C"], "winner": "tie"}], "acceptable": {"A": True}},
    }
    r = aggregate_rankings(rankings, ["A", "B", "C"])
    assert r.order[0] == "C"  # 2.5 of 3
    assert r.stats["A"]["win_rate"] == 0.5 and r.stats["A"]["acceptable"] == 2
    assert r.stats["C"]["blocking"] == ["breaks under load"]


def test_meta_veto_overrides_accept(tmp_path, reg):
    class Blocker(FakeAdapter):
        def run(self, task, timeout_s):
            res = super().run(task, timeout_s)
            if task.phase == "rank":
                data = json.loads(task.expected.read_text())
                data["blocking"] = {k: ["unsafe"] for k in data["blocking"]}
                task.expected.write_text(json.dumps(data))
            if task.phase == "meta":
                (task.expected.parent / "meta.json").write_text('{"decision": "accept", "winner": "A"}')
            return res

    s, eng = start(tmp_path, reg, factory=lambda e, r, b: Blocker(e, r.cli_for(e)), max_rounds=1)
    eng.run()
    assert s.state["decision"]["accept"] is False
    assert (s.root / "solution.md").exists()


def test_load_json_tolerates_prose(tmp_path):
    f = tmp_path / "v.json"
    f.write_text('Here you go:\n```json\n{"decision": "accept"}\n```')
    assert load_json(f) == {"decision": "accept"}
    f.write_text("no json here")
    assert load_json(f) is None


def test_clean_env_strips_parent_claude_session(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "x")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://proxy")
    monkeypatch.setenv("OPENROUTER_API_KEY", "keep")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/keep")
    env = clean_env({"EXTRA": "1"})
    assert "CLAUDE_CODE_SESSION_ID" not in env and "ANTHROPIC_BASE_URL" not in env
    assert env["OPENROUTER_API_KEY"] == "keep" and env["CLAUDE_CONFIG_DIR"] == "/keep"
    assert env["EXTRA"] == "1"


def test_opencode_parse_sums_cost_tokens_and_takes_last_text(reg):
    ad = OpenCodeAdapter(reg.expert("a"), CliProfile("opencode", "opencode", "opencode"))
    lines = [
        {"type": "step_finish", "part": {"cost": 0.01, "tokens": {
            "input": 100, "output": 10, "reasoning": 5, "cache": {"read": 50, "write": 0}}}},
        {"type": "text", "part": {"text": "first"}},
        {"type": "text", "part": {"text": "final"}},
        {"type": "step_finish", "part": {"cost": 0.02, "tokens": {
            "input": 20, "output": 30, "reasoning": 0, "cache": {"read": 150, "write": 10}}}},
    ]
    task = Task("x", "", Path("."), Path("o.md"), Path("l.log"))
    text, cost, err, tokens = ad.parse("\n".join(json.dumps(l) for l in lines), task)
    assert text == "final" and abs(cost - 0.03) < 1e-9 and err is None
    assert tokens == {"input": 330, "cached": 200, "output": 45, "reasoning": 5}


def test_docs_access_per_cli(reg, tmp_path):
    env = {"SOCRATES_DOCS": "/s/library/docs", "SOCRATES_DOCS_CMD": "/py -m socrates docs get"}
    task = Task("x", "p", tmp_path, tmp_path / "o.md", tmp_path / "l.log", env=env)
    codex = CodexAdapter(reg.expert("a"), CliProfile("codex", "codex", "codex")).command(task)
    assert "--add-dir" in codex and "sandbox_workspace_write.network_access=true" in codex
    claude = ClaudeAdapter(reg.expert("a"), CliProfile("claude", "claude", "claude")).command(task)
    tools = claude[claude.index("--allowedTools") + 1]
    assert "Bash(/py -m socrates docs get:*)" in tools and "Read(/s/library/docs/**)" in tools


def test_local_override_sets_binary(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "socrates.local.yaml").write_text("clis:\n  claude:\n    binary: claude-work\n")
    reg = load_registry()
    assert reg.cli_for(reg.expert("fable")).binary == "claude-work"
    assert reg.cli_for(reg.expert("astra")).binary == "codex"


def test_docs_helpers():
    assert normalize_url("https://arxiv.org/abs/1706.03762v7") == "https://arxiv.org/pdf/1706.03762v7"
    title, text = html_to_text("<html><title>T</title><script>x()</script><p>Hello</p><p>World</p></html>")
    assert title == "T" and "Hello" in text and "x()" not in text


def test_opencode_counts_subagent_sessions(reg, tmp_path, monkeypatch):
    ad = OpenCodeAdapter(reg.expert("a"), CliProfile("opencode", "opencode", "opencode"))
    exports = {
        "ses_sub": {"messages": [
            {"info": {"cost": 0.5, "tokens": {"input": 100, "output": 10, "cache": {"read": 0}}},
             "parts": [{"tool": "task", "state": {"metadata": {"sessionId": "ses_nested"}}}]}]},
        "ses_nested": {"messages": [{"info": {"cost": 0.25, "tokens": {"input": 50, "output": 5}}}]},
    }
    monkeypatch.setattr(ad, "export", lambda sid, task: exports.get(sid))
    stream = "\n".join(json.dumps(e) for e in [
        {"type": "tool_use", "part": {"tool": "task", "state": {"metadata": {"sessionId": "ses_sub"}}}},
        {"type": "step_finish", "part": {"cost": 0.1, "tokens": {"input": 10, "output": 1}}},
    ])
    task = Task("x", "", tmp_path, tmp_path / "o.md", tmp_path / "l.log")
    ad._sub_sessions = []
    _, cost, _, _ = ad.parse(stream, task)
    sub_cost, sub_tok = ad.subagent_usage(ad._sub_sessions, task)
    assert abs(cost + sub_cost - 0.85) < 1e-9
    assert sub_tok["input"] == 150 and sub_tok["output"] == 15


def test_context_snapshot_respects_gitignore_and_limits(tmp_path):
    import subprocess
    from socrates.context import MAX_FILE, snapshot
    proj = tmp_path / "proj"
    (proj / "src").mkdir(parents=True)
    (proj / "src" / "model.py").write_text("print(1)")
    (proj / ".gitignore").write_text("data/\n")
    (proj / "data").mkdir()
    (proj / "data" / "x.bin").write_text("ignored")
    (proj / "big.npy").write_bytes(b"0" * (MAX_FILE + 1))
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    notes = tmp_path / "notes.md"
    notes.write_text("measured: IoU 0.84")
    plain = tmp_path / "plain"
    (plain / "node_modules").mkdir(parents=True)
    (plain / "node_modules" / "dep.js").write_text("x")
    (plain / "a.txt").write_text("a")

    out = tmp_path / "ctx"
    summary = snapshot([proj, notes, plain], out)
    assert (out / "proj" / "src" / "model.py").exists()
    assert not (out / "proj" / "data").exists() and not (out / "proj" / "big.npy").exists()
    assert (out / "notes.md").read_text() == "measured: IoU 0.84"
    assert (out / "plain" / "a.txt").exists() and not (out / "plain" / "node_modules").exists()
    assert summary["skipped"] == 1
    manifest = (out / "MANIFEST.md").read_text()
    assert "big.npy" in manifest and "git ls-files" in manifest and "folder walk" in manifest


def test_context_reaches_prompts_and_permissions(tmp_path, reg):
    from socrates.context import snapshot
    s, eng = start(tmp_path, reg)
    assert "SOCRATES_CONTEXT" not in eng.task("research", "x", s.root / "o.md").env  # from scratch
    (tmp_path / "prior.md").write_text("prototype exists")
    s.state["context"] = snapshot([tmp_path / "prior.md"], s.p("context"))
    t = eng.task("research", "x", s.root / "o.md")
    assert t.env["SOCRATES_CONTEXT"] == str(s.p("context"))
    assert "MANIFEST.md" in t.prompt and "Do not research again" in t.prompt
    assert "Existing work" in eng.task("frame", "x", s.root / "o.md").prompt
    claude = ClaudeAdapter(reg.expert("a"), CliProfile("claude", "claude", "claude")).command(t)
    assert f"Read({s.p('context')}/**)" in claude[claude.index("--allowedTools") + 1]


def test_context_snapshot_copies_gitignored_folder(tmp_path):
    import subprocess
    from socrates.context import snapshot
    repo = tmp_path / "repo"
    (repo / "inputs" / "ctx").mkdir(parents=True)
    (repo / ".gitignore").write_text("inputs/\n")
    (repo / "inputs" / "ctx" / "a.md").write_text("x")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    summary = snapshot([repo / "inputs" / "ctx"], tmp_path / "out")
    assert summary["files"] == 1 and (tmp_path / "out" / "ctx" / "a.md").exists()


def test_kill_running_stops_agent_process_group(reg, tmp_path):
    import threading, time
    import socrates.adapters as ad

    class Sleeper(ad.Adapter):
        def command(self, task):
            return ["sh", "-c", "sleep 30 & sleep 30"]  # child process in the same group

        def parse(self, stdout, task):
            return "", None, None, None

    task = Task("x", "p", tmp_path, tmp_path / "o.md", tmp_path / "l.log")
    out = {}
    t = threading.Thread(target=lambda: out.update(r=Sleeper(reg.expert("a"), CliProfile("x", "fake", "x")).run(task, 60)))
    start = time.monotonic()
    t.start()
    while not ad._RUNNING and time.monotonic() - start < 5:
        time.sleep(0.05)
    try:
        assert ad.kill_running() == 1
        t.join(5)
        assert not t.is_alive() and time.monotonic() - start < 5 and not out["r"].ok
    finally:
        ad._STOPPING.clear()


def test_parallel_covers_panel_and_queued_are_shown(tmp_path, reg):
    from rich.console import Console
    s, eng = start(tmp_path, reg, panel=("a", "b", "c"), parallel=2)
    assert s.state["parallel"] == 3
    eng.queued = ["b:research"]
    out = Console(record=True, width=120)
    out.print(eng._status())
    assert "queued" in out.export_text()


def test_agent_status_is_shown_and_recorded(tmp_path, reg):
    s, eng = start(tmp_path, reg)
    d = eng.private("a")
    t = eng.task("research", "x", d / "research.md", cwd=d, tag="a")
    (d / ".status").mkdir()
    (d / ".status" / "a.txt").write_text("Lese Paper zu Relighting, Tendenz: Einsetzen\n")
    (d / "research.md").write_text("# R\n\n## Stand der Technik\n\n## Luecken\n")
    (d / "sources.jsonl").write_text('{"url": "u", "title": "IC-Light"}\n')
    assert eng.agent_status("a", t).startswith("Lese Paper")
    assert eng.agent_status("a", t)  # unchanged: recorded once
    summary = eng.content_summary(t)
    assert "1 sources, latest: IC-Light" in summary and "Stand der Technik / Luecken" in summary
    log = (s.root / "logs" / "status.jsonl").read_text().splitlines()
    assert len(log) == 1 and json.loads(log[0])["expert"] == "a"


def test_every_call_asks_for_a_status_line(tmp_path, reg):
    seen = []

    class Spy(FakeAdapter):
        def run(self, task, timeout_s):
            seen.append(task.prompt)
            return super().run(task, timeout_s)

    s, eng = start(tmp_path, reg, factory=lambda e, r, c: Spy(e, r.cli_for(e)))
    eng.research()
    assert seen and all(".status/" in p for p in seen)


def _bg_session(tmp_path, reg_path, panel=True):
    s = Session.create(tmp_path / "sessions", "Wie lösen wir X?", {
        "moderator": "mod", "max_rounds": 1, "budget_usd": 1.0, "timeout_s": 10,
        "research_timeout_s": 20, "parallel": 4, "registry": str(reg_path)})
    if panel:
        s.state["panel"] = [{"name": n, "role": "r"} for n in ("a", "b", "c")]
        s.save()
    return s


def _wait(pred, timeout=30):
    import time
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.1)
    return False


def test_background_runner_finishes_session(tmp_path, monkeypatch):
    from socrates import runner
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SOCRATES_NO_DOCS", "1")
    reg_path = tmp_path / "reg.yaml"
    reg_path.write_text(yaml.safe_dump(REGISTRY))
    s = _bg_session(tmp_path, reg_path)
    assert runner.start(s.root, cwd=tmp_path)
    assert _wait(lambda: not runner.is_running(s.root))
    info = runner.session_info(s.root)
    assert info["status"] == "done", (s.root / "runner.log").read_text()
    assert (s.root / "solution.md").exists() and not (s.root / "runner.pid").exists()
    assert runner.list_sessions(tmp_path / "sessions")[0]["name"] == s.root.name


def test_background_runner_waits_for_panel(tmp_path, monkeypatch):
    from socrates import runner
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SOCRATES_NO_DOCS", "1")
    reg_path = tmp_path / "reg.yaml"
    reg_path.write_text(yaml.safe_dump(REGISTRY))
    s = _bg_session(tmp_path, reg_path, panel=False)
    runner.start(s.root, cwd=tmp_path)
    assert _wait(lambda: not runner.is_running(s.root))
    state = json.loads((s.root / "state.json").read_text())
    assert state["status"] == "awaiting_panel" and len(state["panel_proposal"]["panel"]) >= 2


def test_stop_ends_background_run(tmp_path, monkeypatch):
    from socrates import runner
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SOCRATES_NO_DOCS", "1")
    monkeypatch.setenv("SOCRATES_FAKE_DELAY", "2")
    reg_path = tmp_path / "reg.yaml"
    reg_path.write_text(yaml.safe_dump(REGISTRY))
    s = _bg_session(tmp_path, reg_path)
    runner.start(s.root, cwd=tmp_path)
    assert runner.is_running(s.root)
    assert not runner.start(s.root, cwd=tmp_path)  # a second start attaches instead
    assert runner.stop(s.root)
    assert not runner.is_running(s.root)
    assert runner.session_info(s.root)["status"] == "stopped", (s.root / "runner.log").read_text()
