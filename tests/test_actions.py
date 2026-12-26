"""Action tests: hostile input table, redaction, and consequence rules against real pages."""

from __future__ import annotations

import unittest
from typing import Any

from core.actions import (
    ActionError,
    judge,
    origin_of,
    probe_focus,
    probe_target,
    redact_for_storage,
    relevant_probes,
    scrub,
    validate_action,
)
from tests.helpers import attach_tab, page_url, require_browser, start_site

VIEW = (800, 600)


class TestHostileInput(unittest.TestCase):
    """Every refusal below must raise ActionError, never pass through or crash differently."""

    def assert_refused(self, raw: Any, viewport: tuple[int, int] | None = VIEW) -> None:
        with self.assertRaises(ActionError, msg=repr(raw)[:120]):
            validate_action(raw, viewport=viewport)

    def test_refused_shapes_and_kinds(self) -> None:
        cases: list[Any] = [
            None,
            "click",
            ["click"],
            {},
            {"kind": None},
            {"kind": 5},
            {"kind": "eval"},
            {"kind": "CLICK", "target": {"selector": "#a"}},
            {"kind": "click"},
            {"kind": "click", "target": {"selector": "#a"}, "extra": 1},
            {"kind": "click", "target": {"selector": "#a"}, "script": "alert(1)"},
            {"kind": "click", "target": "#a"},
            {"kind": "click", "target": {}},
            {"kind": "click", "target": {"selector": "#a", "point": {"x": 1, "y": 1}}},
            {"kind": "done", "extra": True},
        ]
        for raw in cases:
            with self.subTest(raw=repr(raw)[:60]):
                self.assert_refused(raw)

    def test_refused_selectors(self) -> None:
        cases = [
            {"kind": "click", "target": {"selector": ""}},
            {"kind": "click", "target": {"selector": "a" * 501}},
            {"kind": "click", "target": {"selector": "#a\nb"}},
            {"kind": "click", "target": {"selector": "#a\x00"}},
            {"kind": "click", "target": {"selector": 12}},
        ]
        for raw in cases:
            with self.subTest(raw=repr(raw)[:60]):
                self.assert_refused(raw)

    def test_refused_points(self) -> None:
        cases = [
            {"x": -1, "y": 10},
            {"x": 10, "y": -0.5},
            {"x": 800, "y": 10},
            {"x": 10, "y": 600},
            {"x": float("nan"), "y": 1},
            {"x": 1, "y": float("inf")},
            {"x": float("-inf"), "y": 1},
            {"x": True, "y": 1},
            {"x": "1", "y": "1"},
            {"x": 1},
            {"x": 1, "y": 1, "z": 1},
            [1, 2],
        ]
        for point in cases:
            with self.subTest(point=repr(point)):
                self.assert_refused({"kind": "click", "target": {"point": point}})

    def test_refused_numbers_for_wait_and_scroll(self) -> None:
        self.assert_refused({"kind": "wait", "seconds": -1})
        self.assert_refused({"kind": "wait", "seconds": 10.5})
        self.assert_refused({"kind": "wait", "seconds": float("nan")})
        self.assert_refused({"kind": "wait", "seconds": True})
        self.assert_refused({"kind": "wait", "seconds": "1"})
        self.assert_refused({"kind": "scroll", "delta_x": 0, "delta_y": 1e9})
        self.assert_refused({"kind": "scroll", "delta_x": float("inf"), "delta_y": 0})

    def test_refused_text_and_keys(self) -> None:
        self.assert_refused({"kind": "type", "target": {"selector": "#a"}, "text": ""})
        self.assert_refused({"kind": "type", "target": {"selector": "#a"}, "text": "x" * 4001})
        self.assert_refused({"kind": "type", "target": {"selector": "#a"}, "text": "a\nb"})
        self.assert_refused({"kind": "type", "target": {"selector": "#a"}, "text": "a\x00b"})
        self.assert_refused({"kind": "type", "target": {"selector": "#a"}, "text": 5})
        self.assert_refused({"kind": "keypress", "key": "Enter;rm"})
        self.assert_refused({"kind": "keypress", "key": "Enter Enter"})
        self.assert_refused({"kind": "keypress", "key": ""})
        self.assert_refused({"kind": "keypress", "key": "a" * 41})

    def test_refused_urls(self) -> None:
        for url in (
            "javascript:alert(1)",
            "file:///etc/passwd",
            "data:text/html,hi",
            "ftp://example.com/",
            "https://",
            "https://user:pass@example.com/",
            "https://exa mple.com/",
            "https://example.com/" + "a" * 2000,
            "",
            "http://",
        ):
            with self.subTest(url=url[:50]):
                self.assert_refused({"kind": "navigate", "url": url})

    def test_refused_done_summary_and_drag(self) -> None:
        self.assert_refused({"kind": "done", "summary": "x" * 4001})
        self.assert_refused({"kind": "done", "summary": "a\x07"})
        self.assert_refused({"kind": "drag", "from": {"point": {"x": 1, "y": 1}}})
        self.assert_refused({"kind": "drag", "from": {"point": {"x": 1, "y": 1}}, "to": {"point": {"x": 900, "y": 1}}})

    def test_valid_actions_are_canonical(self) -> None:
        cases = [
            ({"kind": "click", "target": {"selector": "#go"}}, {"kind": "click", "target": {"selector": "#go"}}),
            ({"kind": "click", "target": {"point": {"x": 10, "y": 20}}}, None),
            ({"kind": "type", "target": {"selector": "#name"}, "text": "hello"}, None),
            ({"kind": "keypress", "key": "Control+a"}, None),
            ({"kind": "keypress", "key": "Enter", "target": {"selector": "#name"}}, None),
            ({"kind": "scroll", "delta_x": 0, "delta_y": 300}, None),
            ({"kind": "drag", "from": {"point": {"x": 1, "y": 1}}, "to": {"point": {"x": 2, "y": 2}}}, None),
            ({"kind": "wait", "seconds": 0}, None),
            ({"kind": "navigate", "url": "https://example.com/a?b=1"}, None),
            ({"kind": "done"}, None),
            ({"kind": "done", "summary": ""}, None),
        ]
        for raw, expected in cases:
            with self.subTest(kind=raw["kind"]):
                out = validate_action(raw, viewport=VIEW)
                self.assertEqual(out["kind"], raw["kind"])
                if expected is not None:
                    self.assertEqual(out, expected)

    def test_point_on_viewport_edge_is_refused_only_at_or_past_size(self) -> None:
        validate_action({"kind": "click", "target": {"point": {"x": 799.9, "y": 599.9}}}, viewport=VIEW)
        self.assert_refused({"kind": "click", "target": {"point": {"x": 800, "y": 599}}})

    def test_origin_of(self) -> None:
        self.assertEqual(origin_of("https://Example.com:443/a"), "https://example.com:443")
        self.assertEqual(origin_of("about:blank"), "")
        self.assertEqual(origin_of("javascript:1"), "")


class TestRedaction(unittest.TestCase):
    def test_typed_text_is_replaced_by_length(self) -> None:
        action = validate_action({"kind": "type", "target": {"selector": "#a"}, "text": "hunter2"})
        stored = redact_for_storage(action)
        self.assertNotIn("text", stored)
        self.assertEqual(stored["text_length"], 7)
        self.assertNotIn("hunter2", repr(stored))

    def test_error_messages_lose_typed_text(self) -> None:
        action = {"kind": "type", "text": "hunter2"}
        message = scrub("failed while typing hunter2 into the field", action)
        self.assertNotIn("hunter2", message)
        self.assertIn("7 chars", message)


class TestConsequenceRules(unittest.IsolatedAsyncioTestCase):
    """Rules evaluated against real pages in a temporary headless browser."""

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
        self.engine, self.tab = await attach_tab(self.browser.endpoint, page_url(self.site))
        self.page = self.tab.page
        self.origin = origin_of(self.site.base_url)

    async def asyncTearDown(self) -> None:
        await self.engine.disconnect()

    async def verdict(self, raw: dict[str, Any], *, allow_consequential: bool = False, allow_canvas: bool = False):
        action = validate_action(raw, viewport=await self._viewport())
        probes = {}
        for key in relevant_probes(action):
            if key == "focus":
                probes[key] = await probe_focus(self.page)
            else:
                probes[key] = await probe_target(self.page, action[key] if key in ("from", "to") else action["target"])
        return judge(
            action,
            probes,
            current_origin=self.origin,
            allow_consequential=allow_consequential,
            allow_canvas=allow_canvas,
        )

    async def _viewport(self) -> tuple[int, int]:
        size = await self.page.evaluate("() => [window.innerWidth, window.innerHeight]")
        return int(size[0]), int(size[1])

    async def center_of(self, selector: str) -> dict[str, dict[str, float]]:
        box = await self.page.locator(selector).bounding_box()
        assert box is not None, selector
        return {"point": {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}}

    async def test_plain_button_is_allowed(self) -> None:
        verdict = await self.verdict({"kind": "click", "target": {"selector": "#go"}})
        self.assertTrue(verdict.allowed, verdict.reasons)

    async def test_submit_button_is_blocked_by_default_and_allowed_with_flag(self) -> None:
        blocked = await self.verdict({"kind": "click", "target": {"selector": "#place"}})
        self.assertFalse(blocked.allowed)
        self.assertTrue(any("submits a form" in r for r in blocked.reasons), blocked.reasons)
        allowed = await self.verdict(
            {"kind": "click", "target": {"selector": "#place"}}, allow_consequential=True
        )
        self.assertTrue(allowed.allowed, allowed.reasons)

    async def test_point_on_nested_span_in_submit_button_is_blocked(self) -> None:
        # The label is a span inside the submit button; the closest control is the button.
        target = await self.center_of("#placespan")
        verdict = await self.verdict({"kind": "click", "target": target})
        self.assertFalse(verdict.allowed)
        self.assertTrue(any("submits a form" in r for r in verdict.reasons), verdict.reasons)

    async def test_point_on_nested_span_in_plain_button_is_allowed(self) -> None:
        target = await self.center_of("#deepspan")
        verdict = await self.verdict({"kind": "click", "target": target})
        self.assertTrue(verdict.allowed, verdict.reasons)

    async def test_control_name_keyword_is_blocked(self) -> None:
        verdict = await self.verdict({"kind": "click", "target": {"selector": "#removebtn"}})
        self.assertFalse(verdict.allowed)
        self.assertTrue(any("consequential word" in r for r in verdict.reasons), verdict.reasons)

    async def test_file_input_is_blocked(self) -> None:
        verdict = await self.verdict({"kind": "click", "target": {"selector": "#upload"}})
        self.assertFalse(verdict.allowed)
        self.assertIn("file input", verdict.reasons)

    async def test_password_field_typing_is_blocked(self) -> None:
        verdict = await self.verdict({"kind": "type", "target": {"selector": "#pw"}, "text": "x"})
        self.assertFalse(verdict.allowed)
        self.assertIn("password field", verdict.reasons)

    async def test_canvas_point_needs_allow_canvas(self) -> None:
        target = await self.center_of("#canvas")
        blocked = await self.verdict({"kind": "click", "target": target})
        self.assertFalse(blocked.allowed)
        self.assertTrue(any("canvas" in r for r in blocked.reasons), blocked.reasons)
        allowed = await self.verdict({"kind": "click", "target": target}, allow_canvas=True)
        self.assertTrue(allowed.allowed, allowed.reasons)

    async def test_enter_inside_form_field_is_blocked(self) -> None:
        await self.page.locator("#qty").focus()
        blocked = await self.verdict({"kind": "keypress", "key": "Enter"})
        self.assertFalse(blocked.allowed)
        self.assertIn("Enter inside a form field", blocked.reasons)
        other = await self.verdict({"kind": "keypress", "key": "a"})
        self.assertTrue(other.allowed, other.reasons)

    async def test_navigation_to_another_origin_is_blocked(self) -> None:
        blocked = await self.verdict({"kind": "navigate", "url": "https://example.com/"})
        self.assertFalse(blocked.allowed)
        self.assertIn("navigates to another origin", blocked.reasons)
        same = await self.verdict({"kind": "navigate", "url": self.site.base_url + "/long.html"})
        self.assertTrue(same.allowed, same.reasons)

    async def test_plain_link_is_allowed(self) -> None:
        verdict = await self.verdict({"kind": "click", "target": {"selector": "#local"}})
        self.assertTrue(verdict.allowed, verdict.reasons)

    async def test_link_to_another_origin_is_blocked_by_default(self) -> None:
        verdict = await self.verdict({"kind": "click", "target": {"selector": "#away"}})
        self.assertFalse(verdict.allowed)
        self.assertTrue(any("another origin" in r for r in verdict.reasons), verdict.reasons)

    async def test_ambiguous_and_missing_targets_are_refused(self) -> None:
        ambiguous = await self.verdict({"kind": "click", "target": {"selector": "button"}})
        self.assertFalse(ambiguous.allowed)
        self.assertTrue(any("matches" in r for r in ambiguous.reasons), ambiguous.reasons)
        missing = await self.verdict({"kind": "click", "target": {"selector": "#does-not-exist"}})
        self.assertFalse(missing.allowed)

    async def test_probing_never_changes_the_page(self) -> None:
        before = await self.page.evaluate("() => document.body.innerHTML.length")
        await self.verdict({"kind": "click", "target": {"selector": "#place"}})
        after = await self.page.evaluate("() => document.body.innerHTML.length")
        self.assertEqual(before, after)
        self.assertEqual(self.site.counts().get("submitted"), None)


if __name__ == "__main__":
    unittest.main()
