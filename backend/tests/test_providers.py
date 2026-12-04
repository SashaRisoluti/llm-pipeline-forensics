import json
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from pipeline.llm import PROVIDERS, make_provider
from pipeline.providers import AzureOpenAIClient, OllamaClient, OpenAIClient


class Out(BaseModel):
    answer: str


def transport(responses: list[httpx.Response], seen: list[httpx.Request]) -> httpx.Client:
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return queue.pop(0)

    return httpx.Client(transport=httpx.MockTransport(handler))


def body(request: httpx.Request) -> dict[str, Any]:
    parsed: dict[str, Any] = json.loads(request.content)
    return parsed


def openai_reply(text: str = '{"answer": "42"}') -> httpx.Response:
    return httpx.Response(200, json={
        "choices": [{"message": {"content": text}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 4}})


def test_ollama_request_and_response() -> None:
    seen: list[httpx.Request] = []
    client = OllamaClient(model="m1", host="http://ollama.local:11434", http=transport([
        httpx.Response(200, json={"message": {"content": '{"answer": "42"}'},
                                  "prompt_eval_count": 11, "eval_count": 4})], seen))
    out, call = client.generate_structured("q?", Out)
    assert out == Out(answer="42")
    assert (call.prompt, call.tokens_in, call.tokens_out) == ("q?", 11, 4)
    assert str(seen[0].url) == "http://ollama.local:11434/api/chat"
    sent = body(seen[0])
    assert sent["model"] == "m1" and sent["stream"] is False
    assert sent["format"] == Out.model_json_schema()
    assert sent["messages"] == [{"role": "user", "content": "q?"}]
    assert sent["options"]["temperature"] == 0


def test_ollama_requires_a_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OLLAMA_MODEL", raising=False)
    with pytest.raises(ValueError, match="OLLAMA_MODEL"):
        OllamaClient()


def test_openai_request_and_response(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    seen: list[httpx.Request] = []
    client = OpenAIClient(model="m1", http=transport([openai_reply()], seen))
    out, call = client.generate_structured("q?", Out)
    assert out == Out(answer="42") and (call.tokens_in, call.tokens_out) == (11, 4)
    assert str(seen[0].url) == "https://api.openai.com/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer test-key"
    sent = body(seen[0])
    assert sent["model"] == "m1" and sent["temperature"] == 0
    assert sent["response_format"]["type"] == "json_schema"
    assert sent["response_format"]["json_schema"]["schema"] == Out.model_json_schema()


def test_openai_requires_key_and_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        OpenAIClient(model="m1")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    with pytest.raises(ValueError, match="OPENAI_MODEL"):
        OpenAIClient()


def test_azure_url_header_and_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {"AZURE_OPENAI_API_KEY": "az-key",
                        "AZURE_OPENAI_ENDPOINT": "https://res.openai.azure.com/",
                        "AZURE_OPENAI_API_VERSION": "2099-01-01"}.items():
        monkeypatch.setenv(name, value)
    seen: list[httpx.Request] = []
    client = AzureOpenAIClient(model="dep1", http=transport([openai_reply()], seen))
    out, _ = client.generate_structured("q?", Out)
    assert out == Out(answer="42")
    assert str(seen[0].url) == (
        "https://res.openai.azure.com/openai/deployments/dep1/chat/completions"
        "?api-version=2099-01-01")
    assert seen[0].headers["api-key"] == "az-key"
    assert "authorization" not in seen[0].headers
    assert "model" not in body(seen[0])


def test_azure_requires_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT",
                 "AZURE_OPENAI_API_VERSION", "AZURE_OPENAI_DEPLOYMENT"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValueError, match="AZURE_OPENAI_ENDPOINT"):
        AzureOpenAIClient(model="dep1")


@pytest.mark.parametrize("status", [429, 503])
def test_retries_then_succeeds(status: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    seen: list[httpx.Request] = []
    client = OpenAIClient(model="m1", base_delay=0.0, http=transport(
        [httpx.Response(status), openai_reply()], seen))
    out, _ = client.generate_structured("q?", Out)
    assert out == Out(answer="42") and len(seen) == 2


def test_gives_up_after_max_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    seen: list[httpx.Request] = []
    client = OpenAIClient(model="m1", max_retries=2, base_delay=0.0, http=transport(
        [httpx.Response(429), httpx.Response(429)], seen))
    with pytest.raises(httpx.HTTPStatusError):
        client.generate_structured("q?", Out)
    assert len(seen) == 2


def test_other_errors_are_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    seen: list[httpx.Request] = []
    client = OpenAIClient(model="m1", base_delay=0.0, http=transport(
        [httpx.Response(401)], seen))
    with pytest.raises(httpx.HTTPStatusError):
        client.generate_structured("q?", Out)
    assert len(seen) == 1


def test_invalid_json_raises_validation_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import ValidationError

    monkeypatch.setenv("OPENAI_API_KEY", "k")
    client = OpenAIClient(model="m1", http=transport([openai_reply('{"x": 1}')], []))
    with pytest.raises(ValidationError):
        client.generate_structured("q?", Out)


def test_registered_and_selectable(monkeypatch: pytest.MonkeyPatch) -> None:
    assert {"ollama", "openai", "azure"} <= set(PROVIDERS)
    monkeypatch.setenv("OLLAMA_MODEL", "m1")
    assert isinstance(make_provider("ollama"), OllamaClient)
