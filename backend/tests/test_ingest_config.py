from pathlib import Path

import pytest
from pydantic import ValidationError

from ingest.config import IngestConfig, StepRule, load_config


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "forensics.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_without_file() -> None:
    cfg = load_config(None)
    assert cfg == IngestConfig()
    assert (cfg.content, cfg.truncate_chars) == ("truncate", 4000)
    assert cfg.max_body_bytes == 5_000_000
    assert cfg.steps == []


def test_loads_limits_and_rules_in_order(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, """
[ingest]
content = "hash"
max_spans_per_trace = 10

[[steps]]
step = "retrieve"
span_name = "*Retriever"

[[steps]]
attribute = "openinference.span.kind"
equals = "LLM"

[[steps]]
step = "extract"
under = "extract*"
"""))
    assert cfg.content == "hash"
    assert cfg.max_spans_per_trace == 10
    assert cfg.steps == [
        StepRule(step="retrieve", span_name="*Retriever"),
        StepRule(attribute="openinference.span.kind", equals="LLM"),
        StepRule(step="extract", under="extract*"),
    ]


@pytest.mark.parametrize("text", [
    '[[steps]]\nstep = "x"\n',                         # no matcher
    '[[steps]]\nspan_name = "a"\nequals = "b"\n',      # equals without attribute
    '[[steps]]\nspan_name = "a"\nfoo = 1\n',           # unknown rule key
    '[ingest]\ncontent = "redact"\n',                  # unknown content mode
    '[ingest]\nmax_body_bytes = 0\n',
    '[other]\nx = 1\n',                                # unknown table
])
def test_invalid_config_is_rejected(tmp_path: Path, text: str) -> None:
    with pytest.raises((ValidationError, ValueError)):
        load_config(write(tmp_path, text))
