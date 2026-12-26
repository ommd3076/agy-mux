"""Action schema, validation, bounds, consequence rules and redaction.

``validate_action`` turns untrusted planner output into a canonical dict or raises
``ActionError``. ``probe_target`` and ``probe_focus`` read the real page (never change it).
``judge`` applies the consequence rules to those probes. ``redact_for_storage`` removes
typed text before anything reaches SQLite, logs or stdout.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:  # pragma: no cover
    from playwright.async_api import Page

KINDS = ("click", "double_click", "type", "keypress", "scroll", "drag", "move", "wait", "navigate", "done")
MAX_TEXT = 4000
MAX_SELECTOR = 500
MAX_KEY_LENGTH = 40
MAX_URL = 2000
MAX_WAIT_S = 10.0
MAX_DELTA = 10000.0
MAX_SUMMARY = 4000
MAX_NAME_CHARS = 300

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_KEY_RE = re.compile(r"^[A-Za-z0-9]{1,16}(\+[A-Za-z0-9]{1,16}){0,3}$")
_KEYWORDS_RE = re.compile(
    r"\b(delete|remove|destroy|erase|purge|buy|purchase|checkout|pay|payment|send|publish|post|"
    r"confirm|submit|order|transfer|withdraw|approve|unsubscribe|deactivate)\b",
    re.IGNORECASE,
)

# Exact field sets per kind. Anything else is refused.
_FIELDS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "click": (frozenset({"kind", "target"}), frozenset()),
    "double_click": (frozenset({"kind", "target"}), frozenset()),
    "type": (frozenset({"kind", "target", "text"}), frozenset()),
    "keypress": (frozenset({"kind", "key"}), frozenset({"target"})),
    "scroll": (frozenset({"kind", "delta_x", "delta_y"}), frozenset({"target"})),
    "drag": (frozenset({"kind", "from", "to"}), frozenset()),
    "move": (frozenset({"kind", "target"}), frozenset()),
    "wait": (frozenset({"kind", "seconds"}), frozenset()),
    "navigate": (frozenset({"kind", "url"}), frozenset()),
    "done": (frozenset({"kind"}), frozenset({"summary"})),
}
_TARGET_KINDS = frozenset({"click", "double_click", "type", "move"})


class ActionError(ValueError):
    """A planner action was refused by validation."""


@dataclass(frozen=True)
class Verdict:
    """Outcome of the consequence rules for one action."""

    allowed: bool
    reasons: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class Probe:
    """What the page says about one element. Read-only."""

    found: bool
    matches: int = 0
    tag: str = ""
    input_type: str = ""
    name: str = ""
    control_tag: str = ""
    control_type: str = ""
    control_name: str = ""
    submit: bool = False
    in_form: bool = False
    file_input: bool = False
    password: bool = False
    canvas: bool = False
    embedded: bool = False
    link_href: str = ""
    link_download: bool = False
    via_label: bool = False


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _require_keys(raw: Mapping[str, Any], kind: str) -> None:
    required, optional = _FIELDS[kind]
    keys = set(raw.keys())
    missing = required - keys
    if missing:
        raise ActionError(f"{kind} is missing {sorted(missing)}")
    extra = keys - required - optional
    if extra:
        raise ActionError(f"{kind} has unknown fields {sorted(extra)}")


def _clean_text(value: object, *, field_name: str, max_len: int, min_len: int = 1) -> str:
    if not isinstance(value, str):
        raise ActionError(f"{field_name} must be a string")
    if not (min_len <= len(value) <= max_len):
        raise ActionError(f"{field_name} must be {min_len} to {max_len} characters")
    if _CONTROL_CHARS.search(value):
        raise ActionError(f"{field_name} contains control characters")
    return value


def _validate_point(raw: object, viewport: tuple[int, int] | None) -> dict[str, float]:
    if not isinstance(raw, Mapping) or set(raw.keys()) != {"x", "y"}:
        raise ActionError("point must be an object with exactly x and y")
    x, y = raw["x"], raw["y"]
    if not (_is_number(x) and _is_number(y)):
        raise ActionError("point coordinates must be finite numbers")
    x, y = float(x), float(y)
    if x < 0 or y < 0:
        raise ActionError("point must be inside the viewport")
    if viewport is not None:
        width, height = viewport
        if x >= width or y >= height:
            raise ActionError(f"point ({x}, {y}) is outside the {width}x{height} viewport")
    return {"x": x, "y": y}


def _validate_target(raw: object, viewport: tuple[int, int] | None) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ActionError("target must be an object")
    keys = set(raw.keys())
    if keys == {"selector"}:
        selector = _clean_text(raw["selector"], field_name="selector", max_len=MAX_SELECTOR)
        return {"selector": selector}
    if keys == {"point"}:
        return {"point": _validate_point(raw["point"], viewport)}
    raise ActionError("target must hold exactly one of selector or point")


def validate_action(raw: object, *, viewport: tuple[int, int] | None = None) -> dict[str, Any]:
    """Return the canonical action dict or raise ActionError.

    ``viewport`` (width, height) bounds points. Unknown fields, wrong types, booleans as
    numbers, NaN, infinity and out-of-range values are refused.
    """
    if not isinstance(raw, Mapping):
        raise ActionError("action must be an object")
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in KINDS:
        raise ActionError(f"unknown action kind {str(kind)[:40]!r}")
    _require_keys(raw, kind)

    if kind in _TARGET_KINDS:
        out: dict[str, Any] = {"kind": kind, "target": _validate_target(raw["target"], viewport)}
        if kind == "type":
            out["text"] = _clean_text(raw["text"], field_name="text", max_len=MAX_TEXT)
        return out
    if kind == "keypress":
        key = _clean_text(raw["key"], field_name="key", max_len=MAX_KEY_LENGTH)
        if not _KEY_RE.match(key):
            raise ActionError("key must be a key name such as Enter, Tab or Control+a")
        out = {"kind": kind, "key": key}
        if "target" in raw:
            out["target"] = _validate_target(raw["target"], viewport)
        return out
    if kind == "scroll":
        for name in ("delta_x", "delta_y"):
            value = raw[name]
            if not _is_number(value) or abs(value) > MAX_DELTA:
                raise ActionError(f"{name} must be a finite number within ±{MAX_DELTA:g}")
        out = {"kind": kind, "delta_x": float(raw["delta_x"]), "delta_y": float(raw["delta_y"])}
        if "target" in raw:
            out["target"] = _validate_target(raw["target"], viewport)
        return out
    if kind == "drag":
        return {
            "kind": kind,
            "from": _validate_target(raw["from"], viewport),
            "to": _validate_target(raw["to"], viewport),
        }
    if kind == "wait":
        seconds = raw["seconds"]
        if not _is_number(seconds) or not (0 <= seconds <= MAX_WAIT_S):
            raise ActionError(f"seconds must be a finite number from 0 to {MAX_WAIT_S:g}")
        return {"kind": kind, "seconds": float(seconds)}
    if kind == "navigate":
        return {"kind": kind, "url": _validate_url(raw["url"])}
    # done
    out = {"kind": kind}
    if "summary" in raw:
        out["summary"] = _clean_text(raw["summary"], field_name="summary", max_len=MAX_SUMMARY, min_len=0)
    return out


def _validate_url(raw: object) -> str:
    url = _clean_text(raw, field_name="url", max_len=MAX_URL)
    if any(ch.isspace() for ch in url):
        raise ActionError("url must not contain whitespace")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ActionError("url must use http or https")
    if not parts.hostname:
        raise ActionError("url must have a host")
    if parts.username is not None or parts.password is not None:
        raise ActionError("url must not carry credentials")
    return url


def origin_of(url: str) -> str:
    """Scheme, host and port of an http(s) URL, or '' for anything else."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{parts.hostname.lower()}{port}"


def redact_for_storage(action: Mapping[str, Any]) -> dict[str, Any]:
    """Copy of a canonical action with typed text replaced by its length."""
    out = dict(action)
    if "text" in out:
        text = out.pop("text")
        out["text_length"] = len(text)
    return out


def scrub(message: str, action: Mapping[str, Any]) -> str:
    """Remove typed text from an error message, so it can be stored or printed."""
    text = action.get("text")
    if isinstance(text, str) and text:
        message = message.replace(text, f"<{len(text)} chars>")
    return message[:2000]


def requires_target(kind: str) -> bool:
    return kind in _TARGET_KINDS or kind == "drag"


_PROBE_JS = """(el) => {
  const TAGS = 'button,input,select,textarea,a[href],summary,label,[role=button],[role=link],' +
    '[role=menuitem],[role=checkbox],[role=radio],[role=switch],[role=tab],[role=option]';
  const up = (n) => n.parentElement || (n.parentNode && n.parentNode.host) || null;
  const closestDeep = (n, sel) => {
    for (let c = n; c; c = up(c)) { if (c.nodeType === 1 && c.matches(sel)) return c; }
    return null;
  };
  const nameOf = (n) => {
    if (!n) return '';
    const aria = n.getAttribute('aria-label');
    if (aria && aria.trim()) return aria.trim();
    const type = (n.getAttribute('type') || '').toLowerCase();
    if (n.tagName === 'INPUT' && ['submit', 'button', 'reset', 'image'].includes(type) && n.value) return n.value;
    const text = (n.innerText || n.textContent || '').replace(/\\s+/g, ' ').trim();
    if (text) return text;
    return (n.getAttribute('title') || n.getAttribute('value') || n.getAttribute('alt') || '').trim();
  };
  const submitLike = (n) => !!n && (
    (n.tagName === 'INPUT' && ['submit', 'image'].includes((n.getAttribute('type') || '').toLowerCase())) ||
    (n.tagName === 'BUTTON' && !['button', 'reset'].includes((n.getAttribute('type') || 'submit').toLowerCase())));
  const isPassword = (n) => !!n && n.tagName === 'INPUT' && (n.getAttribute('type') || '').toLowerCase() === 'password';
  const isFile = (n) => !!n && n.tagName === 'INPUT' && (n.getAttribute('type') || '').toLowerCase() === 'file';
  // A click on a label activates its control, so the control is what gets judged.
  const label = closestDeep(el, 'label');
  const viaLabel = !!(label && label.control);
  const subject = viaLabel ? label.control : el;
  const ctl = closestDeep(subject, TAGS);
  const field = closestDeep(subject, 'input,textarea,select');
  const link = closestDeep(subject, 'a[href]');
  const form = (n) => (n && (n.form || closestDeep(n, 'form'))) || null;
  const EMBED = ['IFRAME', 'FRAME', 'FRAMESET', 'OBJECT', 'EMBED'];
  return {
    found: true,
    matches: 1,
    tag: subject.tagName.toLowerCase(),
    input_type: (subject.getAttribute('type') || '').toLowerCase(),
    name: nameOf(subject).slice(0, 300),
    control_tag: ctl ? ctl.tagName.toLowerCase() : '',
    control_type: ctl ? (ctl.getAttribute('type') || '').toLowerCase() : '',
    control_name: nameOf(ctl).slice(0, 300),
    submit: !!(ctl && form(ctl) && submitLike(ctl)),
    in_form: !!(form(field) || form(subject)),
    file_input: isFile(subject) || isFile(ctl),
    password: isPassword(subject) || isPassword(ctl),
    canvas: subject.tagName === 'CANVAS' || !!closestDeep(subject, 'canvas'),
    embedded: EMBED.includes(subject.tagName) || !!closestDeep(subject, 'iframe,frame,object,embed'),
    link_href: link ? String(link.href || '').slice(0, 2000) : '',
    link_download: !!(link && link.hasAttribute('download')),
    via_label: viaLabel,
  };
}"""

# Resolves a point to the innermost element, crossing open shadow roots.
_DEEP_POINT_JS = """(p) => {
  let el = document.elementFromPoint(p.x, p.y);
  while (el && el.shadowRoot) {
    const inner = el.shadowRoot.elementFromPoint(p.x, p.y);
    if (!inner || inner === el) break;
    el = inner;
  }
  return el;
}"""


_NOT_FOUND = Probe(found=False)


async def probe_target(page: Page, target: Mapping[str, Any]) -> Probe:
    """Describe the element a canonical target refers to. Never changes the page."""
    if "point" in target:
        point = target["point"]
        handle = await page.evaluate_handle(_DEEP_POINT_JS, {"x": point["x"], "y": point["y"]})
        element = handle.as_element()
        if element is None:
            return _NOT_FOUND
        return _probe_from_element(await element.evaluate(_PROBE_JS), matches=1)
    locator = page.locator(target["selector"])
    count = await locator.count()
    if count != 1:
        return Probe(found=False, matches=count)
    element = await locator.element_handle()
    if element is None:
        return _NOT_FOUND
    return _probe_from_element(await element.evaluate(_PROBE_JS), matches=1)


async def probe_focus(page: Page) -> Probe:
    """Describe the element that currently has focus (keypress without a target)."""
    handle = await page.evaluate_handle("() => document.activeElement")
    element = handle.as_element()
    if element is None:
        return _NOT_FOUND
    return _probe_from_element(await element.evaluate(_PROBE_JS), matches=1)


def _probe_from_element(data: Mapping[str, Any], *, matches: int) -> Probe:
    return Probe(
        found=bool(data.get("found")),
        matches=matches,
        tag=str(data.get("tag", "")),
        input_type=str(data.get("input_type", "")),
        name=str(data.get("name", "")),
        control_tag=str(data.get("control_tag", "")),
        control_type=str(data.get("control_type", "")),
        control_name=str(data.get("control_name", "")),
        submit=bool(data.get("submit")),
        in_form=bool(data.get("in_form")),
        file_input=bool(data.get("file_input")),
        password=bool(data.get("password")),
        canvas=bool(data.get("canvas")),
        embedded=bool(data.get("embedded")),
        link_href=str(data.get("link_href", "")),
        link_download=bool(data.get("link_download")),
        via_label=bool(data.get("via_label")),
    )


def _enter_key(key: str) -> bool:
    """True when the last key of a combination is Enter, so Control+Enter and Shift+Enter count."""
    return key.split("+")[-1] in ("Enter", "NumpadEnter")


def _activation_reasons(probe: Probe, current_origin: str) -> list[str]:
    """Rules for an element that would be clicked or activated (a click or Enter on it)."""
    reasons: list[str] = []
    if probe.submit:
        reasons.append("submits a form")
    label = probe.control_name or probe.name
    if label and _KEYWORDS_RE.search(label):
        reasons.append(f"control name matches a consequential word: {label[:80]!r}")
    if probe.file_input:
        reasons.append("file input")
    if probe.password:
        reasons.append("password field")
    if probe.link_href:
        scheme = urlsplit(probe.link_href).scheme.lower()
        if scheme not in ("http", "https"):
            reasons.append(f"link with a {scheme or 'non-web'} address")
        elif not current_origin or origin_of(probe.link_href) != current_origin:
            reasons.append("link to another origin")
    if probe.link_download:
        reasons.append("download link")
    return reasons


def relevant_probes(action: Mapping[str, Any]) -> tuple[str, ...]:
    """Probe keys ("target", "from", "to", "focus") that the consequence rules need for this action."""
    kind = action["kind"]
    if kind == "drag":
        return ("from", "to")
    if kind == "keypress":
        return ("target",) if "target" in action else ("focus",)
    if "target" in action:
        return ("target",)
    return ()


def _rules_for(action: Mapping[str, Any], probe: Probe, current_origin: str) -> list[str]:
    kind = action["kind"]
    reasons: list[str] = []
    if kind in ("click", "double_click", "drag"):
        reasons.extend(_activation_reasons(probe, current_origin))
    elif kind == "keypress":
        reasons.extend(_activation_reasons(probe, current_origin))
        if _enter_key(action["key"]) and probe.in_form:
            reasons.append("Enter inside a form field")
    elif kind == "type":
        if probe.password:
            reasons.append("password field")
        if probe.file_input:
            reasons.append("file input")
    return reasons


def judge(
    action: Mapping[str, Any],
    probes: Mapping[str, Probe],
    *,
    current_origin: str,
    allow_consequential: bool = False,
    allow_canvas: bool = False,
) -> Verdict:
    """Apply the consequence rules to a canonical action.

    ``probes`` is keyed by 'target', 'from', 'to' or 'focus' (see ``relevant_probes``).
    Consequential reasons block unless allow_consequential. Input on a canvas, or on an
    iframe, frame, object or embed (their content cannot be inspected), blocks unless
    allow_canvas. An element that is missing, or matches more than one element, is refused.
    """
    kind = action["kind"]
    if kind in ("wait", "done"):
        return Verdict(True)
    if kind == "navigate":
        if not current_origin or origin_of(action["url"]) != current_origin:
            return _decide(["navigates to another origin"], [], allow_consequential, allow_canvas)
        return Verdict(True)

    reasons: list[str] = []
    opaque: list[str] = []
    for key in relevant_probes(action):
        probe = probes.get(key)
        if probe is None or (not probe.found and probe.matches == 0):
            return Verdict(False, (f"no element found for {key}",))
        if probe.matches != 1:
            return Verdict(False, (f"{key} matches {probe.matches} elements; refusing an ambiguous target",))
        reasons.extend(_rules_for(action, probe, current_origin))
        if probe.canvas:
            opaque.append("canvas content cannot be checked; needs allow_canvas")
        if probe.embedded:
            opaque.append("iframe, frame, object or embed content cannot be checked; needs allow_canvas")
    return _decide(reasons, opaque, allow_consequential, allow_canvas)


def _decide(consequential: list[str], opaque: list[str], allow_consequential: bool, allow_canvas: bool) -> Verdict:
    reasons: list[str] = []
    if consequential and not allow_consequential:
        reasons.extend(consequential)
    if opaque and not allow_canvas:
        reasons.extend(dict.fromkeys(opaque))
    return Verdict(allowed=not reasons, reasons=tuple(reasons))
