# agy-mux: locked plan

Approved on 2026-12-26. A Python 3.11+ library and CLI that drives one existing browser tab over CDP, records every step durably, and can replay a successful run without a model. Runtime dependency: `playwright` only. Everything else is the standard library.

## Keep, remove, change

- Keep `core/engine.py`, `core/browser_skills.py` and their tests.
- Delete `daemon_sync.py` completely, and every mention of an authorised push cadence in README, constitution, manifest and `orchestrator.md`. The README notes the removal in one sentence.
- Delete the persona swarm (`core/orchestrator.py`, `orchestrator.md`). The steps table has `actor_role`: planner, executor, critic or replay.
- `core/computer_use.py` is replaced by the modules below. `COMPUTER_USE.md` and `skills.md` are deleted or reduced to what is true.
- Attach only by default. A new tab is opened only with `--allow-open-tab`. Existing tabs are never closed.
- Two processes of the user's own must never be touched: port 9222 and any personal browser profile. Nothing in the tests or the benchmark uses them.

## Modules

| Module | Content |
|---|---|
| `core/store.py` | SQLite run store, leases, recovery, traces, benchmark results |
| `core/actions.py` | Action schema, validation, bounds, consequence rules, redaction |
| `core/planners.py` | Planner protocol; Gemini, OpenAI and scripted planners |
| `core/runner.py` | Run loop: lease, intent, input, result |
| `core/fingerprint.py` | Structural fingerprint and locator checks |
| `core/replay.py` | Save a trace from a run, replay it, drift reasons |
| `core/critic.py` | Geometry measurements from real element boxes |
| `core/bench.py`, `core/bench_tasks/` | Local tasks, checkers, runner, report |
| `core/faults.py` | Named fault points through `AGY_FAULT_POINT`, inert otherwise |
| `core/cli.py`, `core/__main__.py` | `python -m core <command>` |
| `core/migrations/0001_initial.sql` | Schema with CHECK and foreign keys |

## Store

- Every connection: WAL, foreign_keys ON, synchronous FULL, busy_timeout 5000. Writes use BEGIN IMMEDIATE. Path: `AGY_DB`, default `~/.agy-mux/runs.db`.
- `runs`: id, goal, planner kind (`gemini`, `openai`, `scripted`, `replay`), model name, target id, start origin, status, limits, created, finished, error. Status: `running`, `succeeded`, `failed`, `interrupted`, `interrupted_unknown`.
- `steps`: run id, sequence, actor_role, action JSON (redacted), status (`intent`, `done`, `failed`, `unknown`), fencing number, before and after fingerprint, error, times. UNIQUE(run id, sequence). At most one open intent per run (partial unique index).
- `leases`: endpoint and target id as key, owner, fencing number that only grows, expiry.
- `traces`, `trace_steps`, `bench_runs`, `bench_results`.
- **Order of a step:** (1) validate; (2) one transaction checks the lease and fencing number, renews the lease and writes the intent, then commits; (3) browser input with a timeout; (4) one transaction checks the fencing number and writes done or failed.
- The lease time is always longer than the step timeout plus a margin, and this is enforced. A takeover is possible only after expiry. A worker that lost its lease can write nothing and stops.
- **Recovery:** when a lease is expired, an open intent becomes `unknown` and its run `interrupted_unknown`; a run with no open intent becomes `interrupted`. An unknown step is never repeated automatically. Continuing such a run needs `--acknowledge-unknown`.
- A run succeeds only when the planner says done and, if a check was given, the check passes. A planner or network error makes the run `failed` with the reason. No error is swallowed.

## Actions

- Kinds: click, double_click, type, keypress, scroll, drag, move, wait, navigate, done. Exact fields per kind; unknown fields, wrong types, NaN and infinity are refused.
- A target is a selector or a viewport point. Points must be inside the viewport. Text at most 4000 characters, wait at most 10 seconds.
- Limits: `max_steps` (default 15, at most 100), step timeout (default 10 s), at most 3 refused actions in a row.
- **Consequential actions are blocked by default**: submitting a form, controls that delete, buy, pay, send, publish or confirm (by role, type and accessible name, in the element or its closest control), Enter inside a form field, file inputs, password fields, and navigation to another origin. `--allow-consequential` allows them. For a point, the element under the point is checked. On a canvas the content cannot be seen, so canvas points need `--allow-canvas`. The README says this list is a heuristic, not a guarantee.
- A blocked action is recorded as failed with the reason, and no input is sent.
- Typed text is redacted before it reaches SQLite, logs or stdout: length only. A trace step for typed text stores a named parameter, and replay asks for its value (`--param name=value`).

## Planners

- Gemini: key only in the `x-goog-api-key` header. OpenAI: key only in `Authorization`. Keys come from the environment and never reach the store, logs, errors or a URL.
- The model name comes from `--model` or an environment variable, with no silent default to an old preview model.
- Page content is untrusted and is labelled so in the prompt. Answers are parsed as strict JSON and validated by `core/actions.py`.
- Tests use a local HTTP server that imitates the answers. No real model is called, and the README says so.

## Traces and replay

- Only a succeeded run in which every step has a selector can become a trace.
- Fingerprint: SHA-256 of canonical JSON of origin, path, landmark and control structure, and the target's selector, role and accessible name. No raw HTML, no pixels, no field values.
- Before each replayed step: the locator matches exactly one element, visible and enabled, and the fingerprint is equal. Otherwise the replay stops with `url_changed`, `selector_missing`, `ambiguous_match`, `not_actionable` or `structure_changed`.
- `--fallback-model` is the only way a model continues after drift. The switch is recorded.
- A replay is a normal run with intents, results, limits and the consequence rules.

## Critic

Measures real element boxes: overlap, clipping by the viewport or a parent, and alignment differences in pixels. Canvas content returns `not_measurable`. It never prints a verdict it did not measure.

## Benchmark

- At least six fixed local HTML tasks served on 127.0.0.1, among them one whose page changes so that replay must stop with drift.
- Each task has a checker that reads the real page or server state, never the planner's claim.
- Compares a scripted cold run with a replay: success, steps, planner calls, time (median and all values). Labelled `planner: scripted`. Never described as a model result.
- Starts its own temporary headless browser on a free port and stops exactly that process.

## CLI

`tabs`, `run`, `runs`, `show`, `recover`, `trace save|list|show`, `replay`, `critic`, `bench`. `--json` on the read commands. Exit codes: 0 success, 1 failed, 2 usage, 3 drift, 4 interrupted or unknown, 5 lease held.

## Proof

- Unit tests, live tests on a temporary headless browser, real-process lease races, kills at every named point (before intent, after intent, after input, before result, after result) and at random.
- After a kill between intent and result: the step is unknown, the page's own counter shows the input happened at most once, and nothing repeats it.
- In CI a missing browser is an error, not a skip (`AGY_REQUIRE_BROWSER=1`). CI: Linux and Windows, Python 3.11 and 3.14.
- No stubs, no TODOs, no invented numbers, no em dashes in user text.
