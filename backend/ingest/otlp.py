"""Decode OTLP/HTTP trace payloads and reduce each span to the fields we store."""

import base64
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from google.protobuf import json_format
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue
from opentelemetry.proto.trace.v1.trace_pb2 import Span, Status

from ingest.config import IngestConfig

AttrValue = str | bool | int | float

# attributes the mapping reads (OpenInference and GenAI semconv); everything else is dropped
KEPT_KEYS = {
    "input.value", "input.mime_type", "output.value", "output.mime_type",
    "llm.token_count.prompt", "llm.token_count.completion",
    "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens",
    "gen_ai.usage.prompt_tokens", "gen_ai.usage.completion_tokens",
    "gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.system_instructions",
    "error.type",
    "forensics.step",  # set by forensics_sdk
}
MESSAGE_KEY = re.compile(r"llm\.(input|output)_messages\.\d+\.message\.(role|content)")
CONTENT_KEYS = {
    "input.value", "output.value",
    "gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.system_instructions",
}
TRUNCATED = "…[truncated]"


class DecodeError(ValueError):
    pass


class UnsupportedContentType(ValueError):
    pass


@dataclass
class RawSpan:
    trace_id: str  # 32 hex chars
    span_id: str  # 16 hex chars
    parent_span_id: str | None
    name: str
    start_ns: int
    end_ns: int
    error: bool
    error_message: str | None
    attributes: dict[str, AttrValue] = field(default_factory=dict)


def decode(body: bytes, content_type: str) -> ExportTraceServiceRequest:
    media_type = content_type.split(";")[0].strip().lower()
    if media_type == "application/x-protobuf":
        try:
            req: ExportTraceServiceRequest = ExportTraceServiceRequest.FromString(body)
        except Exception as exc:
            raise DecodeError(f"invalid protobuf body: {exc}") from exc
        return req
    if media_type == "application/json":
        try:
            doc = _hex_ids_to_base64(json.loads(body))
            parsed = ExportTraceServiceRequest()
            json_format.ParseDict(doc, parsed, ignore_unknown_fields=True)
            return parsed
        except Exception as exc:
            raise DecodeError(f"invalid OTLP/JSON body: {exc}") from exc
    raise UnsupportedContentType(f"unsupported content type {content_type!r}")


def _hex_ids_to_base64(node: Any) -> Any:
    """OTLP/JSON writes ids as hex; protobuf's JSON mapping expects base64 for bytes."""
    if isinstance(node, dict):
        return {k: base64.b64encode(bytes.fromhex(v)).decode()
                if k in ("traceId", "spanId", "parentSpanId") and isinstance(v, str)
                else _hex_ids_to_base64(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_hex_ids_to_base64(v) for v in node]
    return node


def normalise(
    req: ExportTraceServiceRequest, cfg: IngestConfig
) -> tuple[list[RawSpan], list[str]]:
    """Valid spans, and one message per rejected span."""
    keep = KEPT_KEYS | {r.attribute for r in cfg.steps if r.attribute is not None}
    spans: list[RawSpan] = []
    rejected: list[str] = []
    for resource_spans in req.resource_spans:
        for scope_spans in resource_spans.scope_spans:
            for span in scope_spans.spans:
                problem = _invalid(span)
                if problem:
                    rejected.append(f"span {span.span_id.hex() or '?'}: {problem}")
                    continue
                spans.append(_to_raw(span, keep, cfg))
    return spans, rejected


def _invalid(span: Span) -> str | None:
    if len(span.trace_id) != 16 or not any(span.trace_id):
        return "trace id must be 16 non-zero bytes"
    if len(span.span_id) != 8 or not any(span.span_id):
        return "span id must be 8 non-zero bytes"
    if len(span.parent_span_id) not in (0, 8):
        return "parent span id must be empty or 8 bytes"
    if span.end_time_unix_nano < span.start_time_unix_nano:
        return "span ends before it starts"
    return None


def _to_raw(span: Span, keep: set[str], cfg: IngestConfig) -> RawSpan:
    attributes: dict[str, AttrValue] = {}
    for kv in span.attributes:
        if kv.key not in keep and not MESSAGE_KEY.fullmatch(kv.key):
            continue
        value = _scalar(kv.value)
        if value is None:
            continue
        if isinstance(value, str) and (
                kv.key in CONTENT_KEYS or kv.key.endswith(".message.content")):
            value = _apply_policy(value, cfg)
        attributes[kv.key] = value
    error = span.status.code == Status.STATUS_CODE_ERROR
    message = None
    if error:
        raw = span.status.message or _exception_message(span) or attributes.get("error.type")
        message = _apply_policy(str(raw), cfg) if raw else None
    parent = span.parent_span_id
    return RawSpan(
        trace_id=span.trace_id.hex(),
        span_id=span.span_id.hex(),
        parent_span_id=parent.hex() if any(parent) else None,
        name=span.name,
        start_ns=span.start_time_unix_nano,
        end_ns=span.end_time_unix_nano,
        error=error,
        error_message=message,
        attributes=attributes,
    )


def _scalar(value: AnyValue) -> AttrValue | None:
    kind = value.WhichOneof("value")
    if kind in ("string_value", "bool_value", "int_value", "double_value"):
        scalar: AttrValue = getattr(value, kind)
        return scalar
    return None  # arrays, maps and bytes are not read by the mapping


def _exception_message(span: Span) -> str | None:
    for event in span.events:
        if event.name == "exception":
            for kv in event.attributes:
                if kv.key == "exception.message":
                    return kv.value.string_value or None
    return None


def _apply_policy(text: str, cfg: IngestConfig) -> str:
    if cfg.content == "hash":
        return "sha256:" + hashlib.sha256(text.encode()).hexdigest()
    if cfg.content == "truncate" and len(text) > cfg.truncate_chars:
        return text[:cfg.truncate_chars] + TRUNCATED
    return text
