import pytest

from ingest.config import IngestConfig, StepRule
from ingest.otlp import DecodeError, RawSpan, UnsupportedContentType, decode, normalise
from tests.otlp_fixtures import fixture_bytes, fixture_spans, request_with

PROTOBUF = "application/x-protobuf"
FULL = IngestConfig(content="full")


def spans_of(name: str, cfg: IngestConfig = FULL) -> dict[str, RawSpan]:
    spans, rejected = normalise(decode(fixture_bytes(f"{name}.pb"), PROTOBUF), cfg)
    assert rejected == []
    # names repeat in some fixtures; key by span id prefix where that matters
    return {s.name: s for s in spans}


def test_protobuf_openinference_spans() -> None:
    spans, _ = normalise(decode(fixture_bytes("langchain_rag.pb"), PROTOBUF), FULL)
    assert len(spans) == 9
    roots = [s for s in spans if s.parent_span_id is None]
    assert [r.name for r in roots] == ["RunnableSequence"]
    assert all(len(s.trace_id) == 32 and len(s.span_id) == 16 for s in spans)
    llm = next(s for s in spans if s.name == "FakeListChatModel")
    assert llm.attributes["llm.output_messages.0.message.content"] == (
        "The invoice total is 12,400 EUR, due 2026-12-15.")
    assert llm.attributes["input.mime_type"] == "application/json"
    assert llm.end_ns >= llm.start_ns
    assert not llm.error


def test_unknown_attributes_are_dropped() -> None:
    llm = spans_of("langchain_rag")["FakeListChatModel"]
    for dropped in ("metadata", "llm.invocation_parameters", "llm.provider",
                    "openinference.span.kind"):
        assert dropped not in llm.attributes
    retriever = spans_of("langchain_rag")["KeywordRetriever"]
    assert not any(k.startswith("retrieval.documents") for k in retriever.attributes)


def test_rule_attributes_are_kept() -> None:
    cfg = IngestConfig(content="full", steps=[
        StepRule(attribute="openinference.span.kind", equals="LLM")])
    llm = spans_of("langchain_rag", cfg)["FakeListChatModel"]
    assert llm.attributes["openinference.span.kind"] == "LLM"


def test_genai_spans() -> None:
    spans, _ = normalise(decode(fixture_bytes("openai_pipeline.pb"), PROTOBUF), FULL)
    chat = [s for s in spans if s.name == "chat gpt-4o-mini"]
    assert len(chat) == 2
    attrs = chat[0].attributes
    assert attrs["gen_ai.usage.input_tokens"] == 42
    assert attrs["gen_ai.usage.output_tokens"] == 17
    assert '"role":"' in str(attrs["gen_ai.input.messages"])
    assert "gen_ai.request.model" not in attrs


def test_error_status_and_message() -> None:
    spans = spans_of("langchain_error")
    failed = spans["parse_amount"]
    assert failed.error
    assert failed.error_message is not None and "no amount in answer" in failed.error_message
    assert not spans["StrOutputParser"].error


def test_json_matches_protobuf() -> None:
    from_pb, _ = normalise(decode(fixture_bytes("langchain_rag.pb"), PROTOBUF), FULL)
    from_json, rejected = normalise(
        decode(fixture_bytes("langchain_rag.json"), "application/json; charset=utf-8"), FULL)
    assert rejected == []
    assert from_json == from_pb


def test_truncate_policy_applies_to_content_and_errors() -> None:
    cfg = IngestConfig(content="truncate", truncate_chars=10)
    llm = spans_of("langchain_rag", cfg)["FakeListChatModel"]
    assert llm.attributes["llm.output_messages.0.message.content"] == "The invoic…[truncated]"
    assert llm.attributes["input.mime_type"] == "application/json"  # not content
    assert llm.attributes["llm.input_messages.0.message.role"] == "system"
    failed = spans_of("langchain_error", cfg)["parse_amount"]
    assert failed.error_message is not None and failed.error_message.endswith("…[truncated]")


def test_short_content_is_not_marked_truncated() -> None:
    cfg = IngestConfig(content="truncate", truncate_chars=4000)
    llm = spans_of("langchain_rag", cfg)["FakeListChatModel"]
    assert llm.attributes["llm.output_messages.0.message.content"] == (
        "The invoice total is 12,400 EUR, due 2026-12-15.")


def test_hash_policy() -> None:
    llm = spans_of("langchain_rag", IngestConfig(content="hash"))["FakeListChatModel"]
    value = str(llm.attributes["output.value"])
    assert value.startswith("sha256:") and len(value) == len("sha256:") + 64
    assert "EUR" not in str(llm.attributes)


def test_invalid_spans_are_rejected_individually() -> None:
    good, short_id, zero_trace, backwards = fixture_spans("langchain_rag")[:4]
    short_id.span_id = b"\x01\x02"
    zero_trace.trace_id = bytes(16)
    backwards.end_time_unix_nano = backwards.start_time_unix_nano - 1
    spans, rejected = normalise(
        decode(request_with([good, short_id, zero_trace, backwards]), PROTOBUF), FULL)
    assert [s.span_id for s in spans] == [good.span_id.hex()]
    assert len(rejected) == 3


def test_zero_parent_id_means_root() -> None:
    span = fixture_spans("langchain_rag")[0]
    span.parent_span_id = bytes(8)
    spans, _ = normalise(decode(request_with([span]), PROTOBUF), FULL)
    assert spans[0].parent_span_id is None


@pytest.mark.parametrize(("body", "content_type"), [
    (b"\x0a\xff", PROTOBUF),                                   # truncated protobuf
    (b"{not json", "application/json"),
    (b'{"resourceSpans": [{"scopeSpans": [{"spans": [{"traceId": "zz"}]}]}]}',
     "application/json"),                                       # bad hex id
    (b'{"resourceSpans": "nope"}', "application/json"),
])
def test_undecodable_bodies(body: bytes, content_type: str) -> None:
    with pytest.raises(DecodeError):
        decode(body, content_type)


def test_unsupported_content_type() -> None:
    with pytest.raises(UnsupportedContentType):
        decode(b"", "text/plain")
