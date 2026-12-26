"""Benchmark: scripted cold runs against replays of the same tasks, on local pages.

Every task is a fixed local page served on 127.0.0.1 by this module, with a checker that reads the
real page or the server's own record of clicks and saves, never the planner's claim. The cold
run uses the scripted planner (the actions are in core/bench_tasks/*.json). Its trace is then
replayed with no planner at all. Results are labelled ``planner: scripted``; no model is called.

The benchmark starts its own temporary headless browser on a free port with a temporary profile,
and stops exactly that process. It never uses port 9222 or a personal profile.
"""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import shutil
import socket
import statistics
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.engine import BrowserEngine, resolve_browser_binary
from core.planners import ScriptedPlanner
from core.replay import NoModelPlanner, prepare_replay
from core.runner import CheckSpec, Runner, RunOptions
from core.store import RunStore

TASKS_DIR = Path(__file__).resolve().parent / "bench_tasks"
PLANNER_LABEL = "scripted"
RESERVED_PORT = 9222
VARIANT_SLOT = "<!--slot-->"
VARIANTS = {
    "v1": '<button id="open" onclick="fetch(\'/hit?k=open\', {method: \'POST\'})">Open report</button>',
    "v2": '<main><section><div><button id="open" onclick="fetch(\'/hit?k=open\', {method: \'POST\'})">'
    "Open report</button></div></section></main>",
}


class BenchError(RuntimeError):
    """The benchmark cannot start: no browser, or a broken task file."""


@dataclass(frozen=True)
class Task:
    name: str
    goal: str
    page: str
    plan: list[dict[str, Any]]
    check: CheckSpec | None
    checker: dict[str, Any]
    param_names: dict[int, str]
    params: dict[str, str]
    replay: bool
    drift_variant: str | None


def load_tasks(names: list[str] | None = None) -> list[Task]:
    tasks: list[Task] = []
    for path in sorted(TASKS_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if names and data["name"] not in names:
            continue
        check = data.get("check")
        tasks.append(
            Task(
                name=str(data["name"]),
                goal=str(data["goal"]),
                page=str(data["page"]),
                plan=list(data["plan"]),
                check=CheckSpec(**check) if check else None,
                checker=dict(data["checker"]),
                param_names={int(k): str(v) for k, v in data.get("param_names", {}).items()},
                params={str(k): str(v) for k, v in data.get("params", {}).items()},
                replay=bool(data.get("replay", True)),
                drift_variant=data.get("drift_variant"),
            )
        )
    if names:
        missing = set(names) - {t.name for t in tasks}
        if missing:
            raise BenchError(f"unknown task(s): {', '.join(sorted(missing))}")
    if not tasks:
        raise BenchError("no benchmark tasks found")
    return tasks


# ----- local site ---------------------------------------------------------------


class _SiteHandler(http.server.BaseHTTPRequestHandler):
    server: "BenchSite"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        return

    def _send(self, status: int, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        parts = urllib.parse.urlsplit(self.path)
        if parts.path == "/state":
            self._send(200, json.dumps(self.server.snapshot(), sort_keys=True).encode(), "application/json")
            return
        name = parts.path.lstrip("/")
        if not name or "/" in name or not name.endswith(".html"):
            self._send(404, b"not found", "text/plain")
            return
        path = TASKS_DIR / name
        if not path.is_file():
            self._send(404, b"not found", "text/plain")
            return
        body = path.read_text(encoding="utf-8")
        if VARIANT_SLOT in body:
            body = body.replace(VARIANT_SLOT, VARIANTS[self.server.variant])
        self._send(200, body.encode("utf-8"))

    def do_POST(self) -> None:  # noqa: N802 - stdlib name
        parts = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parts.query)
        if parts.path == "/hit":
            self.server.hit(query.get("k", ["unknown"])[0])
            self._send(200, b"ok", "text/plain")
        elif parts.path == "/save":
            self.server.save(query.get("field", ["unknown"])[0], query.get("value", [""])[0])
            self._send(200, b"ok", "text/plain")
        else:
            self._send(404, b"not found", "text/plain")


class BenchSite(http.server.ThreadingHTTPServer):
    """Serves core/bench_tasks on 127.0.0.1 and keeps the record of hits and saves."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _SiteHandler)
        self._lock = threading.Lock()
        self._hits: dict[str, int] = {}
        self._saved: dict[str, str] = {}
        self.variant = "v1"
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def start(self) -> "BenchSite":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.shutdown()
        self.server_close()

    def hit(self, key: str) -> None:
        with self._lock:
            self._hits[key] = self._hits.get(key, 0) + 1

    def save(self, field: str, value: str) -> None:
        with self._lock:
            self._saved[field] = value[:200]

    def hits(self, key: str) -> int:
        with self._lock:
            return self._hits.get(key, 0)

    def saved(self, field: str) -> str | None:
        with self._lock:
            return self._saved.get(field)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {"hits": dict(self._hits), "saved": dict(self._saved), "variant": self.variant}


# ----- temporary browser --------------------------------------------------------


@dataclass
class TempBrowser:
    process: subprocess.Popen[bytes]
    port: int
    profile: Path

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        """Stop exactly this process tree, then remove its temporary profile."""
        if self.process.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(self.process.pid), "/T", "/F"], capture_output=True, check=False)
            else:
                self.process.kill()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
        shutil.rmtree(self.profile, ignore_errors=True)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    return _free_port() if port == RESERVED_PORT else port


def launch_temporary_browser() -> TempBrowser:
    binary = resolve_browser_binary("edge" if os.name == "nt" else None)
    if binary is None:
        raise BenchError("no Chromium or Edge binary found")
    port = _free_port()
    profile = Path(tempfile.mkdtemp(prefix="agy-bench-profile-"))
    cmd = [
        str(binary),
        "--headless=new",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
    ]
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        cmd.append("--no-sandbox")
    cmd.append("about:blank")
    log_path = profile / "agy-browser-stderr.log"
    with log_path.open("wb") as log:
        process = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=log)
    browser = TempBrowser(process=process, port=port, profile=profile)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        try:
            with urllib.request.urlopen(f"{browser.endpoint}/json/version", timeout=1) as response:
                if response.status == 200:
                    return browser
        except OSError:
            time.sleep(0.2)
    code = process.poll()
    detail = log_path.read_text(encoding="utf-8", errors="replace")[-1500:].strip()
    browser.stop()
    raise BenchError(
        f"the temporary browser did not expose CDP on its port ({binary.name}, exit code {code}): {detail}"
    )


def _open_page(endpoint: str, url: str) -> str:
    req = urllib.request.Request(f"{endpoint}/json/new?{url}", method="PUT")
    with urllib.request.urlopen(req, timeout=10) as response:
        return str(json.loads(response.read())["id"])


# ----- one attempt --------------------------------------------------------------


async def _wait_for(check: Any, timeout_s: float = 3.0) -> bool:
    """Poll a synchronous predicate for a short time; the page's own requests may land a moment late."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            return True
        await asyncio.sleep(0.05)
    return bool(check())


async def _checker_passes(task: Task, site: BenchSite, page: Any, before: dict[str, int]) -> tuple[bool, str]:
    kind = task.checker["kind"]
    if kind == "hit":
        key = str(task.checker["key"])
        want = int(task.checker["delta"])
        await _wait_for(lambda: site.hits(key) - before.get(key, 0) >= want)
        got = site.hits(key) - before.get(key, 0)
        return got == want, f"server counted {got} hit(s) for {key}, expected {want}"
    if kind == "saved":
        field_name = str(task.checker["field"])
        want_value = str(task.checker["equals"])
        await _wait_for(lambda: site.saved(field_name) == want_value)
        return site.saved(field_name) == want_value, f"server saved {site.saved(field_name)!r}"
    if kind == "path":
        want_path = str(task.checker["equals"])

        async def at_path() -> bool:
            return await page.evaluate("() => location.pathname") == want_path

        for _ in range(60):
            if await at_path():
                return True, ""
            await asyncio.sleep(0.05)
        return False, f"page path is {await page.evaluate('() => location.pathname')}"
    if kind == "page_text":
        text = await page.locator(str(task.checker["selector"])).inner_text()
        want_text = str(task.checker["text"])
        return want_text in text, f"page text is {text[:80]!r}"
    raise BenchError(f"unknown checker kind {kind!r} in task {task.name}")


async def _attach(endpoint: str, url: str) -> tuple[BrowserEngine, Any]:
    target = _open_page(endpoint, url)
    engine = BrowserEngine(endpoint, launch_missing=False)
    await engine.connect()
    tab = await engine.attach_target(target)
    await tab.page.wait_for_load_state("domcontentloaded")
    return engine, tab


@dataclass
class Attempt:
    success: bool
    steps: int
    planner_calls: int
    duration_ms: float
    detail: str
    trace_id: str | None = None


async def _cold_attempt(store: RunStore, endpoint: str, site: BenchSite, task: Task) -> Attempt:
    url = f"{site.base_url}/{task.page}"
    before = site.snapshot()["hits"]
    engine, tab = await _attach(endpoint, url)
    try:
        runner = Runner(store, ScriptedPlanner(task.plan), owner=f"bench:{os.getpid()}")
        options = RunOptions(check=task.check)
        started = time.perf_counter()
        result = await runner.run(tab, endpoint=endpoint, goal=task.goal, options=options)
        elapsed = (time.perf_counter() - started) * 1000.0
        ok, detail = (False, result.error or "run did not succeed")
        if result.status == "succeeded":
            ok, detail = await _checker_passes(task, site, tab.page, before)
        trace_id = None
        if ok and task.replay:
            trace_id = uuid.uuid4().hex
            store.create_trace(trace_id, result.run_id, param_names=task.param_names)
        return Attempt(ok, result.steps, result.planner_calls, elapsed, detail if not ok else "", trace_id)
    finally:
        await engine.disconnect()


async def _replay_attempt(store: RunStore, endpoint: str, site: BenchSite, task: Task, trace_id: str) -> Attempt:
    url = f"{site.base_url}/{task.page}"
    before = site.snapshot()["hits"]
    plan = prepare_replay(store, trace_id, task.params)
    engine, tab = await _attach(endpoint, url)
    try:
        runner = Runner(store, NoModelPlanner(), owner=f"bench:{os.getpid()}")
        started = time.perf_counter()
        result = await runner.run(tab, endpoint=endpoint, goal=task.goal, options=RunOptions(check=plan.check), replay=plan)
        elapsed = (time.perf_counter() - started) * 1000.0
        if result.status == "succeeded":
            ok, detail = await _checker_passes(task, site, tab.page, before)
            return Attempt(ok, result.steps, result.planner_calls, elapsed, "" if ok else detail)
        return Attempt(False, result.steps, result.planner_calls, elapsed, result.error or result.status)
    finally:
        await engine.disconnect()


async def _run_tasks(
    endpoint: str, store: RunStore, site: BenchSite, tasks: list[Task], attempts: int
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for task in tasks:
        cold: list[Attempt] = []
        replay: list[Attempt] = []
        for _ in range(attempts):
            site.variant = "v1"
            first = await _cold_attempt(store, endpoint, site, task)
            cold.append(first)
            if task.replay and first.trace_id is not None:
                if task.drift_variant:
                    site.variant = task.drift_variant
                try:
                    replay.append(await _replay_attempt(store, endpoint, site, task, first.trace_id))
                finally:
                    site.variant = "v1"
        out.append({
            "name": task.name,
            "cold": _summary(cold),
            "replay": _summary(replay) if task.replay else None,
            "replay_expected_drift": bool(task.drift_variant),
            "replay_skipped": None if task.replay else "points cannot be traced; cold only",
        })
    return out


def _summary(attempts: list[Attempt]) -> dict[str, Any]:
    durations = [a.duration_ms for a in attempts]
    return {
        "attempts": len(attempts),
        "successes": sum(1 for a in attempts if a.success),
        "steps": attempts[0].steps if attempts else 0,
        "planner_calls": attempts[0].planner_calls if attempts else 0,
        "median_ms": round(statistics.median(durations), 1) if durations else None,
        "all_ms": [round(d, 1) for d in durations],
        "details": [a.detail for a in attempts if a.detail],
    }


def run_benchmark(
    *,
    attempts: int = 3,
    names: list[str] | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Run every task cold and replayed, ``attempts`` times each, on a temporary browser."""
    if attempts < 1 or attempts > 50:
        raise BenchError("attempts must be between 1 and 50")
    tasks = load_tasks(names)
    scratch = Path(tempfile.mkdtemp(prefix="agy-bench-"))
    store = RunStore(db_path or scratch / "bench.db")
    browser = launch_temporary_browser()
    site = BenchSite().start()
    try:
        bench_id = uuid.uuid4().hex
        store.create_bench_run(bench_id, planner_label=PLANNER_LABEL)
        rows = asyncio.run(_run_tasks(browser.endpoint, store, site, tasks, attempts))
        store.finish_bench_run(bench_id)
    finally:
        site.stop()
        browser.stop()
        store.close()
        shutil.rmtree(scratch, ignore_errors=True)
    return {
        "planner": PLANNER_LABEL,
        "note": "scripted planner; no model was called; replays use no planner",
        "attempts": attempts,
        "tasks": rows,
    }


def table(report: dict[str, Any]) -> str:
    head = (
        f"{'task':<18}{'cold ok':>9}{'steps':>7}{'calls':>7}{'median ms':>11}"
        f"{'replay ok':>11}{'steps':>7}{'calls':>7}{'median ms':>11}  replay note"
    )
    lines = [f"planner: {report['planner']} (no model called), attempts per task: {report['attempts']}", head]
    for row in report["tasks"]:
        cold = row["cold"]
        rep = row["replay"]
        if rep is None:
            rep_cells = f"{'-':>11}{'-':>7}{'-':>7}{'-':>11}"
            note = row["replay_skipped"] or ""
        else:
            rep_cells = (
                f"{str(rep['successes']) + '/' + str(rep['attempts']):>11}{rep['steps']:>7}"
                f"{rep['planner_calls']:>7}{rep['median_ms'] if rep['median_ms'] is not None else '-':>11}"
            )
            note = ("expected drift: " + (rep["details"][0] if rep["details"] else "none")) if row["replay_expected_drift"] else ""
        lines.append(
            f"{row['name']:<18}{str(cold['successes']) + '/' + str(cold['attempts']):>9}{cold['steps']:>7}"
            f"{cold['planner_calls']:>7}{cold['median_ms'] if cold['median_ms'] is not None else '-':>11}"
            f"{rep_cells}  {note}"
        )
    return "\n".join(lines)


def exit_code(report: dict[str, Any]) -> int:
    """0 when every cold run and every expected replay behaves as expected; 1 otherwise."""
    for row in report["tasks"]:
        if row["cold"]["successes"] != row["cold"]["attempts"]:
            return 1
        rep = row["replay"]
        if rep is None:
            continue
        if row["replay_expected_drift"]:
            if rep["successes"] != 0 or not any(d.startswith("drift:") for d in rep["details"]):
                return 1
        elif rep["successes"] != rep["attempts"]:
            return 1
    return 0


