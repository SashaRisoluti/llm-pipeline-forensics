import sqlite3
from pathlib import Path

import pytest
from pydantic import BaseModel

from forensics.engine import JudgeVerdict, diagnose
from forensics.judge import JudgeConfig, JudgeSession, Price, load_judge_config
from pipeline.llm import SpendingCapReached
from tests.conftest import MockLLM
from tracing.store import connect


class Out(BaseModel):
    answer: str


PRICES = {"m1": Price(input_per_mtok=1.0, output_per_mtok=2.0)}  # test numbers, not real prices


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    return connect(tmp_path / "forensics.db")


def session(conn: sqlite3.Connection, llm: MockLLM, trace: str = "t1",
            **cfg: object) -> JudgeSession:
    config = JudgeConfig(prices=PRICES, **cfg)
    return JudgeSession(llm, conn, config, provider="mock", model="m1", trace_id=trace)


def test_tokens_cost_and_usage_row(conn: sqlite3.Connection, mock_llm: type[MockLLM]) -> None:
    s = session(conn, mock_llm([Out(answer="a")]))
    out, call = s.generate_structured("p", Out)
    assert out == Out(answer="a") and (call.tokens_in, call.tokens_out) == (10, 5)
    assert s.usage() == {"tokens_in": 10, "tokens_out": 5, "cost_usd": 0.00002, "cache_hits": 0}
    row = conn.execute("SELECT * FROM judge_usage").fetchone()
    assert (row["trace_id"], row["provider"], row["model"], row["cached"]) == (
        "t1", "mock", "m1", 0)
    assert row["tokens_in"] == 10 and row["cost_usd"] == pytest.approx(0.00002)


def test_cache_hit_skips_the_provider_and_costs_nothing(
        conn: sqlite3.Connection, mock_llm: type[MockLLM]) -> None:
    first = session(conn, mock_llm([Out(answer="a")]))
    first.generate_structured("p", Out)
    llm = mock_llm([])  # would fail with IndexError if called
    second = session(conn, llm, trace="t2")
    out, call = second.generate_structured("p", Out)
    assert out == Out(answer="a") and call.prompt == "p"
    assert second.usage() == {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "cache_hits": 1}
    assert llm.prompts == []
    assert conn.execute("SELECT cached FROM judge_usage WHERE trace_id='t2'").fetchone()[0] == 1


def test_cache_key_covers_prompt_model_and_schema(
        conn: sqlite3.Connection, mock_llm: type[MockLLM]) -> None:
    class Other(BaseModel):
        answer: str

    llm = mock_llm([Out(answer="a"), Out(answer="b"), Other(answer="c"), Out(answer="d")])
    s = session(conn, llm)
    s.generate_structured("p", Out)
    s.generate_structured("p2", Out)
    s.generate_structured("p", Other)
    other_model = JudgeSession(llm, conn, JudgeConfig(), provider="mock", model="m2",
                               trace_id="t1")
    other_model.generate_structured("p", Out)
    assert len(llm.prompts) == 4


def test_cache_stores_no_prompt_text(conn: sqlite3.Connection, mock_llm: type[MockLLM]) -> None:
    session(conn, mock_llm([Out(answer="a")])).generate_structured("SECRET prompt", Out)
    dump = " ".join(str(tuple(r)) for t in ("judge_cache", "judge_usage")
                    for r in conn.execute(f"SELECT * FROM {t}"))
    assert "SECRET" not in dump


def test_unpriced_model_has_unknown_cost(conn: sqlite3.Connection,
                                         mock_llm: type[MockLLM]) -> None:
    s = JudgeSession(mock_llm([Out(answer="a")]), conn, JudgeConfig(), provider="mock",
                     model="m9", trace_id="t1")
    s.generate_structured("p", Out)
    assert s.usage()["cost_usd"] is None and s.usage()["tokens_in"] == 10


def test_cap_with_unpriced_model_refuses_to_run(
        conn: sqlite3.Connection, mock_llm: type[MockLLM]) -> None:
    with pytest.raises(ValueError, match="price"):
        JudgeSession(mock_llm([]), conn, JudgeConfig(cap_usd_per_day=1.0), provider="mock",
                     model="m9", trace_id="t1")


def test_per_diagnosis_cap_stops_further_calls(
        conn: sqlite3.Connection, mock_llm: type[MockLLM]) -> None:
    s = session(conn, mock_llm([Out(answer="a"), Out(answer="b")]),
                cap_usd_per_diagnosis=0.00002)
    s.generate_structured("p1", Out)  # spends exactly the cap
    with pytest.raises(SpendingCapReached):
        s.generate_structured("p2", Out)


def test_cached_calls_do_not_count_against_the_cap(
        conn: sqlite3.Connection, mock_llm: type[MockLLM]) -> None:
    session(conn, mock_llm([Out(answer="a")])).generate_structured("p", Out)
    s = session(conn, mock_llm([]), trace="t2", cap_usd_per_diagnosis=0.00001)
    s.generate_structured("p", Out)  # cache hit: allowed although the cap is tiny
    assert s.usage()["cost_usd"] == 0.0


def test_daily_cap_counts_the_last_24_hours_across_diagnoses(
        conn: sqlite3.Connection, mock_llm: type[MockLLM]) -> None:
    session(conn, mock_llm([Out(answer="a")])).generate_structured("p1", Out)
    s = session(conn, mock_llm([Out(answer="b")]), trace="t2", cap_usd_per_day=0.00002)
    with pytest.raises(SpendingCapReached, match="day"):
        s.generate_structured("p2", Out)
    conn.execute("UPDATE judge_usage SET at='2020-01-01T00:00:00+00:00'")  # older than 24 h
    s.generate_structured("p2", Out)


def test_check_cap_before_the_first_call(conn: sqlite3.Connection,
                                         mock_llm: type[MockLLM]) -> None:
    session(conn, mock_llm([Out(answer="a")])).generate_structured("p1", Out)
    s = session(conn, mock_llm([]), trace="t2", cap_usd_per_day=0.00001)
    with pytest.raises(SpendingCapReached):
        s.check_cap()


def test_diagnose_lets_the_cap_error_through(conn: sqlite3.Connection,
                                             mock_llm: type[MockLLM]) -> None:
    trace = {"trace_id": "t1", "spans": [
        {"step": s, "status": "ok", "error": None, "input": {"x": 1}, "output": {"y": 1}}
        for s in ("intake", "extract")]}
    s = session(conn, mock_llm([JudgeVerdict(score=5, reasoning="ok")]),
                cap_usd_per_diagnosis=0.00001)
    with pytest.raises(SpendingCapReached):
        diagnose(trace, s)  # the second step's call hits the cap: not an "unjudgeable" step


def test_load_judge_config(tmp_path: Path) -> None:
    path = tmp_path / "f.toml"
    path.write_text('''
[judge]
provider = "ollama"
model = "m1"
cap_usd_per_day = 1.5

[judge.prices."m1"]
input_per_mtok = 0.5
output_per_mtok = 1.5
''', encoding="utf-8")
    cfg = load_judge_config(path)
    assert (cfg.provider, cfg.model, cfg.cap_usd_per_day) == ("ollama", "m1", 1.5)
    assert cfg.prices["m1"] == Price(input_per_mtok=0.5, output_per_mtok=1.5)
    assert load_judge_config(None) == JudgeConfig()
    path.write_text("[judge]\ncap_usd_per_week = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="cap_usd_per_week"):
        load_judge_config(path)
