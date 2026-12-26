"""Kills at random moments during real runs, against a local page that counts its inputs.

Each child is `python -m core run` with six clicks (each followed by a short wait) on a counter page. The test waits for the
child's run to appear, waits a random delay (from a fixed seed, so the moments are reproducible),
and kills the child by its pid. Then it checks, for every kill:

- the database passes PRAGMA integrity_check;
- at most one step is unknown;
- the page's own counter equals the done clicks, or the done clicks plus the one unknown click;
- recovery settles the run, and a resume (with --acknowledge-unknown when needed) completes it
  without repeating any input.

Lease expiry is simulated by setting the lease's expiry in the database to the past, instead of
waiting out the real lease time. The race tests in test_races.py use real lease times.
"""

from __future__ import annotations

import json
import random
import subprocess
import sys
import time
import unittest

from core.store import RunStore
from tests.helpers import PROJECT_ROOT
from tests.test_faults import DONE_PLAN, FaultCase, _child_env, _run_args

KILLS = 16
SEED = 20261226
SIX_CLICKS = [{"kind": "click", "target": {"selector": "#go"}}, {"kind": "wait", "seconds": 0.6}] * 6 + [
    {"kind": "done"}
]


class TestKillsAtRandomMoments(FaultCase):
    def test_random_kills_keep_the_store_and_the_counter_consistent(self) -> None:
        rng = random.Random(SEED)
        plan = self.scratch.root / "eight.json"
        plan.write_text(json.dumps(SIX_CLICKS), encoding="utf-8")
        done_plan = self.scratch.root / "done.json"
        done_plan.write_text(json.dumps(DONE_PLAN), encoding="utf-8")
        report = []
        for kill_index in range(KILLS):
            with self.subTest(kill=kill_index):
                report.append(self._one_kill(rng, plan, done_plan))
        self.assertEqual(len(report), KILLS)
        self.assertTrue(all(r["run"] for r in report))

    def _one_kill(self, rng: random.Random, plan, done_plan) -> dict:
        before_counter = self.go_hits()
        with RunStore(self.db) as store:
            known = {r.id for r in store.list_runs(1000)}
        args = _run_args(self.db, self.browser.endpoint, self.target, plan)
        child = subprocess.Popen(
            args, env=_child_env(None), stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=PROJECT_ROOT
        )
        run_id = None
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and run_id is None and child.poll() is None:
                time.sleep(0.05)
                if self.db.exists():
                    with RunStore(self.db) as store:
                        fresh = [r.id for r in store.list_runs(20) if r.id not in known]
                        if fresh:
                            run_id = fresh[0]
            self.assertIsNotNone(run_id, "the child never created a run")
            time.sleep(rng.uniform(0.0, 3.0))
            self.assertIsNone(child.poll(), "the run finished before the kill; the kill moment must fall inside the run")
            child.kill()
            child.wait(timeout=30)
        finally:
            if child.poll() is None:
                child.kill()
            if child.stdout:
                child.stdout.close()
            if child.stderr:
                child.stderr.close()
        # Time passes for the lease: expire it in the database instead of waiting the real TTL.
        with RunStore(self.db) as store:
            store._conn.execute("UPDATE leases SET expires_at = 0 WHERE lease_key LIKE ?", (f"%|{self.target}",))
            store._conn.commit()
            changes = store.recover()
        self.wait_for_hits(before_counter, timeout=1.0)
        with RunStore(self.db) as store:
            self.assertEqual(store._conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            run = store.get_run(run_id)
            steps = store.steps(run_id)
            unknown = [s for s in steps if s.status == "unknown"]
            done_clicks = [s for s in steps if s.status == "done" and s.action.get("kind") == "click"]
            self.assertLessEqual(len(unknown), 1, [s.status for s in steps])
            self.assertNotEqual(run.status, "running")
            counter_delta = self.go_hits() - before_counter
            allowed = {len(done_clicks)} | ({len(done_clicks) + 1} if unknown and unknown[0].action.get("kind") == "click" else set())
            self.assertIn(counter_delta, allowed, f"counter {counter_delta}, done {len(done_clicks)}, unknown {len(unknown)}")
            if run.status == "interrupted_unknown":
                ack = True
            elif run.status == "interrupted":
                ack = False
            else:
                self.fail(f"unexpected status after recovery: {run.status}: {run.error}")
        resume = subprocess.run(
            [sys.executable, "-m", "core", "--db", str(self.db), "run", "--endpoint", self.browser.endpoint,
             "--target", self.target, "--planner", "scripted", "--script", str(done_plan), "--resume", run_id,
             "--json", *(["--acknowledge-unknown"] if ack else [])],
            env=_child_env(None), capture_output=True, timeout=120, cwd=PROJECT_ROOT,
        )
        self.assertEqual(resume.returncode, 0, resume.stderr.decode(errors="replace")[-400:])
        self.assertEqual(self.go_hits(), before_counter + counter_delta, "the resume repeated an input")
        with RunStore(self.db) as store:
            self.assertEqual(store.get_run(run_id).status, "succeeded")
        return {"run": run_id, "status_after_recovery": run.status, "counter": counter_delta,
                "changes": len(changes)}


if __name__ == "__main__":
    unittest.main()
