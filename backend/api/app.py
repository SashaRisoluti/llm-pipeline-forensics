import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from evals.runner import run_evals
from evals.store import EvalCase, create_case
from forensics.engine import diagnose
from forensics.judge import JudgeConfig, JudgeSession, load_judge_config
from ingest.api import make_router
from ingest.config import IngestConfig, load_config
from pipeline.llm import LLMProvider, SpendingCapReached, make_provider
from pipeline.models import Diagnosis
from pipeline.orchestrator import run_pipeline
from tracing.exporter import ForensicsExporter
from tracing.recorder import PayloadRecorder
from tracing.setup import build_tracer
from tracing.store import connect


class RunRequest(BaseModel):
    text: str
    doc_id: str


class EvalCreateRequest(BaseModel):
    trace_id: str
    corrected_output: dict[str, Any]


def _now() -> str:
    return datetime.now(UTC).isoformat()


def create_app(
    data_dir: Path, llm: LLMProvider | None = None, ingest_config: IngestConfig | None = None,
    judge_config: JudgeConfig | None = None,
) -> FastAPI:
    data_dir = Path(data_dir)
    conn = connect(data_dir / "forensics.db")
    recorder = PayloadRecorder()
    tracer = build_tracer(ForensicsExporter(conn, data_dir / "traces", recorder))
    evals_dir = data_dir / "evals"
    config_path = os.environ.get("FORENSICS_INGEST_CONFIG")
    config_file = Path(config_path) if config_path else None
    judge_cfg = judge_config or load_judge_config(config_file)
    judge_name = os.environ.get("JUDGE_PROVIDER") or judge_cfg.provider
    judge_model = os.environ.get("JUDGE_MODEL") or judge_cfg.model
    provider_label = judge_name or ("injected" if llm else os.environ.get("LLM_PROVIDER", "gemini"))
    if llm is None:
        llm = make_provider()
    # the judge may run on another provider than the pipeline under test
    judge_llm = make_provider(judge_name, judge_model) if judge_name else llm
    model_label = (judge_model or getattr(judge_llm, "_model", None)
                   or getattr(judge_llm, "_deployment", None) or "unknown")
    # fail at startup, not on the first flag, if a cap is set for an unpriced model
    JudgeSession(judge_llm, conn, judge_cfg, provider=provider_label, model=model_label,
                 trace_id="")
    if ingest_config is None:
        ingest_config = load_config(config_file)

    app = FastAPI(title="Failure Forensics")
    app.add_middleware(CORSMiddleware, allow_origins=["*"],
                       allow_methods=["*"], allow_headers=["*"])
    app.include_router(make_router(conn, data_dir / "traces", ingest_config))

    def load_trace(trace_id: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT json_path FROM traces WHERE trace_id=?", (trace_id,)).fetchone()
        if row is None:
            raise HTTPException(404, f"trace {trace_id} not found")
        doc: dict[str, Any] = json.loads(Path(row["json_path"]).read_text(encoding="utf-8"))
        return doc

    @app.post("/api/runs")
    def run(req: RunRequest) -> dict[str, str]:
        trace_id = run_pipeline(req.text, req.doc_id, llm, tracer, recorder)
        return {"trace_id": trace_id}

    @app.get("/api/traces")
    def list_traces(status: str | None = None, flagged: bool | None = None,
                     root_cause_step: str | None = None) -> list[dict[str, Any]]:
        sql = ("SELECT t.trace_id, t.doc_id, t.created_at, t.status, t.flagged, "
               "d.root_cause_step, d.category FROM traces t "
               "LEFT JOIN diagnoses d ON d.trace_id = t.trace_id")
        conditions = []
        params: list[Any] = []
        if status is not None:
            conditions.append("t.status=?")
            params.append(status)
        if flagged is not None:
            conditions.append("t.flagged=?")
            params.append(int(flagged))
        if root_cause_step is not None:
            conditions.append("d.root_cause_step=?")
            params.append(root_cause_step)
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY t.created_at DESC"
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    @app.get("/api/traces/{trace_id}")
    def get_trace(trace_id: str) -> dict[str, Any]:
        return load_trace(trace_id)

    @app.post("/api/traces/{trace_id}/flag")
    def flag(trace_id: str) -> dict[str, Any]:
        trace_doc = load_trace(trace_id)
        if all(s["step"] == "pipeline" for s in trace_doc["spans"]):
            raise HTTPException(409, "trace has no steps to judge; check the span-to-step rules")
        judge = JudgeSession(judge_llm, conn, judge_cfg, provider=provider_label,
                             model=model_label, trace_id=trace_id)
        try:
            judge.check_cap()  # no tokens spent on a diagnosis that cannot start
            diagnosis = diagnose(trace_doc, judge)
        except SpendingCapReached as exc:
            raise HTTPException(429, str(exc)) from exc
        diagnosis = diagnosis.model_copy(update=judge.usage())
        conn.execute(
            "INSERT OR REPLACE INTO diagnoses "
            "(trace_id, root_cause_step, category, created_at, json) VALUES (?,?,?,?,?)",
            (trace_id, diagnosis.root_cause_step, diagnosis.category.value,
             _now(), diagnosis.model_dump_json()),
        )
        conn.execute("UPDATE traces SET flagged=1 WHERE trace_id=?", (trace_id,))
        conn.commit()
        return diagnosis.model_dump()

    @app.get("/api/traces/{trace_id}/diagnosis")
    def get_diagnosis(trace_id: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT json FROM diagnoses WHERE trace_id=?", (trace_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "no diagnosis; flag the trace first")
        diagnosis: dict[str, Any] = json.loads(row["json"])
        return diagnosis

    @app.post("/api/evals")
    def create_eval(req: EvalCreateRequest) -> dict[str, Any]:
        row = conn.execute(
            "SELECT json FROM diagnoses WHERE trace_id=?", (req.trace_id,)).fetchone()
        if row is None:
            raise HTTPException(409, "flag and diagnose the trace before creating an eval")
        diagnosis = Diagnosis.model_validate_json(row["json"])
        trace_doc = load_trace(req.trace_id)
        span = next(s for s in trace_doc["spans"]
                    if s["step"] == diagnosis.root_cause_step)
        case = EvalCase(
            case_id=f"case-{req.trace_id[:12]}",
            trace_id=req.trace_id,
            failing_step=diagnosis.root_cause_step,
            category=diagnosis.category,
            original_input=span["input"],
            bad_output=span["output"] or {},
            corrected_output=req.corrected_output,
        )
        create_case(conn, evals_dir, case, created_at=_now())
        return case.model_dump()

    @app.get("/api/evals")
    def list_evals(trace_id: str | None = None) -> list[dict[str, Any]]:
        sql = ("SELECT case_id, trace_id, failing_step, category, created_at "
               "FROM eval_cases")
        params: tuple[str, ...] = ()
        if trace_id:
            sql += " WHERE trace_id=?"
            params = (trace_id,)
        return [dict(r) for r in conn.execute(sql + " ORDER BY created_at", params)]

    @app.post("/api/evals/run")
    def run_eval_dataset() -> list[dict[str, Any]]:
        return run_evals(conn, evals_dir, llm, run_at=_now())

    @app.get("/api/stats")
    def stats() -> dict[str, Any]:
        failure_types = [
            {"category": r["category"], "count": r["c"]}
            for r in conn.execute(
                "SELECT category, COUNT(*) c FROM diagnoses GROUP BY category "
                "ORDER BY c DESC")]
        failures_per_step = [
            {"step": r["root_cause_step"], "count": r["c"]}
            for r in conn.execute(
                "SELECT root_cause_step, COUNT(*) c FROM diagnoses "
                "GROUP BY root_cause_step ORDER BY c DESC")]
        rate_over_time = [
            {"day": r["day"], "total": r["total"], "flagged": r["flagged"]}
            for r in conn.execute(
                "SELECT substr(created_at, 1, 10) day, COUNT(*) total, "
                "SUM(flagged) flagged FROM traces GROUP BY day ORDER BY day")]
        eval_trend = [
            {"run_at": r["run_at"], "total": r["total"], "passed": r["passed"]}
            for r in conn.execute(
                "SELECT run_at, COUNT(*) total, SUM(passed) passed "
                "FROM eval_results GROUP BY run_at ORDER BY run_at")]
        return {"failure_types": failure_types,
                "failures_per_step": failures_per_step,
                "rate_over_time": rate_over_time,
                "eval_trend": eval_trend}

    return app


def create_default_app() -> FastAPI:
    """uvicorn api.app:create_default_app --factory"""
    default = Path(__file__).resolve().parents[2] / "data"
    return create_app(Path(os.environ.get("DATA_DIR", str(default))))
