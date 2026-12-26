"""Runner end to end on a real temporary headless browser, with a page that counts inputs on a local server."""

from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path

from core.engine import BrowserEngine
from core.planners import GeminiPlanner, ScriptedPlanner
from core.runner import CheckSpec, Runner, RunOptions
from core.store import LeaseHeldError, RunStateError, RunStore
from tests.helpers import Scratch, attach_tab, page_url, require_browser, start_site
from tests.test_planners import KEY, ModelServer

OWNER = "test-owner"


class RunnerCase(unittest.IsolatedAsyncioTestCase):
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

    async def asyncSetUp(self) -> None:
        self.scratch = Scratch()
        self.db_path = Path(self.scratch.root) / "runs.db"
        self.store = RunStore(self.db_path)
        self.engine, self.tab = await attach_tab(self.browser.endpoint, page_url(self.site))

    async def asyncTearDown(self) -> None:
        await self.engine.disconnect()
        self.store.close()
        self.scratch.close()

    async def run_plan(self, actions, options: RunOptions, planner=None):
        planner = planner or ScriptedPlanner(actions)
        runner = Runner(self.store, planner, owner=OWNER)
        return await runner.run(
            self.tab,
            endpoint=self.browser.endpoint,
            goal="test goal",
            options=options,
        )

    def counts(self) -> dict[str, int]:
        return self.site.counts()


class TestSuccessfulRuns(RunnerCase):
    async def test_scripted_click_then_done_with_check_succeeds(self) -> None:
        before = self.counts().get("go", 0)
        options = RunOptions(check=CheckSpec(selector="h1", text="Counter page"))
        result = await self.run_plan([{"kind": "click", "target": {"selector": "#go"}}, {"kind": "done"}], options)
        self.assertEqual(result.status, "succeeded", result.error)
        self.assertEqual(self.counts().get("go", 0), before + 1)
        steps = self.store.steps(result.run_id)
        self.assertEqual([s.status for s in steps], ["done", "done"])
        self.assertEqual([s.sequence for s in steps], [1, 2])
        self.assertEqual(self.store.get_run(result.run_id).status, "succeeded")

    async def test_two_point_clicks_through_cdp_count_exactly_two(self) -> None:
        box = await self.tab.page.locator("#go").bounding_box()
        assert box is not None
        point = {"point": {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}}
        before = self.counts().get("go", 0)
        result = await self.run_plan(
            [{"kind": "click", "target": point}, {"kind": "click", "target": point}, {"kind": "done"}],
            RunOptions(),
        )
        self.assertEqual(result.status, "succeeded", result.error)
        self.assertEqual(self.counts().get("go", 0), before + 2)

    async def test_failed_check_fails_the_run(self) -> None:
        options = RunOptions(check=CheckSpec(selector="h1", text="not on the page"))
        result = await self.run_plan([{"kind": "done"}], options)
        self.assertEqual(result.status, "failed")
        self.assertIn("check text", result.error or "")

    async def test_typed_text_never_reaches_the_database(self) -> None:
        result = await self.run_plan(
            [
                {"kind": "click", "target": {"selector": "#name"}},
                {"kind": "type", "target": {"selector": "#name"}, "text": "hunter2"},
                {"kind": "done"},
            ],
            RunOptions(),
        )
        self.assertEqual(result.status, "succeeded", result.error)
        self.store.close()
        raw = self.db_path.read_bytes()
        for wal in (self.db_path.with_name("runs.db-wal"),):
            if wal.exists():
                raw += wal.read_bytes()
        self.assertNotIn(b"hunter2", raw)
        self.store = RunStore(self.db_path)
        typed = self.store.steps(result.run_id)[1]
        self.assertEqual(typed.action, {"kind": "type", "target": {"selector": "#name"}, "text_length": 7})

    async def test_canvas_point_needs_allow_canvas(self) -> None:
        box = await self.tab.page.locator("#canvas").bounding_box()
        assert box is not None
        point = {"point": {"x": box["x"] + 10, "y": box["y"] + 10}}
        before = self.counts().get("canvas", 0)
        blocked = await self.run_plan([{"kind": "click", "target": point}, {"kind": "done"}], RunOptions())
        self.assertEqual(self.counts().get("canvas", 0), before)
        self.assertEqual(self.store.steps(blocked.run_id)[0].status, "failed")
        allowed = await self.run_plan(
            [{"kind": "click", "target": point}, {"kind": "done"}], RunOptions(allow_canvas=True)
        )
        self.assertEqual(allowed.status, "succeeded", allowed.error)
        self.assertEqual(self.counts().get("canvas", 0), before + 1)


class TestRefusalsAndLimits(RunnerCase):
    async def test_consequential_submit_sends_no_input(self) -> None:
        url_before = self.tab.page.url
        result = await self.run_plan(
            [{"kind": "click", "target": {"selector": "#place"}}, {"kind": "done"}], RunOptions()
        )
        steps = self.store.steps(result.run_id)
        self.assertEqual(steps[0].status, "failed")
        self.assertIn("submits a form", steps[0].error or "")
        self.assertEqual(steps[1].status, "done")
        self.assertEqual(self.tab.page.url, url_before)

    async def test_consequential_submit_runs_with_flag(self) -> None:
        result = await self.run_plan(
            [{"kind": "click", "target": {"selector": "#place"}}, {"kind": "done"}],
            RunOptions(allow_consequential=True),
        )
        self.assertEqual(result.status, "succeeded", result.error)
        await self.tab.page.wait_for_url("**/submitted*")

    async def test_three_refusals_in_a_row_fail_the_run(self) -> None:
        bad = {"kind": "click", "target": {"selector": "button"}}
        result = await self.run_plan([bad, bad, bad, {"kind": "done"}], RunOptions())
        self.assertEqual(result.status, "failed")
        self.assertIn("refused", result.error or "")

    async def test_max_steps_stops_the_run(self) -> None:
        result = await self.run_plan(
            [{"kind": "wait", "seconds": 0}, {"kind": "wait", "seconds": 0}, {"kind": "wait", "seconds": 0}, {"kind": "done"}],
            RunOptions(max_steps=2),
        )
        self.assertEqual(result.status, "failed")
        self.assertIn("max_steps", result.error or "")
        self.assertEqual(len(self.store.steps(result.run_id)), 2)

    async def test_script_running_out_fails_the_run(self) -> None:
        result = await self.run_plan([{"kind": "wait", "seconds": 0}], RunOptions())
        self.assertEqual(result.status, "failed")
        self.assertIn("planner error", result.error or "")


class TestUnknownAndLeases(RunnerCase):
    async def test_input_timeout_is_unknown_and_never_repeated(self) -> None:
        # The page's handler blocks for 3 s, so the click's input is still in flight at the 1 s timeout.
        options = RunOptions(step_timeout_s=1.0, lease_ttl_s=6.0)
        go_before = self.counts().get("go", 0)
        result = await self.run_plan(
            [{"kind": "click", "target": {"selector": "#busy"}}, {"kind": "done"}],
            options,
        )
        self.assertEqual(result.status, "interrupted_unknown")
        steps = self.store.steps(result.run_id)
        self.assertEqual([s.status for s in steps], ["unknown"])
        self.assertEqual(self.store.get_run(result.run_id).status, "interrupted_unknown")
        # Resuming without acknowledging the unknown step is refused, and nothing is repeated.
        runner = Runner(self.store, ScriptedPlanner([{"kind": "done"}]), owner=OWNER)
        with self.assertRaises(RunStateError):
            await runner.run(
                self.tab,
                endpoint=self.browser.endpoint,
                goal="test goal",
                options=options,
                resume_run_id=result.run_id,
                acknowledge_unknown=False,
            )
        self.assertEqual(self.store.get_run(result.run_id).status, "interrupted_unknown")
        self.assertEqual(self.counts().get("go", 0), go_before)

    async def test_cancel_during_input_is_unknown_and_recorded_as_interrupted(self) -> None:
        # Ctrl+C reaches the run as cancellation of its task; the open intent must become unknown.
        runner = Runner(self.store, ScriptedPlanner([{"kind": "wait", "seconds": 10}, {"kind": "done"}]), owner=OWNER)
        task = asyncio.create_task(
            runner.run(self.tab, endpoint=self.browser.endpoint, goal="test goal", options=RunOptions(step_timeout_s=30))
        )
        found = False
        for _ in range(200):
            runs = self.store.list_runs(1)
            if runs and self.store.open_intent(runs[0].id) is not None:
                found = True
                break
            await asyncio.sleep(0.05)
        self.assertTrue(found, "the wait step must be in flight before the cancel")
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        run = self.store.list_runs(1)[0]
        self.assertEqual(run.status, "interrupted_unknown")
        self.assertEqual([s.status for s in self.store.steps(run.id)], ["unknown"])

    async def test_held_lease_is_refused(self) -> None:
        self.store.acquire_lease(self.browser.endpoint, self.tab.target_id, "other-worker", 120.0, 10_000)
        with self.assertRaises(LeaseHeldError):
            await self.run_plan([{"kind": "done"}], RunOptions())

    async def test_planner_error_fails_run_and_key_is_absent_everywhere(self) -> None:
        server = ModelServer().start()
        try:
            server.mode = "server-error"
            planner = GeminiPlanner(api_key=KEY, model="model-a", base_url=server.base_url, timeout_s=2)
            result = await self.run_plan([], RunOptions(), planner=planner)
        finally:
            server.stop()
        self.assertEqual(result.status, "failed")
        self.assertIn("planner error", result.error or "")
        self.assertNotIn(KEY, result.error or "")
        self.assertNotIn(KEY, json.dumps(self.store.get_run(result.run_id).__dict__, default=str))
        self.store.close()
        self.assertNotIn(KEY.encode(), self.db_path.read_bytes())
        self.store = RunStore(self.db_path)


class TestTabsAndEngine(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.browser = require_browser()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.browser is not None:
            cls.browser.stop()

    async def test_attach_only_refuses_to_open_a_tab(self) -> None:
        from core.engine import TargetNotFoundError

        engine = BrowserEngine(self.browser.endpoint, launch_missing=False)
        try:
            with self.assertRaises(TargetNotFoundError):
                await engine.get_or_open_target("no-such-page-here.invalid", "about:blank")
        finally:
            await engine.disconnect()


if __name__ == "__main__":
    unittest.main()
