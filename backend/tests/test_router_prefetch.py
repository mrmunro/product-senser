from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

import httpx

from app import case_generator
from app.config import settings
from app.models import CasePacket, PhaseId, SessionState
from app.phase_machine import get_all_phases, get_phase_for_elapsed
from app.prefetch import PrefetchBranch, PrefetchCache, run_background_analysis_and_prefetch
from app.router import route_turn


def _make_demo_case_and_session(duration_minutes: int = 45) -> tuple[CasePacket, SessionState]:
    packet = case_generator._demo_generate_case(
        source_markdown="# Role Prep: Senior PM — Developer Experience — Sokin\n\nSokin operates in 36 licensed countries.",
        url_sections=[],
        topic="External Developer Experience & Sandbox Parity",
        company="Sokin",
        role="Senior PM",
        duration_minutes=duration_minutes,
        case_id="test-sokin-v2",
    )
    phases = get_all_phases(duration_minutes)
    session = SessionState(
        session_id="sess-router-test",
        case_id=packet.id,
        title=packet.title,
        company=packet.company,
        role=packet.role,
        started_at=datetime.now(timezone.utc),
        duration_minutes=duration_minutes,
        demo_mode=True,
        current_phase=phases[0],
        phases=phases,
        interviewers=packet.interviewers,
        candidate_brief_markdown=packet.candidate_brief_markdown,
    )
    return packet, session


def test_ssrf_url_blocking(monkeypatch):
    called = False

    def fail_if_called(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("httpx.AsyncClient should not be called for blocked URLs")

    monkeypatch.setattr(httpx, "AsyncClient", fail_if_called)

    blocked_urls = [
        "http://127.0.0.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "http://localhost:8000/health",
        "http://[::1]/status",
        "http://10.0.0.5/internal",
        "http://192.168.1.10/router",
        "http://172.16.0.1/metrics",
        "http://service.internal/api",
        "http://printer.local/",
    ]

    for url in blocked_urls:
        text, err = asyncio.run(case_generator.fetch_url_text(url))
        assert text == "", f"Expected empty text for {url}"
        assert err is not None and err.startswith("Blocked unsafe/private URL:"), f"Unexpected error for {url}: {err}"

    assert called is False


def test_case_packet_v2_generation(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "")
    result = asyncio.run(
        case_generator.generate_case_packet(
            source_markdown="# Role Prep: Senior PM — Acme\n\nBuilding developer APIs.",
            urls=[],
            topic="API Gateway Prioritisation",
            company="Acme",
            role="Senior PM",
        )
    )
    packet = result.case_packet
    assert result.used_demo_mode is True
    assert 5 <= len(packet.clarification_kb) <= 10
    assert all(entry.id and entry.canonical_answer and entry.likely_questions for entry in packet.clarification_kb)
    assert len(packet.phase_checkpoints) >= 4
    assert 3 <= len(packet.out_of_scope_boundaries) <= 4


def test_backchannel_routing_on_non_question_turns():
    packet, session = _make_demo_case_and_session()
    phase = get_phase_for_elapsed(120, packet.duration_minutes)

    d1 = asyncio.run(
        route_turn(
            case_packet=packet,
            session=session,
            phase=phase,
            candidate_transcript="I am jotting down the key stakeholders and separating core platform from app layer.",
            elapsed_seconds=120,
            has_visual_wb_change=False,
        )
    )
    assert d1.route == "backchannel"
    assert d1.contains_question is False
    assert d1.drift_status == "on_track"
    assert d1.reply in {"Got it, keep going.", "I see — please continue.", "Makes sense, go on."}
    assert d1.router_ms < 50.0

    # Phase 5 Executive Wrap-Up should NOT backchannel — it goes to full_llm
    wrapup_phase = get_phase_for_elapsed(39 * 60, packet.duration_minutes)
    assert wrapup_phase.id == PhaseId.EXECUTIVE_WRAPUP
    d_wrapup = asyncio.run(
        route_turn(
            case_packet=packet,
            session=session,
            phase=wrapup_phase,
            candidate_transcript="To summarise, my recommendation is to sequence reliability in Q1 and flagship in Q2.",
            elapsed_seconds=39 * 60,
            has_visual_wb_change=False,
        )
    )
    assert d_wrapup.route == "full_llm"


def test_kb_fastpath_hit_and_hidden_facts_fallback():
    packet, session = _make_demo_case_and_session()
    phase = get_phase_for_elapsed(90, packet.duration_minutes)

    decision = asyncio.run(
        route_turn(
            case_packet=packet,
            session=session,
            phase=phase,
            candidate_transcript="What is our engineering capacity and how many engineers do we have?",
            elapsed_seconds=90,
            has_visual_wb_change=False,
        )
    )
    assert decision.route == "kb_fastpath"
    assert decision.contains_question is True
    assert decision.matched_kb_ids == ["kb_engineering_capacity"]
    assert "5 engineers" in (decision.reply or "")
    assert decision.speaker_name == "Sam"

    # Test hidden_facts fallback when clarification_kb is empty
    packet_no_kb = packet.model_copy(update={"clarification_kb": []})
    fallback_decision = asyncio.run(
        route_turn(
            case_packet=packet_no_kb,
            session=session,
            phase=phase,
            candidate_transcript="What is our engineering capacity right now?",
            elapsed_seconds=90,
            has_visual_wb_change=False,
        )
    )
    assert fallback_decision.route == "kb_fastpath"
    assert "5 engineers" in (fallback_decision.reply or "")


def test_prefetch_cache_hit_and_background_analysis(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "")
    packet, session = _make_demo_case_and_session()
    phase = get_phase_for_elapsed(150, packet.duration_minutes)
    cache = PrefetchCache(ttl_seconds=180.0)

    cache.put(
        session.session_id,
        [
            PrefetchBranch(
                branch_key="branch_sandbox_parity",
                trigger_summary="Questions about sandbox parity and webhook testing",
                keywords=["sandbox", "parity", "webhook", "testing"],
                speaker_name="Sam",
                speaker_role="Principal Engineer",
                draft_reply="Sandbox parity is currently partial; webhooks lag production by 1 schema version.",
                created_at=time.time(),
            )
        ],
    )

    decision = asyncio.run(
        route_turn(
            case_packet=packet,
            session=session,
            phase=phase,
            candidate_transcript="How does sandbox parity work for webhook testing?",
            elapsed_seconds=150,
            has_visual_wb_change=False,
            prefetch_cache=cache,
        )
    )
    assert decision.route == "prefetch"
    assert decision.matched_prefetch_key == "branch_sandbox_parity"
    assert "Sandbox parity" in (decision.reply or "")
    assert decision.speaker_name == "Sam"

    # Background prefetch populates cache safely in Demo Mode
    cache.clear(session.session_id)
    asyncio.run(
        run_background_analysis_and_prefetch(
            case_packet=packet,
            session=session,
            phase=phase,
            last_transcript="Thanks, let's check compliance next.",
            prefetch_cache=cache,
        )
    )
    # Expired branch should not match
    expired_cache = PrefetchCache(ttl_seconds=1.0)
    expired_cache.put(
        session.session_id,
        [
            PrefetchBranch(
                branch_key="old",
                trigger_summary="old",
                keywords=["sandbox", "parity"],
                speaker_name="Sam",
                speaker_role="Principal Engineer",
                draft_reply="Old reply",
                created_at=time.time() - 10.0,
            )
        ],
    )
    assert expired_cache.match(session.session_id, "What about sandbox parity?") is None


def test_out_of_scope_drift_and_premature_solutioning():
    packet, session = _make_demo_case_and_session()
    phase1 = get_phase_for_elapsed(90, packet.duration_minutes)

    drift_decision = asyncio.run(
        route_turn(
            case_packet=packet,
            session=session,
            phase=phase1,
            candidate_transcript="I propose rewriting the entire core ledger and billing engine from scratch in Q1.",
            elapsed_seconds=90,
            has_visual_wb_change=False,
        )
    )
    assert drift_decision.drift_status == "out_of_scope_drift"
    assert drift_decision.drift_nudge is not None
    assert "out of scope" in drift_decision.drift_nudge.lower()
    assert drift_decision.route == "full_llm"

    # Premature solutioning in Phase 1 (< 240s, no prior clarifying question)
    premature_decision = asyncio.run(
        route_turn(
            case_packet=packet,
            session=session,
            phase=phase1,
            candidate_transcript="My plan is that we should build the new developer portal in Q1 right away.",
            elapsed_seconds=90,
            has_visual_wb_change=False,
        )
    )
    assert premature_decision.drift_status == "premature_solutioning"
    assert premature_decision.drift_nudge is not None
    assert premature_decision.route == "full_llm"


def test_curveball_and_visual_wb_force_full_llm():
    packet, session = _make_demo_case_and_session()
    phase = get_phase_for_elapsed(120, packet.duration_minutes)

    d_cb = asyncio.run(
        route_turn(
            case_packet=packet,
            session=session,
            phase=phase,
            candidate_transcript="Thinking through the options.",
            elapsed_seconds=120,
            has_visual_wb_change=False,
            curveball_pending=True,
        )
    )
    assert d_cb.route == "full_llm"

    d_wb = asyncio.run(
        route_turn(
            case_packet=packet,
            session=session,
            phase=phase,
            candidate_transcript="Thinking through the options.",
            elapsed_seconds=120,
            has_visual_wb_change=True,
        )
    )
    assert d_wb.route == "full_llm"
