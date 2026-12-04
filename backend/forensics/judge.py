"""Judge calls: cache, token and cost ledger, spending cap."""

import hashlib
import json
import sqlite3
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from pipeline.llm import LLMCall, LLMProvider, SpendingCapReached


class Price(BaseModel):
    """USD per million tokens. No prices ship with the code: fill them in from your provider."""

    model_config = ConfigDict(extra="forbid")

    input_per_mtok: float = Field(ge=0)
    output_per_mtok: float = Field(ge=0)


class JudgeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str | None = None  # default: the pipeline's provider
    model: str | None = None
    cap_usd_per_diagnosis: float | None = Field(None, gt=0)
    cap_usd_per_day: float | None = Field(None, gt=0)  # rolling 24 hours, all diagnoses
    prices: dict[str, Price] = Field(default_factory=dict)  # by model name


def load_judge_config(path: Path | None) -> JudgeConfig:
    """The optional [judge] table of the TOML config file."""
    if path is None:
        return JudgeConfig()
    return JudgeConfig.model_validate(tomllib.loads(path.read_text("utf-8")).get("judge", {}))


class JudgeSession:
    """One diagnosis' view of the judge: wraps the provider and totals what it used.

    A call whose cost is already at or over a cap is refused (a call can overshoot the cap
    by its own cost). Cached calls cost nothing and are always allowed.
    """

    def __init__(
        self, inner: LLMProvider, conn: sqlite3.Connection, cfg: JudgeConfig, *,
        provider: str, model: str, trace_id: str,
    ) -> None:
        self._inner = inner
        self._conn = conn
        self._cfg = cfg
        self._provider = provider
        self._model = model
        self._trace_id = trace_id
        self._price = cfg.prices.get(model)
        if self._price is None and (cfg.cap_usd_per_diagnosis or cfg.cap_usd_per_day):
            raise ValueError(
                f"a spending cap is set but model {model!r} has no price; add "
                f"[judge.prices.\"{model}\"] (use 0 for a local model)")
        self._tokens_in = self._tokens_out = self._hits = 0
        self._cost = 0.0
        self._cost_known = True

    def usage(self) -> dict[str, int | float | None]:
        return {"tokens_in": self._tokens_in, "tokens_out": self._tokens_out,
                "cost_usd": self._cost if self._cost_known else None,
                "cache_hits": self._hits}

    def check_cap(self) -> None:
        if self._cfg.cap_usd_per_diagnosis and self._cost >= self._cfg.cap_usd_per_diagnosis:
            raise SpendingCapReached(
                f"spending cap of ${self._cfg.cap_usd_per_diagnosis} per diagnosis reached")
        if self._cfg.cap_usd_per_day:
            since = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
            spent = self._conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM judge_usage WHERE at >= ?",
                (since,)).fetchone()[0]
            if spent >= self._cfg.cap_usd_per_day:
                raise SpendingCapReached(
                    f"spending cap of ${self._cfg.cap_usd_per_day} per day reached")

    def generate_structured[T: BaseModel](
        self, prompt: str, schema: type[T]
    ) -> tuple[T, LLMCall]:
        key = hashlib.sha256(json.dumps(
            [self._provider, self._model, prompt, schema.model_json_schema()],
            sort_keys=True).encode()).hexdigest()
        row = self._conn.execute(
            "SELECT verdict, tokens_in, tokens_out FROM judge_cache WHERE key=?",
            (key,)).fetchone()
        if row is not None:
            self._hits += 1
            self._record(0, 0, 0.0, cached=True)
            return schema.model_validate_json(row["verdict"]), LLMCall(
                prompt=prompt, raw_response=row["verdict"],
                tokens_in=row["tokens_in"], tokens_out=row["tokens_out"])
        self.check_cap()
        verdict, call = self._inner.generate_structured(prompt, schema)
        cost = None if self._price is None else (
            call.tokens_in * self._price.input_per_mtok
            + call.tokens_out * self._price.output_per_mtok) / 1e6
        self._tokens_in += call.tokens_in
        self._tokens_out += call.tokens_out
        if cost is None:
            self._cost_known = False
        else:
            self._cost += cost
        self._record(call.tokens_in, call.tokens_out, cost, cached=False)
        # the verdict JSON only: the prompt is never stored
        self._conn.execute(
            "INSERT OR REPLACE INTO judge_cache (key, verdict, tokens_in, tokens_out)"
            " VALUES (?,?,?,?)", (key, call.raw_response, call.tokens_in, call.tokens_out))
        self._conn.commit()
        return verdict, call

    def _record(self, tokens_in: int, tokens_out: int, cost: float | None, *,
                cached: bool) -> None:
        self._conn.execute(
            "INSERT INTO judge_usage (at, trace_id, provider, model, tokens_in, tokens_out,"
            " cost_usd, cached) VALUES (?,?,?,?,?,?,?,?)",
            (datetime.now(UTC).isoformat(), self._trace_id, self._provider, self._model,
             tokens_in, tokens_out, cost, int(cached)))
        self._conn.commit()
