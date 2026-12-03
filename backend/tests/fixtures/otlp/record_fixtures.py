"""Record the OTLP fixtures in this folder.

Runs small pipelines against fake LLMs (no network), captures their spans with an
in-memory exporter and encodes them with the OTLP exporter's own encoder, so each
.pb file holds the bytes an OTLP/HTTP exporter would POST to /v1/traces.

    python -m venv /tmp/rec && /tmp/rec/bin/pip install -r requirements.txt
    /tmp/rec/bin/python record_fixtures.py            # every scenario
    /tmp/rec/bin/python record_fixtures.py sdk        # one scenario

The OpenAI and SDK scenarios each run in their own process: the GenAI
instrumentation reads its settings from the environment when it is set up, and
the SDK uses the process-wide tracer provider, which can only be set once.
"""

import base64
import contextlib
import json
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Any

from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

HERE = Path(__file__).parent
PACKAGES = [
    "langchain-core", "openinference-instrumentation-langchain",
    "openinference-semantic-conventions", "openai", "opentelemetry-instrumentation-openai-v2",
    "opentelemetry-util-genai", "opentelemetry-sdk", "opentelemetry-exporter-otlp-proto-common",
    "opentelemetry-proto", "forensics-sdk",
]


def _provider() -> tuple[TracerProvider, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def _save(name: str, exporter: InMemorySpanExporter) -> bytes:
    body: bytes = encode_spans(exporter.get_finished_spans()).SerializeToString()
    (HERE / f"{name}.pb").write_bytes(body)
    print(f"{name}.pb: {len(exporter.get_finished_spans())} spans")
    return body


def record_langchain() -> None:
    from langchain_core.callbacks import CallbackManagerForRetrieverRun
    from langchain_core.documents import Document
    from langchain_core.language_models.fake_chat_models import FakeListChatModel
    from langchain_core.output_parsers import StrOutputParser
    from langchain_core.prompts import ChatPromptTemplate
    from langchain_core.retrievers import BaseRetriever
    from langchain_core.runnables import RunnableLambda, RunnablePassthrough
    from openinference.instrumentation.langchain import LangChainInstrumentor

    provider, exporter = _provider()
    LangChainInstrumentor().instrument(tracer_provider=provider)

    docs = [
        Document(
            page_content="Invoice INV-1042 from Nordlys ApS: total 12,400 DKK, due 2026-12-15."),
        Document(page_content="Contract with Fjord Insurance renews on 2027-01-01."),
    ]

    class KeywordRetriever(BaseRetriever):
        def _get_relevant_documents(
            self, query: str, *, run_manager: CallbackManagerForRetrieverRun
        ) -> list[Document]:
            words = set(query.lower().split())
            return [max(docs, key=lambda d: len(words & set(d.page_content.lower().split())))]

    retriever = KeywordRetriever()
    prompt = ChatPromptTemplate.from_messages([
        ("system", "Answer only from the context.\n\nContext:\n{context}"),
        ("human", "{question}"),
    ])

    def join_docs(docs: list[Document]) -> str:
        return "\n".join(d.page_content for d in docs)

    # the fake model answers with the wrong currency: the fault a judge should catch
    llm = FakeListChatModel(responses=["The invoice total is 12,400 EUR, due 2026-12-15."])
    rag = (
        {"context": retriever | join_docs, "question": RunnablePassthrough()}
        | prompt | llm | StrOutputParser()
    )
    rag.invoke("What is the total of invoice INV-1042?")
    _save("langchain_rag", exporter)
    exporter.clear()

    def parse_amount(text: str) -> float:
        raise ValueError(f"no amount in answer: {text!r}")

    failing = prompt | FakeListChatModel(responses=["I cannot tell."]) | StrOutputParser() \
        | RunnableLambda(parse_amount)
    with contextlib.suppress(ValueError):
        failing.invoke({"context": "Invoice INV-1042", "question": "Total?"})
    _save("langchain_error", exporter)


def record_openai(name: str) -> None:
    import httpx
    from openai import OpenAI
    from opentelemetry.instrumentation.openai_v2 import OpenAIInstrumentor

    provider, exporter = _provider()
    OpenAIInstrumentor().instrument(tracer_provider=provider)
    answers = [
        '{"dates": ["2026-12-15"], "amounts": [12400], "currencies": ["DKK"]}',
        "Invoice from Nordlys ApS for 12,400 EUR, due 15 December 2026.",
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "id": "chatcmpl-fixture", "object": "chat.completion", "created": 0,
            "model": "gpt-4o-mini",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": answers.pop(0)}}],
            "usage": {"prompt_tokens": 42, "completion_tokens": 17, "total_tokens": 59},
        })

    client = OpenAI(api_key="not-a-key", base_url="http://llm.invalid/v1",
                    http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    tracer = provider.get_tracer("invoice-pipeline")
    text = "Invoice INV-1042 from Nordlys ApS: total 12,400 DKK, due 2026-12-15."
    with tracer.start_as_current_span("pipeline"):
        with tracer.start_as_current_span("extract"):
            extracted = client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": "Extract dates, amounts, currencies as JSON."},
                    {"role": "user", "content": text}])
        with tracer.start_as_current_span("summarize"):
            client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user",
                           "content": f"Summarise: {extracted.choices[0].message.content}"}])
    _save(name, exporter)


def record_sdk() -> None:
    import forensics_sdk as forensics
    from opentelemetry import trace

    provider, exporter = _provider()
    trace.set_tracer_provider(provider)
    text = "Invoice INV-1042 from Nordlys ApS: total 12,400 DKK, due 2026-12-15."

    @forensics.step("intake")
    def intake(text: str) -> dict[str, str]:
        return {"doc_id": "INV-1042", "text": text}

    @forensics.step("extract")
    def extract(doc: dict[str, str]) -> dict[str, object]:
        return {"amount": 12400, "currency": "EUR"}  # the fault: DKK became EUR

    # the pipeline runs inside a web request, so the steps are not children of the root
    with provider.get_tracer("web").start_as_current_span("POST /invoices"), \
            forensics.pipeline("invoice"):
        entities = extract(intake(text))
        with forensics.step("summarize") as s:
            s.input(entities)
            s.output("Invoice from Nordlys ApS for 12,400 EUR.")
    _save("sdk_pipeline", exporter)


def write_json(pb_name: str) -> None:
    """OTLP/JSON copy of a protobuf fixture: hex ids, integer enums, camelCase keys."""
    from google.protobuf.json_format import MessageToDict
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    req = ExportTraceServiceRequest.FromString((HERE / f"{pb_name}.pb").read_bytes())
    doc = MessageToDict(req, use_integers_for_enums=True)

    def to_hex(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("traceId", "spanId", "parentSpanId"):
                    node[key] = base64.b64decode(value).hex()
                else:
                    to_hex(value)
        elif isinstance(node, list):
            for item in node:
                to_hex(item)

    to_hex(doc)
    (HERE / f"{pb_name}.json").write_text(json.dumps(doc, indent=1), encoding="utf-8")
    print(f"{pb_name}.json: derived from {pb_name}.pb")


CONTENT_ENV = {"OTEL_SEMCONV_STABILITY_OPT_IN": "gen_ai_latest_experimental",
               "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT": "span_only"}
SUBPROCESS = {"openai_pipeline": CONTENT_ENV, "openai_no_content": {}, "sdk": {}}


def main(names: list[str]) -> None:
    for name in names or ["langchain", *SUBPROCESS]:
        if name == "langchain":
            record_langchain()
            write_json("langchain_rag")
        else:
            env = {k: v for k, v in os.environ.items() if not k.startswith("OTEL_")}
            subprocess.run([sys.executable, __file__, "--child", name],
                           env=env | SUBPROCESS[name], check=True)
    lines = [f"{p}=={version(p)}" for p in PACKAGES]
    (HERE / "VERSIONS.txt").write_text(
        f"python=={sys.version.split()[0]}\n" + "\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        record_sdk() if sys.argv[2] == "sdk" else record_openai(sys.argv[2])
    else:
        main(sys.argv[1:])
