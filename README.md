# llm-pipeline-forensics

**Find the step where a multi-step LLM pipeline went wrong — in seconds, not hours — and make sure it stays fixed.**

On a seeded benchmark of injected faults it names the right failing step for 7 of 12 corrupted documents, with a median of 30 s from flag to diagnosis.

[![tests](https://github.com/SashaRisoluti/llm-pipeline-forensics/actions/workflows/tests.yml/badge.svg)](https://github.com/SashaRisoluti/llm-pipeline-forensics/actions/workflows/tests.yml)
![licence](https://img.shields.io/badge/licence-MIT-blue)

![Dashboard: most common failure types, failures per pipeline step, flagged traces over time and eval pass rate](docs/img/dashboard.png)

## Why it matters

When a document pipeline (intake → extraction → classification → summarisation) returns a wrong summary, the visible error is rarely where the fault started. A hallucinated amount in extraction becomes a wrong category, then a confident but wrong summary. Teams debug this by reading logs step by step.

This tool records every step as an OpenTelemetry span and, when a run is flagged, walks the trace backwards with an LLM judge to find **the first step where quality collapsed**. Confirmed diagnoses become **regression eval cases**, so a known failure that comes back is caught automatically. This is the observability and evaluation layer that regulated organisations need before they put LLM pipelines in front of staff or customers.

## Quickstart

```bash
export GEMINI_API_KEY=...            # Google AI Studio, free tier works
docker compose up -d --build && docker compose exec backend python -m scripts.run_batch --n 50 --seed 42
# open http://localhost:5173
```

## How it works

```
synthetic documents ──► intake ──► extraction ──► classification ──► summarisation
 (invoices, contracts,        │            │                │                 │
  meeting notes, reports,     └────────────┴── OpenTelemetry spans ───────────┘
  receipts;                                         │
  ~20% deliberately corrupted)                      │
                                                    ▼
                                SQLite + JSON traces ─► FastAPI ─► React UI
                                                    │
                        flag a bad run ─► LLM judge scores each step 1–5
                                                    │
               root cause = earliest step scoring ≥ 2 below the previous judged step
          (the first step is compared with 5; a step that errored scores 1;
                 a step the judge could not score is skipped)
                                                    │
                       second LLM call assigns one failure category
                                                    │
                  confirm ─► eval case ─► re-run eval set to check regressions
```

**What each span records:** prompt, raw response, token counts, latency, confidence.

**Failure categories:** extraction hallucination · misclassification · propagation error · context loss · prompt failure.

**Synthetic data with known faults.** The generator produces five document types and injects three kinds of corruption (stripped dates, currency mismatch, ambiguous category), so every diagnosis can be checked against the fault that was actually injected.

## Results

Of 50 seeded synthetic documents, 12 carry an injected fault. Each one is flagged, diagnosed, and scored against where that fault is expected to show up: stripped dates and currency mismatch at extraction (extraction hallucination), ambiguous category at classification (misclassification).

| Metric | Value |
|---|---|
| Root-cause step correctly identified on corrupted documents | 7 / 12 (58 %) |
| Failure category matching the injected corruption | 7 / 12 (58 %) |
| Median time from flag to diagnosis | 29.6 s |

| Corruption | n | Root-cause step correct | Category correct | Median flag→diagnosis (s) |
|---|---|---|---|---|
| ambiguous category | 3 | 0 / 3 | 0 / 3 | 32.2 |
| currency mismatch | 5 | 5 / 5 | 5 / 5 | 39.7 |
| stripped dates | 4 | 2 / 4 | 2 / 4 | 17.4 |

Reproduce with `cd backend && python -m scripts.evaluate_diagnosis --n 50 --seed 42` (needs `GEMINI_API_KEY`; measured with `gemini-3.5-flash-lite` on 2026-11-17, 0 / 50 pipeline runs errored). Runs whose pipeline errors are reported and left out of the scores.

Currency mismatches are traced reliably; ambiguous-category faults are not yet traced to classification. Twelve documents is a small sample, so read the percentages as indicative. The timing is wall-clock and includes retry back-off on the Gemini free tier.

## Interface

![Trace view: the four pipeline steps as a graph, with the selected step's input, output, prompt and raw response](docs/img/trace.png)

## API

| Method | Endpoint | Purpose |
|---|---|---|
| POST | `/api/runs` | Run the pipeline on a document |
| GET | `/api/traces`, `/api/traces/{id}` | List and inspect traces |
| POST | `/api/traces/{id}/flag` | Flag a bad run and trigger diagnosis |
| GET | `/api/traces/{id}/diagnosis` | Root cause, per-step scores, category |
| POST/GET | `/api/evals` | Create or list eval cases |
| POST | `/api/evals/run` | Re-run the eval set |
| GET | `/api/stats` | Aggregates for the dashboard |
| POST | `/v1/traces` | Ingest OTLP/HTTP spans from your own pipeline |

## Ingest your own traces

The backend accepts OpenTelemetry trace exports at `POST /v1/traces` (OTLP/HTTP, protobuf or JSON, optionally gzip-compressed). Spans that follow the OpenInference conventions (Phoenix, LangChain and LlamaIndex instrumentors) or the OpenTelemetry GenAI conventions are mapped to pipeline steps. You can then flag and diagnose them like the built-in demo.

Point your instrumented pipeline at the server:

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318   # Docker Compose; use :8000 when running uvicorn directly
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
# opentelemetry-instrumentation-openai-v2 only puts prompts and responses on spans with:
export OTEL_SEMCONV_STABILITY_OPT_IN=gen_ai_latest_experimental
export OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=span_only
```

**Hand-written pipelines.** The SDK in [`sdk/`](sdk/) (`pip install -e sdk`) marks each step with one decorator or one `with` block:

```python
import forensics_sdk as forensics

forensics.init("http://localhost:4318")    # skip if your app already configures OpenTelemetry

@forensics.step("extract")                 # records arguments and return value
def extract(doc: str) -> dict: ...

@forensics.step("kyc", capture=False)      # opt out for steps that handle personal data
def kyc(cpr_number: str) -> bool: ...

with forensics.pipeline("invoice"):
    entities = extract(doc)
    with forensics.step("summarize") as s:
        s.input(entities)
        s.output(summary := summarise(entities))
```

SDK steps are found wherever they sit in the trace, for example inside a web request span. Captured values leave your process in full; the server truncates them before storage.

**Mapping spans to steps.** Without a config file, steps marked by the SDK are used if the trace has any; otherwise the direct children of the root span are the steps. Everything below a step folds into it: token counts are summed, and the prompt and response come from the LLM call inside. For other trace shapes, write rules in a TOML file and set `FORENSICS_INGEST_CONFIG` to its path. Rules are checked in order, and the first match wins:

```toml
[ingest]
content = "truncate"        # truncate (default, 4000 characters) | full | hash
truncate_chars = 4000

[[steps]]
step = "retrieve"
span_name = "*Retriever"                 # glob on the span name

[[steps]]
step = "generate"
attribute = "openinference.span.kind"    # attribute present, optionally with a value
equals = "LLM"

[[steps]]
step = "extract"
under = "extract*"                       # the span or one of its ancestors has this name
```

**What is stored.** Prompt and response text is truncated to 4,000 characters before storage by default. Attributes the mapping does not read are dropped. A step that arrives with no input or output is marked unjudgeable instead of being scored. The endpoint has no authentication, so keep it on localhost or a private network. The design is in [docs/design/specs/2026-12-03-otlp-ingest-design.md](docs/design/specs/2026-12-03-otlp-ingest-design.md).

## Choose the judge

The judge can run on a different provider than the pipeline under test: set `JUDGE_PROVIDER` and `JUDGE_MODEL`, or the same keys in a `[judge]` table of the config file. They default to `LLM_PROVIDER`. Keys and endpoints come only from the environment, and there is no default model for the new providers:

| Provider | Required environment |
|---|---|
| `ollama` | `OLLAMA_MODEL`; `OLLAMA_HOST` (default `http://localhost:11434`) |
| `openai` | `OPENAI_API_KEY`, `OPENAI_MODEL`; `OPENAI_BASE_URL` for compatible servers |
| `azure` | `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_VERSION`, `AZURE_OPENAI_DEPLOYMENT` |
| `bedrock` | `BEDROCK_MODEL_ID`, plus AWS credentials and region from the standard chain; install with `pip install -e ".[bedrock]"`. The model must support tool use |
| `gemini` | `GEMINI_API_KEY` |

Judge calls are cached by a hash of provider, model, prompt and response schema, so flagging the same trace again costs nothing. The cache stores the verdict and token counts, never the prompt. Each diagnosis reports `tokens_in`, `tokens_out`, `cost_usd` and `cache_hits`. Cost is estimated from prices you provide, because none ship with the code; a model without a price has cost `null`. An optional spending cap makes the flag endpoint answer `429` once it is reached:

```toml
[judge]
provider = "ollama"
model = "your-model"
cap_usd_per_diagnosis = 0.05    # optional
cap_usd_per_day = 1.00          # optional, rolling 24 hours across diagnoses

[judge.prices."your-model"]     # USD per million tokens; 0 for a local model
input_per_mtok = 0.0
output_per_mtok = 0.0
```

A cap needs a price for the judge's model, otherwise the server refuses to start. The design is in [docs/design/specs/2026-12-04-judge-anywhere-design.md](docs/design/specs/2026-12-04-judge-anywhere-design.md).

## Stack

Python 3.12 · Pydantic v2 · OpenTelemetry SDK with a custom exporter · SQLite · FastAPI · React + react-flow + recharts · Docker Compose · LLM: Gemini Flash-Lite by default, behind a provider interface (`LLM_PROVIDER`: `gemini`, `ollama`, `openai`, `azure`, `bedrock`)

## Development

```bash
cd backend && python -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"
pytest                      # runs fully offline with a mock LLM
ruff check . && mypy .      # lint and strict type check, as in CI
uvicorn api.app:create_default_app --factory --reload
cd ../frontend && npm install && npm run dev
cd ../sdk && pip install -e ".[dev]" && pytest   # the pipeline SDK, tested separately
```

## Limitations

- The judge is itself an LLM: scores are noisy. Diagnoses are suggestions that a human confirms before they become eval cases.
- Documents are synthetic. Real documents (KYC files, credit applications) would need new corruption types and a domain-specific judge prompt.
- The root-cause rule (a drop of ≥ 2 points) is a heuristic; a calibrated threshold is on the roadmap.
- The benchmark has 12 corrupted documents; ambiguous-category faults are currently missed.

## Roadmap

- [ ] Financial document flow (credit application intake) with domain-specific failure categories
- [ ] Judge agreement study: LLM judge vs human labels on 100 traces
- [ ] Measure how many eval cases stay fixed after a prompt change

## Licence

MIT
