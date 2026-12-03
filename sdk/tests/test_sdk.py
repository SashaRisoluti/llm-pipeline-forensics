import asyncio
import json
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from pydantic import BaseModel

import forensics_sdk as forensics


def by_name(exporter: InMemorySpanExporter) -> dict[str, ReadableSpan]:
    return {s.name: s for s in exporter.get_finished_spans()}


def attrs(span: ReadableSpan) -> dict[str, Any]:
    return dict(span.attributes or {})


class Entities(BaseModel):
    amount: float
    currency: str


@dataclass
class Doc:
    doc_id: str


@forensics.step("extract")
def extract(doc: Doc, hint: str = "invoice") -> Entities:
    return Entities(amount=12400, currency="EUR")


def test_decorator_records_marker_input_and_output(spans: InMemorySpanExporter) -> None:
    assert extract(Doc("d1")) == Entities(amount=12400, currency="EUR")
    a = attrs(by_name(spans)["extract"])
    assert a["forensics.step"] == "extract"
    assert json.loads(a["input.value"]) == {"doc": {"doc_id": "d1"}}
    assert a["input.mime_type"] == "application/json"
    assert json.loads(a["output.value"]) == {"amount": 12400.0, "currency": "EUR"}
    assert a["output.mime_type"] == "application/json"


def test_text_is_recorded_as_text(spans: InMemorySpanExporter) -> None:
    @forensics.step("summarize")
    def summarize(text: str) -> str:
        return text.upper()

    summarize("hi")
    a = attrs(by_name(spans)["summarize"])
    assert a["output.value"] == "HI"
    assert a["output.mime_type"] == "text/plain"


def test_capture_opt_out(spans: InMemorySpanExporter) -> None:
    @forensics.step("kyc", capture=False)
    def kyc(cpr_number: str) -> str:
        return "verified"

    kyc("010203-1234")
    a = attrs(by_name(spans)["kyc"])
    assert a == {"forensics.step": "kyc"}


def test_methods_leave_out_self(spans: InMemorySpanExporter) -> None:
    class Classifier:
        @forensics.step("classify")
        def run(self, text: str) -> str:
            return "invoice"

    Classifier().run("Invoice 1")
    assert json.loads(attrs(by_name(spans)["classify"])["input.value"]) == {"text": "Invoice 1"}


def test_context_manager_records_explicit_values_even_without_capture(
        spans: InMemorySpanExporter) -> None:
    with forensics.step("summarize", capture=False) as s:
        s.input({"amount": 1})
        s.output("one")
    a = attrs(by_name(spans)["summarize"])
    assert json.loads(a["input.value"]) == {"amount": 1}
    assert a["output.value"] == "one"


def test_pipeline_parents_its_steps(spans: InMemorySpanExporter) -> None:
    with forensics.pipeline("invoice"):
        extract(Doc("d1"))
    got = by_name(spans)
    assert attrs(got["invoice"])["forensics.pipeline"] == "invoice"
    assert got["extract"].parent is not None
    assert got["extract"].parent.span_id == got["invoice"].context.span_id


def test_pipeline_as_decorator_nests_under_a_foreign_root(spans: InMemorySpanExporter) -> None:
    @forensics.pipeline("invoice")
    def run() -> None:
        extract(Doc("d1"))

    with trace.get_tracer("web").start_as_current_span("GET /invoices"):
        run()
    got = by_name(spans)
    assert got["invoice"].parent is not None
    assert got["invoice"].parent.span_id == got["GET /invoices"].context.span_id
    assert got["extract"].context.trace_id == got["GET /invoices"].context.trace_id


def test_errors_are_recorded_and_reraised(spans: InMemorySpanExporter) -> None:
    @forensics.step("parse")
    def parse(text: str) -> float:
        raise ValueError("no amount")

    with pytest.raises(ValueError, match="no amount"):
        parse("?")
    span = by_name(spans)["parse"]
    assert span.status.status_code == StatusCode.ERROR
    assert [e.name for e in span.events] == ["exception"]
    assert "output.value" not in attrs(span)


def test_async_steps(spans: InMemorySpanExporter) -> None:
    @forensics.step("fetch")
    async def fetch(doc_id: str) -> dict[str, str]:
        await asyncio.sleep(0)
        return {"doc_id": doc_id}

    assert asyncio.run(fetch("d9")) == {"doc_id": "d9"}
    assert json.loads(attrs(by_name(spans)["fetch"])["output.value"]) == {"doc_id": "d9"}


def test_unserialisable_values_fall_back_to_str(spans: InMemorySpanExporter) -> None:
    with forensics.step("odd") as s:
        s.output({"when": object})
    assert "class 'object'" in attrs(by_name(spans)["odd"])["output.value"]


INIT_SCRIPT = """
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
import forensics_sdk as forensics
provider = forensics.init("http://127.0.0.1:9/")
assert isinstance(provider, TracerProvider)
assert trace.get_tracer_provider() is provider
exporter = provider._active_span_processor._span_processors[0].span_exporter
assert exporter._endpoint == "http://127.0.0.1:9/v1/traces", exporter._endpoint
assert forensics.init() is None  # already configured: left alone
print("ok")
"""


def test_init_installs_provider_once_in_a_fresh_process() -> None:
    # a fresh interpreter: the global provider of this test process is already set
    out = subprocess.run([sys.executable, "-c", INIT_SCRIPT], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ok"


def test_init_leaves_an_existing_setup_alone() -> None:
    assert forensics.init() is None
