"""Regression tests for the review fixes: input-phase errors, Enter combinations, links, frames,
shadow roots, labels, origin checks. Live cases use a temporary headless browser; unit cases do not."""

from __future__ import annotations

import time
import unittest
from unittest import mock

from playwright.async_api import Error as PlaywrightError

import core.runner as runner_module
from core.actions import Probe, judge, origin_of
from core.runner import RunOptions
from tests.helpers import start_site
from tests.test_runner import RunnerCase

def _verdict(action, probe, origin="http://127.0.0.1:1", **kw):
    probes = {"target": probe} if "target" in action else {"focus": probe}
    return judge(action, probes, current_origin=origin, **kw)


class TestJudgeRules(unittest.TestCase):
    def test_enter_with_any_modifier_inside_a_form_is_blocked(self) -> None:
        probe = Probe(found=True, matches=1, tag="input", in_form=True)
        for key in ("Enter", "Control+Enter", "Shift+Enter", "Meta+Enter", "Alt+Shift+Enter"):
            with self.subTest(key=key):
                verdict = _verdict({"kind": "keypress", "key": key, "target": {"selector": "#f"}}, probe)
                self.assertFalse(verdict.allowed)
                self.assertTrue(any("Enter inside a form" in r for r in verdict.reasons), verdict.reasons)

    def test_other_keys_inside_a_form_are_allowed(self) -> None:
        probe = Probe(found=True, matches=1, tag="input", in_form=True)
        verdict = _verdict({"kind": "keypress", "key": "Tab", "target": {"selector": "#f"}}, probe)
        self.assertTrue(verdict.allowed, verdict.reasons)

    def test_link_to_another_origin_is_consequential(self) -> None:
        probe = Probe(found=True, matches=1, tag="a", link_href="https://example.org/x")
        verdict = _verdict({"kind": "click", "target": {"selector": "a"}}, probe)
        self.assertFalse(verdict.allowed)
        allowed = _verdict({"kind": "click", "target": {"selector": "a"}}, probe, allow_consequential=True)
        self.assertTrue(allowed.allowed)

    def test_same_origin_link_is_allowed(self) -> None:
        probe = Probe(found=True, matches=1, tag="a", link_href="http://127.0.0.1:1/detail")
        self.assertTrue(_verdict({"kind": "click", "target": {"selector": "a"}}, probe).allowed)

    def test_javascript_and_download_links_are_consequential(self) -> None:
        js = Probe(found=True, matches=1, tag="a", link_href="javascript:alert(1)")
        self.assertFalse(_verdict({"kind": "click", "target": {"selector": "a"}}, js).allowed)
        download = Probe(found=True, matches=1, tag="a", link_href="http://127.0.0.1:1/f.zip", link_download=True)
        self.assertFalse(_verdict({"kind": "click", "target": {"selector": "a"}}, download).allowed)

    def test_enter_on_a_cross_origin_link_is_consequential(self) -> None:
        probe = Probe(found=True, matches=1, tag="a", link_href="https://example.org/")
        verdict = _verdict({"kind": "keypress", "key": "Enter", "target": {"selector": "a"}}, probe)
        self.assertFalse(verdict.allowed)

    def test_frame_or_object_under_a_point_needs_allow_canvas(self) -> None:
        probe = Probe(found=True, matches=1, tag="iframe", embedded=True)
        action = {"kind": "click", "target": {"point": {"x": 5, "y": 5}}}
        verdict = _verdict(action, probe)
        self.assertFalse(verdict.allowed)
        self.assertTrue(any("iframe, frame, object or embed" in r and "allow_canvas" in r for r in verdict.reasons))
        self.assertTrue(_verdict(action, probe, allow_canvas=True).allowed)


class RunnerFixCase(RunnerCase):
    async def insert(self, html: str) -> None:
        await self.tab.page.evaluate("(h) => document.body.insertAdjacentHTML('beforeend', h)", html)


class TestInputPhase(RunnerFixCase):
    async def test_error_after_the_first_input_event_is_unknown_and_stops_the_run(self) -> None:
        async def broken(cdp, x, y, count):
            await cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
            raise RuntimeError("Target closed")

        box = await self.tab.page.locator("#go").bounding_box()
        assert box is not None
        point = {"point": {"x": box["x"] + 5, "y": box["y"] + 5}}
        with mock.patch("core.runner._cdp_click", side_effect=broken):
            result = await self.run_plan([{"kind": "click", "target": point}, {"kind": "done"}], RunOptions())
        self.assertEqual(result.status, "interrupted_unknown")
        steps = self.store.steps(result.run_id)
        self.assertEqual([s.status for s in steps], ["unknown"])
        self.assertEqual(self.store.get_run(result.run_id).status, "interrupted_unknown")

    async def test_page_read_failure_after_a_completed_input_keeps_the_step_done(self) -> None:
        """A click may start a navigation; losing the page context while reading it back is not unknown input."""
        real = runner_module.fp.snapshot
        calls = {"n": 0}

        async def flaky(page, target):
            calls["n"] += 1
            if calls["n"] == 2:  # first read: before the input; second: right after it
                raise RuntimeError("Execution context was destroyed, most likely because of a navigation")
            return await real(page, target)

        with mock.patch.object(runner_module.fp, "snapshot", side_effect=flaky):
            result = await self.run_plan(
                [{"kind": "click", "target": {"selector": "#go"}}, {"kind": "done"}], RunOptions()
            )
        self.assertEqual(result.status, "succeeded")
        steps = self.store.steps(result.run_id)
        self.assertEqual([x.status for x in steps], ["done", "done"])

    async def test_page_read_before_the_next_step_survives_a_navigation_in_progress(self) -> None:
        real = runner_module.Runner._context
        calls = {"n": 0}

        async def flaky(runner, *args):
            calls["n"] += 1
            if calls["n"] == 2:
                raise PlaywrightError("Page.evaluate: Execution context was destroyed, most likely because of a navigation")
            return await real(runner, *args)

        with mock.patch.object(runner_module.Runner, "_context", flaky):
            result = await self.run_plan(
                [{"kind": "click", "target": {"selector": "#go"}}, {"kind": "done"}], RunOptions()
            )
        self.assertEqual(result.status, "succeeded")

    async def test_error_before_the_first_input_event_is_a_failed_step_and_the_run_goes_on(self) -> None:
        async def refuse_to_start():
            raise RuntimeError("CDP session could not be opened")

        with mock.patch.object(type(self.tab), "get_cdp_session", side_effect=refuse_to_start):
            box = await self.tab.page.locator("#go").bounding_box()
            assert box is not None
            point = {"point": {"x": box["x"] + 5, "y": box["y"] + 5}}
            result = await self.run_plan([{"kind": "click", "target": point}, {"kind": "done"}], RunOptions())
        steps = self.store.steps(result.run_id)
        self.assertEqual(steps[0].status, "failed")
        self.assertIn("CDP session", steps[0].error or "")
        self.assertEqual(result.status, "succeeded", result.error)

    async def test_invisible_element_fails_quickly_and_is_not_unknown(self) -> None:
        await self.tab.page.evaluate("() => { document.getElementById('go').style.display = 'none'; }")
        before = self.counts().get("go", 0)
        started = time.monotonic()
        result = await self.run_plan(
            [{"kind": "click", "target": {"selector": "#go"}}, {"kind": "done"}],
            RunOptions(step_timeout_s=2.0, lease_ttl_s=10.0),
        )
        elapsed = time.monotonic() - started
        steps = self.store.steps(result.run_id)
        self.assertEqual(steps[0].status, "failed", steps[0].error)
        self.assertNotEqual(result.status, "interrupted_unknown")
        self.assertLess(elapsed, 2.0)
        self.assertEqual(self.counts().get("go", 0), before)


class TestOriginAfterStep(RunnerFixCase):
    async def test_page_that_moves_to_another_origin_fails_the_run_truthfully(self) -> None:
        other = start_site()
        try:
            await self.insert(
                f"<button id=\"jump\" onclick=\"location.href='{other.base_url}/counter.html'\">Jump</button>"
            )
            result = await self.run_plan(
                [{"kind": "click", "target": {"selector": "#jump"}}, {"kind": "done"}], RunOptions()
            )
        finally:
            other.stop()
        self.assertEqual(result.status, "failed")
        self.assertIn("moved", result.error or "")
        steps = self.store.steps(result.run_id)
        self.assertEqual(steps[0].status, "done")
        self.assertEqual(len(steps), 1)

    async def test_the_same_move_is_allowed_with_allow_consequential(self) -> None:
        other = start_site()
        try:
            await self.insert(
                f"<button id=\"jump\" onclick=\"location.href='{other.base_url}/counter.html'\">Jump</button>"
            )
            result = await self.run_plan(
                [{"kind": "click", "target": {"selector": "#jump"}}, {"kind": "done"}],
                RunOptions(allow_consequential=True),
            )
        finally:
            other.stop()
        self.assertEqual(result.status, "succeeded", result.error)


class TestEmbeddedAndShadowLive(RunnerFixCase):
    async def test_point_on_an_iframe_is_refused_without_allow_canvas(self) -> None:
        await self.insert('<iframe id="fr" src="about:blank" style="position:absolute;left:400px;top:300px;width:120px;height:60px"></iframe>')
        before = self.counts().get("go", 0)
        result = await self.run_plan(
            [{"kind": "click", "target": {"point": {"x": 450, "y": 320}}}, {"kind": "done"}], RunOptions()
        )
        self.assertEqual(self.store.steps(result.run_id)[0].status, "failed")
        self.assertIn("allow_canvas", self.store.steps(result.run_id)[0].error or "")
        self.assertEqual(self.counts().get("go", 0), before)

    async def test_point_inside_an_open_shadow_submit_button_is_blocked(self) -> None:
        await self.tab.page.evaluate(
            """() => {
              const host = document.createElement('div');
              host.id = 'host';
              host.style.cssText = 'position:absolute;left:400px;top:200px';
              document.body.appendChild(host);
              const root = host.attachShadow({mode: 'open'});
              root.innerHTML = '<form><button type="submit" style="width:120px;height:40px">Plain text</button></form>';
            }"""
        )
        box = await self.tab.page.evaluate("() => { const b = document.getElementById('host').shadowRoot.querySelector('button').getBoundingClientRect(); return {x: b.left + 5, y: b.top + 5}; }")
        result = await self.run_plan([{"kind": "click", "target": {"point": box}}, {"kind": "done"}], RunOptions())
        self.assertEqual(self.store.steps(result.run_id)[0].status, "failed")
        self.assertIn("submits a form", self.store.steps(result.run_id)[0].error or "")

    async def test_closest_control_crosses_a_shadow_boundary(self) -> None:
        await self.tab.page.evaluate(
            """() => {
              const host = document.createElement('div');
              host.id = 'host2';
              host.style.cssText = 'position:absolute;left:400px;top:260px';
              document.body.appendChild(host);
              const root = host.attachShadow({mode: 'open'});
              root.innerHTML = '<button style="width:120px;height:40px"><span id="inner">Delete account</span></button>';
            }"""
        )
        box = await self.tab.page.evaluate("() => { const b = document.getElementById('host2').shadowRoot.getElementById('inner').getBoundingClientRect(); return {x: b.left + 2, y: b.top + 2}; }")
        result = await self.run_plan([{"kind": "click", "target": {"point": box}}, {"kind": "done"}], RunOptions())
        self.assertEqual(self.store.steps(result.run_id)[0].status, "failed")
        self.assertIn("consequential word", self.store.steps(result.run_id)[0].error or "")

    async def test_click_on_a_label_judges_its_file_input(self) -> None:
        await self.insert(
            '<label id="pick" for="up" style="position:absolute;left:400px;top:360px;width:120px;height:30px;display:block">Pick</label>'
            '<input id="up" type="file" style="position:absolute;left:600px;top:360px">'
        )
        box = await self.tab.page.locator("#pick").bounding_box()
        assert box is not None
        result = await self.run_plan(
            [{"kind": "click", "target": {"point": {"x": box["x"] + 5, "y": box["y"] + 5}}}, {"kind": "done"}], RunOptions()
        )
        self.assertEqual(self.store.steps(result.run_id)[0].status, "failed")
        self.assertIn("file input", self.store.steps(result.run_id)[0].error or "")


class TestOriginHelper(unittest.TestCase):
    def test_origin_of_treats_loopback_spellings_by_their_text_only(self) -> None:
        self.assertEqual(origin_of("http://127.0.0.1:8080/a?b"), "http://127.0.0.1:8080")
        self.assertEqual(origin_of("about:blank"), "")


if __name__ == "__main__":
    unittest.main()
