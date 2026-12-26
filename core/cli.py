"""Command line: tabs, run, runs, show, recover.

Exit codes: 0 success, 1 failed, 2 usage, 3 drift (a replay stopped because the page changed),
4 interrupted or unknown, 5 lease held.

The CLI only attaches to a browser that is already running on a loopback endpoint. It never
starts a browser, never uses port 9222, and never opens a tab unless --allow-open-tab is given.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from core.bench import BenchError, exit_code as bench_exit_code, run_benchmark, table
from core.critic import CriticError, measure
from core.engine import BrowserEngine, EngineError, TargetNotFoundError
from core.planners import PlannerError, load_script, planner_from_env
from core.replay import ReplayError, NoModelPlanner, parse_params, prepare_replay
from core.runner import CheckSpec, RunnerError, RunOptions, RunResult, Runner
from core.store import LeaseHeldError, RunStore, StoreError, default_db_path

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_DRIFT = 3
EXIT_INTERRUPTED = 4
EXIT_LEASE_HELD = 5
RESERVED_PORT = 9222
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class UsageError(Exception):
    """A command line problem. Reported on stderr with exit code 2."""


def _check_endpoint(endpoint: str) -> str:
    parts = urlsplit(endpoint)
    if parts.scheme not in ("http", "https") or parts.hostname not in _LOOPBACK:
        raise UsageError("endpoint must be http(s) on a loopback host (127.0.0.1, localhost or ::1)")
    if parts.port is None:
        raise UsageError("endpoint must name an explicit port")
    if parts.port == RESERVED_PORT:
        raise UsageError("port 9222 is reserved for the user's own browser and is never used")
    return f"http://{parts.hostname}:{parts.port}"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m core", description="Drive one existing browser tab over CDP.")
    parser.add_argument("--db", default=None, help="SQLite database (default: AGY_DB or ~/.agy-mux/runs.db)")
    sub = parser.add_subparsers(dest="command", required=True)

    tabs = sub.add_parser("tabs", help="List page tabs on a running browser endpoint")
    tabs.add_argument("--endpoint", required=True)
    tabs.add_argument("--json", action="store_true")

    run = sub.add_parser("run", help="Run a goal on one existing tab")
    run.add_argument("--endpoint", required=True)
    target = run.add_mutually_exclusive_group(required=True)
    target.add_argument("--target", help="target id from `tabs`")
    target.add_argument("--url-contains", help="attach to the tab whose URL contains this text")
    run.add_argument("--open-url", default=None, help="with --allow-open-tab: URL for a blank or new tab")
    run.add_argument("--allow-open-tab", action="store_true")
    run.add_argument("--goal", default=None, help="the goal (required unless --resume)")
    run.add_argument("--planner", choices=("gemini", "openai", "scripted"), default=None)
    run.add_argument("--model", default=None, help="model name (or AGY_GEMINI_MODEL / AGY_OPENAI_MODEL)")
    run.add_argument("--script", default=None, help="JSON file of actions for --planner scripted")
    run.add_argument("--check", nargs=2, metavar=("SELECTOR", "TEXT"), default=None,
                     help="success check: the selector matches one element containing TEXT")
    run.add_argument("--allow-consequential", action="store_true")
    run.add_argument("--allow-canvas", action="store_true",
                     help="also allow input on canvas, iframe, frame, object and embed content, whose "
                     "content cannot be inspected from outside")
    run.add_argument("--max-steps", type=int, default=15)
    run.add_argument("--step-timeout", type=float, default=10.0, help="seconds per step (1 to 600)")
    run.add_argument("--lease-ttl", type=float, default=None,
                     help="lease seconds; at least step timeout + 5 (default: step timeout + 90)")
    run.add_argument("--resume", default=None, metavar="RUN_ID", help="continue an interrupted run")
    run.add_argument("--acknowledge-unknown", action="store_true", help="allow resuming past an unknown step")
    run.add_argument("--json", action="store_true")

    runs = sub.add_parser("runs", help="List recent runs")
    runs.add_argument("--limit", type=int, default=20)
    runs.add_argument("--json", action="store_true")

    show = sub.add_parser("show", help="Show one run and its steps")
    show.add_argument("run_id")
    show.add_argument("--json", action="store_true")

    recover = sub.add_parser("recover", help="Settle runs whose lease expired")
    recover.add_argument("--json", action="store_true")

    trace = sub.add_parser("trace", help="Save, list or show traces of succeeded runs")
    tsub = trace.add_subparsers(dest="trace_command", required=True)
    tsave = tsub.add_parser("save", help="Save a succeeded run as a trace")
    tsave.add_argument("run_id")
    tsave.add_argument("--id", default=None, help="trace id (default: generated)")
    tsave.add_argument("--name", action="append", default=[], metavar="SEQ=PARAM",
                       help="parameter name for the typed step SEQ (repeatable); the text is never stored")
    tsave.add_argument("--json", action="store_true")
    tlist = tsub.add_parser("list", help="List traces")
    tlist.add_argument("--json", action="store_true")
    tshow = tsub.add_parser("show", help="Show a trace's steps and fingerprints")
    tshow.add_argument("trace_id")
    tshow.add_argument("--json", action="store_true")

    rep = sub.add_parser("replay", help="Replay a trace with no planner, under the same rules as a run")
    rep.add_argument("trace_id")
    rep.add_argument("--endpoint", required=True)
    rtarget = rep.add_mutually_exclusive_group(required=True)
    rtarget.add_argument("--target", help="target id from `tabs`")
    rtarget.add_argument("--url-contains", help="attach to the tab whose URL contains this text")
    rep.add_argument("--param", action="append", default=[], metavar="NAME=VALUE",
                     help="value for a typed step's parameter (required for every parameter)")
    rep.add_argument("--fallback-model", default=None, metavar="KIND:MODEL",
                     help="after drift, let this model continue (gemini:NAME or openai:NAME); recorded")
    rep.add_argument("--allow-consequential", action="store_true")
    rep.add_argument("--allow-canvas", action="store_true")
    rep.add_argument("--step-timeout", type=float, default=10.0)
    rep.add_argument("--lease-ttl", type=float, default=None)
    rep.add_argument("--json", action="store_true")

    critic = sub.add_parser("critic", help="Measure real element boxes: overlap, clipping, alignment")
    critic.add_argument("--endpoint", required=True)
    ctarget = critic.add_mutually_exclusive_group(required=True)
    ctarget.add_argument("--target", help="target id from `tabs`")
    ctarget.add_argument("--url-contains", help="attach to the tab whose URL contains this text")
    critic.add_argument("--selector", action="append", required=True, help="selector matching one element (repeatable)")
    critic.add_argument("--align", choices=("top", "left"), default=None)
    critic.add_argument("--json", action="store_true")

    bench = sub.add_parser("bench", help="Scripted cold runs against replays, on local pages")
    bench.add_argument("--attempts", type=int, default=3, help="attempts per task (1 to 50)")
    bench.add_argument("--task", action="append", default=None, help="run only this task (repeatable)")
    bench.add_argument("--json", action="store_true")
    bench.add_argument("--out", default=None, help="also write the JSON report to this file")
    return parser


def _emit(data: Any, as_json: bool, text: str) -> None:
    if as_json:
        print(json.dumps(data, indent=2, sort_keys=True))
    else:
        print(text)


def _exit_code_for(status: str) -> int:
    return {
        "succeeded": EXIT_OK,
        "failed": EXIT_FAILED,
        "interrupted": EXIT_INTERRUPTED,
        "interrupted_unknown": EXIT_INTERRUPTED,
        "running": EXIT_INTERRUPTED,
    }.get(status, EXIT_FAILED)


def _cmd_tabs(args: argparse.Namespace) -> int:
    endpoint = _check_endpoint(args.endpoint)

    async def go() -> list[dict[str, str]]:
        engine = BrowserEngine(endpoint, launch_missing=False)
        try:
            await engine.connect()
            targets = await engine.list_targets()
            return [{"target_id": t.target_id, "title": t.title, "url": t.url} for t in targets]
        finally:
            await engine.disconnect()

    rows = asyncio.run(go())
    text = "\n".join(f"{r['target_id']}  {r['url']}  {r['title']}" for r in rows) or "(no page tabs)"
    _emit(rows, args.json, text)
    return EXIT_OK


def _cmd_run(args: argparse.Namespace, store: RunStore) -> int:
    endpoint = _check_endpoint(args.endpoint)
    if args.allow_open_tab and not args.open_url and args.url_contains:
        raise UsageError("--allow-open-tab needs --open-url")
    check = CheckSpec(selector=args.check[0], text=args.check[1]) if args.check else None

    resumed = None
    if args.resume:
        resumed = store.get_run(args.resume)
        goal = resumed.goal
        if resumed.planner_kind == "replay":
            raise UsageError(f"run {resumed.id} is a replay; start a new replay instead")
        if resumed.status == "running":
            raise UsageError(f"run {resumed.id} is still marked running; wait for it or run `recover`")
        if args.planner is not None and args.planner != resumed.planner_kind:
            raise UsageError(f"run {resumed.id} used the {resumed.planner_kind} planner")
        planner_kind = resumed.planner_kind
        model = resumed.model_name or args.model
        options = RunOptions(
            max_steps=resumed.max_steps,
            step_timeout_s=resumed.step_timeout_ms / 1000.0,
            allow_consequential=resumed.allow_consequential,
            allow_canvas=resumed.allow_canvas,
            allow_open_tab=resumed.allow_open_tab,
            check=CheckSpec(**resumed.check) if resumed.check else None,
            lease_ttl_s=args.lease_ttl,
        )
    else:
        if not args.goal:
            raise UsageError("--goal is required")
        if args.planner is None:
            raise UsageError("--planner is required (gemini, openai or scripted)")
        goal = args.goal
        planner_kind = args.planner
        model = args.model
        options = RunOptions(
            max_steps=args.max_steps,
            step_timeout_s=args.step_timeout,
            allow_consequential=args.allow_consequential,
            allow_canvas=args.allow_canvas,
            allow_open_tab=args.allow_open_tab,
            check=check,
            lease_ttl_s=args.lease_ttl,
        )

    script = load_script(args.script) if args.script else None
    if planner_kind == "scripted" and script is None:
        raise UsageError("--planner scripted needs --script FILE")
    try:
        planner = planner_from_env(planner_kind, model=model, scripted_actions=script)
    except PlannerError as exc:
        raise UsageError(str(exc)) from None

    async def go() -> RunResult:
        engine = BrowserEngine(endpoint, launch_missing=False)
        try:
            await engine.connect()
            if args.target:
                tab = await engine.attach_target(args.target)
            else:
                tab = await engine.get_or_open_target(
                    args.url_contains,
                    args.open_url or "about:blank",
                    allow_open_tab=args.allow_open_tab,
                )
            runner = Runner(store, planner, owner=f"cli:{os.getpid()}:{uuid.uuid4().hex[:8]}")
            return await runner.run(
                tab,
                endpoint=endpoint,
                goal=goal,
                options=options,
                resume_run_id=args.resume,
                acknowledge_unknown=args.acknowledge_unknown,
            )
        finally:
            await engine.disconnect()

    result = asyncio.run(go())
    data = asdict(result)
    text = (
        f"run {result.run_id}: {result.status} steps={result.steps} "
        f"planner_calls={result.planner_calls}" + (f" error={result.error}" if result.error else "")
    )
    _emit(data, args.json, text)
    return _exit_code_for(result.status)


def _cmd_runs(args: argparse.Namespace, store: RunStore) -> int:
    runs = store.list_runs(args.limit)
    rows = [
        {
            "id": r.id,
            "status": r.status,
            "planner": r.planner_kind,
            "created_at": r.created_at,
            "goal": r.goal,
        }
        for r in runs
    ]
    text = "\n".join(f"{r['id']}  {r['status']:<20} {r['planner']:<9} {r['goal'][:60]}" for r in rows) or "(no runs)"
    _emit(rows, args.json, text)
    return EXIT_OK


def _cmd_show(args: argparse.Namespace, store: RunStore) -> int:
    run = store.get_run(args.run_id)
    steps = store.steps(run.id)
    data = {"run": asdict(run), "steps": [asdict(s) for s in steps]}
    lines = [f"run {run.id}  {run.status}  planner={run.planner_kind}  goal={run.goal[:80]}"]
    if run.error:
        lines.append(f"error: {run.error}")
    for s in steps:
        lines.append(f"  {s.sequence:>3} {s.status:<8} {s.actor_role:<8} {json.dumps(s.action, sort_keys=True)}"
                     + (f"  [{s.error}]" if s.error else ""))
    _emit(data, args.json, "\n".join(lines))
    return EXIT_OK


def _cmd_recover(args: argparse.Namespace, store: RunStore) -> int:
    changes = store.recover()
    rows = [asdict(c) for c in changes]
    text = "\n".join(
        f"run {c.run_id}: {c.run_status}" + (f" step {c.sequence} {c.step_status}" if c.sequence is not None else "")
        for c in changes
    ) or "nothing to recover"
    _emit(rows, args.json, text)
    return EXIT_OK


def _parse_name_pairs(pairs: list[str]) -> dict[int, str]:
    out: dict[int, str] = {}
    for pair in pairs:
        seq, sep, name = pair.partition("=")
        if not sep or not seq.isdigit():
            raise UsageError(f"--name must look like SEQ=PARAM, got {pair!r}")
        out[int(seq)] = name
    return out


def _cmd_trace(args: argparse.Namespace, store: RunStore) -> int:
    if args.trace_command == "save":
        trace_id = args.id or uuid.uuid4().hex
        store.create_trace(trace_id, args.run_id, param_names=_parse_name_pairs(args.name))
        data = {"trace_id": trace_id, "run_id": args.run_id}
        _emit(data, args.json, f"trace {trace_id} saved from run {args.run_id}")
        return EXIT_OK
    if args.trace_command == "list":
        rows = store.list_traces()
        text = "\n".join(f"{r['id']}  steps={r['steps']}  {r['goal'][:60]}" for r in rows) or "(no traces)"
        _emit(rows, args.json, text)
        return EXIT_OK
    record = store.get_trace(args.trace_id)
    rows = [
        {
            "sequence": s.sequence,
            "action": s.action,
            "fingerprint": s.fingerprint,
            "page_location": s.page_location,
        }
        for s in record.steps
    ]
    lines = [f"trace {record.id}  goal={record.goal[:80]}"]
    if record.check:
        lines.append(f"check: {record.check['selector']} contains {record.check['text']!r}")
    for r in rows:
        lines.append(f"  {r['sequence']:>3} {json.dumps(r['action'], sort_keys=True)}  fp={r['fingerprint'][:12]}")
    data = {"id": record.id, "goal": record.goal, "check": record.check, "steps": rows}
    _emit(data, args.json, "\n".join(lines))
    return EXIT_OK


def _cmd_replay(args: argparse.Namespace, store: RunStore) -> int:
    endpoint = _check_endpoint(args.endpoint)
    try:
        params = parse_params(args.param)
    except ReplayError as exc:
        raise UsageError(str(exc)) from None
    fallback = None
    label = ""
    if args.fallback_model:
        kind, sep, model = args.fallback_model.partition(":")
        if not sep or kind not in ("gemini", "openai") or not model:
            raise UsageError("--fallback-model must look like gemini:MODEL or openai:MODEL")
        try:
            fallback = planner_from_env(kind, model=model)
        except PlannerError as exc:
            raise UsageError(str(exc)) from None
        label = f"{kind}:{model}"
    try:
        plan = prepare_replay(store, args.trace_id, params, fallback=fallback, fallback_label=label)
    except ReplayError as exc:
        raise UsageError(str(exc)) from None
    options = RunOptions(
        check=plan.check,
        step_timeout_s=args.step_timeout,
        allow_consequential=args.allow_consequential,
        allow_canvas=args.allow_canvas,
        lease_ttl_s=args.lease_ttl,
    )

    async def go() -> RunResult:
        engine = BrowserEngine(endpoint, launch_missing=False)
        try:
            await engine.connect()
            if args.target:
                tab = await engine.attach_target(args.target)
            else:
                tab = await engine.get_or_open_target(args.url_contains, "about:blank", allow_open_tab=False)
            runner = Runner(store, NoModelPlanner(), owner=f"replay:{os.getpid()}:{uuid.uuid4().hex[:8]}")
            return await runner.run(tab, endpoint=endpoint, goal=plan.goal, options=options, replay=plan)
        finally:
            await engine.disconnect()

    result = asyncio.run(go())
    data = asdict(result)
    text = f"run {result.run_id}: {result.status} steps={result.steps}" + (
        f" drift={result.drift}" if result.drift else ""
    ) + (f" error={result.error}" if result.error else "")
    _emit(data, args.json, text)
    if result.drift is not None and result.status == "failed":
        return EXIT_DRIFT
    return _exit_code_for(result.status)


def _cmd_critic(args: argparse.Namespace) -> int:
    endpoint = _check_endpoint(args.endpoint)

    async def go() -> dict[str, Any]:
        engine = BrowserEngine(endpoint, launch_missing=False)
        try:
            await engine.connect()
            if args.target:
                tab = await engine.attach_target(args.target)
            else:
                tab = await engine.get_or_open_target(args.url_contains, "about:blank", allow_open_tab=False)
            return await measure(tab.page, list(args.selector), align=args.align)
        finally:
            await engine.disconnect()

    try:
        report = asyncio.run(go())
    except CriticError as exc:
        raise UsageError(str(exc)) from None
    lines = []
    for item in report["elements"]:
        if item.get("measured"):
            lines.append(
                f"{item['selector']}: box=({item['x']},{item['y']},{item['width']}x{item['height']}) "
                f"clipped_viewport={item['clipped_by_viewport_px']}px clipped_parent={item['clipped_by_parent_px']}px"
            )
        else:
            lines.append(f"{item['selector']}: not measured ({item.get('reason', 'unknown')})")
    for pair in report["overlaps"]:
        lines.append(f"overlap {pair['a']} / {pair['b']}: {pair['area_px']} px^2")
    if report["alignment"]:
        lines.append(f"alignment {report['alignment']['edge']}: {report['alignment']['max_difference_px']}px")
    _emit(report, args.json, "\n".join(lines))
    return EXIT_OK


def _cmd_bench(args: argparse.Namespace) -> int:
    db_path = Path(args.db) if args.db else None
    report = run_benchmark(attempts=args.attempts, names=args.task, db_path=db_path)
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(table(report))
    return bench_exit_code(report)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "tabs":
            return _cmd_tabs(args)
        if args.command == "critic":
            return _cmd_critic(args)
        if args.command == "bench":
            return _cmd_bench(args)
        db_path = Path(args.db) if args.db else default_db_path()
        with RunStore(db_path) as store:
            if args.command == "run":
                return _cmd_run(args, store)
            if args.command == "runs":
                return _cmd_runs(args, store)
            if args.command == "show":
                return _cmd_show(args, store)
            if args.command == "recover":
                return _cmd_recover(args, store)
            if args.command == "trace":
                return _cmd_trace(args, store)
            if args.command == "replay":
                return _cmd_replay(args, store)
        parser.error(f"unknown command {args.command}")
    except UsageError as exc:
        print(f"usage error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except LeaseHeldError as exc:
        print(f"lease held: {exc}", file=sys.stderr)
        return EXIT_LEASE_HELD
    except TargetNotFoundError as exc:
        print(f"target error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except (RunnerError, PlannerError, ReplayError) as exc:
        print(f"usage error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except BenchError as exc:
        print(f"bench error: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except (StoreError, EngineError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except KeyboardInterrupt:
        print("interrupted; the run was recorded as interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED
    return EXIT_FAILED
