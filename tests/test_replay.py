"""Fingerprints, traces, replay, drift and fallback, on the real counter page in a temporary browser."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest

from core import fingerprint as fp
from core.planners import GeminiPlanner
from core.replay import NoModelPlanner, ReplayError, parse_params, prepare_replay
from core.runner import CheckSpec, Runner, RunnerError, RunOptions
from core.store import RunStore
from tests.helpers import PROJECT_ROOT
from tests.test_planners import KEY, ModelServer
from tests.test_runner import OWNER, RunnerCase


class FingerprintCase(RunnerCase):
    async def set_body(self, html: str) -> None:
        await self.tab.page.evaluate("(h) => { document.body.innerHTML = h; }", html)

    async def digest(self, selector: str) -> str:
        return (await fp.snapshot(self.tab.page, {"selector": selector})).digest


class TestFingerprint(FingerprintCase):
    async def test_typed_values_counters_and_clock_text_do_not_change_it(self) -> None:
        await self.set_body('<button id="b">Cart (3) 12:31</button><input id="n" aria-label="Name">')
        before = await self.digest("#b")
        await self.tab.page.evaluate(
            "() => { document.getElementById('n').value = 'secret typed text';"
            " document.getElementById('b').textContent = 'Cart (4) 12:45'; }"
        )
        self.assertEqual(await self.digest("#b"), before)

    async def test_role_name_selector_match_and_structure_each_change_it(self) -> None:
        await self.set_body('<button id="b">Checkout</button><div class="item">one</div>')
        base = await self.digest("#b")
        # Name change.
        await self.tab.page.evaluate("() => { document.getElementById('b').textContent = 'Pay now'; }")
        self.assertNotEqual(await self.digest("#b"), base)
        await self.tab.page.evaluate("() => { document.getElementById('b').textContent = 'Checkout'; }")
        self.assertEqual(await self.digest("#b"), base)
        # Role change: the same element is now a link.
        await self.tab.page.evaluate(
            "() => { const a = document.createElement('a'); a.id = 'b'; a.href = '#x'; a.textContent = 'Checkout';"
            " document.getElementById('b').replaceWith(a); }"
        )
        self.assertNotEqual(await self.digest("#b"), base)
        await self.set_body('<button id="b">Checkout</button><div class="item">one</div>')
        self.assertEqual(await self.digest("#b"), base)
        # Selector match: a second match makes the selector ambiguous.
        item = await self.digest(".item")
        await self.tab.page.evaluate("() => { document.body.insertAdjacentHTML('beforeend', '<div class=\"item\">two</div>'); }")
        self.assertNotEqual(await self.digest(".item"), item)
        # Control structure: a new control elsewhere on the page changes the page part.
        await self.set_body('<button id="b">Checkout</button><div class="item">one</div>')
        self.assertEqual(await self.digest("#b"), base)
        await self.tab.page.evaluate("() => { document.body.insertAdjacentHTML('beforeend', '<button>More</button>'); }")
        self.assertNotEqual(await self.digest("#b"), base)

    async def test_replay_check_reports_each_reason(self) -> None:
        await self.set_body('<button id="b">Go</button><button id="c" style="display:none">Hidden</button>')
        snap = await fp.snapshot(self.tab.page, {"selector": "#b"})
        self.assertIsNone(fp.check_against(snap, snap.digest, snap.location))
        self.assertEqual(fp.check_against(snap, snap.digest, "http://elsewhere/"), "url_changed")
        self.assertEqual(fp.check_against(snap, "0" * 64, snap.location), "structure_changed")
        missing = await fp.snapshot(self.tab.page, {"selector": "#nothere"})
        self.assertEqual(fp.check_against(missing, snap.digest, snap.location), "selector_missing")
        many = await fp.snapshot(self.tab.page, {"selector": "button"})
        self.assertEqual(fp.check_against(many, snap.digest, snap.location), "ambiguous_match")
        hidden = await fp.snapshot(self.tab.page, {"selector": "#c"})
        self.assertEqual(fp.check_against(hidden, hidden.digest, hidden.location), "not_actionable")


class ReplayLive(RunnerCase):
    def setUp(self) -> None:
        super().setUp()
        self.model = ModelServer().start()

    def tearDown(self) -> None:
        self.model.stop()
        super().tearDown()

    async def record(self, actions, options: RunOptions, param_names=None):
        result = await self.run_plan(actions, options)
        self.assertEqual(result.status, "succeeded", result.error)
        trace_id = f"trace-{result.run_id[:8]}"
        self.store.create_trace(trace_id, result.run_id, param_names=param_names or {})
        return trace_id

    async def replay(self, trace_id: str, params=None, *, fallback=None, options=None):
        plan = prepare_replay(self.store, trace_id, params or {}, fallback=fallback, fallback_label="gemini:model-a" if fallback else "")
        runner = Runner(self.store, NoModelPlanner(), owner=OWNER)
        return await runner.run(
            self.tab,
            endpoint=self.browser.endpoint,
            goal=plan.goal,
            options=options or RunOptions(check=plan.check),
            replay=plan,
        )


class TestReplay(ReplayLive):
    async def test_recorded_run_replays_with_no_planner_and_no_extra_done_input(self) -> None:
        trace_id = await self.record(
            [{"kind": "click", "target": {"selector": "#go"}}, {"kind": "done"}],
            RunOptions(check=CheckSpec(selector="h1", text="Counter page")),
        )
        before = self.counts().get("go", 0)
        result = await self.replay(trace_id)
        self.assertEqual(result.status, "succeeded", result.error)
        self.assertEqual(result.planner_calls, 0)
        self.assertEqual(self.counts().get("go", 0), before + 1)
        steps = self.store.steps(result.run_id)
        self.assertEqual([s.actor_role for s in steps], ["replay", "replay"])
        self.assertIsNotNone(steps[0].before_fingerprint)
        self.assertEqual(len(steps[0].after_fingerprint or ""), 64)
        self.assertEqual(self.store.get_run(result.run_id).planner_kind, "replay")

    async def test_typed_text_comes_from_a_parameter_and_missing_one_is_refused_first(self) -> None:
        trace_id = await self.record(
            [
                {"kind": "click", "target": {"selector": "#name"}},
                {"kind": "type", "target": {"selector": "#name"}, "text": "hunter2"},
                {"kind": "done"},
            ],
            RunOptions(),
            param_names={2: "who"},
        )
        runs_before = len(self.store.list_runs(100))
        with self.assertRaises(ReplayError):
            prepare_replay(self.store, trace_id, {})
        with self.assertRaises(ReplayError):
            prepare_replay(self.store, trace_id, {"who": "x", "extra": "y"})
        self.assertEqual(len(self.store.list_runs(100)), runs_before)
        await self.tab.page.evaluate("() => { document.getElementById('name').value = ''; }")
        result = await self.replay(trace_id, {"who": "ada"})
        self.assertEqual(result.status, "succeeded", result.error)
        value = await self.tab.page.evaluate("() => document.getElementById('name').value")
        self.assertEqual(value, "ada")
        self.assertNotIn(b"hunter2", self.db_path.read_bytes())

    async def test_changed_page_stops_the_replay_with_drift_and_sends_nothing(self) -> None:
        trace_id = await self.record(
            [{"kind": "click", "target": {"selector": "#go"}}, {"kind": "done"}], RunOptions()
        )
        await self.tab.page.evaluate("() => { document.getElementById('go').textContent = 'Start'; }")
        before = self.counts().get("go", 0)
        result = await self.replay(trace_id)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.drift, "structure_changed")
        self.assertTrue((result.error or "").startswith("drift:"))
        self.assertEqual(self.counts().get("go", 0), before)
        self.assertEqual(self.store.get_run(result.run_id).drift_reason, "structure_changed")

    async def test_removed_target_is_selector_missing(self) -> None:
        trace_id = await self.record([{"kind": "click", "target": {"selector": "#go"}}, {"kind": "done"}], RunOptions())
        await self.tab.page.evaluate("() => { document.getElementById('go').remove(); }")
        result = await self.replay(trace_id)
        self.assertEqual(result.drift, "selector_missing")

    async def test_fallback_model_continues_after_drift_and_the_switch_is_recorded(self) -> None:
        trace_id = await self.record([{"kind": "click", "target": {"selector": "#go"}}, {"kind": "done"}], RunOptions())
        await self.tab.page.evaluate("() => { document.getElementById('go').textContent = 'Start'; }")
        self.model.answers["ok"] = '{"kind": "done"}'
        fallback = GeminiPlanner(api_key=KEY, model="model-a", base_url=self.model.base_url, timeout_s=2)
        result = await self.replay(trace_id, fallback=fallback)
        self.assertEqual(result.status, "succeeded", result.error)
        self.assertEqual(result.planner_calls, 1)
        record = self.store.get_run(result.run_id)
        self.assertEqual(record.fallback_model, "gemini:model-a")
        self.assertEqual(record.drift_reason, "structure_changed")

    async def test_stored_check_runs_again_after_replay(self) -> None:
        trace_id = await self.record(
            [{"kind": "click", "target": {"selector": "#go"}}, {"kind": "done"}],
            RunOptions(check=CheckSpec(selector="h1", text="Counter page")),
        )
        self.assertEqual(self.store.get_trace(trace_id).check, {"selector": "h1", "text": "Counter page"})
        await self.tab.page.evaluate("() => { document.querySelector('h1').textContent = 'Changed heading'; }")
        result = await self.replay(trace_id)
        self.assertEqual(result.status, "failed")
        self.assertIn("check text", result.error or "")
        self.assertIsNone(result.drift)

    async def test_consequence_rules_apply_to_replayed_steps(self) -> None:
        trace_id = await self.record(
            [{"kind": "click", "target": {"selector": "#removebtn"}}, {"kind": "done"}],
            RunOptions(allow_consequential=True),
        )
        before = self.counts().get("remove", 0)
        refused = await self.replay(trace_id)
        self.assertEqual(refused.status, "failed")
        self.assertIn("too many", refused.error or "")
        self.assertEqual(self.counts().get("remove", 0), before)
        allowed = await self.replay(trace_id, options=RunOptions(allow_consequential=True))
        self.assertEqual(allowed.status, "succeeded", allowed.error)
        self.assertEqual(self.counts().get("remove", 0), before + 1)

    async def test_replay_cannot_be_resumed(self) -> None:
        trace_id = await self.record([{"kind": "click", "target": {"selector": "#go"}}, {"kind": "done"}], RunOptions())
        plan = prepare_replay(self.store, trace_id, {})
        runner = Runner(self.store, NoModelPlanner(), owner=OWNER)
        with self.assertRaises(RunnerError):
            await runner.run(self.tab, endpoint=self.browser.endpoint, goal="g", options=RunOptions(), resume_run_id="x", replay=plan)


class TestParameters(unittest.TestCase):
    def test_parse_params_accepts_name_value_pairs_only(self) -> None:
        self.assertEqual(parse_params(["name=ada=lovelace"]), {"name": "ada=lovelace"})
        for bad in (["name"], ["1bad=x"], ["a=1", "a=2"]):
            with self.subTest(bad=bad), self.assertRaises(ReplayError):
                parse_params(bad)


class TestCli(unittest.TestCase):
    def test_trace_commands_and_drift_exit_code_three(self) -> None:
        from tests.helpers import Scratch

        scratch = Scratch()
        try:
            db = scratch.root / "cli.db"
            RunStore(db).close()
            env = {"PYTHONPATH": str(PROJECT_ROOT), **{k: v for k, v in __import__("os").environ.items() if k != "PYTHONPATH"}}
            listing = subprocess.run(
                [sys.executable, "-m", "core", "--db", str(db), "trace", "list", "--json"],
                capture_output=True, text=True, cwd=PROJECT_ROOT, env=env, timeout=60,
            )
            self.assertEqual(listing.returncode, 0, listing.stderr)
            self.assertEqual(json.loads(listing.stdout), [])
            missing = subprocess.run(
                [sys.executable, "-m", "core", "--db", str(db), "trace", "show", "nope"],
                capture_output=True, text=True, cwd=PROJECT_ROOT, env=env, timeout=60,
            )
            self.assertEqual(missing.returncode, 1)
            usage = subprocess.run(
                [sys.executable, "-m", "core", "--db", str(db), "replay", "nope", "--endpoint", "http://127.0.0.1:9",
                 "--target", "t", "--param", "bad"],
                capture_output=True, text=True, cwd=PROJECT_ROOT, env=env, timeout=60,
            )
            self.assertEqual(usage.returncode, 2, usage.stderr)
        finally:
            scratch.close()


if __name__ == "__main__":
    unittest.main()


class TestDriftExitCode(ReplayLive):
    async def test_cli_replay_exits_three_on_drift(self) -> None:
        trace_id = await self.record([{"kind": "click", "target": {"selector": "#go"}}, {"kind": "done"}], RunOptions())
        await self.tab.page.evaluate("() => { document.getElementById('go').textContent = 'Start'; }")
        env = dict(__import__("os").environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT)
        completed = subprocess.run(
            [sys.executable, "-m", "core", "--db", str(self.db_path), "replay", trace_id,
             "--endpoint", self.browser.endpoint, "--target", self.tab.target_id, "--json"],
            capture_output=True, text=True, cwd=PROJECT_ROOT, env=env, timeout=120,
        )
        self.assertEqual(completed.returncode, 3, completed.stderr[-400:])
        self.assertEqual(json.loads(completed.stdout)["drift"], "structure_changed")
