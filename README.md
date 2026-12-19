# Socrates

A panel of AI agents from different labs researches a hard problem, proposes solutions and
runs them through an anonymous peer review until one is accepted. All from the command line.

Every expert is a headless agent CLI ([Codex](https://github.com/openai/codex),
[Claude Code](https://docs.anthropic.com/en/docs/claude-code) or
[OpenCode](https://opencode.ai)) with its own web search and file tools. Through OpenCode
the panel can use any model family available on OpenRouter (Kimi, DeepSeek, Gemini, Grok,
GLM, Qwen, ...). Socrates only orchestrates: it runs the phases, shares the files, keeps a
library of sources and tracks cost.

> Status: experimental. It works end to end, but prompts, defaults and the registry are
> still being tuned.

## Why

A single model tends to answer from memory and reinvent solutions. Socrates makes several
models from different labs first research prior art (papers, open source projects,
production reports), then propose independently, then review each other like at a scientific
conference. Different model families disagree more usefully than one model with itself.

## How a session runs

1. **Framing**: the moderator turns your request into `problem.md` (success criteria,
   research directions, open questions).
2. **Panel**: the moderator proposes experts and roles from the registry; you accept or
   override.
3. **Independent research**: every expert follows a fixed research method (surveys and
   papers, implementations, production reports, "is this already solved?" check) without
   seeing the others. Time budget about 30 minutes, hard limit 60.
4. **Shared library**: the moderator merges all research into `library/index.md` and
   `library/sources.jsonl`; Socrates downloads the sources into `library/docs/`.
5. **Independent proposals**: every expert proposes a solution based on the library, still
   without seeing the other proposals.
6. **Review rounds**, modelled on conference peer review and on tournament-style idea
   evolution:
   - **Anonymous reviews**: proposals are shuffled and labelled A, B, C; every expert reviews
     all proposals except its own (strengths, weaknesses, prior art, verified claims,
     blocking issues, questions).
   - **Rebuttal**: each author answers every point: accept, dispute with evidence, or clarify.
   - **Ranking**: reviewers compare the proposals pairwise after the rebuttals and list
     unresolved blocking issues; Socrates aggregates a win rate.
   - **Meta review**: the moderator, as area chair, accepts a proposal or continues, deciding
     by arguments rather than votes. An unresolved blocking issue vetoes acceptance.
   - **Evolve** (if nothing is accepted): the two best proposals are revised, and the
     best-ranked remaining expert writes a combined proposal from the strongest ideas. These
     compete in the next round.
7. **Synthesis**: `solution.md`, opening with a short summary and a concrete first step,
   followed by the full recommendation, prior art, evidence, dissent and further reading.

## Requirements

- [uv](https://docs.astral.sh/uv/) and Python 3.12+
- At least one of the agent CLIs, logged in:
  - `codex` for OpenAI models (uses your ChatGPT plan)
  - `claude` for Anthropic models (uses your Claude plan)
  - `opencode` with a provider such as OpenRouter for all other families
- Optional: `pdftotext` (poppler) for better PDF text extraction; `pypdf` is the fallback.

## Quick start

```bash
git clone https://github.com/dnoegel/socrates.git
cd socrates
uv sync
uv run socrates models check      # are the CLIs installed and the model ids valid? (free)
uv run socrates                   # open the app
```

The app starts with your sessions and a field for a new problem. Describe what you want; the
moderator drafts `problem.md` and asks back where the request is unclear. Refine it in a few
turns, then press `ctrl+s` to start. The moderator proposes a panel, you confirm or change
it, and the run begins.

While a session runs you see every agent with its phase, time, number of sources and a one
line status it keeps up to date ("what I am doing, current hunch"), the file it is writing
rendered live, and the shared library with the sources several agents found independently on
top. Keys: `n` note to all agents, `x` stop the run, `r` resume, `s` solution, `l` session
list, `q` quit.

Runs happen in a background process per session. Closing the app never stops a run; reopen it
any time, from any terminal:

```bash
uv run socrates resume            # pick a session; several can run at the same time
uv run socrates list              # sessions with their state, as plain text
uv run socrates stop [session]    # stop a run and all its agents
```

Without the app (scripts, CI, no terminal):

```bash
uv run socrates new -f problem.md -e research -r 3 -b 15 -y --headless
uv run socrates run --headless    # resume the latest session in the foreground
uv run socrates run -d            # resume it in the background
uv run socrates note "Please also consider approach Y"   # read by the agents in later steps
uv run socrates status            # progress, cost and tokens per expert
```

Finished steps are skipped on resume, so an interrupted or failed session continues where it
stopped.

### From scratch or building on existing work

By default the panel researches from scratch: the experts only see your request. That is
useful when you want an unbiased view. To build on what you already have, pass it with
`--context` (repeatable) or in the context field of the app: files, folders or a whole
project.

```bash
uv run socrates new -f problem.md --context ../my-project --context notes/measurements.md
```

Socrates copies a read only snapshot into `<session>/context/` (git projects via
`git ls-files`, so `.gitignore` applies; files over 2 MB and anything beyond 200 MB in total
are skipped and listed in `context/MANIFEST.md`). The moderator then frames the problem as
the next step from that work, the experts research only what it leaves open and check its
assumptions against the literature, and proposals reuse what is already built or measured.

## Session folder

```
context/                     snapshot of --context (MANIFEST.md lists it)
request.md  problem.md  panel.json  notes.md  ledger.md  solution.md
research/<expert>.md, <expert>.sources.jsonl
library/index.md, sources.jsonl, additions/
library/docs/                originals (.pdf, .html), text versions (.txt), index.jsonl
proposals/v<N>-<expert>.md   proposals/mix-r<N>.md (combined proposals)
rounds/r<N>/proposals/<A..>.md, reviews/, rebuttals/, rankings/, meta.md, meta.json
private/<expert>/            blind working folders for research and first proposals
logs/  transcript.jsonl  state.json  live.json  runner.log
private/<expert>/.status/     the one line status each agent keeps
```

Sessions are written to `./sessions/` (override with `SOCRATES_SESSIONS`).

## Shared document store

Agents fetch papers and pages through one command that downloads each URL once for the whole
panel, keeps the original and converts it to text:

```bash
uv run socrates docs get "https://arxiv.org/abs/1706.03762" --dir <session>/library/docs
uv run socrates docs fetch            # download all library sources of the latest session
```

Only public http(s) URLs are fetched. arXiv and OpenReview landing pages are resolved to
their PDFs.

## Model registry

Experts, presets and defaults live in [`src/socrates/models.yaml`](src/socrates/models.yaml):
CLI, model id, family, cost tier and strengths per expert. The moderator picks the panel from
it, preferring different model families. Presets: `balanced`, `code`, `research`, `max`,
`cheap`. The strengths are a judgement call; edit them to match your experience.

Local overrides go into `socrates.local.yaml` (git ignored) or `~/.socrates/config.yaml` and
are merged on top. For example, to run Claude Code through a wrapper script and keep a second
account as an extra profile:

```yaml
clis:
  claude:
    binary: claude-work
  claude-private:
    kind: claude
    env:
      CLAUDE_CONFIG_DIR: ~/.claude-private
      CLAUDE_SECURESTORAGE_CONFIG_DIR: ~/.claude-private
```

Pick a profile per session with `socrates new "..." --cli claude=claude-private`; it is
remembered on resume.

## Costs

Every call logs cost and tokens (input, cached, output, reasoning), including the sub-agent
sessions an OpenCode expert starts (read via `opencode export`). The live status shows a
running total, every phase ends with a summary line, and `socrates status` has a table per
expert.

Experts with `cost: subscription` (Codex, Claude Code on a plan) are not charged against
`--budget` and have no per-call dollar cap; Claude's notional list price is still logged. All
other experts (OpenCode) are charged with the price they report and capped per call. The
budget is checked before the proposal phase and before every round, so a run can overshoot by
one phase.

Agents may start sub-agents to research in parallel. That can be much more expensive: in one
session a Kimi research call cost $0.40 itself and $3.71 for its five sub-agents.

For orientation: a small one-round session with cheap models (GPT-6 Luna, DeepSeek V4.1
Flash, Claude Sonnet 5.5) took about 10 minutes, cost $0.11 on OpenRouter plus subscription
usage, and processed about 8M input tokens, most of them cached.

## Safety notes

Agents run with write access to the session folder and with web access:

- Codex runs in its `workspace-write` sandbox (network enabled so it can use the document
  store).
- Claude Code gets an allow list: web search and fetch, file tools, and the document store
  command. No other shell commands.
- OpenCode runs with `--auto`, which approves its tool calls. Only run sessions on machines
  and folders where that is acceptable.

Downloaded documents and web content are untrusted input to the agents.

## Development

```bash
uv run pytest
```

Tests run the whole phase engine with a fake adapter, without network or cost. Design
decisions are in [`docs/specs/2026-12-19-socrates-mvp.md`](docs/specs/2026-12-19-socrates-mvp.md).
