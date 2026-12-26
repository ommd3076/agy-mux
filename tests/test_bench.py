"""Benchmark: six fixed tasks, cold and replay, on a temporary browser. Drift is an expected outcome."""

from __future__ import annotations

import unittest

from core.bench import exit_code, load_tasks, run_benchmark, table
from tests.helpers import require_browser


class TestBench(unittest.TestCase):
    def test_six_tasks_exist_and_one_of_them_drifts(self) -> None:
        tasks = load_tasks()
        self.assertGreaterEqual(len(tasks), 6)
        self.assertTrue(any(t.drift_variant for t in tasks))

    def test_full_run_passes_and_is_labelled_scripted(self) -> None:
        require_browser  # the benchmark starts its own browser; this import keeps the policy visible
        report = run_benchmark(attempts=1)
        self.assertEqual(report["planner"], "scripted")
        self.assertEqual(len(report["tasks"]), len(load_tasks()))
        for row in report["tasks"]:
            self.assertEqual(row["cold"]["successes"], row["cold"]["attempts"], row)
            if row["replay"] is not None and not row["replay_expected_drift"]:
                self.assertEqual(row["replay"]["successes"], 1, row)
                self.assertEqual(row["replay"]["planner_calls"], 0)
        drift = [r for r in report["tasks"] if r["replay_expected_drift"]]
        self.assertTrue(drift and drift[0]["replay"]["successes"] == 0)
        self.assertTrue(drift[0]["replay"]["details"][0].startswith("drift:"))
        self.assertEqual(exit_code(report), 0)
        self.assertIn("scripted", table(report))

    def test_unknown_task_name_is_refused(self) -> None:
        from core.bench import BenchError

        with self.assertRaises(BenchError):
            load_tasks(["nope"])


if __name__ == "__main__":
    unittest.main()
