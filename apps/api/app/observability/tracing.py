"""OpenTelemetry setup and explicit-parent spans.

Spans take their parent explicitly instead of from the ambient context: streaming
responses are produced by generators that outlive the handler, where attaching and
detaching context variables is unreliable.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import Span, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from app.core.config import Settings

tracer = trace.get_tracer("relay.gateway")
_propagator = TraceContextTextMapPropagator()


def configure_tracing(settings: Settings, service: str) -> TracerProvider:
    provider = TracerProvider(
        resource=Resource.create(
            {"service.name": service, "deployment.environment.name": settings.environment}
        ),
        sampler=ParentBased(TraceIdRatioBased(settings.otel_sample_ratio)),
    )
    if settings.otel_endpoint:
        exporter = OTLPSpanExporter(endpoint=settings.otel_endpoint, insecure=True)
        provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return provider


def start_root(name: str, headers: dict[str, str], attributes: dict[str, Any]) -> Span:
    return tracer.start_span(name, context=_propagator.extract(headers), attributes=attributes)


def trace_id_of(span: Span) -> str | None:
    ctx = span.get_span_context()
    return f"{ctx.trace_id:032x}" if ctx.is_valid else None


def start_child(parent: Span, name: str, **attributes: Any) -> Span:
    clean = {k: v for k, v in attributes.items() if v is not None}
    return tracer.start_span(name, context=trace.set_span_in_context(parent), attributes=clean)


def fail(span: Span, message: str) -> None:
    span.set_status(Status(StatusCode.ERROR, message))


@contextmanager
def child(parent: Span, name: str, **attributes: Any) -> Iterator[Span]:
    span = start_child(parent, name, **attributes)
    try:
        yield span
    except Exception as exc:
        # Class name only: messages can carry upstream text.
        fail(span, type(exc).__name__)
        raise
    finally:
        span.end()
