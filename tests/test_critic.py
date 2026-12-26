"""Critic: real element boxes. Overlap is measured, separated boxes give zero, canvas is not measurable."""

from __future__ import annotations

from core.critic import overlap_area, Box, measure
from tests.test_runner import RunnerCase


class TestCritic(RunnerCase):
    async def place(self) -> None:
        await self.tab.page.evaluate(
            """() => {
              document.body.innerHTML = `
                <div id="a" style="position:absolute;left:400px;top:300px;width:100px;height:100px;background:red"></div>
                <div id="b" style="position:absolute;left:450px;top:320px;width:100px;height:100px;background:blue"></div>
                <div id="c" style="position:absolute;left:100px;top:400px;width:50px;height:50px;background:green"></div>
                <div id="d" style="position:absolute;left:-50px;top:0px;width:100px;height:100px;background:gray"></div>
                <div id="clip" style="width:40px;height:40px;overflow:hidden;position:absolute;left:600px;top:50px">
                  <div id="inner" style="width:100px;height:100px;background:black"></div></div>
                <canvas id="cv" width="50" height="50" style="position:absolute;left:200px;top:200px"></canvas>`;
            }"""
        )

    async def test_overlap_is_measured_and_separated_boxes_give_zero(self) -> None:
        await self.place()
        report = await measure(self.tab.page, ["#a", "#b", "#c"])
        pairs = {(p["a"], p["b"]): p["area_px"] for p in report["overlaps"]}
        self.assertEqual(pairs[("#a", "#b")], 50 * 80)  # 50 px wide and 80 px tall shared strip
        self.assertEqual(pairs[("#a", "#c")], 0)
        self.assertEqual(pairs[("#b", "#c")], 0)

    async def test_clipping_by_viewport_and_by_parent_is_measured(self) -> None:
        await self.place()
        report = await measure(self.tab.page, ["#d", "#inner"])
        by = {e["selector"]: e for e in report["elements"]}
        self.assertEqual(by["#d"]["clipped_by_viewport_px"], 50 * 100)
        self.assertEqual(by["#inner"]["clipped_by_parent_px"], 100 * 100 - 40 * 40)

    async def test_alignment_difference_in_pixels(self) -> None:
        await self.place()
        report = await measure(self.tab.page, ["#a", "#c"], align="top")
        self.assertEqual(report["alignment"]["max_difference_px"], 100)

    async def test_canvas_is_not_measurable_and_no_overlap_is_claimed(self) -> None:
        await self.place()
        report = await measure(self.tab.page, ["#cv", "#a"])
        cv = next(e for e in report["elements"] if e["selector"] == "#cv")
        self.assertFalse(cv["measured"])
        self.assertEqual(cv["status"], "not_measurable")
        self.assertEqual(report["overlaps"], [])

    async def test_overlap_arithmetic(self) -> None:
        self.assertEqual(overlap_area(Box(0, 0, 10, 10), Box(20, 20, 30, 30)), 0.0)
        self.assertEqual(overlap_area(Box(0, 0, 10, 10), Box(5, 5, 15, 15)), 25.0)
