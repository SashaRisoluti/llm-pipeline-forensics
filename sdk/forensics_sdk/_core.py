import dataclasses
import functools
import inspect
import json
from collections.abc import Callable
from contextlib import AbstractContextManager
from types import TracebackType
from typing import Any, ParamSpec, TypeVar, cast

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

P = ParamSpec("P")
R = TypeVar("R")

TRACER_NAME = "forensics_sdk"


def _jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):  # pydantic v2
        return value.model_dump(mode="json")
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    return str(value)


class StepSpan:
    """Handle to the current step's span: record what the step read and produced."""

    def __init__(self, span: trace.Span) -> None:
        self.span = span

    def input(self, value: Any) -> None:
        self._set("input", value)

    def output(self, value: Any) -> None:
        self._set("output", value)

    def _set(self, side: str, value: Any) -> None:
        # OpenInference attributes, which the forensics server reads
        if isinstance(value, str):
            text, mime = value, "text/plain"
        else:
            text, mime = json.dumps(value, default=_jsonable), "application/json"
        self.span.set_attribute(f"{side}.value", text)
        self.span.set_attribute(f"{side}.mime_type", mime)


class step:  # lower-case: used as @forensics.step(...)
    """A pipeline step, as a decorator or a context manager.

    The decorator records the call's arguments as input and the return value as
    output, unless `capture=False`. Explicit `StepSpan.input/output` calls always record.
    """

    _marker = "forensics.step"

    def __init__(self, name: str, *, capture: bool = True) -> None:
        self.name = name
        self.capture = capture
        self._open: list[AbstractContextManager[trace.Span]] = []

    def _start(self) -> AbstractContextManager[trace.Span]:
        return trace.get_tracer(TRACER_NAME).start_as_current_span(
            self.name, attributes={self._marker: self.name})

    def __enter__(self) -> StepSpan:
        cm = self._start()
        self._open.append(cm)
        return StepSpan(cm.__enter__())

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        # the OTel context manager records the exception and sets status ERROR
        self._open.pop().__exit__(exc_type, exc, tb)

    def __call__(self, fn: Callable[P, R]) -> Callable[P, R]:
        signature = inspect.signature(fn)

        def arguments(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
            bound = signature.bind(*args, **kwargs).arguments
            return {k: v for k, v in bound.items() if k not in ("self", "cls")}

        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def run_async(*args: P.args, **kwargs: P.kwargs) -> Any:
                with self._start() as span:
                    s = StepSpan(span)
                    if self.capture:
                        s.input(arguments(args, kwargs))
                    result = await cast(Any, fn)(*args, **kwargs)
                    if self.capture:
                        s.output(result)
                    return result
            return cast(Callable[P, R], run_async)

        @functools.wraps(fn)
        def run(*args: P.args, **kwargs: P.kwargs) -> R:
            with self._start() as span:
                s = StepSpan(span)
                if self.capture:
                    s.input(arguments(args, kwargs))
                result = fn(*args, **kwargs)
                if self.capture:
                    s.output(result)
                return result
        return run


class pipeline(step):
    """One pipeline run: the parent of its steps. Same forms as `step`."""

    _marker = "forensics.pipeline"


def init(endpoint: str | None = None, *,
         service_name: str = "forensics-pipeline") -> TracerProvider | None:
    """Send spans to a forensics server, unless the app already set up OpenTelemetry.

    `endpoint` is the server base URL (`/v1/traces` is appended); without it the
    exporter reads OTEL_EXPORTER_OTLP_* and defaults to http://localhost:4318.
    Returns the new provider (flush or shut it down on exit), or None.
    """
    if isinstance(trace.get_tracer_provider(), TracerProvider):
        return None
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    url = endpoint.rstrip("/") + "/v1/traces" if endpoint else None
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=url)))
    trace.set_tracer_provider(provider)
    return provider
