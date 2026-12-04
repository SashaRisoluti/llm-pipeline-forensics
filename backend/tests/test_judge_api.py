from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from api.app import create_app
from forensics.engine import CategoryVerdict, JudgeVerdict
from forensics.judge import JudgeConfig, Price
from pipeline.llm import PROVIDERS
from pipeline.models import FailureCategory
from tests.conftest import MockLLM
from tests.test_api import FORENSICS, run_one

PRICES = {"m1": Price(input_per_mtok=1.0, output_per_mtok=2.0)}  # test numbers


def make(tmp_path: Path, llm: MockLLM, **cfg: object) -> TestClient:
    config = JudgeConfig(model="m1", prices=PRICES, **cfg)
    return TestClient(create_app(tmp_path / "data", llm=llm, judge_config=config))


def test_diagnosis_reports_usage_and_second_flag_hits_the_cache(tmp_path: Path) -> None:
    llm = MockLLM()
    client = make(tmp_path, llm)
    trace_id = run_one(client, llm)
    llm.responses.extend(FORENSICS)
    first = client.post(f"/api/traces/{trace_id}/flag").json()
    assert first["tokens_in"] == 50 and first["tokens_out"] == 25  # 5 calls x (10, 5)
    assert first["cost_usd"] == pytest.approx(0.0001) and first["cache_hits"] == 0
    again = client.post(f"/api/traces/{trace_id}/flag").json()  # no responses queued
    assert again["root_cause_step"] == "extract"
    assert (again["cache_hits"], again["tokens_in"], again["cost_usd"]) == (5, 0, 0.0)
    assert client.get(f"/api/traces/{trace_id}/diagnosis").json() == again


def test_cap_returns_429_and_stores_nothing(tmp_path: Path) -> None:
    llm = MockLLM()
    client = make(tmp_path, llm, cap_usd_per_diagnosis=0.00002)
    trace_id = run_one(client, llm)
    llm.responses.extend(FORENSICS)
    resp = client.post(f"/api/traces/{trace_id}/flag")
    assert resp.status_code == 429 and "cap" in resp.json()["detail"]
    assert client.get(f"/api/traces/{trace_id}/diagnosis").status_code == 404
    assert client.get("/api/traces").json()[0]["flagged"] == 0


def test_judge_provider_is_separate_from_the_pipeline_provider(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    verdicts: list[BaseModel | Exception] = [JudgeVerdict(score=5, reasoning="ok")] * 4
    verdicts.append(CategoryVerdict(category=FailureCategory.context_loss, explanation="x"))
    judge = MockLLM(verdicts)
    seen: dict[str, str | None] = {}

    def build(model: str | None = None) -> MockLLM:
        seen["model"] = model
        return judge

    monkeypatch.setitem(PROVIDERS, "fakejudge", build)
    monkeypatch.setenv("JUDGE_PROVIDER", "fakejudge")
    monkeypatch.setenv("JUDGE_MODEL", "m1")
    pipeline = MockLLM()
    client = TestClient(create_app(tmp_path / "data", llm=pipeline,
                                   judge_config=JudgeConfig(prices=PRICES)))
    trace_id = run_one(client, pipeline)
    client.post(f"/api/traces/{trace_id}/flag")
    assert seen["model"] == "m1" and len(judge.prompts) == 5
    assert all("QA judge" in p or "failed" in p for p in judge.prompts)
    assert len(pipeline.prompts) == 3  # only the three pipeline calls


def test_config_file_may_hold_a_judge_table(tmp_path: Path,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "forensics.toml"
    path.write_text('[ingest]\ncontent = "full"\n\n[judge]\nmodel = "m1"\n'
                    '[judge.prices."m1"]\ninput_per_mtok = 1\noutput_per_mtok = 2\n',
                    encoding="utf-8")
    monkeypatch.setenv("FORENSICS_INGEST_CONFIG", str(path))
    llm = MockLLM()
    client = TestClient(create_app(tmp_path / "data", llm=llm))
    trace_id = run_one(client, llm)
    llm.responses.extend(FORENSICS)
    assert client.post(f"/api/traces/{trace_id}/flag").json()["cost_usd"] > 0
