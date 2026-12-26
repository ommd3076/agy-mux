-- agy-mux schema version 1.
-- Every connection runs: PRAGMA journal_mode=WAL, foreign_keys=ON, synchronous=FULL, busy_timeout=5000.

CREATE TABLE runs (
    id                  TEXT PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 64),
    goal                TEXT NOT NULL CHECK (length(goal) BETWEEN 1 AND 4000),
    planner_kind        TEXT NOT NULL CHECK (planner_kind IN ('gemini', 'openai', 'scripted', 'replay')),
    model_name          TEXT NOT NULL DEFAULT '' CHECK (length(model_name) <= 200),
    endpoint            TEXT NOT NULL CHECK (length(endpoint) BETWEEN 1 AND 300),
    target_id           TEXT NOT NULL CHECK (length(target_id) BETWEEN 1 AND 200),
    start_origin        TEXT NOT NULL DEFAULT '' CHECK (length(start_origin) <= 300),
    status              TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed', 'interrupted', 'interrupted_unknown')),
    max_steps           INTEGER NOT NULL CHECK (max_steps BETWEEN 1 AND 100),
    step_timeout_ms     INTEGER NOT NULL CHECK (step_timeout_ms BETWEEN 1000 AND 600000),
    allow_consequential INTEGER NOT NULL DEFAULT 0 CHECK (allow_consequential IN (0, 1)),
    allow_canvas        INTEGER NOT NULL DEFAULT 0 CHECK (allow_canvas IN (0, 1)),
    allow_open_tab      INTEGER NOT NULL DEFAULT 0 CHECK (allow_open_tab IN (0, 1)),
    check_json          TEXT CHECK (check_json IS NULL OR json_valid(check_json)),
    fallback_model      TEXT CHECK (fallback_model IS NULL OR length(fallback_model) <= 200),
    drift_reason        TEXT CHECK (drift_reason IS NULL OR length(drift_reason) <= 500),
    created_at          REAL NOT NULL,
    finished_at         REAL,
    error               TEXT CHECK (error IS NULL OR length(error) <= 2000),
    CHECK (finished_at IS NULL OR finished_at >= created_at)
);

CREATE TABLE leases (
    lease_key   TEXT PRIMARY KEY CHECK (length(lease_key) BETWEEN 1 AND 600),
    owner       TEXT NOT NULL CHECK (length(owner) BETWEEN 1 AND 200),
    fencing     INTEGER NOT NULL CHECK (fencing >= 1),
    expires_at  REAL NOT NULL
);

CREATE TABLE steps (
    run_id              TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    sequence            INTEGER NOT NULL CHECK (sequence >= 1),
    actor_role          TEXT NOT NULL CHECK (actor_role IN ('planner', 'executor', 'critic', 'replay')),
    action_json         TEXT NOT NULL CHECK (json_valid(action_json)),
    status              TEXT NOT NULL CHECK (status IN ('intent', 'done', 'failed', 'unknown')),
    fencing             INTEGER NOT NULL CHECK (fencing >= 1),
    before_fingerprint  TEXT CHECK (before_fingerprint IS NULL OR length(before_fingerprint) = 64),
    page_location       TEXT CHECK (page_location IS NULL OR length(page_location) <= 600),
    after_fingerprint   TEXT CHECK (after_fingerprint IS NULL OR length(after_fingerprint) = 64),
    error               TEXT CHECK (error IS NULL OR length(error) <= 2000),
    acknowledged        INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1)),
    started_at          REAL NOT NULL,
    finished_at         REAL,
    PRIMARY KEY (run_id, sequence),
    UNIQUE (run_id, sequence),
    CHECK (finished_at IS NULL OR finished_at >= started_at),
    CHECK ((status = 'intent') = (finished_at IS NULL)),
    CHECK (acknowledged = 0 OR status = 'unknown')
);

-- At most one open intent per run.
CREATE UNIQUE INDEX steps_one_open_intent ON steps (run_id) WHERE status = 'intent';

CREATE TABLE traces (
    id              TEXT PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 64),
    source_run_id   TEXT NOT NULL REFERENCES runs(id),
    goal            TEXT NOT NULL CHECK (length(goal) BETWEEN 1 AND 4000),
    check_json      TEXT CHECK (check_json IS NULL OR json_valid(check_json)),
    created_at      REAL NOT NULL
);

CREATE TABLE trace_steps (
    trace_id        TEXT NOT NULL REFERENCES traces(id) ON DELETE CASCADE,
    sequence        INTEGER NOT NULL CHECK (sequence >= 1),
    action_json    TEXT NOT NULL CHECK (json_valid(action_json)),
    fingerprint     TEXT NOT NULL CHECK (length(fingerprint) = 64),
    page_location   TEXT NOT NULL CHECK (length(page_location) <= 600),
    PRIMARY KEY (trace_id, sequence)
);

CREATE TABLE bench_runs (
    id              TEXT PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 64),
    planner_label   TEXT NOT NULL CHECK (planner_label = 'scripted'),
    created_at      REAL NOT NULL,
    finished_at     REAL
);

CREATE TABLE bench_results (
    bench_run_id    TEXT NOT NULL REFERENCES bench_runs(id) ON DELETE CASCADE,
    task            TEXT NOT NULL CHECK (length(task) BETWEEN 1 AND 100),
    mode            TEXT NOT NULL CHECK (mode IN ('cold', 'replay')),
    attempt         INTEGER NOT NULL CHECK (attempt >= 1),
    success         INTEGER NOT NULL CHECK (success IN (0, 1)),
    steps           INTEGER NOT NULL CHECK (steps >= 0),
    planner_calls   INTEGER NOT NULL CHECK (planner_calls >= 0),
    duration_ms     REAL NOT NULL CHECK (duration_ms >= 0),
    detail          TEXT CHECK (detail IS NULL OR length(detail) <= 500),
    PRIMARY KEY (bench_run_id, task, mode, attempt)
);
