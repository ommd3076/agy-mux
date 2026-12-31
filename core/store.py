"""SQLite run store: leases with fencing numbers, durable steps, recovery, traces, benchmarks.

Every state change is one method. Each method runs in a single ``BEGIN IMMEDIATE``
transaction and checks the caller's lease (owner and fencing number, and expiry for
live writes) inside that transaction, so a worker whose lease was taken over cannot write.

Step lifecycle: ``begin_step`` writes an ``intent`` row (one open intent per run is
enforced by a partial unique index), the caller performs the input, then ``finish_step``
writes ``done``, ``failed`` or ``unknown``. Recovery turns an open intent left by a dead
worker into ``unknown``; an unknown step is never repeated automatically.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SCHEMA_VERSION_MAX = 1
MAX_TRACE_STEPS = 100
LEASE_MARGIN_S = 5.0
MIN_STEP_TIMEOUT_MS = 1000
MAX_STEP_TIMEOUT_MS = 600_000
MAX_STEPS_LIMIT = 100
ACTOR_ROLES = ("planner", "executor", "critic", "replay")
RUN_STATUSES = ("running", "succeeded", "failed", "interrupted", "interrupted_unknown")
STEP_STATUSES = ("intent", "done", "failed", "unknown")
PLANNER_KINDS = ("gemini", "openai", "scripted", "replay")
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_PARAM_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
_MIGRATION_RE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Switch to WAL, trying again for up to five seconds.

    While another process creates or opens the same file, SQLite can answer "database is locked"
    here without waiting for the busy timeout, and Windows can answer "disk I/O error".
    """
    deadline = time.monotonic() + 5.0
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            transient = any(text in str(exc).lower() for text in ("locked", "busy", "disk i/o"))
            if not transient or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def _split_statements(script: str) -> list[str]:
    """Split a migration into statements, so that all of them run in one explicit transaction."""
    statements: list[str] = []
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer)
            buffer = ""
    if any(line.strip() and not line.strip().startswith("--") for line in buffer.splitlines()):
        raise StoreError("a migration ends with an incomplete statement")
    return statements


class StoreError(RuntimeError):
    """Base error for store refusals."""


class SchemaTooNewError(StoreError):
    """The database was written by a newer schema version than this code knows."""


class LeaseHeldError(StoreError):
    """Another owner holds an unexpired lease for this endpoint and target."""


class LeaseLostError(StoreError):
    """The caller's lease is expired, taken over, or its fencing number is stale."""


class RunStateError(StoreError):
    """The run is not in a state that allows the requested change."""


class StepStateError(StoreError):
    """The step is not in a state that allows the requested change."""


class LimitReachedError(StoreError):
    """A run already has max_steps steps."""


@dataclass(frozen=True)
class Lease:
    """A lease handle returned by acquire_lease. Only its owner and fencing number matter."""

    key: str
    owner: str
    fencing: int
    ttl_s: float


@dataclass(frozen=True)
class RunRecord:
    id: str
    goal: str
    planner_kind: str
    model_name: str
    endpoint: str
    target_id: str
    start_origin: str
    status: str
    max_steps: int
    step_timeout_ms: int
    allow_consequential: bool
    allow_canvas: bool
    allow_open_tab: bool
    check: dict[str, str] | None
    created_at: float
    finished_at: float | None
    error: str | None
    fallback_model: str | None
    drift_reason: str | None


@dataclass(frozen=True)
class StepRecord:
    run_id: str
    sequence: int
    actor_role: str
    action: dict[str, Any]
    status: str
    fencing: int
    before_fingerprint: str | None
    after_fingerprint: str | None
    page_location: str | None
    error: str | None
    acknowledged: bool
    started_at: float
    finished_at: float | None


@dataclass(frozen=True)
class RecoveryChange:
    run_id: str
    run_status: str
    sequence: int | None
    step_status: str | None


@dataclass(frozen=True)
class TraceStepInput:
    sequence: int
    action: dict[str, Any]
    fingerprint: str
    page_location: str = ""


@dataclass(frozen=True)
class TraceRecord:
    id: str
    goal: str
    check: dict[str, str] | None
    steps: list[TraceStepInput]


def default_db_path() -> Path:
    """Database path from AGY_DB, or ~/.agy-mux/runs.db."""
    env = os.environ.get("AGY_DB")
    if env:
        return Path(env)
    return Path.home() / ".agy-mux" / "runs.db"


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def normalize_endpoint(endpoint: str) -> str:
    """Canonical endpoint: scheme and host lower case, loopback names unified, no path or slash.

    localhost, 127.0.0.1 and ::1 name the same browser on the same port, so they share one key.
    """
    parts = urlsplit(endpoint.strip())
    host = (parts.hostname or "").lower()
    if not host or parts.scheme.lower() not in ("http", "https") or parts.port is None:
        raise StoreError(f"endpoint must be http(s) with a host and an explicit port: {endpoint!r}")
    if host in _LOOPBACK_HOSTS:
        host = "127.0.0.1"
    return f"{parts.scheme.lower()}://{host}:{parts.port}"


def lease_key(endpoint: str, target_id: str) -> str:
    return f"{normalize_endpoint(endpoint)}|{target_id}"


def _clamp(now: float, since: float) -> float:
    """A finish time that never precedes its start, even if the system clock went backwards."""
    return now if now >= since else since


def _migrations() -> list[tuple[int, Path]]:
    found: list[tuple[int, Path]] = []
    for path in MIGRATIONS_DIR.iterdir():
        match = _MIGRATION_RE.match(path.name)
        if match:
            found.append((int(match.group(1)), path))
    found.sort()
    versions = [version for version, _ in found]
    if versions != list(range(1, len(versions) + 1)):
        raise StoreError(f"migration files are not contiguous: {versions}")
    return found


class RunStore:
    """Synchronous SQLite store. Create one per process or per thread."""

    def __init__(self, path: str | os.PathLike[str], *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self._clock = clock
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), isolation_level=None, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA busy_timeout=5000")
            _enable_wal(self._conn)
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._migrate()
        except BaseException:
            self._conn.close()
            raise

    # ----- connection and schema -------------------------------------------------

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> RunStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def schema_version(self) -> int:
        return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def _migrate(self) -> None:
        current = self.schema_version()
        if current > SCHEMA_VERSION_MAX:
            raise SchemaTooNewError(
                f"database schema version {current} is newer than supported {SCHEMA_VERSION_MAX}; refusing to open"
            )
        for version, path in _migrations():
            if version <= current:
                continue
            statements = _split_statements(path.read_text(encoding="utf-8"))
            try:
                self._begin()
                # Read the version again under the write lock: another process may have just migrated.
                if self.schema_version() < version:
                    for statement in statements:
                        self._conn.execute(statement)
                    self._conn.execute(f"PRAGMA user_version={version}")
                self._commit()
            except sqlite3.Error as exc:
                self._rollback()
                raise StoreError(f"migration {path.name} failed: {exc}") from exc
            current = version

    def _now(self) -> float:
        return float(self._clock())

    def _check_run_lease(self, lease: Lease, endpoint: str, target_id: str) -> None:
        if lease.key != lease_key(endpoint, target_id):
            raise StoreError("lease does not belong to this run's endpoint and target")

    def _begin(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def _commit(self) -> None:
        self._conn.execute("COMMIT")

    def _rollback(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("ROLLBACK")

    def _check_lease(self, lease: Lease, *, live: bool) -> float:
        """Inside a transaction: the lease must be the current one (and unexpired when live)."""
        row = self._conn.execute(
            "SELECT owner, fencing, expires_at FROM leases WHERE lease_key = ?", (lease.key,)
        ).fetchone()
        now = self._now()
        if row is None or row["owner"] != lease.owner or int(row["fencing"]) != lease.fencing:
            raise LeaseLostError(f"lease {lease.key} is not held by fencing {lease.fencing}")
        if live and float(row["expires_at"]) <= now:
            raise LeaseLostError(f"lease {lease.key} expired; this worker must stop")
        return now

    def _renew(self, lease: Lease, now: float) -> None:
        self._conn.execute(
            "UPDATE leases SET expires_at = ? WHERE lease_key = ?", (now + lease.ttl_s, lease.key)
        )

    # ----- leases ----------------------------------------------------------------

    def acquire_lease(
        self,
        endpoint: str,
        target_id: str,
        owner: str,
        ttl_s: float,
        step_timeout_ms: int,
    ) -> Lease:
        """Take the lease for an endpoint and target, or raise LeaseHeldError.

        The lease must outlive one step: ttl_s >= step timeout + LEASE_MARGIN_S.
        A takeover is possible only after expiry; each acquisition increments the fencing number.
        """
        if not (MIN_STEP_TIMEOUT_MS <= step_timeout_ms <= MAX_STEP_TIMEOUT_MS):
            raise StoreError(f"step_timeout_ms must be between {MIN_STEP_TIMEOUT_MS} and {MAX_STEP_TIMEOUT_MS}")
        if ttl_s < step_timeout_ms / 1000.0 + LEASE_MARGIN_S:
            raise StoreError(
                f"lease ttl {ttl_s}s must be at least the step timeout plus {LEASE_MARGIN_S}s"
            )
        if not owner or len(owner) > 200:
            raise StoreError("lease owner must be 1 to 200 characters")
        key = lease_key(endpoint, target_id)
        self._begin()
        try:
            now = self._now()
            row = self._conn.execute(
                "SELECT owner, fencing, expires_at FROM leases WHERE lease_key = ?", (key,)
            ).fetchone()
            if row is None:
                fencing = 1
            else:
                if float(row["expires_at"]) > now:
                    raise LeaseHeldError(f"lease {key} is held by {row['owner']} until it expires")
                fencing = int(row["fencing"]) + 1
                self._settle_runs_for_key(key, now, reason="lease expired and was taken over")
            self._conn.execute(
                "INSERT INTO leases (lease_key, owner, fencing, expires_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(lease_key) DO UPDATE SET owner = excluded.owner, "
                "fencing = excluded.fencing, expires_at = excluded.expires_at",
                (key, owner, fencing, now + ttl_s),
            )
            self._commit()
        except BaseException:
            self._rollback()
            raise
        return Lease(key=key, owner=owner, fencing=fencing, ttl_s=float(ttl_s))

    def _settle_runs_for_key(self, key: str, now: float, *, reason: str) -> list[RecoveryChange]:
        """Inside a transaction: settle the running runs of a lease key whose worker is gone."""
        changes: list[RecoveryChange] = []
        runs = self._conn.execute(
            "SELECT id, endpoint, target_id FROM runs WHERE status = 'running' ORDER BY created_at, id"
        ).fetchall()
        for run in runs:
            if lease_key(run["endpoint"], run["target_id"]) == key:
                changes.extend(self._settle_one(run["id"], now, reason))
        return changes

    def renew_lease(self, lease: Lease) -> None:
        """Extend a live lease. Refused when it expired or was taken over."""
        self._begin()
        try:
            now = self._check_lease(lease, live=True)
            self._renew(lease, now)
            self._commit()
        except BaseException:
            self._rollback()
            raise

    def release_lease(self, lease: Lease) -> None:
        """Expire the lease now. The fencing number is kept, so it still only grows."""
        self._begin()
        try:
            self._check_lease(lease, live=False)
            self._conn.execute(
                "UPDATE leases SET expires_at = ? WHERE lease_key = ?", (self._now(), lease.key)
            )
            self._commit()
        except BaseException:
            self._rollback()
            raise

    def lease_state(self, endpoint: str, target_id: str) -> tuple[str, int, float] | None:
        """(owner, fencing, expires_at) for a lease key, or None."""
        row = self._conn.execute(
            "SELECT owner, fencing, expires_at FROM leases WHERE lease_key = ?",
            (lease_key(endpoint, target_id),),
        ).fetchone()
        if row is None:
            return None
        return str(row["owner"]), int(row["fencing"]), float(row["expires_at"])

    # ----- runs ------------------------------------------------------------------

    def create_run(
        self,
        lease: Lease,
        *,
        run_id: str,
        goal: str,
        planner_kind: str,
        model_name: str,
        endpoint: str,
        target_id: str,
        max_steps: int,
        step_timeout_ms: int,
        start_origin: str = "",
        allow_consequential: bool = False,
        allow_canvas: bool = False,
        allow_open_tab: bool = False,
        check: dict[str, str] | None = None,
    ) -> str:
        """Create a running run. Requires a live lease for its endpoint and target."""
        endpoint = normalize_endpoint(endpoint)
        if planner_kind not in PLANNER_KINDS:
            raise StoreError(f"unknown planner kind {planner_kind!r}")
        if not (1 <= max_steps <= MAX_STEPS_LIMIT):
            raise StoreError(f"max_steps must be between 1 and {MAX_STEPS_LIMIT}")
        if lease.key != lease_key(endpoint, target_id):
            raise StoreError("lease does not belong to this endpoint and target")
        check_json = json.dumps(check, sort_keys=True) if check is not None else None
        self._begin()
        try:
            now = self._check_lease(lease, live=True)
            self._conn.execute(
                "INSERT INTO runs (id, goal, planner_kind, model_name, endpoint, target_id, start_origin, "
                "status, max_steps, step_timeout_ms, allow_consequential, allow_canvas, allow_open_tab, "
                "check_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    goal,
                    planner_kind,
                    model_name,
                    endpoint,
                    target_id,
                    start_origin,
                    max_steps,
                    step_timeout_ms,
                    int(allow_consequential),
                    int(allow_canvas),
                    int(allow_open_tab),
                    check_json,
                    now,
                ),
            )
            self._renew(lease, now)
            self._commit()
        except BaseException:
            self._rollback()
            raise
        return run_id

    def get_run(self, run_id: str) -> RunRecord:
        row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise StoreError(f"no run {run_id!r}")
        return _run_from_row(row)

    def list_runs(self, limit: int = 50) -> list[RunRecord]:
        if not (1 <= limit <= 1000):
            raise StoreError("limit must be between 1 and 1000")
        rows = self._conn.execute(
            "SELECT * FROM runs ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [_run_from_row(row) for row in rows]

    def steps(self, run_id: str) -> list[StepRecord]:
        rows = self._conn.execute(
            "SELECT * FROM steps WHERE run_id = ? ORDER BY sequence", (run_id,)
        ).fetchall()
        return [_step_from_row(row) for row in rows]

    def open_intent(self, run_id: str) -> StepRecord | None:
        row = self._conn.execute(
            "SELECT * FROM steps WHERE run_id = ? AND status = 'intent'", (run_id,)
        ).fetchone()
        return _step_from_row(row) if row is not None else None

    # ----- steps -----------------------------------------------------------------

    def begin_step(
        self,
        lease: Lease,
        run_id: str,
        action: dict[str, Any],
        *,
        actor_role: str = "planner",
        before_fingerprint: str | None = None,
        page_location: str | None = None,
    ) -> int:
        """Write an intent for the next step and renew the lease. Returns the sequence number.

        ``action`` must already be redacted: a ``text`` key is refused.
        """
        if actor_role not in ACTOR_ROLES:
            raise StoreError(f"unknown actor role {actor_role!r}")
        if "text" in action:
            raise StoreError("action holds raw typed text; redact it before storing")
        if before_fingerprint is not None and len(before_fingerprint) != 64:
            raise StoreError("a fingerprint is a 64 character SHA-256 hex digest")
        action_json = json.dumps(action, sort_keys=True, separators=(",", ":"))
        self._begin()
        try:
            now = self._check_lease(lease, live=True)
            run = self._conn.execute(
                "SELECT status, max_steps, endpoint, target_id FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if run is None:
                raise StoreError(f"no run {run_id!r}")
            self._check_run_lease(lease, run["endpoint"], run["target_id"])
            if run["status"] != "running":
                raise RunStateError(f"run {run_id} is {run['status']}, not running")
            if self._conn.execute(
                "SELECT 1 FROM steps WHERE run_id = ? AND status = 'intent'", (run_id,)
            ).fetchone():
                raise RunStateError(f"run {run_id} already has an open intent")
            count_row = self._conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(sequence), 0) FROM steps WHERE run_id = ?", (run_id,)
            ).fetchone()
            if int(count_row[0]) >= int(run["max_steps"]):
                raise LimitReachedError(f"run {run_id} reached max_steps={run['max_steps']}")
            sequence = int(count_row[1]) + 1
            self._conn.execute(
                "INSERT INTO steps (run_id, sequence, actor_role, action_json, status, fencing, started_at, "
                "before_fingerprint, page_location) VALUES (?, ?, ?, ?, 'intent', ?, ?, ?, ?)",
                (run_id, sequence, actor_role, action_json, lease.fencing, now, before_fingerprint, page_location),
            )
            self._renew(lease, now)
            self._commit()
        except BaseException:
            self._rollback()
            raise
        return sequence

    def finish_step(
        self,
        lease: Lease,
        run_id: str,
        sequence: int,
        status: str,
        *,
        error: str | None = None,
        after_fingerprint: str | None = None,
    ) -> None:
        """Write the result of an open intent: done, failed or unknown."""
        if status not in ("done", "failed", "unknown"):
            raise StepStateError(f"a finished step cannot be {status!r}")
        if error is not None and len(error) > 2000:
            error = error[:2000]
        self._begin()
        try:
            now = self._check_lease(lease, live=True)
            row = self._conn.execute(
                "SELECT s.status, s.fencing, s.started_at, r.endpoint, r.target_id "
                "FROM steps s JOIN runs r ON r.id = s.run_id WHERE s.run_id = ? AND s.sequence = ?",
                (run_id, sequence),
            ).fetchone()
            if row is None:
                raise StepStateError(f"no step {sequence} in run {run_id}")
            self._check_run_lease(lease, row["endpoint"], row["target_id"])
            if row["status"] != "intent":
                raise StepStateError(f"step {sequence} of run {run_id} is {row['status']}, not an open intent")
            if int(row["fencing"]) != lease.fencing:
                raise LeaseLostError(f"step {sequence} was written under another fencing number")
            self._conn.execute(
                "UPDATE steps SET status = ?, error = ?, after_fingerprint = ?, finished_at = ? "
                "WHERE run_id = ? AND sequence = ?",
                (status, error, after_fingerprint, _clamp(now, float(row["started_at"])), run_id, sequence),
            )
            self._renew(lease, now)
            self._commit()
        except BaseException:
            self._rollback()
            raise

    # ----- run completion --------------------------------------------------------

    def finish_run(self, lease: Lease, run_id: str, status: str, *, error: str | None = None) -> None:
        """Mark a run succeeded or failed and release the lease. No intent may be open."""
        if status not in ("succeeded", "failed"):
            raise RunStateError(f"finish_run takes succeeded or failed, not {status!r}")
        if error is not None and len(error) > 2000:
            error = error[:2000]
        self._begin()
        try:
            now = self._check_lease(lease, live=True)
            created = self._require_running(run_id, lease)
            if self._conn.execute(
                "SELECT 1 FROM steps WHERE run_id = ? AND status = 'intent'", (run_id,)
            ).fetchone():
                raise StepStateError(f"run {run_id} has an open intent; it cannot finish yet")
            finished = _clamp(now, created)
            self._conn.execute(
                "UPDATE runs SET status = ?, error = ?, finished_at = ? WHERE id = ?",
                (status, error, finished, run_id),
            )
            self._conn.execute("UPDATE leases SET expires_at = ? WHERE lease_key = ?", (finished, lease.key))
            self._commit()
        except BaseException:
            self._rollback()
            raise

    def interrupt_run(self, lease: Lease, run_id: str, *, reason: str) -> str:
        """Clean stop by the lease owner (for example Ctrl+C). Returns the new run status.

        An open intent becomes ``unknown`` and the run ``interrupted_unknown``; otherwise the
        run becomes ``interrupted``. The lease is released. Requires ownership, not liveness.
        """
        if len(reason) > 2000:
            reason = reason[:2000]
        self._begin()
        try:
            now = self._check_lease(lease, live=False)
            created = self._require_running(run_id, lease)
            now = _clamp(now, created)
            intent = self._conn.execute(
                "SELECT sequence, started_at FROM steps WHERE run_id = ? AND status = 'intent'", (run_id,)
            ).fetchone()
            if intent is not None:
                self._conn.execute(
                    "UPDATE steps SET status = 'unknown', error = ?, finished_at = ? WHERE run_id = ? AND sequence = ?",
                    (reason, _clamp(now, float(intent["started_at"])), run_id, int(intent["sequence"])),
                )
                new_status = "interrupted_unknown"
            else:
                new_status = "interrupted"
            self._conn.execute(
                "UPDATE runs SET status = ?, error = ?, finished_at = ? WHERE id = ?",
                (new_status, reason, now, run_id),
            )
            self._conn.execute("UPDATE leases SET expires_at = ? WHERE lease_key = ?", (now, lease.key))
            self._commit()
        except BaseException:
            self._rollback()
            raise
        return new_status

    def resume_run(self, lease: Lease, run_id: str, *, acknowledge_unknown: bool) -> RunRecord:
        """Set an interrupted run back to running under a live lease.

        An ``interrupted_unknown`` run needs acknowledge_unknown=True. Unknown steps stay
        unknown forever; they are only marked acknowledged.
        """
        self._begin()
        try:
            self._check_lease(lease, live=True)
            row = self._conn.execute("SELECT status, endpoint, target_id FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                raise StoreError(f"no run {run_id!r}")
            if lease.key != lease_key(row["endpoint"], row["target_id"]):
                raise StoreError("lease does not belong to this run's endpoint and target")
            status = row["status"]
            if status == "interrupted_unknown":
                if not acknowledge_unknown:
                    raise RunStateError(f"run {run_id} has an unknown step; pass acknowledge_unknown to continue")
                self._conn.execute(
                    "UPDATE steps SET acknowledged = 1 WHERE run_id = ? AND status = 'unknown'", (run_id,)
                )
            elif status != "interrupted":
                raise RunStateError(f"run {run_id} is {status}; only interrupted runs can resume")
            self._conn.execute(
                "UPDATE runs SET status = 'running', finished_at = NULL, error = NULL WHERE id = ?", (run_id,)
            )
            self._commit()
        except BaseException:
            self._rollback()
            raise
        return self.get_run(run_id)

    def _settle_one(self, run_id: str, now: float, reason: str) -> list[RecoveryChange]:
        """Inside a transaction: settle one running run whose worker is gone."""
        intent = self._conn.execute(
            "SELECT sequence, started_at FROM steps WHERE run_id = ? AND status = 'intent'", (run_id,)
        ).fetchone()
        created = float(self._conn.execute("SELECT created_at FROM runs WHERE id = ?", (run_id,)).fetchone()[0])
        if intent is not None:
            sequence = int(intent["sequence"])
            self._conn.execute(
                "UPDATE steps SET status = 'unknown', error = ?, finished_at = ? WHERE run_id = ? AND sequence = ?",
                (reason, _clamp(now, float(intent["started_at"])), run_id, sequence),
            )
            run_status = "interrupted_unknown"
            change = RecoveryChange(run_id, run_status, sequence, "unknown")
        else:
            run_status = "interrupted"
            change = RecoveryChange(run_id, run_status, None, None)
        self._conn.execute(
            "UPDATE runs SET status = ?, error = ?, finished_at = ? WHERE id = ?",
            (run_status, reason, _clamp(now, created), run_id),
        )
        return [change]

    def _require_running(self, run_id: str, lease: Lease | None = None) -> float:
        """Inside a transaction: the run must be running (and owned by lease if given). Returns its creation time."""
        row = self._conn.execute(
            "SELECT status, created_at, endpoint, target_id FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise StoreError(f"no run {run_id!r}")
        if lease is not None:
            self._check_run_lease(lease, row["endpoint"], row["target_id"])
        if row["status"] != "running":
            raise RunStateError(f"run {run_id} is {row['status']}, not running")
        return float(row["created_at"])

    # ----- recovery --------------------------------------------------------------

    def recover(self) -> list[RecoveryChange]:
        """Finish runs whose lease expired and whose worker is gone.

        A running run with an open intent: the intent becomes ``unknown`` and the run
        ``interrupted_unknown``. A running run without an open intent becomes ``interrupted``.
        Runs whose lease is still live are left alone.
        """
        changes: list[RecoveryChange] = []
        self._begin()
        try:
            now = self._now()
            runs = self._conn.execute(
                "SELECT id, endpoint, target_id FROM runs WHERE status = 'running' ORDER BY created_at, id"
            ).fetchall()
            for run in runs:
                lease_row = self._conn.execute(
                    "SELECT expires_at FROM leases WHERE lease_key = ?",
                    (lease_key(run["endpoint"], run["target_id"]),),
                ).fetchone()
                if lease_row is not None and float(lease_row["expires_at"]) > now:
                    continue
                changes.extend(self._settle_one(run["id"], now, "worker lost its lease; recovered from store"))
            self._commit()
        except BaseException:
            self._rollback()
            raise
        return changes

    # ----- drift and fallback ----------------------------------------------------

    def record_drift(self, lease: Lease, run_id: str, reason: str) -> None:
        """Record why a replay stopped or switched to a fallback model. Requires a live lease."""
        self._begin()
        try:
            self._check_lease(lease, live=True)
            self._require_running(run_id, lease)
            self._conn.execute("UPDATE runs SET drift_reason = ? WHERE id = ?", (reason[:500], run_id))
            self._commit()
        except BaseException:
            self._rollback()
            raise

    def record_fallback(self, lease: Lease, run_id: str, model: str) -> None:
        """Record that a model continued a replay after drift. Requires a live lease."""
        self._begin()
        try:
            self._check_lease(lease, live=True)
            self._require_running(run_id, lease)
            self._conn.execute("UPDATE runs SET fallback_model = ? WHERE id = ?", (model[:200], run_id))
            self._commit()
        except BaseException:
            self._rollback()
            raise

    # ----- traces ----------------------------------------------------------------

    def create_trace(
        self,
        trace_id: str,
        source_run_id: str,
        *,
        param_names: Mapping[int, str] | None = None,
    ) -> str:
        """Save a trace from a succeeded run. Read from the store, never from the caller.

        Every step of the run must be done. The final ``done`` step is not part of the trace.
        Every other step must target a selector and carry its before-fingerprint and page
        location. A typed step keeps only a parameter name: ``param_names`` maps its sequence
        number to that name, because the typed text itself was never stored.
        """
        names = dict(param_names or {})
        self._begin()
        try:
            run = self._conn.execute(
                "SELECT status, goal, check_json FROM runs WHERE id = ?", (source_run_id,)
            ).fetchone()
            if run is None:
                raise StoreError(f"no run {source_run_id!r}")
            if run["status"] != "succeeded":
                raise RunStateError("only a succeeded run can become a trace")
            rows = self._conn.execute(
                "SELECT sequence, action_json, status, before_fingerprint, page_location FROM steps "
                "WHERE run_id = ? ORDER BY sequence",
                (source_run_id,),
            ).fetchall()
            if not rows or any(r["status"] != "done" for r in rows):
                raise RunStateError("every step of the run must be done to make a trace")
            if json.loads(rows[-1]["action_json"]).get("kind") != "done":
                raise RunStateError("the run must end with its done step")
            body = rows[:-1]
            if len(body) > MAX_TRACE_STEPS:
                raise StoreError(f"a trace holds at most {MAX_TRACE_STEPS} steps")
            trace_steps: list[tuple[int, dict[str, Any], str, str]] = []
            for row in body:
                action = json.loads(row["action_json"])
                kind = action.get("kind")
                target = action.get("target")
                if kind not in ("click", "double_click", "type", "keypress", "scroll", "move"):
                    raise StoreError(f"step {row['sequence']} ({kind}) cannot be replayed from a trace")
                if not isinstance(target, dict) or "selector" not in target:
                    raise StoreError(f"step {row['sequence']} has no selector; only selector steps can be traced")
                if row["before_fingerprint"] is None or row["page_location"] is None:
                    raise StoreError(f"step {row['sequence']} has no fingerprint; the run cannot be traced")
                if kind == "type":
                    name = names.get(int(row["sequence"]))
                    if not name or not _PARAM_RE.match(name):
                        raise StoreError(f"typed step {row['sequence']} needs a parameter name (letters, digits, _)")
                    action.pop("text_length", None)
                    action["param"] = name
                trace_steps.append((int(row["sequence"]), action, str(row["before_fingerprint"]), str(row["page_location"])))
            self._conn.execute(
                "INSERT INTO traces (id, source_run_id, goal, check_json, created_at) VALUES (?, ?, ?, ?, ?)",
                (trace_id, source_run_id, run["goal"], run["check_json"], self._now()),
            )
            for sequence, action, fingerprint, location in trace_steps:
                self._conn.execute(
                    "INSERT INTO trace_steps (trace_id, sequence, action_json, fingerprint, page_location) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (trace_id, sequence, json.dumps(action, sort_keys=True, separators=(",", ":")), fingerprint, location),
                )
            self._commit()
        except BaseException:
            self._rollback()
            raise
        return trace_id

    def get_trace(self, trace_id: str) -> TraceRecord:
        head = self._conn.execute("SELECT goal, check_json FROM traces WHERE id = ?", (trace_id,)).fetchone()
        if head is None:
            raise StoreError(f"no trace {trace_id!r}")
        rows = self._conn.execute(
            "SELECT sequence, action_json, fingerprint, page_location FROM trace_steps "
            "WHERE trace_id = ? ORDER BY sequence",
            (trace_id,),
        ).fetchall()
        steps = [
            TraceStepInput(int(r["sequence"]), json.loads(r["action_json"]), str(r["fingerprint"]), str(r["page_location"]))
            for r in rows
        ]
        check = json.loads(head["check_json"]) if head["check_json"] else None
        return TraceRecord(id=trace_id, goal=str(head["goal"]), check=check, steps=steps)

    def list_traces(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT t.id, t.goal, t.source_run_id, t.created_at, COUNT(s.sequence) AS steps "
            "FROM traces t LEFT JOIN trace_steps s ON s.trace_id = t.id "
            "GROUP BY t.id ORDER BY t.created_at, t.id"
        ).fetchall()
        return [
            {"id": r["id"], "goal": r["goal"], "source_run_id": r["source_run_id"],
             "created_at": float(r["created_at"]), "steps": int(r["steps"])}
            for r in rows
        ]

    # ----- benchmark -------------------------------------------------------------

    def create_bench_run(self, bench_run_id: str, *, planner_label: str = "scripted") -> str:
        self._begin()
        try:
            self._conn.execute(
                "INSERT INTO bench_runs (id, planner_label, created_at) VALUES (?, ?, ?)",
                (bench_run_id, planner_label, self._now()),
            )
            self._commit()
        except BaseException:
            self._rollback()
            raise
        return bench_run_id

    def finish_bench_run(self, bench_run_id: str) -> None:
        self._begin()
        try:
            self._conn.execute(
                "UPDATE bench_runs SET finished_at = ? WHERE id = ?", (self._now(), bench_run_id)
            )
            self._commit()
        except BaseException:
            self._rollback()
            raise

    def record_bench_result(
        self,
        bench_run_id: str,
        *,
        task: str,
        mode: str,
        attempt: int,
        success: bool,
        steps: int,
        planner_calls: int,
        duration_ms: float,
        detail: str | None = None,
    ) -> None:
        self._begin()
        try:
            self._conn.execute(
                "INSERT INTO bench_results (bench_run_id, task, mode, attempt, success, steps, planner_calls, "
                "duration_ms, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (bench_run_id, task, mode, attempt, int(success), steps, planner_calls, duration_ms, detail),
            )
            self._commit()
        except BaseException:
            self._rollback()
            raise

    def bench_results(self, bench_run_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT task, mode, attempt, success, steps, planner_calls, duration_ms, detail "
            "FROM bench_results WHERE bench_run_id = ? ORDER BY task, mode, attempt",
            (bench_run_id,),
        ).fetchall()
        return [
            {
                "task": r["task"],
                "mode": r["mode"],
                "attempt": int(r["attempt"]),
                "success": bool(r["success"]),
                "steps": int(r["steps"]),
                "planner_calls": int(r["planner_calls"]),
                "duration_ms": float(r["duration_ms"]),
                "detail": r["detail"],
            }
            for r in rows
        ]


def _run_from_row(row: sqlite3.Row) -> RunRecord:
    check = json.loads(row["check_json"]) if row["check_json"] else None
    return RunRecord(
        id=row["id"],
        goal=row["goal"],
        planner_kind=row["planner_kind"],
        model_name=row["model_name"],
        endpoint=row["endpoint"],
        target_id=row["target_id"],
        start_origin=row["start_origin"],
        status=row["status"],
        max_steps=int(row["max_steps"]),
        step_timeout_ms=int(row["step_timeout_ms"]),
        allow_consequential=bool(row["allow_consequential"]),
        allow_canvas=bool(row["allow_canvas"]),
        allow_open_tab=bool(row["allow_open_tab"]),
        check=check,
        created_at=float(row["created_at"]),
        finished_at=float(row["finished_at"]) if row["finished_at"] is not None else None,
        error=row["error"],
        fallback_model=row["fallback_model"],
        drift_reason=row["drift_reason"],
    )


def _step_from_row(row: sqlite3.Row) -> StepRecord:
    return StepRecord(
        run_id=row["run_id"],
        sequence=int(row["sequence"]),
        actor_role=row["actor_role"],
        action=json.loads(row["action_json"]),
        status=row["status"],
        fencing=int(row["fencing"]),
        before_fingerprint=row["before_fingerprint"],
        after_fingerprint=row["after_fingerprint"],
        page_location=row["page_location"],
        error=row["error"],
        acknowledged=bool(row["acknowledged"]),
        started_at=float(row["started_at"]),
        finished_at=float(row["finished_at"]) if row["finished_at"] is not None else None,
    )
