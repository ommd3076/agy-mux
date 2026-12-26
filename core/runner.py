"""Run loop. Each step, in this exact order:

1. Validate the planner's action (or, in a replay, the trace's next action) and read the page
   with read-only probes. A replay step first checks the target against its trace fingerprint:
   drift stops the replay (or hands over to a fallback model). The consequence rules then judge
   the action. A refused action is recorded as failed with its reason and no input is sent.
2. One store transaction checks the lease and fencing number, renews the lease and writes the
   intent together with the before-fingerprint.
3. Input, under a step timeout, with the tab lock held. Before the first input event, any error
   is a failure of that step (nothing was sent). From the first input event on, any error or
   timeout leaves the intent open: the step is unknown, the run stops, and the step is never
   repeated.
4. One store transaction checks the fencing number and writes done, failed or unknown. After
   every input the page's origin is compared with the origin allowed for the run.

Lease loss stops the worker without any further write.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core import fingerprint as fp
from core.actions import (
    ActionError,
    Probe,
    judge,
    origin_of,
    probe_focus,
    probe_target,
    redact_for_storage,
    relevant_probes,
    scrub,
)
from core.engine import TabSession
from core.faults import fault_point
from core.planners import PlanContext, Planner, PlannerError
from core.store import LeaseLostError, LimitReachedError, Lease, RunStore, StoreError

from playwright.async_api import Error as PlaywrightError

if TYPE_CHECKING:  # pragma: no cover
    from playwright.async_api import Page

    from core.replay import ReplayPlan

MAX_CHECK_SELECTOR = 500
MAX_CHECK_TEXT = 4000
HISTORY_LIMIT = 30
DEFAULT_LEASE_MARGIN_S = 90.0
AFTER_READ_TIMEOUT_S = 3.0
READ_ATTEMPTS = 5
PRE_INPUT_MIN_MS = 200


class RunnerError(RuntimeError):
    """A usage problem detected before a run starts."""


@dataclass(frozen=True)
class CheckSpec:
    """A success check: the selector matches exactly one element whose text contains ``text``."""

    selector: str
    text: str

    def __post_init__(self) -> None:
        if not (1 <= len(self.selector) <= MAX_CHECK_SELECTOR):
            raise RunnerError("check selector must be 1 to 500 characters")
        if not (1 <= len(self.text) <= MAX_CHECK_TEXT):
            raise RunnerError("check text must be 1 to 4000 characters")

    def to_json(self) -> dict[str, str]:
        return {"selector": self.selector, "text": self.text}


@dataclass(frozen=True)
class RunOptions:
    max_steps: int = 15
    step_timeout_s: float = 10.0
    lease_ttl_s: float | None = None
    allow_consequential: bool = False
    allow_canvas: bool = False
    allow_open_tab: bool = False
    max_refusals_in_row: int = 3
    check: CheckSpec | None = None

    def __post_init__(self) -> None:
        if not (1 <= self.max_steps <= 100):
            raise RunnerError("max_steps must be between 1 and 100")
        if not (1.0 <= self.step_timeout_s <= 600.0):
            raise RunnerError("step timeout must be between 1 and 600 seconds")
        if not (1 <= self.max_refusals_in_row <= 10):
            raise RunnerError("max refusals in a row must be between 1 and 10")

    @property
    def ttl_s(self) -> float:
        return self.lease_ttl_s if self.lease_ttl_s is not None else self.step_timeout_s + DEFAULT_LEASE_MARGIN_S


@dataclass(frozen=True)
class RunResult:
    run_id: str
    status: str
    steps: int
    planner_calls: int
    error: str | None
    drift: str | None = None


class Runner:
    """Runs one goal on one attached tab, recording everything in a RunStore."""

    def __init__(self, store: RunStore, planner: Planner, *, owner: str) -> None:
        if not owner or len(owner) > 200:
            raise RunnerError("owner must be 1 to 200 characters")
        self.store = store
        self.planner = planner
        self.owner = owner

    async def run(
        self,
        tab: TabSession,
        *,
        endpoint: str,
        goal: str,
        options: RunOptions,
        resume_run_id: str | None = None,
        acknowledge_unknown: bool = False,
        replay: "ReplayPlan | None" = None,
    ) -> RunResult:
        """Run until done, a failure, an interruption, drift, or lease loss.

        Raises store.LeaseHeldError when another worker holds the lease for this target.
        """
        if replay is not None and resume_run_id is not None:
            raise RunnerError("a replay cannot be resumed; start a new replay")
        step_timeout_ms = int(round(options.step_timeout_s * 1000))
        lease = self.store.acquire_lease(endpoint, tab.target_id, self.owner, options.ttl_s, step_timeout_ms)
        role = "replay" if replay is not None else "planner"
        state = _RunState(
            lease=lease,
            run_id=None,
            steps=0,
            planner_calls=0,
            planner=self.planner,
            actor_role=role,
            allowed_origins=set(),
        )
        try:
            if resume_run_id is None:
                state.run_id = uuid.uuid4().hex
                start = origin_of(tab.page.url)
                self.store.create_run(
                    lease,
                    run_id=state.run_id,
                    goal=goal,
                    planner_kind="replay" if replay is not None else self.planner.kind,
                    model_name="" if replay is not None else self.planner.model_name,
                    endpoint=endpoint,
                    target_id=tab.target_id,
                    max_steps=options.max_steps,
                    step_timeout_ms=step_timeout_ms,
                    start_origin=start,
                    allow_consequential=options.allow_consequential,
                    allow_canvas=options.allow_canvas,
                    allow_open_tab=options.allow_open_tab,
                    check=options.check.to_json() if options.check else None,
                )
                state.allowed_origins = {start}
            else:
                state.run_id = resume_run_id
                record = self.store.resume_run(lease, resume_run_id, acknowledge_unknown=acknowledge_unknown)
                state.allowed_origins = {record.start_origin}
                state.steps = len(self.store.steps(resume_run_id))
        except BaseException:
            # Setup refused (for example a resume that needs acknowledgement): nothing ran, so release.
            self._release_quietly(lease)
            raise
        try:
            return await self._loop(tab, goal, options, state, replay)
        except LeaseLostError as exc:
            return self._result(state, "running", str(exc))
        except (asyncio.CancelledError, KeyboardInterrupt):
            if state.run_id is not None:
                try:
                    self.store.interrupt_run(lease, state.run_id, reason="run was interrupted (Ctrl+C or cancel)")
                except StoreError:
                    pass  # lease already lost: recovery settles the run
            raise
        except Exception as exc:
            # Unexpected failure: record it truthfully, never repeat the step, and return it.
            return self._settle_unexpected(state, exc)

    def _release_quietly(self, lease: Lease) -> None:
        try:
            self.store.release_lease(lease)
        except StoreError:
            pass

    async def _loop(
        self, tab: TabSession, goal: str, options: RunOptions, state: "_RunState", replay: "ReplayPlan | None"
    ) -> RunResult:
        run_id = state.run_id
        assert run_id is not None
        refusals = 0
        index = 0
        while True:
            self.store.renew_lease(state.lease)
            page = tab.page
            action: dict[str, Any] | None = None
            snap: fp.Snapshot | None = None
            from_trace = False
            if replay is not None and replay.active:
                if index < len(replay.steps):
                    step = replay.steps[index]
                    try:
                        action = replay.render(step)
                    except ActionError as exc:
                        return self._finish(state, "failed", f"trace step {step.sequence} is invalid: {exc}")
                    target = action.get("target")
                    snap = await _read(page, lambda: fp.snapshot(page, target))
                    drift = _drift_reason(snap, action, step)
                    if drift is not None:
                        self.store.record_drift(state.lease, run_id, drift)
                        if replay.fallback is None:
                            return self._finish(state, "failed", f"drift: {drift}", drift=drift)
                        self.store.record_fallback(state.lease, run_id, replay.fallback_label)
                        replay.active = False
                        state.planner = replay.fallback
                        state.actor_role = "planner"
                        state.drift = drift
                        action, snap = None, None
                    else:
                        from_trace = True
                else:
                    action = {"kind": "done"}
            if action is None:
                context = await _read(page, lambda: self._context(page, goal, run_id, options))
                state.planner_calls += 1
                try:
                    action = await asyncio.to_thread(state.planner.next_action, context)
                except ActionError as exc:
                    refusals += 1
                    await self._record_refusal(state, {"invalid": str(exc)[:200]}, f"invalid planner answer: {exc}"[:2000])
                    if refusals >= options.max_refusals_in_row:
                        return self._finish(state, "failed", "too many refused actions in a row")
                    continue
                except PlannerError as exc:
                    return self._finish(state, "failed", f"planner error: {exc}")

            verdict_error = None
            try:
                chosen = action
                probes = await _read(page, lambda: self._probe(page, chosen))
                verdict = judge(
                    action,
                    probes,
                    current_origin=origin_of(page.url),
                    allow_consequential=options.allow_consequential,
                    allow_canvas=options.allow_canvas,
                )
            except Exception as exc:  # the probe itself failed; no input has been sent
                verdict = None
                verdict_error = f"probe failed: {type(exc).__name__}: {exc}"
            if verdict_error is not None or verdict is None or not verdict.allowed:
                reason = verdict_error or "refused: " + "; ".join(verdict.reasons)
                refusals += 1
                await self._record_refusal(state, redact_for_storage(action), reason)
                if refusals >= options.max_refusals_in_row:
                    return self._finish(state, "failed", "too many refused actions in a row")
                continue
            refusals = 0
            if from_trace:
                index += 1  # a trace step counts as consumed only once the rules have accepted it

            if action["kind"] == "done":
                await self._commit_done(state, action)
                check_error = await self._check(page, options)
                if check_error is None:
                    self.store.finish_run(state.lease, run_id, "succeeded")
                    return self._result(state, "succeeded", None)
                self.store.finish_run(state.lease, run_id, "failed", error=check_error)
                return self._result(state, "failed", check_error)

            if snap is None:
                target = action.get("target")
                snap = await _read(page, lambda: fp.snapshot(page, target))
            try:
                sequence = self._begin(state, action, before=snap.digest, location=snap.location)
            except LimitReachedError as exc:
                return self._finish(state, "failed", str(exc))
            state.steps += 1
            outcome = await self._input(tab, action, options, state, sequence)
            if outcome == "unknown":
                return self._result(state, "interrupted_unknown", "input may have started; outcome of the step is unknown")
            moved = self._origin_problem(state, page, options)
            if moved is not None:
                return self._finish(state, "failed", moved)
            if outcome is not None and outcome.startswith("failed:"):
                refusals = 0
                continue

    # ----- steps -----------------------------------------------------------------

    def _begin(
        self,
        state: "_RunState",
        action: dict[str, Any],
        *,
        before: str | None = None,
        location: str | None = None,
    ) -> int:
        fault_point("step.before_intent")
        sequence = self.store.begin_step(
            state.lease,  # type: ignore[arg-type]
            state.run_id,  # type: ignore[arg-type]
            redact_for_storage(action),
            actor_role=state.actor_role,
            before_fingerprint=before,
            page_location=location,
        )
        fault_point("step.after_intent")
        return sequence

    async def _record_refusal(self, state: "_RunState", stored_action: dict[str, Any], reason: str) -> None:
        sequence = self._begin(state, stored_action)
        state.steps += 1
        fault_point("step.before_result_commit")
        self.store.finish_step(state.lease, state.run_id, sequence, "failed", error=reason[:2000])  # type: ignore[arg-type]
        fault_point("step.after_result")

    async def _commit_done(self, state: "_RunState", action: dict[str, Any]) -> None:
        sequence = self._begin(state, action)
        state.steps += 1
        fault_point("step.after_input")
        fault_point("step.before_result_commit")
        self.store.finish_step(state.lease, state.run_id, sequence, "done")  # type: ignore[arg-type]
        fault_point("step.after_result")

    async def _input(
        self,
        tab: TabSession,
        action: dict[str, Any],
        options: RunOptions,
        state: "_RunState",
        sequence: int,
    ) -> str | None:
        """Send the input for an open intent. Returns None on success, 'unknown', or 'failed:<reason>'.

        ``started`` flips right before the first input event. Anything raised before that is a
        failed step (nothing was sent). Anything raised after it, including a timeout, is unknown.
        """
        timeout_ms = int(options.step_timeout_s * 1000)
        # Last check before input: a worker whose lease expired or was taken over sends nothing.
        self.store.renew_lease(state.lease)
        started = [False]

        def begin_input() -> None:
            started[0] = True

        after: str | None = None
        try:
            async with tab.lock:
                await asyncio.wait_for(
                    self._perform(tab, action, timeout_ms, begin_input), timeout=options.step_timeout_s
                )
        except Exception as exc:
            reason = scrub(f"{type(exc).__name__}: {exc}", action)
            if started[0]:
                fault_point("step.after_input")
                self.store.interrupt_run(
                    state.lease,  # type: ignore[arg-type]
                    state.run_id,  # type: ignore[arg-type]
                    reason=f"input may have started, then failed: {reason}"[:2000],
                )
                return "unknown"
            fault_point("step.before_result_commit")
            self.store.finish_step(state.lease, state.run_id, sequence, "failed", error=reason)  # type: ignore[arg-type]
            fault_point("step.after_result")
            return "failed:" + reason
        fault_point("step.after_input")
        # The page's state after the input, for the record. The input is complete, so a page that
        # cannot be read now (for example while it navigates) leaves the fingerprint empty.
        try:
            target = action.get("target")
            read = _read(tab.page, lambda: fp.snapshot(tab.page, target))
            after = (await asyncio.wait_for(read, timeout=AFTER_READ_TIMEOUT_S)).digest
        except Exception:
            after = None
        fault_point("step.before_result_commit")
        self.store.finish_step(
            state.lease,  # type: ignore[arg-type]
            state.run_id,  # type: ignore[arg-type]
            sequence,
            "done",
            after_fingerprint=after,
        )
        fault_point("step.after_result")
        return None

    async def _perform(self, tab: TabSession, action: dict[str, Any], timeout_ms: int, begin: Any) -> None:
        page = tab.page
        kind = action["kind"]
        pre_ms = max(PRE_INPUT_MIN_MS, timeout_ms * 3 // 10)
        if kind == "wait":
            await asyncio.sleep(float(action["seconds"]))
            return
        if kind == "navigate":
            begin()
            await page.goto(action["url"], wait_until="domcontentloaded", timeout=timeout_ms)
            return
        if kind == "keypress" and "target" not in action:
            begin()
            await page.keyboard.press(action["key"])
            return
        if kind == "drag":
            start = await self._point(page, action["from"], pre_ms)
            end = await self._point(page, action["to"], pre_ms)
            cdp = await tab.get_cdp_session()
            begin()
            await _cdp_drag(cdp, start, end)
            return
        if kind == "scroll" and "target" not in action:
            cdp = await tab.get_cdp_session()
            width, height = await page.evaluate("() => [window.innerWidth, window.innerHeight]")
            begin()
            await _cdp_wheel(cdp, width / 2, height / 2, action["delta_x"], action["delta_y"])
            return
        target = action["target"]
        if "selector" in target:
            locator = page.locator(target["selector"])
            await self._wait_actionable(locator, pre_ms)
            if kind == "scroll":
                x, y = await self._point(page, target, pre_ms)
                cdp = await tab.get_cdp_session()
                begin()
                await _cdp_wheel(cdp, x, y, action["delta_x"], action["delta_y"])
            elif kind == "click":
                begin()
                await locator.click(timeout=timeout_ms)
            elif kind == "double_click":
                begin()
                await locator.dblclick(timeout=timeout_ms)
            elif kind == "type":
                begin()
                await locator.focus(timeout=timeout_ms)
                await page.keyboard.insert_text(action["text"])
            elif kind == "keypress":
                begin()
                await locator.press(action["key"], timeout=timeout_ms)
            elif kind == "move":
                begin()
                await locator.hover(timeout=timeout_ms)
            return
        cdp = await tab.get_cdp_session()
        x, y = target["point"]["x"], target["point"]["y"]
        if kind == "click":
            begin()
            await _cdp_click(cdp, x, y, 1)
        elif kind == "double_click":
            begin()
            await _cdp_click(cdp, x, y, 2)
        elif kind == "type":
            begin()
            await _cdp_click(cdp, x, y, 1)
            await cdp.send("Input.insertText", {"text": action["text"]})
        elif kind == "keypress":
            begin()
            await _cdp_click(cdp, x, y, 1)
            await page.keyboard.press(action["key"])
        elif kind == "move":
            begin()
            await cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        elif kind == "scroll":
            begin()
            await _cdp_wheel(cdp, x, y, action["delta_x"], action["delta_y"])

    async def _wait_actionable(self, locator: Any, pre_ms: int) -> None:
        """Before input: the locator must match one visible, enabled element. Otherwise nothing was sent.

        The visibility wait is shorter than the step timeout, so an element that never shows
        is a failed step, not an unknown one.
        """
        count = await locator.count()
        if count != 1:
            raise _PreInputFailure(f"selector matches {count} elements")
        try:
            await locator.wait_for(state="visible", timeout=pre_ms)
        except Exception:
            raise _PreInputFailure(f"element is not visible within {pre_ms} ms") from None
        if not await locator.is_enabled():
            raise _PreInputFailure("element is disabled")

    async def _point(self, page: "Page", target: dict[str, Any], pre_ms: int) -> tuple[float, float]:
        if "point" in target:
            return float(target["point"]["x"]), float(target["point"]["y"])
        locator = page.locator(target["selector"])
        await self._wait_actionable(locator, pre_ms)
        box = await locator.bounding_box(timeout=pre_ms)
        if box is None:
            raise _PreInputFailure("element has no box")
        return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2

    # ----- observation -----------------------------------------------------------

    async def _probe(self, page: "Page", action: dict[str, Any]) -> dict[str, Probe]:
        probes: dict[str, Probe] = {}
        for key in relevant_probes(action):
            if key == "focus":
                probes[key] = await probe_focus(page)
            else:
                target = action[key] if key in ("from", "to") else action["target"]
                probes[key] = await probe_target(page, target)
        return probes

    async def _context(self, page: "Page", goal: str, run_id: str, options: RunOptions) -> PlanContext:
        viewport = await page.evaluate("() => [window.innerWidth, window.innerHeight]")
        text = await page.evaluate("() => ((document.body && document.body.innerText) || '').slice(0, 4000)")
        history = [
            {
                "sequence": s.sequence,
                "action": s.action,
                "status": s.status,
                "error": (s.error or "")[:200] if s.error else None,
            }
            for s in self.store.steps(run_id)[-HISTORY_LIMIT:]
        ]
        return PlanContext(
            goal=goal,
            history=history,
            page_url=page.url,
            page_title=await page.title(),
            viewport=(int(viewport[0]), int(viewport[1])),
            page_text=str(text),
        )

    async def _check(self, page: "Page", options: RunOptions) -> str | None:
        """None when the check passes (or there is no check); otherwise the reason."""
        if options.check is None:
            return None
        locator = page.locator(options.check.selector)
        count = await locator.count()
        if count != 1:
            return f"check selector matches {count} elements"
        text = await locator.inner_text()
        if options.check.text not in text:
            return "check text not found in the selected element"
        return None

    def _origin_problem(self, state: "_RunState", page: "Page", options: RunOptions) -> str | None:
        """After an input: the page must still be on an origin the run is allowed to use."""
        now = origin_of(page.url)
        if now in state.allowed_origins:
            return None
        if options.allow_consequential:
            state.allowed_origins.add(now)
            return None
        started = ", ".join(sorted(o or "no web origin" for o in state.allowed_origins))
        return (
            f"page moved to {now or 'a page with no web origin'} without permission; "
            f"the run may use only {started} (add --allow-consequential to allow other origins)"
        )

    # ----- finishing -------------------------------------------------------------

    def _settle_unexpected(self, state: "_RunState", exc: Exception) -> RunResult:
        """Record an unexpected error: an open intent becomes unknown, otherwise the run fails."""
        message = f"{type(exc).__name__}: {exc}"[:2000]
        if state.run_id is None:
            return self._result(state, "failed", message)
        try:
            if self.store.open_intent(state.run_id) is not None:
                status = self.store.interrupt_run(state.lease, state.run_id, reason=message)
                return self._result(state, status, message)
            self.store.finish_run(state.lease, state.run_id, "failed", error=message)
        except StoreError:
            return self._result(state, "running", message)
        return self._result(state, "failed", message)

    def _finish(self, state: "_RunState", status: str, error: str, *, drift: str | None = None) -> RunResult:
        assert state.run_id is not None
        self.store.finish_run(state.lease, state.run_id, status, error=error)
        return self._result(state, status, error, drift=drift)

    def _result(self, state: "_RunState", status: str, error: str | None, *, drift: str | None = None) -> RunResult:
        return RunResult(
            run_id=state.run_id or "",
            status=status,
            steps=state.steps,
            planner_calls=state.planner_calls,
            error=error,
            drift=drift if drift is not None else state.drift,
        )


def _drift_reason(snap: fp.Snapshot, action: dict[str, Any], step: Any) -> str | None:
    """The replay check for one step. Target-less steps are checked by page location only."""
    if action.get("target") is None:
        return None if snap.location == step.page_location else "url_changed"
    return fp.check_against(snap, step.fingerprint, step.page_location)


@dataclass
class _RunState:
    lease: Lease
    run_id: str | None
    steps: int
    planner_calls: int
    planner: Planner
    actor_role: str
    allowed_origins: set[str]
    drift: str | None = None


class _PreInputFailure(RuntimeError):
    """Raised before any input is sent. The step is recorded as failed."""


async def _read(page: "Page", read: Any) -> Any:
    """Run a read-only page read again when a navigation replaced the page under it."""
    for attempt in range(READ_ATTEMPTS):
        try:
            return await read()
        except PlaywrightError as exc:
            if attempt == READ_ATTEMPTS - 1 or "context was destroyed" not in str(exc):
                raise
            await page.wait_for_load_state("domcontentloaded", timeout=5000)


async def _cdp_click(cdp: Any, x: float, y: float, count: int) -> None:
    await cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
    for n in range(1, count + 1):
        await cdp.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": n},
        )
        await cdp.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": n},
        )


async def _cdp_wheel(cdp: Any, x: float, y: float, delta_x: float, delta_y: float) -> None:
    await cdp.send(
        "Input.dispatchMouseEvent",
        {"type": "mouseWheel", "x": x, "y": y, "deltaX": delta_x, "deltaY": delta_y},
    )


async def _cdp_drag(cdp: Any, start: tuple[float, float], end: tuple[float, float], steps: int = 12) -> None:
    sx, sy = start
    ex, ey = end
    await cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": sx, "y": sy})
    await cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": sx, "y": sy, "button": "left", "clickCount": 1})
    try:
        for i in range(1, steps + 1):
            px = sx + (ex - sx) * i / steps
            py = sy + (ey - sy) * i / steps
            await cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": px, "y": py, "button": "left"})
            await asyncio.sleep(0.02)
    finally:
        await cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": ex, "y": ey, "button": "left", "clickCount": 1})
