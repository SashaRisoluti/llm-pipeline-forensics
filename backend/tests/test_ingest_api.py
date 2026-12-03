import gzip
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse

from api.app import create_app
from forensics.engine import CategoryVerdict, JudgeVerdict
from ingest.config import IngestConfig
from pipeline.models import FailureCategory
from tests.conftest import MockLLM
from tests.otlp_fixtures import fixture_bytes, fixture_spans, request_with

PROTOBUF = {"Content-Type": "application/x-protobuf"}


def make_client(tmp_path: Path, **cfg: Any) -> tuple[TestClient, MockLLM]:
    llm = MockLLM()
    app = create_app(tmp_path / "data", llm=llm, ingest_config=IngestConfig(**cfg))
    return TestClient(app), llm


@pytest.fixture
def client(tmp_path: Path) -> tuple[TestClient, MockLLM]:
    return make_client(tmp_path)


def post(client: TestClient, body: bytes, **headers: str) -> Any:
    return client.post("/v1/traces", content=body, headers={**PROTOBUF, **headers})


def trace_id_of(name: str) -> str:
    return fixture_spans(name)[0].trace_id.hex()


def steps(client: TestClient, trace_id: str) -> list[str]:
    return [s["step"] for s in client.get(f"/api/traces/{trace_id}").json()["spans"]]


def test_protobuf_ingest_creates_trace(client: tuple[TestClient, MockLLM]) -> None:
    c, _ = client
    resp = post(c, fixture_bytes("langchain_rag.pb"))
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/x-protobuf"
    assert not ExportTraceServiceResponse.FromString(resp.content).HasField("partial_success")
    trace_id = trace_id_of("langchain_rag")
    assert [t["trace_id"] for t in c.get("/api/traces").json()] == [trace_id]
    assert steps(c, trace_id) == ["pipeline", "RunnableParallel<context,question>",
                                  "ChatPromptTemplate", "FakeListChatModel", "StrOutputParser"]


def test_json_ingest(client: tuple[TestClient, MockLLM]) -> None:
    c, _ = client
    resp = c.post("/v1/traces", content=fixture_bytes("langchain_rag.json"),
                  headers={"Content-Type": "application/json"})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/json"
    assert resp.json() == {}
    assert len(steps(c, trace_id_of("langchain_rag"))) == 5


def test_gzip_body(client: tuple[TestClient, MockLLM]) -> None:
    c, _ = client
    resp = post(c, gzip.compress(fixture_bytes("openai_pipeline.pb")), **{
        "Content-Encoding": "gzip"})
    assert resp.status_code == 200
    assert steps(c, trace_id_of("openai_pipeline")) == ["pipeline", "extract", "summarize"]


def test_default_content_policy_truncates(tmp_path: Path) -> None:
    c, _ = make_client(tmp_path, truncate_chars=12)
    post(c, fixture_bytes("langchain_rag.pb"))
    llm = c.get(f"/api/traces/{trace_id_of('langchain_rag')}").json()["spans"][3]
    assert llm["raw_response"] == "The invoice …[truncated]"


def test_oversized_body_is_rejected(tmp_path: Path) -> None:
    c, _ = make_client(tmp_path, max_body_bytes=1000)
    assert post(c, fixture_bytes("langchain_rag.pb")).status_code == 413


def test_oversized_streamed_body_is_rejected(tmp_path: Path) -> None:
    c, _ = make_client(tmp_path, max_body_bytes=1000)
    body = fixture_bytes("langchain_rag.pb")

    def chunks() -> Iterator[bytes]:  # no Content-Length: chunked transfer
        yield from (body[i:i + 500] for i in range(0, len(body), 500))

    assert post(c, chunks()).status_code == 413  # type: ignore[arg-type]


def test_gzip_bomb_is_rejected(tmp_path: Path) -> None:
    c, _ = make_client(tmp_path, max_body_bytes=10_000)
    bomb = gzip.compress(bytes(1_000_000))
    assert len(bomb) < 10_000
    assert post(c, bomb, **{"Content-Encoding": "gzip"}).status_code == 413


@pytest.mark.parametrize(("body", "headers", "status"), [
    (b"x", {"Content-Type": "text/plain"}, 415),
    (b"x", {"Content-Encoding": "br"}, 415),
    (b"\x0a\xff", {}, 400),
    (b"not gzip", {"Content-Encoding": "gzip"}, 400),
])
def test_bad_requests(client: tuple[TestClient, MockLLM], body: bytes,
                      headers: dict[str, str], status: int) -> None:
    c, _ = client
    assert post(c, body, **headers).status_code == status


def test_batches_out_of_order_give_the_same_trace(tmp_path: Path) -> None:
    whole, _ = make_client(tmp_path / "a")
    post(whole, fixture_bytes("langchain_rag.pb"))
    batched, _ = make_client(tmp_path / "b")
    spans = fixture_spans("langchain_rag")
    trace_id = trace_id_of("langchain_rag")
    post(batched, request_with(spans[6:][::-1]))  # root and late steps first
    assert steps(batched, trace_id)[0] == "pipeline"  # partial trace already visible
    post(batched, request_with(spans[3:6]))
    post(batched, request_with(spans[:3]))
    got = batched.get(f"/api/traces/{trace_id}").json()
    want = whole.get(f"/api/traces/{trace_id}").json()
    assert got["spans"] == want["spans"]


def test_duplicate_span_ids_upsert(client: tuple[TestClient, MockLLM]) -> None:
    c, _ = client
    post(c, fixture_bytes("openai_pipeline.pb"))
    post(c, fixture_bytes("openai_pipeline.pb"))  # an OTLP retry resends the batch
    trace_id = trace_id_of("openai_pipeline")
    assert steps(c, trace_id) == ["pipeline", "extract", "summarize"]
    extract = next(s for s in fixture_spans("openai_pipeline") if s.name == "extract")
    renamed = type(extract)()
    renamed.CopyFrom(extract)
    renamed.name = "extract_v2"
    post(c, request_with([extract, renamed]))  # same id twice in one batch: last wins
    assert steps(c, trace_id) == ["pipeline", "extract_v2", "summarize"]


def test_span_cap_rejects_the_rest(tmp_path: Path) -> None:
    c, _ = make_client(tmp_path, max_spans_per_trace=3)
    resp = post(c, fixture_bytes("langchain_rag.pb"))
    assert resp.status_code == 200
    partial = ExportTraceServiceResponse.FromString(resp.content).partial_success
    assert partial.rejected_spans == 6
    assert "max_spans_per_trace" in partial.error_message
    resp = post(c, fixture_bytes("langchain_rag.pb"))  # known spans still update
    assert ExportTraceServiceResponse.FromString(resp.content).partial_success.rejected_spans == 6


def test_invalid_span_reported_as_partial_success(client: tuple[TestClient, MockLLM]) -> None:
    c, _ = client
    good, bad = fixture_spans("openai_pipeline")[:2]
    bad.span_id = b"\x00" * 8
    resp = post(c, request_with([good, bad]))
    assert ExportTraceServiceResponse.FromString(resp.content).partial_success.rejected_spans == 1


def judge_rag(llm: MockLLM) -> None:
    llm.responses.extend([
        JudgeVerdict(score=5, reasoning="right document retrieved"),   # RunnableParallel
        JudgeVerdict(score=5, reasoning="prompt carries the context"),  # ChatPromptTemplate
        JudgeVerdict(score=2, reasoning="answer says EUR, source says DKK"),  # LLM
        JudgeVerdict(score=2, reasoning="passes the wrong answer on"),  # StrOutputParser
        CategoryVerdict(category=FailureCategory.extraction_hallucination,
                        explanation="currency invented"),
    ])


def test_end_to_end_ingest_then_diagnose(client: tuple[TestClient, MockLLM]) -> None:
    c, llm = client
    post(c, fixture_bytes("langchain_rag.pb"))
    trace_id = trace_id_of("langchain_rag")
    judge_rag(llm)
    diagnosis = c.post(f"/api/traces/{trace_id}/flag").json()
    assert diagnosis["root_cause_step"] == "FakeListChatModel"
    assert diagnosis["confident"] is True
    assert "12,400 DKK" in llm.prompts[2]  # the judge saw the retrieved source


def test_no_content_steps_are_not_sent_to_the_judge(client: tuple[TestClient, MockLLM]) -> None:
    c, llm = client
    post(c, fixture_bytes("openai_no_content.pb"))
    llm.responses.append(CategoryVerdict(category=FailureCategory.prompt_failure,
                                         explanation="nothing to judge"))
    diagnosis = c.post(f"/api/traces/{trace_id_of('openai_no_content')}/flag").json()
    assert len(llm.prompts) == 1  # the category call only
    assert diagnosis["confident"] is False


def test_late_spans_keep_flag_and_diagnosis(client: tuple[TestClient, MockLLM]) -> None:
    c, llm = client
    spans = fixture_spans("langchain_rag")
    post(c, request_with(spans[:-1]))
    trace_id = trace_id_of("langchain_rag")
    judge_rag(llm)
    c.post(f"/api/traces/{trace_id}/flag")
    post(c, request_with(spans[-1:]))
    assert c.get("/api/traces").json()[0]["flagged"] == 1
    assert c.get(f"/api/traces/{trace_id}/diagnosis").status_code == 200


def test_flag_without_steps_is_a_conflict(tmp_path: Path) -> None:
    c, _ = make_client(tmp_path, steps=[{"span_name": "no-such-span"}])
    post(c, fixture_bytes("langchain_rag.pb"))
    resp = c.post(f"/api/traces/{trace_id_of('langchain_rag')}/flag")
    assert resp.status_code == 409


def test_built_in_runs_and_ingested_traces_coexist(
        client: tuple[TestClient, MockLLM]) -> None:
    from tests.test_api import run_one

    c, llm = client
    built_in = run_one(c, llm)
    post(c, fixture_bytes("openai_pipeline.pb"))
    listed = {t["trace_id"] for t in c.get("/api/traces").json()}
    assert listed == {built_in, trace_id_of("openai_pipeline")}
    assert c.get(f"/api/traces/{built_in}").json()["doc_id"] == "d1"


def test_end_to_end_sdk_pipeline(client: tuple[TestClient, MockLLM]) -> None:
    c, llm = client
    post(c, fixture_bytes("sdk_pipeline.pb"))
    llm.responses.extend([
        JudgeVerdict(score=5, reasoning="document read correctly"),        # intake
        JudgeVerdict(score=2, reasoning="currency is DKK, not EUR"),       # extract
        JudgeVerdict(score=2, reasoning="repeats the wrong currency"),     # summarize
        CategoryVerdict(category=FailureCategory.extraction_hallucination,
                        explanation="currency invented"),
    ])
    diagnosis = c.post(f"/api/traces/{trace_id_of('sdk_pipeline')}/flag").json()
    assert diagnosis["root_cause_step"] == "extract"
    assert diagnosis["confident"] is True
