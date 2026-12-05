import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from app import main
from app.agents.interviewer import InterviewerAPIError
from app.config import settings
from app.storage import Storage


def test_at1_at2_timeout_and_409_429_diagnosis(tmp_path: Path, monkeypatch):
    """AT-1 & AT-2: Non-blocking timeout (504) and upstream 409/429 error propagation."""
    monkeypatch.setattr(settings, "gemini_api_key", "")
    test_storage = Storage(cases_dir=settings.cases_dir, sessions_dir=tmp_path / "sessions")
    monkeypatch.setattr(main, "storage", test_storage)

    client = TestClient(main.app)
    created = client.post(
        "/api/sessions",
        json={"case_id": "sokin-api-vs-mcp-prioritisation"},
    ).json()
    session_id = created["session_id"]

    # Simulate upstream 409 conflict on full_llm turn
    async def raise_409(*args, **kwargs):
        raise InterviewerAPIError(409, "Gemini API 409 Conflict", "APIError")

    monkeypatch.setattr(main, "run_interviewer_turn_async", raise_409)
    res_409 = client.post(
        f"/api/sessions/{session_id}/turn",
        data={
            "elapsed_seconds": str(39 * 60),
            "speaking_duration_seconds": "20.0",
            "demo_transcript": "Here is my final 2-minute executive wrap-up: sequence sandbox parity first, then gateway MCP entitlements.",
        },
    )
    assert res_409.status_code == 409
    assert "409" in res_409.json()["detail"]

    # Simulate 504 timeout
    async def raise_504(*args, **kwargs):
        raise InterviewerAPIError(504, "Interviewer model timed out after 20s.", "TimeoutError")

    monkeypatch.setattr(main, "run_interviewer_turn_async", raise_504)
    res_504 = client.post(
        f"/api/sessions/{session_id}/turn",
        data={
            "elapsed_seconds": str(40 * 60),
            "speaking_duration_seconds": "18.0",
            "demo_transcript": "In summary, our primary metrics are TTFP under 1 day and zero unauthorized agent executions.",
        },
    )
    assert res_504.status_code == 504
    assert "timed out" in res_504.json()["detail"].lower()

    # Health remains fast & responsive
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["stt_model"] == settings.gemini_stt_model
    assert health.json()["interviewer_model"] == settings.gemini_interviewer_model


def test_at3_cancel_endpoint(tmp_path: Path, monkeypatch):
    """AT-3: Cancel endpoint bumps active_turn_seq and returns CancelTurnResponse."""
    monkeypatch.setattr(settings, "gemini_api_key", "")
    test_storage = Storage(cases_dir=settings.cases_dir, sessions_dir=tmp_path / "sessions")
    monkeypatch.setattr(main, "storage", test_storage)

    client = TestClient(main.app)
    session_id = client.post(
        "/api/sessions",
        json={"case_id": "sokin-api-vs-mcp-prioritisation"},
    ).json()["session_id"]

    res = client.post(f"/api/sessions/{session_id}/turns/cancel")
    assert res.status_code == 200
    body = res.json()
    assert body["session_id"] == session_id
    assert body["status"] == "cancelled"
    assert body["active_turn_seq"] >= 1


def test_at11_backchannel_instant_ack(tmp_path: Path, monkeypatch):
    """AT-11: Non-question informational turn hits backchannel route without calling full LLM."""
    monkeypatch.setattr(settings, "gemini_api_key", "")
    test_storage = Storage(cases_dir=settings.cases_dir, sessions_dir=tmp_path / "sessions")
    monkeypatch.setattr(main, "storage", test_storage)

    called_full_llm = False

    async def fail_if_called(*args, **kwargs):
        nonlocal called_full_llm
        called_full_llm = True
        raise AssertionError("Full LLM should not be invoked for a backchannel turn")

    monkeypatch.setattr(main, "run_interviewer_turn_async", fail_if_called)

    client = TestClient(main.app)
    session_id = client.post(
        "/api/sessions",
        json={"case_id": "sokin-api-vs-mcp-prioritisation"},
    ).json()["session_id"]

    res = client.post(
        f"/api/sessions/{session_id}/turn",
        data={
            "elapsed_seconds": "90",
            "speaking_duration_seconds": "15.0",
            "demo_transcript": "Okay, I'm just jotting down a few notes on the brief: 36 licenses, hybrid rails, and MCP.",
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["route"] == "backchannel"
    assert body["is_backchannel"] is True
    assert called_full_llm is False
    assert body["metrics"]["llm_ms"] == 0.0


def test_at9_prompts_and_eval_replay_api(tmp_path: Path, monkeypatch):
    """AT-9: Prompt registry API and /api/eval/replay-turn endpoint."""
    monkeypatch.setattr(settings, "gemini_api_key", "")
    test_storage = Storage(cases_dir=settings.cases_dir, sessions_dir=tmp_path / "sessions")
    monkeypatch.setattr(main, "storage", test_storage)

    client = TestClient(main.app)

    prompts_res = client.get("/api/prompts")
    assert prompts_res.status_code == 200
    assert "interviewer_system" in prompts_res.json()
    assert "router_fastpath" in prompts_res.json()

    replay_res = client.post(
        "/api/eval/replay-turn",
        json={
            "case_id": "sokin-api-vs-mcp-prioritisation",
            "candidate_transcript": "What is our engineering capacity for the next two quarters?",
            "elapsed_seconds": 120,
        },
    )
    assert replay_res.status_code == 200
    body = replay_res.json()
    assert body["phase"] == "brief_clarify"
    assert body["metrics"]["api_status_code"] == 200
    assert len(body["reply"]) > 10


def test_gemini_35_and_4_use_thinking_level_not_budget():
    """Gemini 3.5 & 4 models reject thinking_budget with 400 INVALID_ARGUMENT; must use thinking_level."""
    from app.llm_config import build_thinking_config

    for model in ("gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-4-hydrogen", "gemini-4-neon"):
        cfg = build_thinking_config(model, level="MINIMAL", budget=0)
        assert cfg.thinking_budget is None
        assert cfg.thinking_level.value == "MINIMAL"

        cfg_from_budget = build_thinking_config(model, budget=512)
        assert cfg_from_budget.thinking_budget is None
        assert cfg_from_budget.thinking_level.value == "LOW"

    # Legacy 2.5 models still receive numeric thinking_budget
    legacy_cfg = build_thinking_config("gemini-2.5-flash", budget=0)
    assert legacy_cfg.thinking_budget == 0
    assert legacy_cfg.thinking_level is None
