from __future__ import annotations

import json
import logging

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from app import telemetry


@pytest.fixture()
def memory_exporter() -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    telemetry.init_telemetry(exporter=exporter)
    yield exporter
    exporter.clear()


def test_turn_llm_and_tool_spans_openinference_attributes(
    memory_exporter: InMemorySpanExporter,
) -> None:
    tracer = telemetry.get_tracer()

    with telemetry.start_turn_span(
        session_id="sess-123",
        case_id="sokin-b2b",
        turn_seq=3,
        phase="deep_dive",
    ) as turn_span:
        assert turn_span is not None

        with tracer.start_as_current_span("interviewer.generate") as llm_span:
            telemetry.record_llm_attributes(
                llm_span,
                model="gemini-2.5-flash",
                thinking_budget=512,
                prompt_tokens=1000,
                completion_tokens=200,
                api_status_code=200,
                input_preview="How do you handle FX settlement?",
                output_preview="Let's break down treasury liquidity first.",
            )

        with telemetry.record_tool_span(
            "stt.transcribe",
            session_id="sess-123",
            attributes={"stt.model": "gemini-2.5-flash-lite", "stt.ms": 142.5},
        ):
            pass

    spans = memory_exporter.get_finished_spans()
    assert len(spans) == 3

    by_name = {s.name: s for s in spans}
    chain_span = by_name["interview.turn"]
    llm_span = by_name["interviewer.generate"]
    tool_span = by_name["stt.transcribe"]

    # Resource attributes
    assert chain_span.resource.attributes["service.name"] == "product-sense-harness"
    assert (
        chain_span.resource.attributes["openinference.project.name"]
        == "product-sense-harness"
    )

    # CHAIN span
    assert chain_span.attributes["openinference.span.kind"] == "CHAIN"
    assert chain_span.attributes["session.id"] == "sess-123"
    assert chain_span.attributes["case.id"] == "sokin-b2b"
    assert chain_span.attributes["turn.seq"] == 3
    assert chain_span.attributes["interview.phase"] == "deep_dive"

    # LLM span
    assert llm_span.attributes["openinference.span.kind"] == "LLM"
    assert llm_span.attributes["llm.model_name"] == "gemini-2.5-flash"
    assert llm_span.attributes["llm.thinking_budget"] == 512
    assert llm_span.attributes["llm.token_count.prompt"] == 1000
    assert llm_span.attributes["llm.token_count.completion"] == 200
    assert llm_span.attributes["llm.token_count.total"] == 1200
    assert llm_span.attributes["llm.cost.usd"] == pytest.approx(0.0008, rel=1e-6)
    assert llm_span.attributes["llm.api.status_code"] == 200
    assert llm_span.attributes["input.value"] == "How do you handle FX settlement?"
    assert (
        llm_span.attributes["output.value"]
        == "Let's break down treasury liquidity first."
    )
    assert llm_span.parent.span_id == chain_span.context.span_id

    # TOOL span
    assert tool_span.attributes["openinference.span.kind"] == "TOOL"
    assert tool_span.attributes["session.id"] == "sess-123"
    assert tool_span.attributes["tool.name"] == "stt.transcribe"
    assert tool_span.attributes["stt.model"] == "gemini-2.5-flash-lite"
    assert tool_span.attributes["stt.ms"] == 142.5
    assert tool_span.parent.span_id == chain_span.context.span_id


def test_record_llm_attributes_errors_and_none_span(
    memory_exporter: InMemorySpanExporter,
) -> None:
    telemetry.record_llm_attributes(
        None,
        model="gemini-2.5-flash",
        thinking_budget=None,
        prompt_tokens=10,
        completion_tokens=0,
        api_status_code=504,
        error_type="TimeoutError",
    )

    tracer = telemetry.get_tracer()
    with tracer.start_as_current_span("llm.timeout") as span:
        telemetry.record_llm_attributes(
            span,
            model="gemini-2.5-pro",
            thinking_budget=None,
            prompt_tokens=500,
            completion_tokens=0,
            api_status_code=504,
            error_type="GatewayTimeout",
        )

    spans = memory_exporter.get_finished_spans()
    assert len(spans) == 1
    finished = spans[0]
    assert finished.attributes["llm.api.status_code"] == 504
    assert finished.attributes["error.type"] == "GatewayTimeout"
    assert finished.status.status_code == StatusCode.ERROR


def test_compute_cost_usd_accuracy_and_fallback() -> None:
    # gemini-2.5-flash-lite: 0.10 / 1M prompt, 0.40 / 1M completion
    assert telemetry.compute_cost_usd("gemini-2.5-flash-lite", 1_000_000, 1_000_000) == pytest.approx(0.50)
    # gemini-2.5-flash: 0.30 / 1M prompt, 2.50 / 1M completion
    assert telemetry.compute_cost_usd("gemini-2.5-flash", 500_000, 100_000) == pytest.approx(0.40)
    # gemini-2.5-pro: 1.25 / 1M prompt, 10.00 / 1M completion
    assert telemetry.compute_cost_usd("gemini-2.5-pro", 200_000, 50_000) == pytest.approx(0.75)
    # gemini-4-hydrogen & gemini-4-neon
    assert telemetry.compute_cost_usd("gemini-4-hydrogen", 1_000_000, 0) == pytest.approx(0.50)
    assert telemetry.compute_cost_usd("gemini-4-neon", 0, 1_000_000) == pytest.approx(0.60)
    # models/ prefix normalization
    assert telemetry.compute_cost_usd("models/gemini-2.5-flash", 1_000_000, 0) == pytest.approx(0.30)
    # unknown model falls back to default (0.30 / 2.50)
    assert telemetry.compute_cost_usd("unknown-future-model", 1_000_000, 1_000_000) == pytest.approx(2.80)
    # negative tokens clamped to 0
    assert telemetry.compute_cost_usd("gemini-2.5-flash", -100, -50) == 0.0


def test_log_structured_emits_single_line_json(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="product_sense.telemetry"):
        line = telemetry.log_structured(
            "turn.completed",
            session_id="sess-99",
            status_code=429,
            stt_ms=110.2,
            llm_ms=420.8,
            tts_ms=95.0,
            prompt_tokens=300,
            completion_tokens=80,
            cost_usd=0.00029,
        )

    assert "\n" not in line
    parsed = json.loads(line)
    assert parsed["event"] == "turn.completed"
    assert parsed["session_id"] == "sess-99"
    assert parsed["status_code"] == 429
    assert parsed["cost_usd"] == 0.00029
    assert "timestamp" in parsed

    matching = [r.message for r in caplog.records if r.name == "product_sense.telemetry"]
    assert len(matching) >= 1
    assert json.loads(matching[-1])["event"] == "turn.completed"


def test_graceful_degradation_when_phoenix_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(telemetry.settings, "otel_enabled", True)
    monkeypatch.setattr(
        telemetry.settings,
        "otel_exporter_otlp_endpoint",
        "http://127.0.0.1:19999",
    )

    tracer = telemetry.init_telemetry()
    assert tracer is not None

    with telemetry.start_turn_span(
        session_id="sess-offline",
        case_id="case-1",
        turn_seq=1,
        phase="brief_clarify",
    ) as span:
        telemetry.record_llm_attributes(
            span,
            model="gemini-2.5-flash",
            thinking_budget=0,
            prompt_tokens=100,
            completion_tokens=20,
            api_status_code=200,
        )

    if telemetry._tracer_provider is not None:
        telemetry._tracer_provider.shutdown()
