"""LLM providers that speak HTTP (Ollama, OpenAI, Azure OpenAI) and AWS Bedrock.

Secrets and required settings come from the environment only; none has a default model.
"""

import json
import os
import random
import time
from typing import Any

import httpx
from pydantic import BaseModel

from pipeline.llm import LLMCall

RETRYABLE = (429, 503)  # rate limit, temporary overload
BEDROCK_RETRYABLE = ("ThrottlingException", "ServiceUnavailableException")


def _required(value: str | None, env: str) -> str:
    value = value or os.environ.get(env)
    if not value:
        raise ValueError(f"set {env}")
    return value


class _HTTPProvider:
    def __init__(self, http: httpx.Client | None, max_retries: int, base_delay: float) -> None:
        self._http = http or httpx.Client(timeout=300.0)
        self._max_retries = max_retries
        self._base_delay = base_delay

    def _post(self, url: str, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
        delay = self._base_delay
        for attempt in range(self._max_retries):
            resp = self._http.post(url, headers=headers, json=payload)
            if resp.status_code in RETRYABLE and attempt < self._max_retries - 1:
                time.sleep(delay + random.uniform(0, delay / 2))
                delay *= 2
                continue
            resp.raise_for_status()
            data: dict[str, Any] = resp.json()
            return data
        raise ValueError("max_retries must be at least 1")


class OllamaClient(_HTTPProvider):
    """A model served by a local Ollama: $OLLAMA_MODEL (required), $OLLAMA_HOST."""

    def __init__(
        self, model: str | None = None, host: str | None = None, *,
        http: httpx.Client | None = None, max_retries: int = 3, base_delay: float = 2.0,
    ) -> None:
        super().__init__(http, max_retries, base_delay)
        self._model = _required(model, "OLLAMA_MODEL")
        self._host = (host or os.environ.get("OLLAMA_HOST", "http://localhost:11434")).rstrip("/")

    def generate_structured[T: BaseModel](
        self, prompt: str, schema: type[T]
    ) -> tuple[T, LLMCall]:
        data = self._post(f"{self._host}/api/chat", {}, {
            "model": self._model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "format": schema.model_json_schema(),  # constrains the reply to the schema
            "options": {"temperature": 0},
        })
        text = data["message"]["content"] or ""
        call = LLMCall(prompt=prompt, raw_response=text,
                       tokens_in=data.get("prompt_eval_count", 0),
                       tokens_out=data.get("eval_count", 0))
        return schema.model_validate_json(text), call


class _ChatCompletions(_HTTPProvider):
    """The OpenAI chat-completions wire format, shared by OpenAI and Azure."""

    def _complete[T: BaseModel](
        self, url: str, headers: dict[str, str], extra: dict[str, Any], prompt: str,
        schema: type[T],
    ) -> tuple[T, LLMCall]:
        data = self._post(url, headers, {
            **extra,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "response_format": {"type": "json_schema", "json_schema": {
                # not strict: strict mode rejects schemas with defaults or ranges
                "name": schema.__name__, "schema": schema.model_json_schema(), "strict": False}},
        })
        text = data["choices"][0]["message"]["content"] or ""
        usage = data.get("usage") or {}
        call = LLMCall(prompt=prompt, raw_response=text,
                       tokens_in=usage.get("prompt_tokens", 0),
                       tokens_out=usage.get("completion_tokens", 0))
        return schema.model_validate_json(text), call


class OpenAIClient(_ChatCompletions):
    """OpenAI, or any compatible server: $OPENAI_API_KEY and $OPENAI_MODEL (required),
    $OPENAI_BASE_URL (default https://api.openai.com/v1)."""

    def __init__(
        self, model: str | None = None, *, http: httpx.Client | None = None,
        max_retries: int = 5, base_delay: float = 2.0,
    ) -> None:
        super().__init__(http, max_retries, base_delay)
        self._key = _required(None, "OPENAI_API_KEY")
        self._model = _required(model, "OPENAI_MODEL")
        self._base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")

    def generate_structured[T: BaseModel](
        self, prompt: str, schema: type[T]
    ) -> tuple[T, LLMCall]:
        return self._complete(f"{self._base}/chat/completions",
                              {"Authorization": f"Bearer {self._key}"},
                              {"model": self._model}, prompt, schema)


class AzureOpenAIClient(_ChatCompletions):
    """Azure OpenAI: $AZURE_OPENAI_API_KEY, $AZURE_OPENAI_ENDPOINT, $AZURE_OPENAI_API_VERSION
    and the deployment name in $AZURE_OPENAI_DEPLOYMENT (all required)."""

    def __init__(
        self, model: str | None = None, *, http: httpx.Client | None = None,
        max_retries: int = 5, base_delay: float = 2.0,
    ) -> None:
        super().__init__(http, max_retries, base_delay)
        self._endpoint = _required(None, "AZURE_OPENAI_ENDPOINT").rstrip("/")
        self._key = _required(None, "AZURE_OPENAI_API_KEY")
        self._version = _required(None, "AZURE_OPENAI_API_VERSION")
        self._deployment = _required(model, "AZURE_OPENAI_DEPLOYMENT")

    def generate_structured[T: BaseModel](
        self, prompt: str, schema: type[T]
    ) -> tuple[T, LLMCall]:
        url = (f"{self._endpoint}/openai/deployments/{self._deployment}/chat/completions"
               f"?api-version={self._version}")
        return self._complete(url, {"api-key": self._key}, {}, prompt, schema)


class BedrockClient:
    """A model on AWS Bedrock, through boto3 (`pip install -e ".[bedrock]"`).

    $BEDROCK_MODEL_ID is required. Region and credentials come from the standard AWS chain
    (AWS_REGION, AWS_PROFILE, ...). The model needs tool use with a forced tool choice,
    which is how the response schema is enforced.
    """

    def __init__(
        self, model: str | None = None, *, client: Any = None, max_retries: int = 5,
        base_delay: float = 2.0,
    ) -> None:
        self._model = _required(model, "BEDROCK_MODEL_ID")
        if client is None:
            import boto3

            client = boto3.client("bedrock-runtime")
        self._client = client
        self._max_retries = max_retries
        self._base_delay = base_delay

    def _converse(self, **request: Any) -> dict[str, Any]:
        delay = self._base_delay
        for attempt in range(self._max_retries):
            try:
                data: dict[str, Any] = self._client.converse(**request)
            except Exception as exc:  # botocore's ClientError, matched by code
                code = getattr(exc, "response", {}).get("Error", {}).get("Code")
                if code not in BEDROCK_RETRYABLE or attempt == self._max_retries - 1:
                    raise
                time.sleep(delay + random.uniform(0, delay / 2))
                delay *= 2
                continue
            return data
        raise ValueError("max_retries must be at least 1")

    def generate_structured[T: BaseModel](
        self, prompt: str, schema: type[T]
    ) -> tuple[T, LLMCall]:
        tool = schema.__name__
        data = self._converse(
            modelId=self._model,
            messages=[{"role": "user", "content": [{"text": prompt}]}],
            inferenceConfig={"temperature": 0},
            toolConfig={
                "tools": [{"toolSpec": {"name": tool, "inputSchema": {
                    "json": schema.model_json_schema()}}}],
                "toolChoice": {"tool": {"name": tool}},
            })
        blocks = data["output"]["message"]["content"]
        tool_use = next((b["toolUse"] for b in blocks if "toolUse" in b), None)
        if tool_use is None:
            raise ValueError("Bedrock reply has no tool call")
        text = json.dumps(tool_use["input"])
        usage = data.get("usage") or {}
        call = LLMCall(prompt=prompt, raw_response=text,
                       tokens_in=usage.get("inputTokens", 0),
                       tokens_out=usage.get("outputTokens", 0))
        return schema.model_validate_json(text), call
