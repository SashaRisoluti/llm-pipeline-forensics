import json
import sqlite3
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS traces (
    trace_id TEXT PRIMARY KEY,
    doc_id TEXT,
    created_at TEXT,
    status TEXT,
    flagged INTEGER NOT NULL DEFAULT 0,
    json_path TEXT
);
CREATE TABLE IF NOT EXISTS spans (
    span_id TEXT PRIMARY KEY,
    trace_id TEXT,
    step TEXT,
    status TEXT,
    latency_ms REAL,
    tokens_in INTEGER,
    tokens_out INTEGER,
    confidence INTEGER,
    error TEXT,
    started_at TEXT
);
CREATE TABLE IF NOT EXISTS diagnoses (
    trace_id TEXT PRIMARY KEY,
    root_cause_step TEXT,
    category TEXT,
    created_at TEXT,
    json TEXT
);
CREATE TABLE IF NOT EXISTS eval_cases (
    case_id TEXT PRIMARY KEY,
    trace_id TEXT,
    failing_step TEXT,
    category TEXT,
    created_at TEXT,
    json_path TEXT
);
CREATE TABLE IF NOT EXISTS otlp_spans (
    trace_id TEXT NOT NULL,
    span_id TEXT NOT NULL,
    parent_span_id TEXT,
    name TEXT,
    start_ns INTEGER,
    end_ns INTEGER,
    error INTEGER,
    error_message TEXT,
    attributes TEXT,
    PRIMARY KEY (trace_id, span_id)
);
CREATE TABLE IF NOT EXISTS judge_usage (
    at TEXT NOT NULL,
    trace_id TEXT,
    provider TEXT,
    model TEXT,
    tokens_in INTEGER,
    tokens_out INTEGER,
    cost_usd REAL,
    cached INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS judge_cache (
    key TEXT PRIMARY KEY,
    verdict TEXT NOT NULL,
    tokens_in INTEGER,
    tokens_out INTEGER
);
CREATE TABLE IF NOT EXISTS eval_results (
    run_at TEXT,
    case_id TEXT,
    passed INTEGER,
    score INTEGER
);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def write_span_rows(conn: sqlite3.Connection, trace_id: str, records: list[dict[str, Any]]) -> None:
    conn.executemany(
        "INSERT OR REPLACE INTO spans "
        "(span_id, trace_id, step, status, latency_ms, tokens_in, tokens_out,"
        " confidence, error, started_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        [(r["span_id"], trace_id, r["step"], r["status"], r.get("latency_ms"),
          r.get("tokens_in"), r.get("tokens_out"), r.get("confidence"), r.get("error"),
          r["started_at"]) for r in records],
    )


def write_trace(
    conn: sqlite3.Connection, traces_dir: Path, trace_id: str,
    spans: list[dict[str, Any]], doc_id: str | None,
) -> None:
    """Write the trace JSON file and its `traces` row. Rewriting a trace keeps its flag."""
    spans = sorted(spans, key=lambda s: s["started_at"])
    status = "error" if any(s["status"] == "error" for s in spans) else "ok"
    path = traces_dir / f"{trace_id}.json"
    path.write_text(json.dumps({
        "trace_id": trace_id,
        "doc_id": doc_id,
        "created_at": spans[0]["started_at"],
        "status": status,
        "spans": spans,
    }, indent=2, default=str), encoding="utf-8")
    conn.execute(
        "INSERT INTO traces (trace_id, doc_id, created_at, status, flagged, json_path) "
        "VALUES (?,?,?,?,0,?) ON CONFLICT(trace_id) DO UPDATE SET doc_id=excluded.doc_id, "
        "created_at=excluded.created_at, status=excluded.status, json_path=excluded.json_path",
        (trace_id, doc_id, spans[0]["started_at"], status, str(path)),
    )
