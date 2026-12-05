from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Span, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.trace import Status, StatusCode, Tracer

from app.config import settings

SERVICE_NAME = "product-sense-harness"
PRICING_PATH = Path(__file__).resolve().parent / "pricing.json"

logger = logging.getLogger("product_sense.telemetry")
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)

_tracer_provider: TracerProvider | None = None
_tracer: Tracer | None = None


@lru_cache(maxsize=1)
def _load_pricing() -> dict[str, dict[str, float]]:
    """Load per-1M-token USD pricing table from pricing.json."""
    try:
        raw = json.loads(PRICING_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw
    except Exception:
        pass
    return {"default": {"prompt_per_1m": 0.30, "completion_per_1m": 2.50}}


def _coerce_otel_value(value: Any) -> Any:
    """Coerce arbitrary values into OpenTelemetry-compatible attribute primitives."""
    if isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (list, tuple)):
        return [
            v if isinstance(v, (str, bool, int, float)) else str(v)
            for v in value
        ]
    return str(value)


def init_telemetry(exporter: SpanExporter | None = None) -> Tracer:
    """Configure OpenTelemetry TracerProvider for Arize Phoenix / OTLP or test exporter."""
    global _tracer_provider, _tracer

    resource = Resource.create(
        {
            "service.name": SERVICE_NAME,
            "openinference.project.name": settings.phoenix_project_name,
        }
    )
    provider = TracerProvider(resource=resource)

    if exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    elif settings.otel_enabled:
        try:
            endpoint = f"{settings.otel_exporter_otlp_endpoint.rstrip('/')}/v1/traces"
            otlp_exporter = OTLPSpanExporter(endpoint=endpoint, timeout=2)
            provider.add_span_processor(BatchSpanProcessor(otlp_exporter))
        except Exception as exc:
            log_structured(
                "telemetry.init_warning",
                error=str(exc),
                endpoint=settings.otel_exporter_otlp_endpoint,
            )

    _tracer_provider = provider
    try:
        trace.set_tracer_provider(provider)
    except Exception:
        pass

    _tracer = provider.get_tracer(SERVICE_NAME)
    return _tracer


def get_tracer() -> Tracer:
    """Return the configured OpenTelemetry Tracer, falling back to global tracer."""
    if _tracer is not None:
        return _tracer
    return trace.get_tracer(SERVICE_NAME)


def compute_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Compute USD cost for a model call using per-1M-token rates in pricing.json."""
    pricing = _load_pricing()
    normalized = (model or "").removeprefix("models/").strip()
    rates = pricing.get(normalized) or pricing.get("default") or {
        "prompt_per_1m": 0.30,
        "completion_per_1m": 2.50,
    }
    prompt_rate = float(rates.get("prompt_per_1m", 0.30))
    completion_rate = float(rates.get("completion_per_1m", 2.50))

    p_tokens = max(0, int(prompt_tokens or 0))
    c_tokens = max(0, int(completion_tokens or 0))

    cost = (p_tokens / 1_000_000.0) * prompt_rate + (c_tokens / 1_000_000.0) * completion_rate
    return round(cost, 8)


def log_structured(event: str, **fields: Any) -> str:
    """Emit a single-line JSON structured log via product_sense.telemetry."""
    payload: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": event,
        **fields,
    }
    line = json.dumps(payload, default=str, separators=(",", ":"))
    logger.info(line)
    return line


@contextmanager
def start_turn_span(
    session_id: str,
    case_id: str,
    turn_seq: int,
    phase: str,
) -> Iterator[Span]:
    """Start an OpenInference CHAIN span for a single interview turn."""
    tracer = get_tracer()
    with tracer.start_as_current_span("interview.turn") as span:
        span.set_attribute("openinference.span.kind", "CHAIN")
        span.set_attribute("session.id", session_id)
        span.set_attribute("case.id", case_id)
        span.set_attribute("turn.seq", turn_seq)
        span.set_attribute("interview.phase", phase)
        try:
            yield span
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            raise


def record_llm_attributes(
    span: Span | None,
    *,
    model: str,
    thinking_budget: int | None,
    prompt_tokens: int,
    completion_tokens: int,
    api_status_code: int,
    input_preview: str = "",
    output_preview: str = "",
    error_type: str | None = None,
) -> None:
    """Populate OpenInference LLM semantic attributes and cost on a span."""
    if span is None:
        return

    p_tokens = max(0, int(prompt_tokens or 0))
    c_tokens = max(0, int(completion_tokens or 0))
    cost_usd = compute_cost_usd(model, p_tokens, c_tokens)

    span.set_attribute("openinference.span.kind", "LLM")
    span.set_attribute("llm.model_name", model)
    span.set_attribute("llm.token_count.prompt", p_tokens)
    span.set_attribute("llm.token_count.completion", c_tokens)
    span.set_attribute("llm.token_count.total", p_tokens + c_tokens)
    span.set_attribute("llm.cost.usd", cost_usd)
    span.set_attribute("llm.api.status_code", int(api_status_code))
    span.set_attribute("input.value", input_preview)
    span.set_attribute("output.value", output_preview)

    if thinking_budget is not None:
        span.set_attribute("llm.thinking_budget", int(thinking_budget))

    if error_type:
        span.set_attribute("error.type", error_type)
        span.set_status(Status(StatusCode.ERROR, error_type))
    elif api_status_code >= 400:
        span.set_status(Status(StatusCode.ERROR, f"HTTP {api_status_code}"))


@contextmanager
def record_tool_span(
    name: str,
    *,
    session_id: str,
    attributes: dict[str, Any] | None = None,
) -> Iterator[Span]:
    """Start an OpenInference TOOL span with session context and custom attributes."""
    tracer = get_tracer()
    with tracer.start_as_current_span(name) as span:
        span.set_attribute("openinference.span.kind", "TOOL")
        span.set_attribute("session.id", session_id)
        span.set_attribute("tool.name", name)
        if attributes:
            for key, value in attributes.items():
                if value is not None:
                    span.set_attribute(key, _coerce_otel_value(value))
        try:
            yield span
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            raise
