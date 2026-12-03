# Pipeline SDK — Design Spec

**Date:** 2026-12-03
**Status:** Approved
**Scope:** v0.2 deliverable 2, "Minimal SDK for custom pipelines"

## Goal

Let a hand-written pipeline emit spans that the ingestion endpoint (`POST /v1/traces`) turns into diagnosable steps, with one decorator or one `with` block per step.

```python
import forensics_sdk as forensics

forensics.init()                        # optional: only when the app has no OpenTelemetry setup

@forensics.step("extract")
def extract(doc: str) -> dict: ...

with forensics.pipeline("invoice"):
    entities = extract(doc)
    with forensics.step("summarize") as s:
        s.input(entities)
        s.output(summary := summarise(entities))
```

## Decisions

| Decision | Choice | Alternatives considered |
| --- | --- | --- |
| Packaging | Separate lightweight distribution `forensics-sdk` in `sdk/`, imported as `forensics_sdk`. Depends only on `opentelemetry-api`, `opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http`. Python 3.11+ | Inside the backend's `forensics` package (users would install fastapi and the LLM clients); rename the engine package to free the name `forensics` (rename across the backend) |
| Span format | OpenInference attributes the server already reads: `input.value`, `output.value`, `*.mime_type`. Marker attributes `forensics.step=<name>` and `forensics.pipeline=<name>` | A custom format (the server would need a third convention) |
| Server recognition | Spans carrying `forensics.step` are steps wherever they sit in the trace, ahead of the default "children of the root" rule. Rules from a config file still come first | Rely on the default rule (breaks when steps run inside a web request span) |
| Capture | The decorator records the bound arguments as input and the return value as output, unless the step opts out with `capture=False`. Explicit `s.input()` / `s.output()` calls always record | Record arguments and return values with no opt-out; record only explicit calls (the decorator alone would give the judge nothing) |
| Tracer | The global OpenTelemetry tracer, so the SDK works with an existing setup. `init()` installs a provider with a batching OTLP/HTTP exporter only when none is installed | Its own tracer provider (spans would not join the app's existing traces) |

## Behaviour

- **Forms:** `step(name)` and `pipeline(name)` both work as a decorator and as a context manager. The decorator supports plain and async functions; generators are not supported.
- **Values:**
  - Strings are recorded as text.
  - Other values are recorded as JSON. Pydantic models are converted with `model_dump(mode="json")`, dataclasses with `asdict`, and any other object with `str()`.
  - When the decorator captures arguments, `self` and `cls` are left out.
- **Errors:** an exception inside a step sets the span status to ERROR, records an `exception` event and is re-raised.
- **`init(endpoint=None, service_name="forensics-pipeline")`:**
  - `endpoint` is the server base URL, and `/v1/traces` is appended to it.
  - Without an endpoint, the exporter reads the standard `OTEL_EXPORTER_OTLP_*` variables, and defaults to `http://localhost:4318`.
  - It returns the new provider, so the caller can flush and shut it down. It returns `None` when a provider was already installed.
- **Privacy:** the server truncates content (4,000 characters by default) before storage, but captured values still leave the process in full. Use `capture=False` on steps that handle personal data.

## Testing

- **SDK tests** use an in-memory exporter: span names, markers, captured input and output, opt-out, explicit calls, errors, async functions, nesting under a foreign root span, and `init()` in a fresh process.
- **Server tests** use a fixture recorded with the SDK: a pipeline running inside an HTTP request span. They check that ingestion finds the SDK steps.
- **CI** gets an `sdk` job running ruff, mypy and pytest.

## Out of scope

Moving the built-in demo pipeline onto the SDK · generator steps · publishing the SDK to PyPI (deliverable 4).
