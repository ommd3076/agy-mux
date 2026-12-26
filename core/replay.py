"""Traces and replay: save a succeeded run as a trace, and replay it without a model.

A trace holds the run's steps except the final ``done``. A typed step keeps only a parameter
name (``"param": "name"``), never the text. A replay is a normal run: it goes through
``Runner.run`` with ``actor_role`` replay, so leases, intents, limits and the consequence rules
all apply. Before each step the target is checked against the trace fingerprint; drift stops
the replay with a reason (``drift:`` in the run error), unless a fallback model is given, in
which case that model continues from the current page and the switch is recorded.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from core.actions import validate_action
from core.planners import Planner, PlannerError
from core.store import RunStore, StoreError, TraceStepInput

PARAM_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
MAX_PARAM_CHARS = 4000


class ReplayError(RuntimeError):
    """A replay refused before any input: a missing, unknown or malformed parameter, or a bad trace."""


class NoModelPlanner:
    """The planner of a replay with no fallback: it is never asked for an action."""

    kind = "replay"
    model_name = ""

    def next_action(self, context: Any) -> dict[str, Any]:
        raise PlannerError("a replay has no model; drift stops it")


@dataclass
class ReplayPlan:
    """The steps of one trace with its parameter values. ``active`` turns False after a fallback."""

    trace_id: str
    goal: str
    steps: list[TraceStepInput]
    params: dict[str, str]
    check: Any = None
    fallback: Planner | None = None
    fallback_label: str = ""
    active: bool = True

    def render(self, step: TraceStepInput) -> dict[str, Any]:
        """The canonical action for one trace step, with its typed text filled from the parameters."""
        raw = dict(step.action)
        if raw.get("kind") == "type":
            name = raw.pop("param", None)
            if not isinstance(name, str) or name not in self.params:
                raise ReplayError(f"parameter {name!r} was not given")
            raw["text"] = self.params[name]
        else:
            raw.pop("param", None)
        return validate_action(raw)


def required_params(steps: list[TraceStepInput]) -> set[str]:
    return {str(s.action["param"]) for s in steps if s.action.get("kind") == "type" and "param" in s.action}


def parse_params(pairs: list[str]) -> dict[str, str]:
    """Parse ``name=value`` pairs from the command line. Values may contain '='."""
    out: dict[str, str] = {}
    for pair in pairs:
        name, sep, value = pair.partition("=")
        if not sep or not PARAM_RE.match(name):
            raise ReplayError(f"parameter must look like name=value (name: letters, digits, _): {name!r}")
        if name in out:
            raise ReplayError(f"parameter {name!r} was given twice")
        if len(value) > MAX_PARAM_CHARS:
            raise ReplayError(f"parameter {name!r} is longer than {MAX_PARAM_CHARS} characters")
        out[name] = value
    return out


def prepare_replay(
    store: RunStore,
    trace_id: str,
    params: Mapping[str, str],
    *,
    fallback: Planner | None = None,
    fallback_label: str = "",
) -> ReplayPlan:
    """Load a trace and check its parameters. Nothing is sent to the browser here."""
    try:
        record = store.get_trace(trace_id)
    except StoreError as exc:
        raise ReplayError(str(exc)) from None
    if not record.steps:
        raise ReplayError(f"trace {trace_id} has no steps")
    needed = required_params(record.steps)
    missing = sorted(needed - set(params))
    if missing:
        raise ReplayError(f"missing parameter(s): {', '.join(missing)}; pass --param name=value")
    unknown = sorted(set(params) - needed)
    if unknown:
        raise ReplayError(f"unknown parameter(s) for this trace: {', '.join(unknown)}")
    from core.runner import CheckSpec

    check = CheckSpec(**record.check) if record.check else None
    return ReplayPlan(
        trace_id=trace_id,
        goal=record.goal,
        steps=record.steps,
        params=dict(params),
        check=check,
        fallback=fallback,
        fallback_label=fallback_label,
    )
