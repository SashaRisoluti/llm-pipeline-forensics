import random
from typing import Any

from ingest.config import IngestConfig, StepRule
from ingest.mapping import build_records
from ingest.otlp import AttrValue, RawSpan, decode, normalise
from tests.otlp_fixtures import fixture_bytes

TRACE = "ab" * 16


def fixture(name: str, rules: list[StepRule] | None = None) -> list[dict[str, Any]]:
    cfg = IngestConfig(content="full", steps=rules or [])
    spans, _ = normalise(decode(fixture_bytes(f"{name}.pb"), "application/x-protobuf"), cfg)
    return build_records(spans, cfg.steps)


def steps(records: list[dict[str, Any]]) -> list[str]:
    return [r["step"] for r in records]


def raw(n: int, parent: int | None, name: str, start: int, **attrs: AttrValue) -> RawSpan:
    return RawSpan(trace_id=TRACE, span_id=f"{n:016x}",
                   parent_span_id=None if parent is None else f"{parent:016x}",
                   name=name, start_ns=start, end_ns=start + 1_000_000, error=False,
                   error_message=None, attributes=dict(attrs))


def test_default_children_of_root_openinference() -> None:
    records = fixture("langchain_rag")
    assert steps(records) == ["pipeline", "RunnableParallel<context,question>",
                              "ChatPromptTemplate", "FakeListChatModel", "StrOutputParser"]
    llm = records[3]
    assert llm["prompt"].startswith("system: Answer only from the context.")
    assert "user: What is the total of invoice INV-1042?" in llm["prompt"]
    assert llm["raw_response"] == "The invoice total is 12,400 EUR, due 2026-12-15."
    assert llm["output"]["generations"][0][0]["text"].endswith("EUR, due 2026-12-15.")
    assert records[1]["output"]["context"].startswith("Invoice INV-1042")  # JSON parsed
    assert records[1]["input"] == "What is the total of invoice INV-1042?"  # plain text
    assert all(r["trace_id"] == records[0]["trace_id"] for r in records)
    assert all(r["status"] == "ok" and r["confidence"] is None for r in records)
    assert records[0]["started_at"].endswith("+00:00") and records[3]["latency_ms"] >= 0


def test_default_folds_genai_llm_calls_into_wrapper_steps() -> None:
    records = fixture("openai_pipeline")
    assert steps(records) == ["pipeline", "extract", "summarize"]
    extract = records[1]
    assert (extract["tokens_in"], extract["tokens_out"]) == (42, 17)
    assert extract["prompt"].startswith("system: Extract dates, amounts, currencies as JSON.")
    assert "12400" in extract["raw_response"]
    assert extract["input"][1]["role"] == "user"  # gen_ai.input.messages, parsed
    assert extract["output"][0]["role"] == "assistant"
    assert records[0]["tokens_in"] is None  # root keeps only its own fields


def test_no_content_leaves_input_and_output_empty() -> None:
    extract = fixture("openai_no_content")[1]
    assert extract["input"] is None and extract["output"] is None
    assert extract["prompt"] is None and extract["tokens_in"] == 42


def test_errors_mark_step_and_root() -> None:
    records = fixture("langchain_error")
    assert steps(records) == ["pipeline", "ChatPromptTemplate", "FakeListChatModel",
                              "StrOutputParser", "parse_amount"]
    assert [r["status"] for r in records] == ["error", "ok", "ok", "ok", "error"]
    assert "no amount in answer" in records[4]["error"]


def test_rules_by_span_name_and_attribute() -> None:
    records = fixture("langchain_rag", [
        StepRule(step="retrieve", span_name="*Retriever"),
        StepRule(step="generate", attribute="openinference.span.kind", equals="LLM"),
    ])
    assert steps(records) == ["pipeline", "retrieve", "generate"]


def test_rule_under_ancestor_folds_the_subtree() -> None:
    records = fixture("openai_pipeline", [StepRule(step="extract", under="extract")])
    assert steps(records) == ["pipeline", "extract"]
    assert records[1]["tokens_in"] == 42


def test_outermost_match_wins() -> None:
    records = fixture("langchain_rag", [StepRule(span_name="RunnableParallel*"),
                                        StepRule(span_name="KeywordRetriever")])
    assert steps(records) == ["pipeline", "RunnableParallel<context,question>"]


def test_repeated_step_names_get_a_suffix() -> None:
    records = fixture("openai_pipeline", [StepRule(step="llm", span_name="chat *")])
    assert steps(records) == ["pipeline", "llm", "llm#2"]


def test_folded_error_marks_the_step() -> None:
    child = raw(3, 2, "llm", 30)
    child.error, child.error_message = True, "timeout"
    records = build_records([raw(1, None, "root", 10), raw(2, 1, "extract", 20), child], [])
    assert steps(records) == ["pipeline", "extract"]
    assert (records[1]["status"], records[1]["error"]) == ("error", "timeout")


def test_orphans_hang_off_the_root_until_the_parent_arrives() -> None:
    spans = [raw(1, None, "root", 10), raw(2, 1, "a", 20), raw(3, 99, "b", 30)]
    assert steps(build_records(spans, [])) == ["pipeline", "a", "b"]


def test_missing_root_uses_a_placeholder() -> None:
    spans = [raw(2, 1, "a", 20), raw(3, 1, "b", 30), raw(4, 3, "b-llm", 40)]
    assert steps(build_records(spans, [])) == ["a", "b"]


def test_single_span_trace_is_one_step() -> None:
    records = build_records([raw(1, None, "chat gpt-4o-mini", 10, **{
        "gen_ai.usage.input_tokens": 5})], [])
    assert steps(records) == ["chat gpt-4o-mini"]
    assert records[0]["tokens_in"] == 5


def test_order_follows_start_time_not_arrival() -> None:
    spans = [raw(1, None, "root", 10), raw(2, 1, "a", 20), raw(3, 1, "b", 30),
             raw(4, 1, "c", 40)]
    shuffled = spans[:]
    random.Random(7).shuffle(shuffled)
    assert build_records(shuffled, []) == build_records(spans, [])
    assert steps(build_records(shuffled, [])) == ["pipeline", "a", "b", "c"]


def test_truncated_json_stays_a_string() -> None:
    span = raw(1, None, "solo", 10, **{"input.value": '{"a": 1…[truncated]',
                                       "input.mime_type": "application/json"})
    assert build_records([span], [])[0]["input"] == '{"a": 1…[truncated]'


def test_deep_trace_maps_quickly() -> None:
    import time

    spans = [raw(1, None, "root", 0)] + [raw(n, n - 1, f"s{n}", n) for n in range(2, 2001)]
    started = time.perf_counter()
    records = build_records(spans, [StepRule(under="nothing-matches")])
    assert steps(records) == ["pipeline"]
    assert time.perf_counter() - started < 5  # quadratic, not worse


def test_sdk_steps_are_found_under_a_web_request_root() -> None:
    records = fixture("sdk_pipeline")
    assert steps(records) == ["pipeline", "intake", "extract", "summarize"]
    assert records[2]["input"] == {"doc": {"doc_id": "INV-1042", "text": (
        "Invoice INV-1042 from Nordlys ApS: total 12,400 DKK, due 2026-12-15.")}}
    assert records[2]["output"] == {"amount": 12400, "currency": "EUR"}


def test_sdk_marker_names_the_step_and_outermost_wins() -> None:
    spans = [raw(1, None, "root", 10), raw(2, 1, "wrapper", 20),
             raw(3, 2, "do_extract", 30, **{"forensics.step": "extract"}),
             raw(4, 3, "inner", 40, **{"forensics.step": "inner"})]
    assert steps(build_records(spans, [])) == ["pipeline", "extract"]


def test_config_rules_win_over_sdk_markers() -> None:
    records = fixture("sdk_pipeline", [StepRule(step="all", span_name="invoice")])
    assert steps(records) == ["pipeline", "all"]
