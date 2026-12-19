# Socrates as a terminal app

Date: 2026-12-19
Status: Draft

## Goal

Running `socrates` puts you inside a session: you see who is doing what, in which direction
the panel is heading, what has been found so far and what it costs, without reading log files
and without an extra model summarizing. `status` and a separate `watch` command are no longer
needed.

## Context

Today `socrates new/run` prints a rich live view with one line per running agent (elapsed
time, file sizes) and a summary line per phase. During an hour of research that says little
about content. The user does not want stream parsing or an extra model reading files.
Interrupting the CLI used to leave agents running (fixed in 3ea20d2), which shows that the
run and the view should not share one fragile process.

## Requirements

- `socrates` without arguments opens the app: list of sessions (latest first) and a form for
  a new session (problem text or file, preset or experts, rounds, budget, context paths).
- `socrates new ...` and `socrates run [session]` open the app on that session.
- Starting from an empty app works like a chat: you describe what you want, the moderator
  drafts `problem.md` and asks back where the request is unclear, you refine it in a few
  turns (or edit the draft), and only when you confirm does the session start (panel
  proposal, then research). Each turn is one moderator call; nothing runs in the background
  before you confirm.
- Closing the app never stops a run. Stopping is an explicit action that also ends all agents.
- Reopening attaches to a running session and shows the full state again.
- Several sessions can run at the same time. `socrates resume` (alias `socrates list`) shows
  them with state (running, waiting for input, stopped, done); picking one attaches the app.
  Inside the app you can switch to another session at any time (`l`).
- Interactive steps happen in the app: confirm or change the panel, add notes for the agents.
- Everything shown comes from files in the session folder; no stream parsing, no extra model.
- A headless mode keeps working for scripts and non-terminals (plain line output, `-y`).

## Decisions

- Decision: the run is a detached background process (`socrates` starts it with its own
  session; pid in `<session>/runner.pid`, output in `<session>/runner.log`). The app is a
  viewer and controller that polls the session folder every 2 seconds.
  Rationale: closing or crashing the app cannot kill or orphan a run, any number of terminals
  can attach, and the engine stays unchanged apart from a few control points.
- Decision: the app sends commands through files: `notes.md` (existing), `control/stop`, and
  the panel choice in `panel.json` plus `state.json`. The runner checks them between steps
  and, for the panel, waits in a status `awaiting_panel`.
  Rationale: same mechanism as everything else, works across processes, survives restarts.
- Decision: agents keep a one line `status.txt` in their working folder ("what I am doing,
  current hunch"), asked for in every prompt; the runner records changes in
  `logs/status.jsonl` so the history survives reopening.
  Rationale: the only cheap way to see direction, written by the agent itself.
- Decision: the app reads content that agents write anyway: headings of the current output
  file, number and latest titles of sources, review verdicts and rankings from JSON.
  Rationale: no tokens, no guessing.
- Decision: built with Textual (same authors as rich, already a dependency family).

## Views

- Header: session, phase, elapsed time, cost charged, tokens.
- Research and proposals: three columns. Left the agents with state, time, number of sources
  and status line. Middle the selected agent's current file rendered as Markdown plus its
  status history. Right the shared catalogue: sources across agents, those found by several
  agents first, and how many are stored in the document store.
- Review rounds (second step): matrix of reviewers against proposals A, B, C with verdict and
  blocking issues as they arrive, then rebuttals and the ranking with win rates and the area
  chair decision.
- Result: `solution.md` rendered, with costs per expert.
- Keys: arrows select agent, Enter opens a file, `n` note to all agents, `x` stop the run
  (asks first), `q` close the app (run continues).

## Non-goals

- Live view of agents' reasoning or tool calls.
- Chatting with individual agents.
- A web interface.

## Risks

- Risk: background runner dies or is killed without cleanup.
  Mitigation: pid file plus liveness check; the app shows "not running" and offers resume.
- Risk: agents forget to update `status.txt`.
  Mitigation: the view falls back to headings and sources, which need no cooperation.
- Risk: two runners on one session.
  Mitigation: lock file in the session; a second start attaches instead.
- Risk: more moving parts than the current CLI.
  Mitigation: the engine and adapters stay as they are; the app only reads files.

## Plan

1. Status lines and content summary in the existing live view (prompt change, `status.jsonl`,
   headings and sources). Useful on its own.
2. Background runner with pid, lock, stop control and panel handshake; headless mode.
3. Textual app: session list with resume and switching, new session as a framing dialogue
   with the moderator, research and proposal view, notes, stop.
4. Review matrix and result view.

## Verification

- Unit tests for runner start, attach, stop (kills agents) and the panel handshake, with the
  fake adapter.
- Textual pilot tests for the main views against a recorded session folder.
- One real run with the cheap preset, closing and reopening the app mid run.
