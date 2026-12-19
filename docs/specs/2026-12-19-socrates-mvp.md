# Socrates MVP: Multi-Agent Problem Solving From The Command Line

Date: 2026-12-19
Status: Accepted

## Goal

A CLI that lets a panel of AI agents (from different model families) research a hard problem on their own, propose solutions, critique each other and iterate until they agree on a solution or hit a round or budget limit. The result is a set of Markdown files the user can read, edit and resume.

## Context

- The installed agent CLIs already provide web search, file tools and shell access: `codex exec`, `claude -p` and `opencode run`.
- OpenCode reaches many model families (OpenRouter, Requesty, Hetzner). Its web search tool needs `OPENCODE_ENABLE_EXA=1`.
- Codex has web search enabled by default and needs stdin closed in headless mode.
- `claude -p` must not inherit the `CLAUDE*`/`ANTHROPIC_BASE_URL` environment of a surrounding Claude session (account selection via `CLAUDE_CONFIG_DIR` is kept).
- Agent CLIs are often run through wrappers, for example one per account.

## Requirements

- Must run every expert as a headless CLI agent in a session folder; no own LLM API client and no own search API.
- Must make the agents research prior art (papers, implementations, production reports) before proposing, instead of reinventing solutions.
- Must keep the first research and proposal phase blind: each expert works in its own private folder, results are published afterwards.
- Must record every agent call (expert, phase, duration, cost or null, status) in `transcript.jsonl`.
- Must stop on consensus, max rounds or budget, and decide consensus in code from structured votes.
- Must survive a failing expert as long as at least two experts remain.
- Must let the user override the proposed panel and add notes between runs.

## Decisions

- Decision: Python with `uv`, Typer for the CLI, PyYAML for config.
  Rationale: small dependency set, good fit for subprocess orchestration.
- Decision: a model registry (`socrates/models.yaml`) lists every expert with CLI, model id, family, strengths and cost tier. The moderator proposes a panel from it; the user confirms or overrides with `--experts`.
  Rationale: model knowledge changes fast, so strengths live in an editable file, not in model memory.
- Decision: native routing first (OpenAI models via Codex, Anthropic via Claude Code), all other families via OpenCode.
  Rationale: native CLIs use the user's subscriptions and have the best tool integration.
- Decision: three opening phases: independent research (fixed research method, structured `sources.jsonl`), a shared library built by the moderator (`library/index.md`, `library/sources.jsonl`), then independent proposals based on the library. Each later round is "critique and score", then (if no consensus) "revise". New sources found later are merged into the library by the round summary.
  Rationale: knowledge is shared, ideas stay independent; the library makes prior art the starting point of every proposal.
- Decision: CLI profiles (`clis:` in the registry) with optional `binary`, `env` and `args`, overridable in `socrates.local.yaml` and per session with `--cli claude=<profile>`.
  Rationale: supports wrapper binaries and multiple accounts without making it a prominent concept.
- Decision: experts with `cost: subscription` are not charged against the budget and have no per-call dollar cap; Claude's notional price is logged only.
  Rationale: Claude reports a list price even on a subscription, which would otherwise stop calls early.
- Decision: review rounds follow conference peer review plus a tournament (as in Google's AI co-scientist): anonymous reviews, author rebuttals, pairwise ranking after the rebuttals, a meta review by the moderator as area chair, then the top two proposals are revised and a combined proposal is added.
  Rationale: research on multi-agent debate shows conformity and early saturation; anonymity, explicit rebuttals, pairwise comparison and selection with recombination address that better than free debate.
- Decision: the area chair decides by arguments; code enforces that an unresolved blocking issue vetoes acceptance, and falls back to "every judge accepts the top proposal" if no decision can be parsed.
  Rationale: votes alone reward popularity; the veto keeps the decision honest.
- Decision: a shared document store (`library/docs/`) downloads each source once, keeps the original and a text version, and is offered to agents as `socrates docs get <url>`.
  Rationale: agents should not each fetch and parse the same PDFs; the originals stay on disk for the user.
- Decision: research calls get a separate, longer timeout (60 min) and a time budget in the prompt (about 30 min, write early, stop when saturated). Sub-agents are allowed; the time budget covers them and their cost is counted.
  Rationale: without a stop rule, flagship models researched until the timeout and some never wrote a file.
- Decision: the moderator does not take part in the debate. It frames the problem, proposes the panel, writes round summaries and the final synthesis.
  Rationale: avoids the judge favouring its own proposal.
- Decision: research from scratch is the default; existing work is given explicitly with `socrates new --context <path>` (files, folders, whole projects) and copied as a read only snapshot into `context/`.
  Rationale: sometimes an unbiased fresh look is the point, sometimes the panel should build on measured results instead of rederiving them. A snapshot keeps all agents on the same state and protects the originals.

## Non-Goals

- No source verification step, no persistent agent sessions, no learning from past sessions (later).
- No GUI.

## Risks

- Risk: agents ignore the expected output file.
  Mitigation: the engine checks the file after each call and falls back to the agent's final message.
- Risk: groupthink.
  Mitigation: blind first phase, rotating devil's advocate role, required reason for every change of mind.
- Risk: costs.
  Mitigation: per-session budget, cost per call in the transcript, cheap presets.

## Verification

- Unit tests run the full phase engine with a fake adapter (no network, no cost), including a multi-round run, resume and a failing expert.
- One real end-to-end run with cheap models (Luna via Codex, DeepSeek Flash via OpenCode, Sonnet via Claude Code) and one real panel proposal by the default moderator.
