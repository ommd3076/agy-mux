"""Store tests: leases and fencing, one open intent, limits, recovery, schema refusal, traces."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from core.store import (
    LEASE_MARGIN_S,
    LeaseHeldError,
    LeaseLostError,
    LimitReachedError,
    lease_key,
    RunStateError,
    RunStore,
    SchemaTooNewError,
    StoreError,
)

ENDPOINT = "http://127.0.0.1:1"
FP = "a" * 64


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class StoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy-store-")
        self.db_path = Path(self._tmp.name) / "runs.db"
        self.clock = FakeClock()
        self.store = RunStore(self.db_path, clock=self.clock)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def acquire(self, target: str = "t1", owner: str = "w1", ttl: float = 20.0, step_ms: int = 10_000):
        return self.store.acquire_lease(ENDPOINT, target, owner, ttl, step_ms)

    def new_run(self, lease, run_id: str = "r1", target: str = "t1", max_steps: int = 5) -> str:
        return self.store.create_run(
            lease,
            run_id=run_id,
            goal="goal",
            planner_kind="scripted",
            model_name="",
            endpoint=ENDPOINT,
            target_id=target,
            max_steps=max_steps,
            step_timeout_ms=10_000,
        )


class TestLeases(StoreTestCase):
    def test_held_lease_refused_then_takeover_after_expiry_increments_fencing(self) -> None:
        first = self.acquire()
        self.assertEqual(first.fencing, 1)
        with self.assertRaises(LeaseHeldError):
            self.acquire(owner="w2")
        self.clock.advance(21)
        second = self.acquire(owner="w2")
        self.assertEqual(second.fencing, 2)

    def test_ttl_must_cover_step_timeout_plus_margin(self) -> None:
        with self.assertRaises(StoreError):
            self.store.acquire_lease(ENDPOINT, "t1", "w1", 10.0, 10_000)
        lease = self.store.acquire_lease(ENDPOINT, "t1", "w1", 10.0 + LEASE_MARGIN_S, 10_000)
        self.assertEqual(lease.fencing, 1)

    def test_stale_worker_cannot_write_after_takeover_even_with_same_owner_name(self) -> None:
        # Same owner string on purpose: only the fencing number tells the workers apart.
        old = self.acquire(owner="same")
        run_id = self.new_run(old)
        self.clock.advance(21)
        new = self.acquire(owner="same")
        self.assertEqual(new.fencing, old.fencing + 1)
        with self.assertRaises(LeaseLostError):
            self.store.begin_step(old, run_id, {"kind": "wait", "seconds": 0.0})
        self.assertEqual(self.store.steps(run_id), [])
        # The takeover settled the old run, so the new worker starts its own run.
        self.assertEqual(self.store.get_run(run_id).status, "interrupted")
        self.new_run(new, run_id="r2")
        self.assertEqual(self.store.begin_step(new, "r2", {"kind": "wait", "seconds": 0.0}), 1)

    def test_takeover_settles_the_open_intent_and_refuses_the_stale_result(self) -> None:
        old = self.acquire(owner="same")
        run_id = self.new_run(old)
        sequence = self.store.begin_step(old, run_id, {"kind": "wait", "seconds": 0.0})
        self.clock.advance(21)
        self.acquire(owner="same")
        with self.assertRaises(LeaseLostError):
            self.store.finish_step(old, run_id, sequence, "done")
        step = self.store.steps(run_id)[0]
        self.assertEqual(step.status, "unknown")
        self.assertEqual(self.store.get_run(run_id).status, "interrupted_unknown")

    def test_takeover_settles_only_runs_of_the_same_endpoint_and_target(self) -> None:
        old = self.acquire(target="t1", owner="old")
        self.new_run(old, run_id="same-target")
        other = self.acquire(target="t2", owner="other")
        self.new_run(other, run_id="other-target", target="t2")
        self.clock.advance(21)
        self.acquire(target="t1", owner="new")
        self.assertEqual(self.store.get_run("same-target").status, "interrupted")
        self.assertEqual(self.store.get_run("other-target").status, "running")

    def test_lease_for_other_target_cannot_mutate_run_even_with_same_fencing(self) -> None:
        lease_t1 = self.acquire(target="t1", owner="w1")
        lease_t2 = self.acquire(target="t2", owner="w2")
        self.assertEqual(lease_t1.fencing, lease_t2.fencing)
        run_id = self.new_run(lease_t1, run_id="r-t1", target="t1")
        seq = self.store.begin_step(lease_t1, run_id, {"kind": "wait", "seconds": 0.0})

        with self.assertRaises(StoreError):
            self.store.finish_step(lease_t2, run_id, seq, "done")
        with self.assertRaises(StoreError):
            self.store.begin_step(lease_t2, run_id, {"kind": "wait", "seconds": 0.0})
        with self.assertRaises(StoreError):
            self.store.record_drift(lease_t2, run_id, "cross-target")
        with self.assertRaises(StoreError):
            self.store.record_fallback(lease_t2, run_id, "other-model")
        with self.assertRaises(StoreError):
            self.store.interrupt_run(lease_t2, run_id, reason="cross-target")
        with self.assertRaises(StoreError):
            self.store.finish_run(lease_t2, run_id, "failed")

        self.store.finish_step(lease_t1, run_id, seq, "done")
        self.store.finish_run(lease_t1, run_id, "succeeded")
        self.assertEqual(self.store.get_run(run_id).status, "succeeded")

    def test_lease_key_is_the_same_for_loopback_spellings_of_one_port(self) -> None:
        spellings = [
            "http://127.0.0.1:9333",
            "http://127.0.0.1:9333/",
            "http://localhost:9333",
            "HTTP://LOCALHOST:9333/",
            "http://[::1]:9333",
        ]
        keys = {lease_key(endpoint, "T") for endpoint in spellings}
        self.assertEqual(keys, {"http://127.0.0.1:9333|T"})
        self.assertNotEqual(lease_key("http://127.0.0.1:9334", "T"), lease_key("http://127.0.0.1:9333", "T"))

    def test_clock_going_backwards_never_breaks_the_time_checks(self) -> None:
        lease = self.acquire()
        run_id = self.new_run(lease)
        seq = self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0})
        self.clock.now -= 500
        self.store.finish_step(lease, run_id, seq, "done")
        self.store.finish_run(lease, run_id, "succeeded")
        run = self.store.get_run(run_id)
        self.assertGreaterEqual(run.finished_at, run.created_at)
        step = self.store.steps(run_id)[0]
        self.assertGreaterEqual(step.finished_at, step.started_at)

    def test_expired_lease_cannot_write_even_if_nobody_took_it(self) -> None:
        lease = self.acquire()
        run_id = self.new_run(lease)
        self.clock.advance(21)
        with self.assertRaises(LeaseLostError):
            self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0})

    def test_create_run_requires_lease_for_the_same_target(self) -> None:
        lease = self.acquire(target="t1")
        with self.assertRaises(StoreError):
            self.new_run(lease, target="t2")

    def test_release_keeps_fencing_monotonic(self) -> None:
        lease = self.acquire()
        self.store.release_lease(lease)
        again = self.acquire(owner="w2")
        self.assertEqual(again.fencing, 2)


class TestSteps(StoreTestCase):
    def test_one_open_intent_per_run(self) -> None:
        lease = self.acquire()
        run_id = self.new_run(lease)
        self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0})
        with self.assertRaises(RunStateError):
            self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0})

    def test_done_then_next_step_sequences_in_order(self) -> None:
        lease = self.acquire()
        run_id = self.new_run(lease)
        first = self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0})
        self.store.finish_step(lease, run_id, first, "done", after_fingerprint=FP)
        second = self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0})
        self.assertEqual((first, second), (1, 2))
        steps = self.store.steps(run_id)
        self.assertEqual([s.status for s in steps], ["done", "intent"])
        self.assertEqual(steps[0].after_fingerprint, FP)

    def test_finish_with_wrong_state_refused(self) -> None:
        lease = self.acquire()
        run_id = self.new_run(lease)
        sequence = self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0})
        self.store.finish_step(lease, run_id, sequence, "failed", error="boom")
        with self.assertRaises(StoreError):
            self.store.finish_step(lease, run_id, sequence, "done")

    def test_limit_reached_refuses_more_steps(self) -> None:
        lease = self.acquire()
        run_id = self.new_run(lease, max_steps=2)
        for _ in range(2):
            seq = self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0})
            self.store.finish_step(lease, run_id, seq, "done")
        with self.assertRaises(LimitReachedError):
            self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0})

    def test_raw_text_is_refused_at_the_store(self) -> None:
        lease = self.acquire()
        run_id = self.new_run(lease)
        with self.assertRaises(StoreError):
            self.store.begin_step(lease, run_id, {"kind": "type", "target": {}, "text": "secret"})
        self.assertEqual(self.store.steps(run_id), [])

    def test_finish_run_refused_while_intent_open(self) -> None:
        lease = self.acquire()
        run_id = self.new_run(lease)
        self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0})
        with self.assertRaises(StoreError):
            self.store.finish_run(lease, run_id, "succeeded")

    def test_unknown_step_must_be_acknowledged_before_resume(self) -> None:
        lease = self.acquire()
        run_id = self.new_run(lease)
        self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0})
        status = self.store.interrupt_run(lease, run_id, reason="ctrl-c during input")
        self.assertEqual(status, "interrupted_unknown")
        resumer = self.acquire(owner="w2", ttl=20.0)
        with self.assertRaises(RunStateError):
            self.store.resume_run(resumer, run_id, acknowledge_unknown=False)
        run = self.store.resume_run(resumer, run_id, acknowledge_unknown=True)
        self.assertEqual(run.status, "running")
        step = self.store.steps(run_id)[0]
        self.assertEqual(step.status, "unknown")
        self.assertTrue(step.acknowledged)


class TestRecovery(StoreTestCase):
    def test_expired_lease_with_open_intent_becomes_unknown_not_failed(self) -> None:
        lease = self.acquire(target="t1")
        run_id = self.new_run(lease, target="t1")
        self.store.begin_step(lease, run_id, {"kind": "click", "target": {"selector": "#go"}})
        self.clock.advance(21)
        changes = self.store.recover()
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0].run_status, "interrupted_unknown")
        run = self.store.get_run(run_id)
        self.assertEqual(run.status, "interrupted_unknown")
        step = self.store.steps(run_id)[0]
        self.assertEqual(step.status, "unknown")
        self.assertNotEqual(step.status, "failed")

    def test_expired_lease_without_open_intent_becomes_interrupted(self) -> None:
        lease = self.acquire(target="t2")
        run_id = self.new_run(lease, target="t2")
        seq = self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0})
        self.store.finish_step(lease, run_id, seq, "done")
        self.clock.advance(21)
        self.store.recover()
        self.assertEqual(self.store.get_run(run_id).status, "interrupted")

    def test_live_lease_is_left_alone(self) -> None:
        lease = self.acquire(target="t3")
        run_id = self.new_run(lease, target="t3")
        self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0})
        self.assertEqual(self.store.recover(), [])
        self.assertEqual(self.store.get_run(run_id).status, "running")

    def test_recovery_is_idempotent(self) -> None:
        lease = self.acquire()
        run_id = self.new_run(lease)
        self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0})
        self.clock.advance(21)
        self.store.recover()
        self.assertEqual(self.store.recover(), [])
        self.assertEqual(self.store.get_run(run_id).status, "interrupted_unknown")

    def test_timeout_style_interrupt_keeps_run_unknown(self) -> None:
        lease = self.acquire()
        run_id = self.new_run(lease)
        self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0})
        self.assertEqual(self.store.interrupt_run(lease, run_id, reason="timed out"), "interrupted_unknown")
        self.assertEqual(self.store.steps(run_id)[0].status, "unknown")


class TestSchemaAndTraces(StoreTestCase):
    def test_database_with_newer_schema_is_refused(self) -> None:
        other = Path(self._tmp.name) / "newer.db"
        conn = sqlite3.connect(other)
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
        conn.close()
        with self.assertRaises(SchemaTooNewError):
            RunStore(other)

    def test_connection_pragmas(self) -> None:
        conn = self.store._conn
        self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 2)
        self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
        self.assertEqual(self.store.schema_version(), 1)

    def _click_then_done(self, lease, run_id: str, *, fingerprint: str = FP, location: str = "http://127.0.0.1:1/") -> None:
        seq = self.store.begin_step(
            lease, run_id, {"kind": "click", "target": {"selector": "#go"}},
            before_fingerprint=fingerprint, page_location=location,
        )
        self.store.finish_step(lease, run_id, seq, "done")
        seq = self.store.begin_step(lease, run_id, {"kind": "done"})
        self.store.finish_step(lease, run_id, seq, "done")

    def test_trace_needs_succeeded_run_with_all_steps_done(self) -> None:
        lease = self.acquire()
        run_id = self.new_run(lease)
        self._click_then_done(lease, run_id)
        with self.assertRaises(StoreError):
            self.store.create_trace("tr1", run_id)
        self.store.finish_run(lease, run_id, "succeeded")
        self.store.create_trace("tr1", run_id)
        record = self.store.get_trace("tr1")
        self.assertEqual(record.goal, "goal")
        self.assertEqual([s.sequence for s in record.steps], [1])
        self.assertEqual(record.steps[0].fingerprint, FP)
        self.assertEqual(record.steps[0].action, {"kind": "click", "target": {"selector": "#go"}})

    def test_trace_refuses_a_failed_step_in_the_run(self) -> None:
        lease = self.acquire()
        run_id = self.new_run(lease)
        seq = self.store.begin_step(lease, run_id, {"kind": "click", "target": {"selector": "#go"}},
                                    before_fingerprint=FP, page_location="http://127.0.0.1:1/")
        self.store.finish_step(lease, run_id, seq, "failed", error="x")
        self._click_then_done(lease, run_id)
        self.store.finish_run(lease, run_id, "succeeded")
        with self.assertRaises(RunStateError):
            self.store.create_trace("tr2", run_id)

    def test_trace_refuses_steps_without_selector_or_fingerprint_and_typed_steps_without_name(self) -> None:
        lease = self.acquire()
        run_id = self.new_run(lease)
        seq = self.store.begin_step(lease, run_id, {"kind": "wait", "seconds": 0.0},
                                    before_fingerprint=FP, page_location="http://127.0.0.1:1/")
        self.store.finish_step(lease, run_id, seq, "done")
        seq = self.store.begin_step(lease, run_id, {"kind": "done"})
        self.store.finish_step(lease, run_id, seq, "done")
        self.store.finish_run(lease, run_id, "succeeded")
        with self.assertRaises(StoreError):
            self.store.create_trace("tr3", run_id)
        lease = self.acquire()  # finishing the first run released its lease; take it again
        run2 = self.new_run(lease, run_id="r2")
        seq = self.store.begin_step(lease, run2, {"kind": "type", "target": {"selector": "#n"}, "text_length": 3},
                                    before_fingerprint=FP, page_location="http://127.0.0.1:1/")
        self.store.finish_step(lease, run2, seq, "done")
        seq = self.store.begin_step(lease, run2, {"kind": "done"})
        self.store.finish_step(lease, run2, seq, "done")
        self.store.finish_run(lease, run2, "succeeded")
        with self.assertRaises(StoreError):
            self.store.create_trace("tr4", run2)
        self.store.create_trace("tr5", run2, param_names={1: "name"})
        self.assertEqual(self.store.get_trace("tr5").steps[0].action["param"], "name")

    def test_benchmark_rows_store_planner_label_scripted_only(self) -> None:
        self.store.create_bench_run("b1")
        self.store.record_bench_result(
            "b1", task="t", mode="cold", attempt=1, success=True, steps=2, planner_calls=2, duration_ms=1.5
        )
        rows = self.store.bench_results("b1")
        self.assertEqual(rows[0]["mode"], "cold")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.create_bench_run("b2", planner_label="gemini")


if __name__ == "__main__":
    unittest.main()
