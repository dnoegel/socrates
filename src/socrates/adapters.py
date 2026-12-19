"""Run agent CLIs headless and normalize their results."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import CliProfile, Expert

# Environment of a surrounding Claude Code session must not leak into child agents,
# otherwise a nested `claude` picks up the parent's (scoped) credentials.
_LEAKY_ENV_PREFIXES = ("CLAUDE", "CLAUDECODE")
_LEAKY_ENV_NAMES = ("ANTHROPIC_BASE_URL",)
# Account selection the user set on purpose is kept.
_KEEP_ENV_NAMES = ("CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR")


@dataclass
class Task:
    """One agent call. `expected` is the file the agent must write. If `fallback` is set and
    the agent did not write it, the agent's final message is stored there."""

    phase: str
    prompt: str
    cwd: Path
    expected: Path
    log: Path
    fallback: Path | None = None
    env: dict[str, str] = field(default_factory=dict)
    timeout_s: int | None = None


@dataclass
class CallResult:
    ok: bool
    text: str
    cost_usd: float | None
    duration_s: float
    error: str | None = None
    tokens: dict[str, int] | None = None


def make_tokens(input: int = 0, cached: int = 0, output: int = 0, reasoning: int = 0) -> dict[str, int]:
    """Normalized token usage. `input` includes cached input; `cached` is the part of it read
    from cache. `reasoning` is the part of `output` spent on thinking, where reported."""
    return {"input": int(input), "cached": int(cached), "output": int(output),
            "reasoning": int(reasoning)}


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k in _KEEP_ENV_NAMES
        or (not k.startswith(_LEAKY_ENV_PREFIXES) and k not in _LEAKY_ENV_NAMES)
    }
    env.update(extra or {})
    return env


_RUNNING: set[int] = set()
_RUNNING_LOCK = threading.Lock()
_STOPPING = threading.Event()


def kill_running() -> int:
    """Stop all agent processes started by this Socrates process (used on Ctrl+C: agents run
    in their own process groups, so the terminal's interrupt does not reach them)."""
    _STOPPING.set()
    with _RUNNING_LOCK:
        pids = list(_RUNNING)
    for pid in pids:
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    return len(pids)


class Adapter:
    def __init__(self, expert: Expert, profile: CliProfile):
        self.expert = expert
        self.profile = profile

    def command(self, task: Task) -> list[str]:
        raise NotImplementedError

    def env(self, task: Task | None = None) -> dict[str, str]:
        return clean_env({**self.profile.env, **(task.env if task else {})})

    def parse(self, stdout: str, task: Task) -> tuple[str, float | None, str | None, dict | None]:
        """Return (final text, cost or None, error or None, tokens or None)."""
        raise NotImplementedError

    def run(self, task: Task, timeout_s: int) -> CallResult:
        task.log.parent.mkdir(parents=True, exist_ok=True)
        cmd = self.command(task)
        start = time.monotonic()
        try:
            # Own process group, so a timeout also kills wrapper scripts and agent subprocesses.
            proc = subprocess.Popen(
                cmd, cwd=task.cwd, env=self.env(task), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
            )
        except FileNotFoundError:
            return CallResult(False, "", None, 0.0, f"binary not found: {cmd[0]}")
        with _RUNNING_LOCK:
            _RUNNING.add(proc.pid)
        if _STOPPING.is_set():
            kill_running()
        timeout_s = task.timeout_s or timeout_s
        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except KeyboardInterrupt:
            kill_running()
            raise
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = proc.communicate()
            stdout, stderr = stdout or "", stderr or ""
        finally:
            with _RUNNING_LOCK:
                _RUNNING.discard(proc.pid)
        duration = time.monotonic() - start
        task.log.write_text(stdout + "\n--- stderr ---\n" + stderr)
        try:
            text, cost, error, tokens = self.parse(stdout, task)
        except Exception as exc:  # malformed output must not crash the session
            text, cost, error, tokens = "", None, f"could not parse output: {exc}", None
        if timed_out:  # keep whatever cost and tokens the partial output reports
            error = f"timeout after {timeout_s}s"
        elif proc.returncode != 0 and not error:
            error = f"exit code {proc.returncode}: {stderr.strip()[-300:]}"
        return CallResult(error is None, text, cost, duration, error, tokens)


class CodexAdapter(Adapter):
    def command(self, task: Task) -> list[str]:
        last = task.log.with_suffix(".last.txt")
        cmd = [
            self.profile.binary, "exec",
            "-C", str(task.cwd),
            "--skip-git-repo-check",
            "--ephemeral",
            "-s", "workspace-write",
            "-m", self.expert.model,
            "--json",
            "-o", str(last),
        ]
        if self.expert.effort:
            cmd += ["-c", f"model_reasoning_effort={self.expert.effort}"]
        docs = task.env.get("SOCRATES_DOCS")
        if docs:
            # The shared document store lives outside the working folder and needs network.
            cmd += ["--add-dir", docs, "-c", "sandbox_workspace_write.network_access=true"]
        return cmd + self.profile.args + [task.prompt]

    def parse(self, stdout, task):
        last = task.log.with_suffix(".last.txt")
        text = last.read_text() if last.exists() else ""
        error = None
        tokens = None
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") in ("error", "turn.failed"):
                error = str(event.get("message") or event.get("error") or event)[:300]
            elif event.get("type") == "turn.completed":
                u = event.get("usage") or {}
                prev = tokens or make_tokens()
                tokens = make_tokens(  # OpenAI counts cached input as part of input
                    prev["input"] + (u.get("input_tokens") or 0),
                    prev["cached"] + (u.get("cached_input_tokens") or 0),
                    prev["output"] + (u.get("output_tokens") or 0),
                    prev["reasoning"] + (u.get("reasoning_output_tokens") or 0),
                )
        # Codex on a subscription reports tokens but no price.
        return text, None, error, tokens


class ClaudeAdapter(Adapter):
    TOOLS = "WebSearch,WebFetch,Read,Write,Edit,Glob,Grep"

    def __init__(self, expert, profile, max_budget_usd: float | None = 5.0):
        super().__init__(expert, profile)
        self.max_budget_usd = max_budget_usd

    def command(self, task: Task) -> list[str]:
        tools = self.TOOLS
        if task.env.get("SOCRATES_DOCS_CMD"):
            tools += f",Bash({task.env['SOCRATES_DOCS_CMD']}:*)"
        if task.env.get("SOCRATES_DOCS"):
            tools += f",Read({task.env['SOCRATES_DOCS']}/**)"
        if task.env.get("SOCRATES_CONTEXT"):
            tools += f",Read({task.env['SOCRATES_CONTEXT']}/**)"
        cmd = [
            self.profile.binary, "-p", task.prompt,
            "--model", self.expert.model,
            "--output-format", "json",
            "--permission-mode", "acceptEdits",
            "--allowedTools", tools,
            "--no-session-persistence",
        ]
        if self.max_budget_usd is not None:
            cmd += ["--max-budget-usd", f"{self.max_budget_usd:.2f}"]
        if self.expert.effort:
            cmd += ["--effort", self.expert.effort]
        return cmd + self.profile.args

    def parse(self, stdout, task):
        data = json.loads(stdout)
        error = None
        if data.get("is_error"):
            error = str(data.get("api_error") or "; ".join(data.get("errors") or [])
                        or data.get("subtype") or "claude reported an error")
        tokens = None
        models = data.get("modelUsage") or {}
        if models:  # per model, includes helper models (e.g. for web search)
            m = models.values()
            cache_read = sum(x.get("cacheReadInputTokens") or 0 for x in m)
            tokens = make_tokens(
                sum((x.get("inputTokens") or 0) + (x.get("cacheCreationInputTokens") or 0)
                    for x in m) + cache_read,
                cache_read,
                sum(x.get("outputTokens") or 0 for x in m),
                sum(x.get("thinkingTokens") or 0 for x in m),
            )
        return data.get("result", ""), data.get("total_cost_usd"), error, tokens


class OpenCodeAdapter(Adapter):
    def command(self, task: Task) -> list[str]:
        cmd = [
            self.profile.binary, "run",
            "--dir", str(task.cwd),
            "--format", "json",
            "--auto",
            "-m", self.expert.model,
        ]
        if self.expert.effort:
            cmd += ["--variant", self.expert.effort]
        return cmd + self.profile.args + [task.prompt]

    def env(self, task=None):
        env = super().env(task)
        env.setdefault("OPENCODE_ENABLE_EXA", "1")  # enables the websearch tool
        return env

    def run(self, task: Task, timeout_s: int) -> CallResult:
        self._sub_sessions: list[str] = []
        result = super().run(task, timeout_s)
        # Sub-agents run in their own sessions; their usage is not in the event stream.
        sub_cost, sub_tokens = self.subagent_usage(self._sub_sessions, task)
        if sub_cost or any(sub_tokens.values()):
            base = result.tokens or make_tokens()
            result.tokens = {k: base[k] + sub_tokens[k] for k in base}
            result.cost_usd = (result.cost_usd or 0.0) + sub_cost
        return result

    def export(self, session_id: str, task: Task) -> dict | None:
        out = task.log.with_name(f"{task.log.stem}.{session_id}.json")
        try:
            with out.open("w") as fh:  # to a file: large exports get cut off in a pipe
                subprocess.run([self.profile.binary, "export", session_id], stdout=fh,
                               stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                               env=self.env(task), timeout=120)
            raw = out.read_text()
            return json.loads(raw[raw.index("{"):])
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None

    def subagent_usage(self, session_ids: list[str], task: Task, depth: int = 0) -> tuple[float, dict]:
        cost, tok = 0.0, make_tokens()
        for sid in dict.fromkeys(session_ids):
            data = self.export(sid, task)
            if not data:
                continue
            nested = []
            for msg in data.get("messages") or []:
                info = msg.get("info") or {}
                cost += float(info.get("cost") or 0)
                tk = info.get("tokens") or {}
                cache = tk.get("cache") or {}
                tok["input"] += (tk.get("input") or 0) + (cache.get("read") or 0) + (cache.get("write") or 0)
                tok["cached"] += cache.get("read") or 0
                tok["output"] += (tk.get("output") or 0) + (tk.get("reasoning") or 0)
                tok["reasoning"] += tk.get("reasoning") or 0
                for part in msg.get("parts") or []:
                    sub = ((part.get("state") or {}).get("metadata") or {}).get("sessionId")
                    if part.get("tool") == "task" and sub:
                        nested.append(sub)
            if nested and depth < 3:
                c, t = self.subagent_usage(nested, task, depth + 1)
                cost += c
                tok = {k: tok[k] + t[k] for k in tok}
        return cost, tok

    def parse(self, stdout, task):
        texts: list[str] = []
        cost = 0.0
        error = None
        tok = make_tokens()
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            part = event.get("part") or {}
            if event.get("type") == "text" and part.get("text"):
                texts.append(part["text"])
            elif event.get("type") == "step_finish":
                cost += float(part.get("cost") or 0)
                tk = part.get("tokens") or {}
                cache = tk.get("cache") or {}
                tok = make_tokens(  # OpenCode reports input without cache reads and writes
                    tok["input"] + (tk.get("input") or 0) + (cache.get("read") or 0)
                    + (cache.get("write") or 0),
                    tok["cached"] + (cache.get("read") or 0),
                    tok["output"] + (tk.get("output") or 0) + (tk.get("reasoning") or 0),
                    tok["reasoning"] + (tk.get("reasoning") or 0),
                )
            elif event.get("type") == "error":
                error = str(event.get("error") or event)[:300]
            if event.get("type") == "tool_use" and part.get("tool") == "task":
                sub = ((part.get("state") or {}).get("metadata") or {}).get("sessionId")
                if sub and hasattr(self, "_sub_sessions"):
                    self._sub_sessions.append(sub)
        return (texts[-1] if texts else ""), cost, error, (tok if any(tok.values()) else None)


class FakeAdapter(Adapter):
    """Deterministic stand-in for tests: writes plausible files, costs nothing."""

    def run(self, task: Task, timeout_s: int) -> CallResult:
        if os.environ.get("SOCRATES_FAKE_DELAY"):  # lets tests stop a run midway
            time.sleep(float(os.environ["SOCRATES_FAKE_DELAY"]))
        task.expected.parent.mkdir(parents=True, exist_ok=True)
        name = self.expert.name
        if task.expected.suffix == ".json":
            if task.phase == "panel":
                content = json.dumps({"experts": [], "reasoning": "fake"})
            else:
                # Ranking: the alphabetically first label wins every pair, all are acceptable.
                labels = _marker(task.prompt, "LABELS_TO_JUDGE:")
                pairs = [[a, b] for i, a in enumerate(labels) for b in labels[i + 1:]]
                content = json.dumps({
                    "comparisons": [{"pair": pr, "winner": pr[0], "reason": "fake"} for pr in pairs],
                    "blocking": {lb: [] for lb in labels},
                    "acceptable": {lb: True for lb in labels},
                })
        else:
            content = f"# {task.phase} by {name}\n\nFake content.\n"
        if task.phase == "research":
            src = {"url": f"https://example.org/{name}", "title": "Fake", "type": "paper",
                   "found_by": name, "relevance": "high", "takeaway": "fake"}
            (task.cwd / "sources.jsonl").write_text(json.dumps(src) + "\n")
        if task.phase == "library":
            (task.expected.parent / "sources.jsonl").write_text("")
        task.expected.write_text(content)
        return CallResult(True, f"{name} done", 0.0, 0.0,
                          tokens=make_tokens(input=1000, cached=400, output=200))


def _marker(prompt: str, marker: str) -> list[str]:
    for line in prompt.splitlines():
        if line.startswith(marker):
            return [n.strip() for n in line[len(marker):].split(",") if n.strip()]
    return []


def make_adapter(expert: Expert, profile: CliProfile, max_budget_usd: float | None = 5.0) -> Adapter:
    if profile.kind == "codex":
        return CodexAdapter(expert, profile)
    if profile.kind == "claude":
        return ClaudeAdapter(expert, profile, max_budget_usd)
    if profile.kind == "opencode":
        return OpenCodeAdapter(expert, profile)
    if profile.kind == "fake":
        return FakeAdapter(expert, profile)
    raise ValueError(f"unknown cli kind {profile.kind}")
