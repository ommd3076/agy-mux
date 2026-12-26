"""Lease races between real processes.

Eight worker processes race for one tab lease: exactly one wins. A worker that pauses between its
intent and its input, while its lease expires and another process takes it over, sends no input
and writes no result; the takeover settles its run.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time
import unittest

from core.store import RunStore
from tests.helpers import PROJECT_ROOT, Scratch
from tests.test_faults import FaultCase, _child_env, _run_args

ENDPOINT = "http://127.0.0.1:9333"
WORKER_CODE = """
import os, sys, time
sys.path.insert(0, {project!r})
from core.store import LeaseHeldError, RunStore
store = RunStore({db!r})
print('ready', flush=True)
go = {go!r}
while not os.path.exists(go):
    time.sleep(0.005)
try:
    store.acquire_lease({endpoint!r}, 'tab-1', 'worker-{index}', 60.0, 1000)
    print('won', flush=True)
except LeaseHeldError:
    print('held', flush=True)
store.close()
"""


class TestEightWorkersOneLease(unittest.TestCase):
    def test_exactly_one_of_eight_processes_takes_the_tab_lease(self) -> None:
        scratch = Scratch()
        try:
            db = scratch.root / "race.db"
            RunStore(db).close()
            go = scratch.root / "go"
            procs = []
            for index in range(8):
                code = WORKER_CODE.format(project=str(PROJECT_ROOT), db=str(db), go=str(go), endpoint=ENDPOINT, index=index)
                procs.append(subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                              cwd=PROJECT_ROOT))
            try:
                for proc in procs:
                    assert proc.stdout is not None
                    self.assertEqual(proc.stdout.readline().decode().strip(), "ready")
                go.write_text("go", encoding="utf-8")
                outcomes = []
                for proc in procs:
                    out, err = proc.communicate(timeout=60)
                    self.assertEqual(proc.returncode, 0, err.decode(errors="replace")[-500:])
                    outcomes.append(out.decode().strip().splitlines()[-1])
            finally:
                for proc in procs:
                    if proc.poll() is None:
                        proc.kill()
            self.assertEqual(outcomes.count("won"), 1, outcomes)
            self.assertEqual(outcomes.count("held"), 7, outcomes)
            with RunStore(db) as store:
                owner, fencing, _ = store.lease_state(ENDPOINT, "tab-1")
                self.assertEqual(fencing, 1)
                self.assertTrue(owner.startswith("worker-"))
        finally:
            scratch.close()


class TestPausedWorkerAfterTakeover(FaultCase):
    def test_worker_paused_past_its_lease_sends_no_input_and_its_run_is_settled(self) -> None:
        args = _run_args(self.db, self.browser.endpoint, self.target, self.script)
        child = subprocess.Popen(
            args, env=_child_env("step.after_intent=pause=9"), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=PROJECT_ROOT,
        )
        try:
            # Wait for the intent to be written (the child is now paused after it).
            deadline = time.monotonic() + 30
            run_id = None
            while time.monotonic() < deadline and run_id is None:
                time.sleep(0.1)
                if self.db.exists():
                    with RunStore(self.db) as store:
                        runs = store.list_runs(5)
                        if runs and store.open_intent(runs[0].id) is not None:
                            run_id = runs[0].id
            self.assertIsNotNone(run_id, "the child never wrote an intent")
            with RunStore(self.db) as store:
                _, _, expires = store.lease_state(self.browser.endpoint, self.target)  # type: ignore[misc]
            time.sleep(max(0.0, expires - time.time()) + 0.5)
            with RunStore(self.db) as store:
                store.acquire_lease(self.browser.endpoint, self.target, "takeover", 60.0, 1000)
                run = store.get_run(run_id)
                self.assertEqual(run.status, "interrupted_unknown")
                self.assertEqual([s.status for s in store.steps(run_id)], ["unknown"])
            go_before_wake = self.go_hits()
            returncode = child.wait(timeout=60)
            stderr = child.stderr.read().decode(errors="replace") if child.stderr else ""
        finally:
            if child.poll() is None:
                child.kill()
            if child.stdout:
                child.stdout.close()
            if child.stderr:
                child.stderr.close()
        self.assertNotEqual(returncode, 0, stderr[-300:])
        self.assertEqual(self.go_hits(), go_before_wake, "the paused worker sent input after losing its lease")
        self.assertEqual(self.go_hits(), 0)
        with RunStore(self.db) as store:
            self.assertEqual(len(store.steps(run_id)), 1, "the stale worker wrote no further steps")
            self.assertEqual([s.status for s in store.steps(run_id)], ["unknown"])
            self.assertEqual(store.get_run(run_id).status, "interrupted_unknown")


_OPEN_STORE = """
import sys, time
from core.store import RunStore
print("ready", flush=True)
start = float(sys.stdin.readline())
for index in range(int(sys.argv[2])):
    while time.time() < start + index * 0.15:
        pass
    store = RunStore(f"{sys.argv[1]}/first-{index}.db")
    assert store.schema_version() == 1
    assert store.list_runs() == []
    store.close()
"""


class TestFirstOpen(unittest.TestCase):
    def test_processes_opening_a_new_database_together_all_succeed(self) -> None:
        """Two workers that start on a fresh machine both create the schema; exactly one may do it."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            workers = [
                subprocess.Popen(
                    [sys.executable, "-c", _OPEN_STORE, folder, "20"],
                    cwd=PROJECT_ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                for _ in range(8)
            ]
            for worker in workers:
                assert worker.stdout is not None
                self.assertEqual(worker.stdout.readline().strip(), "ready")
            start = time.time() + 0.3
            for worker in workers:
                assert worker.stdin is not None
                worker.stdin.write(f"{start}\n")
                worker.stdin.flush()
            for worker in workers:
                _, err = worker.communicate(timeout=60)
                self.assertEqual(worker.returncode, 0, err[-600:])


if __name__ == "__main__":
    unittest.main()
