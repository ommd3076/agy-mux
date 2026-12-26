"""Named fault points for crash and race tests.

A fault point is inert unless the environment variable ``AGY_FAULT_POINT`` names it.
Format: ``<point>=<action>`` where action is ``kill`` (``os._exit(86)``) or
``pause=<seconds>`` (sleep, so a test can kill the process from outside).

Points, in step order: ``step.before_intent``, ``step.after_intent``,
``step.after_input``, ``step.before_result_commit``, ``step.after_result``.
"""

from __future__ import annotations

import os
import time

ENV_VAR = "AGY_FAULT_POINT"
KILL_EXIT_CODE = 86

POINTS = (
    "step.before_intent",
    "step.after_intent",
    "step.after_input",
    "step.before_result_commit",
    "step.after_result",
)


def _configured() -> tuple[str, str] | None:
    raw = os.environ.get(ENV_VAR, "").strip()
    if not raw:
        return None
    point, _, action = raw.partition("=")
    if point not in POINTS:
        raise ValueError(f"{ENV_VAR} names an unknown point: {point!r}")
    if action != "kill" and not (action.startswith("pause=") and _valid_pause(action[6:])):
        raise ValueError(f"{ENV_VAR} action must be 'kill' or 'pause=<seconds>', got {action!r}")
    return point, action


def _valid_pause(text: str) -> bool:
    try:
        value = float(text)
    except ValueError:
        return False
    return 0 < value <= 60


def fault_point(name: str) -> None:
    """Trigger the configured action if ``name`` is the configured fault point."""
    if name not in POINTS:
        raise ValueError(f"unknown fault point {name!r}")
    configured = _configured()
    if configured is None or configured[0] != name:
        return
    action = configured[1]
    if action == "kill":
        os._exit(KILL_EXIT_CODE)
    time.sleep(float(action[6:]))
