import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

from tracing.recorder import PayloadRecorder
from tracing.store import write_span_rows, write_trace


class ForensicsExporter(SpanExporter):
    def __init__(
        self, db_conn: sqlite3.Connection, traces_dir: Path, recorder: PayloadRecorder
    ) -> None:
        self._db = db_conn
        self._dir = Path(traces_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._recorder = recorder
        self._buffers: dict[str, list[dict[str, Any]]] = {}

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        for span in spans:
            ctx = span.get_span_context()
            # exported spans have ended, so context and both timestamps are set
            assert ctx is not None and span.start_time is not None and span.end_time is not None
            trace_id = format(ctx.trace_id, "032x")
            payload = self._recorder.pop(ctx.span_id)
            record = {
                "span_id": format(ctx.span_id, "016x"),
                "trace_id": trace_id,
                "step": span.name,
                "status": "error" if span.status.status_code.name == "ERROR" else "ok",
                "latency_ms": (span.end_time - span.start_time) / 1e6,
                "started_at": datetime.fromtimestamp(
                    span.start_time / 1e9, tz=UTC
                ).isoformat(),
                "error": payload.get("error"),
                "tokens_in": payload.get("tokens_in"),
                "tokens_out": payload.get("tokens_out"),
                "confidence": payload.get("confidence"),
                "input": payload.get("input"),
                "output": payload.get("output"),
                "prompt": payload.get("prompt"),
                "raw_response": payload.get("raw_response"),
            }
            self._buffers.setdefault(trace_id, []).append(record)
            write_span_rows(self._db, trace_id, [record])
            if span.parent is None:
                self._flush_trace(trace_id, record)
        self._db.commit()
        return SpanExportResult.SUCCESS

    def _flush_trace(self, trace_id: str, root_record: dict[str, Any]) -> None:
        root_input = root_record.get("input") or {}
        doc_id = root_input.get("doc_id") if isinstance(root_input, dict) else None
        write_trace(self._db, self._dir, trace_id, self._buffers.pop(trace_id), doc_id)

    def shutdown(self) -> None:
        pass
