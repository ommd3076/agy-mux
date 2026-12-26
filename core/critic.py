"""Geometry critic: measures real element boxes in the page. Read-only.

For each selector (which must match exactly one element) it reports the box, how much of the box
lies outside the viewport, and how much lies outside its nearest ancestor that clips
(overflow other than visible). For every pair of measured elements it reports the overlap area
in square pixels, and with ``align`` it reports the largest difference in top or left edges.

Canvas, iframe, frame, object and embed content cannot be measured from outside; such elements
are reported as ``not_measurable`` and the pairs that include them get no overlap number. No
verdict is printed that was not measured.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

MEASURE_JS = """(el) => {
  const EMBED = ['IFRAME', 'FRAME', 'FRAMESET', 'OBJECT', 'EMBED'];
  if (el.tagName === 'CANVAS' || el.closest('canvas') || EMBED.includes(el.tagName) || el.closest('iframe,frame,object,embed')) {
    return { measured: false, reason: 'canvas or embedded content cannot be measured from outside' };
  }
  const r = el.getBoundingClientRect();
  const area = (a) => Math.max(0, a.right - a.left) * Math.max(0, a.bottom - a.top);
  const inter = (a, b) => Math.max(0, Math.min(a.right, b.right) - Math.max(a.left, b.left)) *
    Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top));
  const total = area(r);
  const vp = { left: 0, top: 0, right: window.innerWidth, bottom: window.innerHeight };
  let clipParent = 0;
  for (let p = el.parentElement; p; p = p.parentElement) {
    const cs = getComputedStyle(p);
    if (['hidden', 'clip', 'auto', 'scroll'].includes(cs.overflowX) || ['hidden', 'clip', 'auto', 'scroll'].includes(cs.overflowY)) {
      clipParent = total - inter(r, p.getBoundingClientRect());
      break;
    }
  }
  return {
    measured: true,
    x: r.left, y: r.top, width: r.width, height: r.height,
    clipped_by_viewport_px: total - inter(r, vp),
    clipped_by_parent_px: Math.max(0, clipParent),
  };
}"""


class CriticError(ValueError):
    """A usage problem: a selector that does not name exactly one element, or an unknown alignment."""


@dataclass(frozen=True)
class Box:
    left: float
    top: float
    right: float
    bottom: float


def overlap_area(a: Box, b: Box) -> float:
    """Overlap of two rectangles in square pixels. Separated rectangles give exactly 0."""
    width = min(a.right, b.right) - max(a.left, b.left)
    height = min(a.bottom, b.bottom) - max(a.top, b.top)
    if width <= 0 or height <= 0:
        return 0.0
    return width * height


def _box_of(item: Mapping) -> Box:
    return Box(float(item["x"]), float(item["y"]), float(item["x"]) + float(item["width"]), float(item["y"]) + float(item["height"]))



async def measure(page: Any, selectors: list[str], *, align: str | None = None) -> dict[str, Any]:
    """Measure the elements on a page. Never changes the page."""
    if not selectors:
        raise CriticError("give at least one selector")
    if align not in (None, "top", "left"):
        raise CriticError("align must be top or left")
    items: list[dict[str, Any]] = []
    for selector in selectors:
        locator = page.locator(selector)
        count = await locator.count()
        if count != 1:
            items.append({"selector": selector, "matches": count, "measured": False,
                          "reason": "selector must match exactly one element"})
            continue
        handle = await locator.element_handle()
        data = await handle.evaluate(MEASURE_JS)  # type: ignore[union-attr]
        if not data.get("measured"):
            items.append({"selector": selector, "matches": 1, "measured": False, "status": "not_measurable",
                          "reason": data.get("reason", "not measurable")})
            continue
        items.append({
            "selector": selector,
            "matches": 1,
            "measured": True,
            "x": round(float(data["x"]), 2),
            "y": round(float(data["y"]), 2),
            "width": round(float(data["width"]), 2),
            "height": round(float(data["height"]), 2),
            "clipped_by_viewport_px": round(float(data["clipped_by_viewport_px"]), 2),
            "clipped_by_parent_px": round(float(data["clipped_by_parent_px"]), 2),
        })
    measured = [i for i in items if i.get("measured")]
    overlaps: list[dict[str, Any]] = []
    for i in range(len(measured)):
        for j in range(i + 1, len(measured)):
            a, b = measured[i], measured[j]
            overlaps.append({
                "a": a["selector"],
                "b": b["selector"],
                "area_px": round(overlap_area(_box_of(a), _box_of(b)), 2),
            })
    result: dict[str, Any] = {"elements": items, "overlaps": overlaps, "alignment": None}
    if align is not None and len(measured) >= 2:
        key = "y" if align == "top" else "x"
        values = [float(i[key]) for i in measured]
        result["alignment"] = {
            "edge": align,
            "max_difference_px": round(max(values) - min(values), 2),
            "measured_elements": len(measured),
        }
    return result
