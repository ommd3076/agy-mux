# agy-mux

agy-mux drives one browser tab that is already open, through the Chrome DevTools Protocol (CDP). Every step is written to a local SQLite database before it is sent, so a crash leaves a record of what may have happened. A successful run can be saved as a trace and replayed without a language model. A replay stops when the page no longer matches the trace.

## Install

You need Python 3.11 or newer and Chrome or Edge installed.

```
python -m pip install -r requirements.txt
python -m pip install -r requirements-dev.txt
```

The only runtime dependency is `playwright`. Everything else is the standard library.

## Use a separate browser profile

Do not attach agy-mux to your personal browser profile. The tool sends clicks and typing into the page it attaches to, and a personal profile holds your sign-ins, mail and payment pages. Start a browser that only agy-mux uses, with a new empty folder for its profile:

```
"C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9333 --user-data-dir="C:\agy-mux-profile"
```

Use any free port except 9222. Port 9222 is reserved for your own browser, and the CLI refuses it.

## Quick start (no API key)

This uses the scripted planner on a bundled page. Serve the bundled pages from the project folder:

```
python -m http.server 8765 --bind 127.0.0.1 --directory core/bench_tasks
```

In the separate browser, open `http://127.0.0.1:8765/click_counter.html`. Save this as `plan.json`:

```
[{"kind": "click", "target": {"selector": "#go"}}, {"kind": "done"}]
```

Then, with the browser running on port 9333:

```
python -m core tabs --endpoint http://127.0.0.1:9333
python -m core run --endpoint http://127.0.0.1:9333 --target TARGET_ID --planner scripted --script plan.json --goal "click go" --check h1 "Click counter"
python -m core trace save RUN_ID --id demo
python -m core replay demo --endpoint http://127.0.0.1:9333 --target TARGET_ID
```

Use the target id from `tabs` and the run id printed by `run`. The replay makes no planner call.

## Commands

- `tabs --endpoint E [--json]`: list the page tabs of a running browser.
- `run --endpoint E --target ID --planner gemini|openai|scripted --goal TEXT [--model M] [--script FILE] [--check SELECTOR TEXT]`: run a goal on one tab. Options: `--allow-consequential`, `--allow-canvas`, `--allow-open-tab`, `--max-steps N` (default 15), `--step-timeout S`, `--lease-ttl S`, `--resume RUN_ID [--acknowledge-unknown]`.
- `runs [--limit N]`, `show RUN_ID`, `recover`: read runs and settle runs whose lease expired.
- `trace save RUN_ID [--id ID] [--name SEQ=PARAM]`, `trace list`, `trace show ID`: save a succeeded run as a trace. A typed step needs a parameter name.
- `replay TRACE_ID --endpoint E --target ID [--param NAME=VALUE] [--fallback-model gemini:MODEL|openai:MODEL]`: replay a trace with no planner.
- `critic --endpoint E --target ID --selector SEL [--selector SEL] [--align top|left]`: measure real element boxes for overlap, clipping and alignment.
- `bench [--attempts N] [--task NAME] [--json] [--out FILE]`: run the bundled benchmark on its own temporary browser.

Read commands accept `--json`. Exit codes: 0 success, 1 failed, 2 usage error, 3 drift, 4 interrupted or unknown, 5 lease held.

## Safety rules

These rules are a heuristic. They reduce mistakes; they are not a security boundary.

Refused unless you pass `--allow-consequential`:
- clicking a submit control, or pressing Enter (with or without Control, Shift, Meta or Alt) in a form field;
- controls whose own or closest control's name contains words such as delete, buy, pay, send, submit, publish, confirm or transfer;
- file inputs and password fields;
- links to another origin, `javascript:` links and download links, and navigation to another origin.

Clicking a label judges the control the label activates. Points are resolved through open shadow roots, and the nearest control is searched across shadow boundaries.

Refused unless you pass `--allow-canvas`: input on a canvas, iframe, frame, object or embed, because their content cannot be inspected from outside.

After every step the page's origin must still be the start origin, or an origin added with `--allow-consequential`. Otherwise the run fails with the reason, and the step stays recorded as it happened.

Known gaps: the rules read the page's structure and names, not intent. An icon-only button, a control in another language, a control that submits from script, navigation that starts after a delay, or a closed shadow root can pass. The origin check runs after a step, so one request to another origin can already have been sent.

## What is stored and what is redacted

The database is `AGY_DB`, or `~/.agy-mux/runs.db` by default. It stores run goals, planner kind and model name, endpoint, target id, start origin and limits; each step's action, status, error text, and before and after fingerprints (SHA-256 hashes); the page location (origin and path, without the query string); traces and benchmark results.

Typed text is redacted: only its length is stored, and a trace stores a parameter name instead. Page text, HTML, screenshots and field values are never stored. API keys come from environment variables, go only in request headers, and never appear in the database, logs or errors.

Goals, selectors and URLs are stored as given. A URL in a navigate step keeps its query string, so do not put secrets in goals or URLs.

## Crash behaviour

Each step is written in three parts: an intent (committed before any input), the input, and the result. If the process dies:
- before the intent: nothing was written, and the run is `interrupted`;
- after the intent: the step is `unknown`, because the input may or may not have happened. The run is `interrupted_unknown`. The step is never repeated automatically;
- after the result: the step keeps its result and the run is `interrupted`.

Resuming an `interrupted_unknown` run needs `--acknowledge-unknown`. That flag only marks the step as acknowledged; nothing is sent again. `recover` settles runs whose lease has expired. A lease lasts the step timeout plus 90 seconds by default (`--lease-ttl` overrides it, never below the step timeout plus five seconds), and a worker whose lease was taken over sends no input and writes no result.

Before input, an error fails that step and the run goes on. From the first input event on, an error or timeout makes the step `unknown` and stops the run.

## Traces and drift

Only a succeeded run can become a trace, and every step except the final `done` must target a selector and have a fingerprint. Points, waits and navigation cannot be traced.

Before each replayed step the target is checked. A failed check stops the replay with exit code 3, a run status of `failed`, and an error that starts with `drift:`. The reasons are:
- `selector_missing`: nothing matches;
- `ambiguous_match`: more than one element matches;
- `not_actionable`: the element is hidden or disabled;
- `url_changed`: the page origin or path differs from the trace;
- `structure_changed`: the role, normalised name, ancestor tags or the page's control list differs.

The fingerprint ignores typed values, query strings, page text, digits in names and clock-like text in names, so a counter or a time in a label does not cause drift. `--fallback-model` lets a model continue after drift; the switch and the reason are stored on the run. A check stored with the trace runs again after every replay.

## Benchmark

Scripted planner, five attempts per task, this machine (Windows 11), temporary headless browser on local pages. Times are medians of the run durations in milliseconds.

| Task | Cold ok | Cold steps | Cold planner calls | Cold median ms | Replay ok | Replay steps | Replay planner calls | Replay median ms |
|---|---|---|---|---|---|---|---|---|
| click_counter | 5/5 | 2 | 2 | 110.4 | 5/5 | 2 | 0 | 118.4 |
| type_and_save | 5/5 | 4 | 4 | 224.4 | 5/5 | 4 | 0 | 206.3 |
| follow_link | 5/5 | 2 | 2 | 151.5 | 5/5 | 2 | 0 | 137.7 |
| scroll_to_panel | 5/5 | 3 | 3 | 160.8 | 5/5 | 3 | 0 | 154.5 |
| point_pad | 5/5 | 3 | 3 | 117.3 | not traceable | | | |
| drift_report | 5/5 | 2 | 2 | 110.1 | 0/5, expected drift | 0 | 0 | 50.2 |

The planner in this table is scripted. No real model was measured. Replays save planner calls, not time: the scripted planner costs nothing, so a replay takes about as long as the cold run. The `drift_report` replay is supposed to stop, because its page changes between the cold run and the replay.

## Tests

```
set AGY_REQUIRE_BROWSER=1
python -m pytest -q tests
```

With `AGY_REQUIRE_BROWSER=1` a missing browser is an error, not a skip. The tests start their own temporary headless browsers on free ports with temporary profiles, and stop exactly those processes. They never use port 9222 or a personal profile. The race tests use real processes and real lease times. The kill tests kill real child processes at seeded random moments, check the store and the page's own input counter, and then expire the lease in the database instead of waiting for the real lease time.

## Limits

- One tab per run. There is no multi-tab orchestration.
- Background tabs may be throttled by the browser.
- Canvas, iframe, frame, object and embed content cannot be read or measured, and their input needs `--allow-canvas`.
- Only open shadow roots are searched.
- The fingerprint is structural. A change that keeps role, name, match count and structure passes the replay even if the meaning changed.
- The Gemini and OpenAI planners are tested only against a local fake server. No real model was called.
- The commands in this README were run on Windows. The CI file also covers Linux.

## Removed parts

The earlier automatic commit-and-push daemon (`daemon_sync.py`) and the persona swarm (`core/orchestrator.py`) were removed. Nothing in this project commits or pushes. It contacts a model provider only when you choose the Gemini or OpenAI planner.
