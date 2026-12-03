"""Stage ingested spans in SQLite and rebuild the trace documents they belong to."""

import json
import sqlite3
import threading
from pathlib import Path

from ingest.config import IngestConfig
from ingest.mapping import build_records
from ingest.otlp import RawSpan
from tracing.store import write_span_rows, write_trace

# FastAPI serves requests from a thread pool on one SQLite connection
_LOCK = threading.Lock()


def ingest_spans(
    conn: sqlite3.Connection, traces_dir: Path, spans: list[RawSpan], cfg: IngestConfig
) -> list[str]:
    """Store spans (upsert by trace and span id), rebuild touched traces.

    Returns one message per span rejected by the per-trace cap.
    """
    rejected: list[str] = []
    with _LOCK:
        known: dict[str, set[str]] = {}
        kept: list[RawSpan] = []
        for span in spans:
            ids = known.get(span.trace_id)
            if ids is None:
                ids = known[span.trace_id] = {r[0] for r in conn.execute(
                    "SELECT span_id FROM otlp_spans WHERE trace_id=?", (span.trace_id,))}
            if span.span_id not in ids and len(ids) >= cfg.max_spans_per_trace:
                rejected.append(f"span {span.span_id}: trace {span.trace_id} is over "
                                f"max_spans_per_trace ({cfg.max_spans_per_trace})")
                continue
            ids.add(span.span_id)
            kept.append(span)
        conn.executemany(
            "INSERT OR REPLACE INTO otlp_spans (trace_id, span_id, parent_span_id, name,"
            " start_ns, end_ns, error, error_message, attributes) VALUES (?,?,?,?,?,?,?,?,?)",
            [(s.trace_id, s.span_id, s.parent_span_id, s.name, s.start_ns, s.end_ns,
              int(s.error), s.error_message, json.dumps(s.attributes)) for s in kept])
        for trace_id in dict.fromkeys(s.trace_id for s in kept):
            _rebuild(conn, traces_dir, trace_id, cfg)
        conn.commit()
    return rejected


def _rebuild(conn: sqlite3.Connection, traces_dir: Path, trace_id: str, cfg: IngestConfig) -> None:
    spans = [
        RawSpan(trace_id=trace_id, span_id=r["span_id"], parent_span_id=r["parent_span_id"],
                name=r["name"], start_ns=r["start_ns"], end_ns=r["end_ns"],
                error=bool(r["error"]), error_message=r["error_message"],
                attributes=json.loads(r["attributes"]))
        for r in conn.execute("SELECT * FROM otlp_spans WHERE trace_id=?", (trace_id,))]
    records = build_records(spans, cfg.steps)
    if not records:
        return
    write_trace(conn, traces_dir, trace_id, records, doc_id=None)
    conn.execute("DELETE FROM spans WHERE trace_id=?", (trace_id,))  # mapping may change
    write_span_rows(conn, trace_id, records)
