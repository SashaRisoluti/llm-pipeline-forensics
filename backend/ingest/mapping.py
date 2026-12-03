"""Turn the stored spans of one trace into the step records the judge walks."""

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from typing import Any

from ingest.config import StepRule
from ingest.otlp import RawSpan

TOKENS_IN = ("llm.token_count.prompt", "gen_ai.usage.input_tokens", "gen_ai.usage.prompt_tokens")
TOKENS_OUT = ("llm.token_count.completion", "gen_ai.usage.output_tokens",
              "gen_ai.usage.completion_tokens")
SDK_STEP = "forensics.step"
OI_MESSAGE = re.compile(r"llm\.(input|output)_messages\.(\d+)\.message\.(role|content)")


def build_records(spans: list[RawSpan], rules: list[StepRule]) -> list[dict[str, Any]]:
    """Step records in start order: a `pipeline` record for the root, then one per step.

    Steps come from the config rules if there are any; else from spans marked by
    forensics_sdk if the trace has any; else they are the direct children of the root.
    """
    spans = sorted(spans, key=lambda s: (s.start_ns, s.span_id))
    by_id = {s.span_id: s for s in spans}
    root = next((s for s in spans if s.parent_span_id is None), None)
    sdk_marked = any(SDK_STEP in s.attributes for s in spans)

    def parent(span: RawSpan) -> RawSpan | None:
        if span is root:
            return None
        if span.parent_span_id in by_id:
            return by_id[span.parent_span_id]
        return root  # parent not arrived yet: hang it off the root (None if absent too)

    chains: dict[str, list[RawSpan]] = {}
    names: dict[str, str | None] = {}

    def chain(span: RawSpan) -> list[RawSpan]:
        """The span and its ancestors, outermost first."""
        if span.span_id not in chains:
            found: list[RawSpan] = []
            ids: set[str] = set()
            node: RawSpan | None = span
            while node is not None and node.span_id not in ids:  # guard against parent cycles
                found.append(node)
                ids.add(node.span_id)
                node = parent(node)
            chains[span.span_id] = found[::-1]
        return chains[span.span_id]

    def step_name(span: RawSpan) -> str | None:
        if span.span_id not in names:
            names[span.span_id] = _step_name(span)
        return names[span.span_id]

    def _step_name(span: RawSpan) -> str | None:
        if not rules and sdk_marked:  # spans from forensics_sdk, wherever they sit
            marker = span.attributes.get(SDK_STEP)
            return None if marker is None else str(marker)
        if not rules:
            # default: direct children of the root; a lone span is its own step
            is_child = span is not root and parent(span) is root
            return span.name if is_child or len(spans) == 1 else None
        for rule in rules:
            if _matches(rule, span, chain(span)):
                return rule.step or span.name
        return None

    owners: dict[str, tuple[str, list[RawSpan]]] = {}
    for span in spans:
        for node in chain(span):  # the outermost matching span owns the subtree
            name = step_name(node)
            if name is not None:
                owners.setdefault(node.span_id, (name, []))[1].append(span)
                break

    records = []
    if root is not None and root.span_id not in owners:
        records.append(_record("pipeline", [root]))
    seen: dict[str, int] = {}
    for name, group in owners.values():  # spans were sorted, so owners are in start order
        seen[name] = seen.get(name, 0) + 1
        records.append(_record(name if seen[name] == 1 else f"{name}#{seen[name]}", group))
    return records


def _matches(rule: StepRule, span: RawSpan, chain: list[RawSpan]) -> bool:
    if rule.span_name is not None and not fnmatchcase(span.name, rule.span_name):
        return False
    if rule.attribute is not None:
        if rule.attribute not in span.attributes:
            return False
        if rule.equals is not None and span.attributes[rule.attribute] != rule.equals:
            return False
    return rule.under is None or any(fnmatchcase(s.name, rule.under) for s in chain)


def _record(step: str, group: list[RawSpan]) -> dict[str, Any]:
    """`group[0]` is the step span; the rest are folded into it, in start order."""
    span = group[0]
    errored = [s for s in group if s.error]
    return {
        "span_id": span.span_id,
        "trace_id": span.trace_id,
        "step": step,
        "status": "error" if errored else "ok",
        "latency_ms": (span.end_ns - span.start_ns) / 1e6,
        "started_at": datetime.fromtimestamp(span.start_ns / 1e9, tz=UTC).isoformat(),
        "error": errored[0].error_message if errored else None,
        "tokens_in": _tokens(group, TOKENS_IN),
        "tokens_out": _tokens(group, TOKENS_OUT),
        "confidence": None,
        "input": _pick(group, _input, last=False),
        "output": _pick(group, _output, last=True),
        "prompt": _pick(group, _prompt, last=False),
        "raw_response": _pick(group, _response, last=True),
    }


def _pick(group: list[RawSpan], read: Callable[[RawSpan], Any], last: bool) -> Any:
    """The step span's own value, else the first (or last) folded span that has one."""
    own = read(group[0])
    if own is not None:
        return own
    found = [v for v in map(read, group[1:]) if v is not None]
    return (found[-1] if last else found[0]) if found else None


def _tokens(group: list[RawSpan], keys: tuple[str, ...]) -> int | None:
    def own(span: RawSpan) -> int | None:
        return next((int(span.attributes[k]) for k in keys if k in span.attributes), None)

    if own(group[0]) is not None:
        return own(group[0])
    counts = [c for c in map(own, group[1:]) if c is not None]
    return sum(counts) if counts else None


def _json(value: Any) -> Any:
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value  # plain text, or JSON cut by truncation


def _value(span: RawSpan, side: str) -> Any:
    if f"{side}.value" in span.attributes:
        value = span.attributes[f"{side}.value"]
        is_json = span.attributes.get(f"{side}.mime_type") == "application/json"
        return _json(value) if is_json else value
    if f"gen_ai.{side}.messages" in span.attributes:
        return _json(span.attributes[f"gen_ai.{side}.messages"])
    return None


def _input(span: RawSpan) -> Any:
    return _value(span, "input")


def _output(span: RawSpan) -> Any:
    return _value(span, "output")


def _oi_messages(span: RawSpan, direction: str) -> list[tuple[str, str]]:
    messages: dict[int, dict[str, str]] = {}
    for key, value in span.attributes.items():
        m = OI_MESSAGE.fullmatch(key)
        if m and m.group(1) == direction:
            messages.setdefault(int(m.group(2)), {})[m.group(3)] = str(value)
    return [(msg.get("role", ""), msg.get("content", "")) for _, msg in sorted(messages.items())]


def _genai_messages(raw: Any, role: str | None = None) -> list[tuple[str, str]]:
    """GenAI semconv messages: [{"role", "parts": [{"type": "text", "content"}]}]."""
    parsed = _json(raw)
    if not isinstance(parsed, list):
        return [(role or "", str(raw))]  # hashed or truncated: keep the text as is
    out = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        parts = item.get("parts", [item]) if role is None else [item]
        text = " ".join(str(p.get("content", "")) for p in parts
                        if isinstance(p, dict) and p.get("type", "text") == "text")
        out.append((role or str(item.get("role", "")), text))
    return out


def _render(messages: list[tuple[str, str]]) -> str | None:
    return "\n".join(f"{role}: {text}" for role, text in messages) if messages else None


def _prompt(span: RawSpan) -> str | None:
    messages = _oi_messages(span, "input")
    if not messages:
        attrs = span.attributes
        if "gen_ai.system_instructions" in attrs:
            messages += _genai_messages(attrs["gen_ai.system_instructions"], role="system")
        if "gen_ai.input.messages" in attrs:
            messages += _genai_messages(attrs["gen_ai.input.messages"])
    return _render(messages)


def _response(span: RawSpan) -> str | None:
    messages = _oi_messages(span, "output")
    if not messages and "gen_ai.output.messages" in span.attributes:
        messages = _genai_messages(span.attributes["gen_ai.output.messages"])
    return "\n".join(text for _, text in messages) if messages else None
