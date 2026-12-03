"""Helpers for the recorded OTLP payloads in tests/fixtures/otlp/."""

from pathlib import Path

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.trace.v1.trace_pb2 import Span

FIXTURES = Path(__file__).parent / "fixtures" / "otlp"


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def fixture_request(name: str) -> ExportTraceServiceRequest:
    req: ExportTraceServiceRequest = ExportTraceServiceRequest.FromString(
        fixture_bytes(f"{name}.pb"))
    return req


def fixture_spans(name: str) -> list[Span]:
    req = fixture_request(name)
    return [s for rs in req.resource_spans for ss in rs.scope_spans for s in ss.spans]


def request_with(spans: list[Span]) -> bytes:
    """One protobuf request holding `spans`, in the given order."""
    req = ExportTraceServiceRequest()
    scope = req.resource_spans.add().scope_spans.add()
    for span in spans:
        scope.spans.add().CopyFrom(span)
    body: bytes = req.SerializeToString()
    return body
