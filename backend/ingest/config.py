import tomllib
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StepRule(BaseModel):
    """Marks a span as a pipeline step. All matchers given must hold."""

    model_config = ConfigDict(extra="forbid")

    step: str | None = None  # step name; defaults to the span name
    span_name: str | None = None  # fnmatch glob on the span name
    attribute: str | None = None  # attribute key that must be present
    equals: str | int | float | bool | None = None  # ...with this value
    under: str | None = None  # glob on the name of the span or one of its ancestors

    @model_validator(mode="after")
    def _has_matcher(self) -> Self:
        if self.span_name is None and self.attribute is None and self.under is None:
            raise ValueError("a step rule needs span_name, attribute or under")
        if self.equals is not None and self.attribute is None:
            raise ValueError("equals needs attribute")
        return self


class IngestConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_body_bytes: int = Field(5_000_000, gt=0)
    max_spans_per_trace: int = Field(2000, gt=0)
    content: Literal["truncate", "full", "hash"] = "truncate"
    truncate_chars: int = Field(4000, gt=0)
    steps: list[StepRule] = Field(default_factory=list)  # empty: children of the root


def load_config(path: Path | None) -> IngestConfig:
    """Read a TOML file with an optional [ingest] table and [[steps]] rules."""
    if path is None:
        return IngestConfig()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    unknown = set(data) - {"ingest", "steps", "judge"}  # [judge] is read by forensics.judge
    if unknown:
        raise ValueError(f"unknown config tables: {sorted(unknown)}")
    return IngestConfig.model_validate({**data.get("ingest", {}), "steps": data.get("steps", [])})
