"""Structural fingerprint of the page and of one step's target. Read-only.

The fingerprint is the SHA-256 of canonical JSON built from:

- the page's origin and path (no query string), its landmarks (tag and role) and its control
  structure (tag, input type and role of every link, button, field, frame, canvas and so on,
  in document order);
- the target: the selector as written (or the word "point"), how many elements it matches, the
  element's role, its accessible name, and the tags of its ancestors.

Not included, so they cannot change it: typed values, query strings, page text, pixels, and
digits or clock-like times inside names (a counter such as "Cart (3)" or a time "12:31" in a label
normalises to the same name). Included, so they change it: a different role, a different name,
a different number of matches, or a different control structure.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping

FINGERPRINT_VERSION = 1

PAGE_JS = """() => {
  const LANDMARKS = 'main,nav,header,footer,form,dialog,aside,[role=main],[role=navigation],' +
    '[role=dialog],[role=form],[role=banner],[role=contentinfo]';
  const CONTROLS = 'a[href],button,input:not([type=hidden]),select,textarea,[role=button],[role=link],' +
    '[role=checkbox],[role=tab],iframe,frame,canvas,embed,object';
  const role = (n) => (n.getAttribute('role') || '').toLowerCase();
  const landmarks = [...document.querySelectorAll(LANDMARKS)].slice(0, 200)
    .map((n) => [n.tagName.toLowerCase(), role(n)]);
  const controls = [...document.querySelectorAll(CONTROLS)].slice(0, 500)
    .map((n) => [n.tagName.toLowerCase(), (n.getAttribute('type') || '').toLowerCase(), role(n)]);
  return { origin_path: location.origin + location.pathname, landmarks, controls };
}"""

DEEP_POINT_JS = """(p) => {
  let el = document.elementFromPoint(p.x, p.y);
  while (el && el.shadowRoot) {
    const inner = el.shadowRoot.elementFromPoint(p.x, p.y);
    if (!inner || inner === el) break;
    el = inner;
  }
  return el;
}"""

TARGET_JS = """(el) => {
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase()
    .replace(/\\b\\d{4}-\\d{2}-\\d{2}\\b/g, '<date>')
    .replace(/\\b\\d{1,2}:\\d{2}(:\\d{2})?\\b/g, '<time>')
    .replace(/\\d+/g, '#');
  const IMPLICIT = { A: 'link', BUTTON: 'button', SELECT: 'combobox', TEXTAREA: 'textbox' };
  const tag = el.tagName.toLowerCase();
  const type = (el.getAttribute('type') || '').toLowerCase();
  const explicit = (el.getAttribute('role') || '').toLowerCase();
  let role = explicit || IMPLICIT[el.tagName] || (el.tagName === 'INPUT' ? 'input:' + (type || 'text') : tag);
  let name = el.getAttribute('aria-label') || '';
  if (!name && el.labels && el.labels.length) name = el.labels[0].innerText || '';
  if (!name && (el.tagName === 'BUTTON' || el.tagName === 'A' || explicit === 'button' || explicit === 'link')) {
    name = el.innerText || el.textContent || '';
  }
  if (!name && el.tagName === 'INPUT' && ['submit', 'button', 'reset'].includes(type)) name = el.value || '';
  if (!name) name = el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('name') || '';
  const path = [];
  for (let n = el; n && n.tagName !== 'HTML' && path.length < 12;
       n = n.parentElement || (n.parentNode && n.parentNode.host)) {
    path.push(n.tagName.toLowerCase());
  }
  return { role, name: norm(name).slice(0, 300), path };
}"""


@dataclass(frozen=True)
class Snapshot:
    """What a page and a target look like now. ``digest`` is the fingerprint; the rest is for checks."""

    digest: str
    location: str
    matches: int
    visible: bool
    enabled: bool


def canonical_digest(document: Mapping[str, Any]) -> str:
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _document(page_doc: Mapping[str, Any], target_key: Any, target_doc: Mapping[str, Any] | None) -> dict[str, Any]:
    return {
        "v": FINGERPRINT_VERSION,
        "page": {
            "origin_path": page_doc["origin_path"],
            "landmarks": page_doc["landmarks"],
            "controls": page_doc["controls"],
        },
        "target": None if target_doc is None else {"key": target_key, **target_doc},
    }


async def snapshot(page: Any, target: Mapping[str, Any] | None) -> Snapshot:
    """Read the page and the target (read-only) and return the fingerprint and check facts."""
    page_doc = await page.evaluate(PAGE_JS)
    location = str(page_doc["origin_path"])
    if target is None:
        return Snapshot(canonical_digest(_document(page_doc, None, None)), location, 0, True, True)
    if "point" in target:
        point = target["point"]
        handle = await page.evaluate_handle(DEEP_POINT_JS, {"x": point["x"], "y": point["y"]})
        element = handle.as_element()
        key: Any = "point"
        matches = 1 if element is not None else 0
    else:
        key = str(target["selector"])
        locator = page.locator(key)
        matches = await locator.count()
        element = await locator.element_handle() if matches == 1 else None
    if element is None:
        digest = canonical_digest(_document(page_doc, key, {"matches": matches, "role": None, "name": None, "path": []}))
        return Snapshot(digest, location, matches, False, False)
    target_doc = await element.evaluate(TARGET_JS)
    digest = canonical_digest(_document(page_doc, key, {"matches": matches, **target_doc}))
    visible = bool(await element.is_visible())
    enabled = bool(await element.is_enabled())
    return Snapshot(digest, location, matches, visible, enabled)


def check_against(snap: Snapshot, expected_digest: str, expected_location: str) -> str | None:
    """Replay check. None when the target is the same as in the trace; otherwise the drift reason."""
    if snap.matches == 0:
        return "selector_missing"
    if snap.matches > 1:
        return "ambiguous_match"
    if not (snap.visible and snap.enabled):
        return "not_actionable"
    if snap.location != expected_location:
        return "url_changed"
    if snap.digest != expected_digest:
        return "structure_changed"
    return None
