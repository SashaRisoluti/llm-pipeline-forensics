# OTLP Trace Ingestion — Design Spec

**Date:** 2026-12-03
**Status:** Approved
**Scope:** v0.2 deliverable 1, "Ingestion of existing traces"

## Goal

Accept spans from pipelines that are already instrumented with OpenTelemetry (GenAI semantic conventions) or OpenInference (Phoenix, LangChain, LlamaIndex, OpenAI instrumentors). Map them to pipeline steps and store them in the existing trace format, so the judge walk-back and the UI work on them unchanged. The built-in demo pipeline keeps its own exporter.

## Decisions

| Decision | Choice | Alternatives considered |
| --- | --- | --- |
| Endpoint | `POST /v1/traces` on the existing FastAPI app (port 8000); compose also maps 4318 → 8000 | Separate listener on 4318 (two servers); an OTel Collector in front writing files (extra container) |
| Encodings | Protobuf and JSON, optional gzip | JSON only (Python exporters send protobuf only) |
| Decoder | `opentelemetry-proto` generated classes; JSON ids converted from hex to base64, then `json_format.ParseDict` into the same message | Hand-written protobuf decoder (no dependency, more code at a trust boundary) |
| Assembly | Staging table `otlp_spans` keyed by (trace_id, span_id); every request rebuilds each trace it touched | Reuse `ForensicsExporter` (flushes on root, loses late spans); finalise after a quiet period (background task, still loses late spans) |
| Default span → step mapping | **Direct children of the root span are steps** (M1); a trace with only a root span is one step | Every LLM-like span is a step (misses deterministic steps); no default (traces not diagnosable until configured) |
| Prompt and response storage | **Truncated, configurable**: `content = "truncate"` (default, 4000 characters), `"full"` or `"hash"` | Full text only; hash only (the judge could not score ingested traces) |
| Steps with no captured content | **Marked unjudgeable** in `diagnose()`: placeholder score, never blamed, never a baseline | Send `null` input and output to the judge (meaningless scores) |
| Config format | TOML, read with stdlib `tomllib`, path in `FORENSICS_INGEST_CONFIG` | YAML (new dependency); JSON (no comments); environment variables (too limited for rule lists) |

## Config file

```toml
[ingest]
max_body_bytes = 5_000_000
max_spans_per_trace = 2000
content = "truncate"        # truncate | full | hash
truncate_chars = 4000

# Checked in order on every span; the first match wins.
# All fields given in one rule must hold. `step` defaults to the span name.
[[steps]]
step = "retrieve"
span_name = "*Retriever"    # fnmatch glob on the span name

[[steps]]
step = "generate"
attribute = "openinference.span.kind"
equals = "LLM"              # omit `equals` to match when the attribute exists

[[steps]]
step = "extract"
under = "extract*"          # the span or one of its ancestors has a name matching this glob
```

With no `[[steps]]`, the default mapping (M1) applies.

## Mapping semantics

- **Root:** the span with no parent id. Spans whose parent has not arrived are treated as children of the root (or of a placeholder root, if the root has not arrived either) until the parent arrives.
- **Steps:** a span matched by a rule is a step. Without rules, spans marked `forensics.step` by the SDK are the steps, if the trace has any (see the SDK spec); otherwise the direct children of the root are. If a matched span sits inside another matched span, the outermost one wins.
- **Folding:** every other span below a step folds into that step. Spans that are neither a step nor below one are left out of the trace document; they stay in staging.
- **Root record:** if the root is not a step, it becomes the step `pipeline`, which the engine and UI already skip.
- **Order and names:** steps are ordered by start time. A repeated step name gets a suffix (`generate#2`), because the UI and eval creation use the step name as a key.

## Field mapping

| `SpanRecord` field | OpenInference | GenAI semconv | Step with folded spans |
| --- | --- | --- | --- |
| status, error | status code ERROR; status message, else `exception.message` event | same, plus `error.type` | error if the step or any folded span errored; first error message |
| latency_ms, started_at | end − start, start | same | the step span's own |
| tokens_in, tokens_out | `llm.token_count.prompt`, `llm.token_count.completion` | `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens` (legacy `prompt_tokens`, `completion_tokens`) | the step's own if set, else the sum of folded spans |
| input, output | `input.value`, `output.value` (parsed when the mime type is JSON) | `gen_ai.input.messages`, `gen_ai.output.messages` (parsed JSON) | the step's own if set, else the first (input) or last (output) folded span that has one |
| prompt, raw_response | `llm.input_messages.N.message.{role,content}`, `llm.output_messages.N.message.content` | `gen_ai.system_instructions` + `gen_ai.input.messages`, text parts of `gen_ai.output.messages` | same rule as input and output |
| confidence | — | — | null |

`opentelemetry-instrumentation-openai-v2` only puts message content on spans with `OTEL_SEMCONV_STABILITY_OPT_IN=gen_ai_latest_experimental` and `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=span_only`. Without them, steps arrive with no content and are marked unjudgeable.

## Privacy

- Only the attribute keys listed above, plus keys named in `attribute` rules, are kept. Every other attribute is dropped at parse time, before anything is stored.
- The `content` setting applies at parse time to every content value and error message. Content values are `input.value`, `output.value`, message contents, `gen_ai.*.messages` and `gen_ai.system_instructions`.
  - `truncate`: the first `truncate_chars` characters, then a `…[truncated]` marker.
  - `hash`: `sha256:<hex>`.
- The built-in demo pipeline is unaffected: its documents are synthetic.

## Limits and failure handling

| Case | Response |
| --- | --- |
| Body larger than `max_body_bytes` (checked on `Content-Length`, while streaming, and after gzip decompression) | 413 |
| Content type other than `application/x-protobuf` or `application/json`; content encoding other than gzip or identity | 415 |
| Body that cannot be decoded | 400 |
| Invalid span (trace id not 16 bytes or all zero, span id not 8 bytes or all zero, parent id of wrong length, end before start) | 200; span rejected and counted in `partial_success` |
| Spans beyond `max_spans_per_trace` | 200; extra spans rejected and counted in `partial_success` |
| Duplicate span id, in one batch or across batches | upsert; last write wins (OTLP retries resend whole batches) |
| Spans out of order or across batches; parent missing | stored; the trace is rebuilt on every batch, so it becomes complete when the last span arrives |
| Late spans for a trace that was already flagged | trace rebuilt; the `flagged` mark and diagnosis are kept |

Writes from ingestion are serialised with a lock, because FastAPI runs requests in a thread pool on one SQLite connection.

## Out of scope

Authentication (the endpoint has none, like the rest of the API: do not expose it beyond localhost) · `/v1/logs` (GenAI content sent as log events) · `doc_id` for ingested traces (left null) · the `@forensics.step` SDK (deliverable 2).

## Testing

Fixtures in `backend/tests/fixtures/otlp/` are recorded by `record_fixtures.py` from two instrumentors running against fake LLMs: `openinference-instrumentation-langchain` and `opentelemetry-instrumentation-openai-v2`. `VERSIONS.txt` lists the exact package versions. The JSON fixture is derived from a protobuf fixture, because no Python exporter sends OTLP/JSON. The tests cover:

- parsing both conventions and both encodings;
- the mapping rules;
- out-of-order and batched spans, duplicate ids, oversized bodies;
- an end-to-end test that ingests a fixture, diagnoses it with a stub judge and checks the root-cause step.

## Follow-up decisions (2026-12-03)

- `content = "hash"` also hashes error messages; the diagnosis then shows the hash instead of the error text. Accepted.
- The `examples/langchain_rag/` example (deliverable 5) ships a rules file, so LangChain's trivial runnables (prompt template, output parser) are not judged as steps.
- A shared token for `/v1/traces` is deferred until later.
