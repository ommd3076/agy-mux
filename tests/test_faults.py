"""Kills at each named fault point, with real child processes, plus a real-process lease race.

Each child runs `python -m core run` against a temporary browser. After a kill, the test waits for
the lease to expire, runs recovery, and checks the run store and the page's own input counter.
The counter is the page's proof of how many inputs really happened.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

from core.faults import KILL_EXIT_CODE, POINTS
from core.store import RunStore
from tests.helpers import (
    PROJECT_ROOT,
    Scratch,
    open_test_page,
    page_url,
    require_browser,
    start_site,
)

STEP_TIMEOUT_S = "1"
LEASE_TTL_S = "6"
CLICK_PLAN = [{"kind": "click", "target": {"selector": "#go"}}, {"kind": "done"}]
DONE_PLAN = [{"kind": "done"}]


def _child_env(fault: str | None) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("AGY_FAULT_POINT", None)
    if fault is not None:
        env["AGY_FAULT_POINT"] = fault
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    return env


def _run_args(db: Path, endpoint: str, target: str, script: Path, *extra: str) -> list[str]:
    return [
        sys.executable,
        "-m",
        "core",
        "--db",
        str(db),
        "run",
        "--endpoint",
        endpoint,
        "--target",
        target,
        "--planner",
        "scripted",
        "--script",
        str(script),
        "--goal",
        "click the go button",
        "--step-timeout",
        STEP_TIMEOUT_S,
        "--lease-ttl",
        LEASE_TTL_S,
        "--json",
        *extra,
    ]


class FaultCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.browser = require_browser()
        cls.site = start_site() if cls.browser else None

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.site is not None:
            cls.site.stop()
        if cls.browser is not None:
            cls.browser.stop()

    def setUp(self) -> None:
        self.scratch = Scratch()
        self.db = self.scratch.root / "runs.db"
        self.script = self.scratch.root / "plan.json"
        self.script.write_text(json.dumps(CLICK_PLAN), encoding="utf-8")
        self.baseline = self.site.counts().get("go", 0)
        self.target = open_test_page(self.browser.endpoint, page_url(self.site))

    def tearDown(self) -> None:
        self.scratch.close()

    def go_hits(self) -> int:
        """Inputs counted by the page's own handler during this test."""
        return self.site.counts().get("go", 0) - self.baseline

    def child(self, fault: str | None, plan: Path | None = None) -> subprocess.CompletedProcess[bytes]:
        args = _run_args(self.db, self.browser.endpoint, self.target, plan or self.script)
        return subprocess.run(args, env=_child_env(fault), capture_output=True, timeout=120, cwd=PROJECT_ROOT)

    def wait_for_hits(self, expected: int, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self.go_hits() < expected:
            time.sleep(0.1)

    def settle_after_kill(self) -> None:
        """Wait past the lease expiry, then run recovery in this process."""
        time.sleep(float(LEASE_TTL_S) + 1.0)
        with RunStore(self.db) as store:
            store.recover()

    def only_run(self, store: RunStore):
        runs = store.list_runs(10)
        self.assertEqual(len(runs), 1, "exactly one run must exist")
        return runs[0]


class TestKillAtEachFaultPoint(FaultCase):
    def kill_and_check(self, point: str) -> None:
        completed = self.child(f"{point}=kill")
        self.assertEqual(completed.returncode, KILL_EXIT_CODE, completed.stderr.decode(errors="replace")[-500:])
        before = self.go_hits()
        self.settle_after_kill()
        self.wait_for_hits(before, timeout=2.0)

    def test_before_intent_leaves_no_step_and_no_input(self) -> None:
        self.kill_and_check("step.before_intent")
        with RunStore(self.db) as store:
            run = self.only_run(store)
            self.assertEqual(store.steps(run.id), [])
            self.assertEqual(run.status, "interrupted")
        self.assertEqual(self.go_hits(), 0)

    def test_after_intent_is_unknown_and_input_never_happened(self) -> None:
        self.kill_and_check("step.after_intent")
        with RunStore(self.db) as store:
            run = self.only_run(store)
            steps = store.steps(run.id)
            self.assertEqual([s.status for s in steps], ["unknown"])
            self.assertEqual(run.status, "interrupted_unknown")
        self.assertEqual(self.go_hits(), 0)

    def test_after_input_is_unknown_and_input_happened_once(self) -> None:
        self.kill_and_check("step.after_input")
        with RunStore(self.db) as store:
            run = self.only_run(store)
            steps = store.steps(run.id)
            self.assertEqual([s.status for s in steps], ["unknown"])
            self.assertEqual(run.status, "interrupted_unknown")
        self.assertEqual(self.go_hits(), 1, "the page counter shows the input happened exactly once")

    def test_before_result_commit_is_unknown_and_input_happened_once(self) -> None:
        self.kill_and_check("step.before_result_commit")
        with RunStore(self.db) as store:
            run = self.only_run(store)
            self.assertEqual([s.status for s in store.steps(run.id)], ["unknown"])
            self.assertEqual(run.status, "interrupted_unknown")
        self.assertEqual(self.go_hits(), 1)

    def test_after_result_keeps_the_done_step_and_marks_run_interrupted(self) -> None:
        self.kill_and_check("step.after_result")
        with RunStore(self.db) as store:
            run = self.only_run(store)
            steps = store.steps(run.id)
            self.assertEqual([s.status for s in steps], ["done"])
            self.assertEqual(run.status, "interrupted")
        self.assertEqual(self.go_hits(), 1)

    def test_unknown_step_is_never_repeated_on_resume(self) -> None:
        self.kill_and_check("step.after_input")
        with RunStore(self.db) as store:
            run = self.only_run(store)
        done_plan = self.scratch.root / "done.json"
        done_plan.write_text(json.dumps(DONE_PLAN), encoding="utf-8")
        refused = subprocess.run(
            _run_args(self.db, self.browser.endpoint, self.target, done_plan, "--resume", run.id),
            env=_child_env(None), capture_output=True, timeout=120, cwd=PROJECT_ROOT,
        )
        self.assertNotEqual(refused.returncode, 0)
        resumed = subprocess.run(
            _run_args(
                self.db, self.browser.endpoint, self.target, done_plan,
                "--resume", run.id, "--acknowledge-unknown",
            ),
            env=_child_env(None), capture_output=True, timeout=120, cwd=PROJECT_ROOT,
        )
        self.assertEqual(resumed.returncode, 0, resumed.stderr.decode(errors="replace")[-500:])
        self.assertEqual(self.go_hits(), 1, "resuming must not click again")
        with RunStore(self.db) as store:
            self.assertEqual(store.get_run(run.id).status, "succeeded")
            self.assertEqual(store.steps(run.id)[0].status, "unknown")

    def test_every_fault_point_is_covered(self) -> None:
        self.assertEqual(
            list(POINTS),
            ["step.before_intent", "step.after_intent", "step.after_input", "step.before_result_commit", "step.after_result"],
        )


class TestKillByPidMidInput(FaultCase):
    def test_external_kill_during_input_is_unknown_and_input_once(self) -> None:
        # The child pauses after the input completes; the test kills that process by pid.
        args = _run_args(self.db, self.browser.endpoint, self.target, self.script)
        process = subprocess.Popen(
            args, env=_child_env("step.after_input=pause=20"), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=PROJECT_ROOT,
        )
        try:
            self.wait_for_hits(1, timeout=20)
            self.assertEqual(self.go_hits(), 1)
            process.kill()
            process.wait(timeout=30)
        finally:
            if process.poll() is None:
                process.kill()
        self.settle_after_kill()
        with RunStore(self.db) as store:
            run = self.only_run(store)
            self.assertEqual([s.status for s in store.steps(run.id)], ["unknown"])
            self.assertEqual(run.status, "interrupted_unknown")
        self.assertEqual(self.go_hits(), 1)


class TestLeaseRace(FaultCase):
    def test_second_process_is_refused_while_a_real_lease_is_held(self) -> None:
        holder_code = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(PROJECT_ROOT)!r})\n"
            "from core.store import RunStore\n"
            f"store = RunStore({str(self.db)!r})\n"
            f"store.acquire_lease({self.browser.endpoint!r}, {self.target!r}, 'holder-process', 120.0, 1000)\n"
            "print('held', flush=True)\n"
            "time.sleep(120)\n"
        )
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=PROJECT_ROOT
        )
        try:
            assert holder.stdout is not None
            line = holder.stdout.readline().decode().strip()
            self.assertEqual(line, "held", holder.stderr.read(2000).decode(errors="replace") if holder.poll() else "")
            completed = self.child(None)
            self.assertEqual(completed.returncode, 5, completed.stderr.decode(errors="replace")[-500:])
            self.assertIn("lease held", completed.stderr.decode(errors="replace"))
        finally:
            holder.kill()
            holder.wait(timeout=30)
            holder.stdout.close() if holder.stdout else None
            holder.stderr.close() if holder.stderr else None
        with RunStore(self.db) as store:
            self.assertEqual(store.list_runs(10), [])


if __name__ == "__main__":
    unittest.main()
