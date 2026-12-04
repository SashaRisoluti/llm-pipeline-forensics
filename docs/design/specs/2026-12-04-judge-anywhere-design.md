# Judge anywhere — Design Spec

**Date:** 2026-12-04
**Status:** Draft: defaults marked "open" await the author's decision
**Scope:** v0.2 deliverable 3

## Goal

Run the judge on any of several providers, cache its calls, record tokens and estimated cost per diagnosis, and stop when a spending cap is reached.

## Decisions

| Topic | Choice | Status |
| --- | --- | --- |
| Adapters | Ollama, OpenAI and Azure OpenAI over `httpx` REST; Gemini and llama.cpp exist already. All sit behind the `LLMProvider` protocol and share one retry on 429/503 | Done in this PR |
| Bedrock | `boto3` (optional extra `bedrock`), Converse API; the response schema is the input schema of a forced tool call, so the model must support tool use | Done |
| Models | No default model for any new provider: `OLLAMA_MODEL`, `OPENAI_MODEL`, `AZURE_OPENAI_DEPLOYMENT` are required | Open: default local model is the author's call |
| Default provider | Unchanged: Gemini | Open |
| Judge provider | `JUDGE_PROVIDER` and `JUDGE_MODEL` (or `[judge]` in the config file), defaulting to `LLM_PROVIDER`. The pipeline and the eval re-runs keep `LLM_PROVIDER`. The eval runner's own verdict call is not metered yet | Done, except the eval verdict |
| Cache | SQLite table keyed by `sha256(provider, model, prompt, schema)`. Stores the verdict JSON and token counts, never the prompt. A hit costs 0 | Open: privacy of stored verdicts |
| Cost | `[judge.prices."<model>"]` with `input_per_mtok` and `output_per_mtok` in USD. No prices ship with the code. A model without a price has cost `null` | Done |
| Cap | `cap_usd_per_diagnosis` and `cap_usd_per_day` (rolling 24 hours), both off unless set. A cap with an unpriced model refuses to run. Reaching it raises `SpendingCapReached`; the flag endpoint returns 429 and stores nothing | Open: amounts and scope are the author's call |

## Usage record

Table `judge_usage`: time, trace id, provider, model, tokens in and out, cost, cached. `Diagnosis` gains optional `tokens_in`, `tokens_out`, `cost_usd` and `cache_hits`, so stored diagnoses still load.

## Config

The `[judge]` table lives in the ingestion config file (`FORENSICS_INGEST_CONFIG`). API keys come only from the environment.

```toml
[judge]
provider = "ollama"
model = "..."
cap_usd_per_diagnosis = 0.05
cap_usd_per_day = 1.0

[judge.prices."gpt-4o-mini"]
input_per_mtok = 0.0    # fill in from the provider's price list
output_per_mtok = 0.0
```

## Out of scope

Caching pipeline calls · price tables · a UI for usage.
