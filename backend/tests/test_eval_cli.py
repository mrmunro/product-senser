from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.config import PROJECT_ROOT, settings
from app.eval_runner import replay_turn
from app.models import EvalReplayRequest, PhaseId
from app.prompt_registry import PromptRegistry
from app.storage import Storage


def test_prompt_registry_loads_all_default_templates() -> None:
    registry = PromptRegistry()
    prompts = registry.list_prompts()
    assert set(prompts.keys()) >= {
        "interviewer_system",
        "router_fastpath",
        "prefetch_speculator",
        "evaluator_debrief",
    }
    for name in ("interviewer_system", "router_fastpath", "prefetch_speculator", "evaluator_debrief"):
        tpl = registry.get_prompt(name)
        assert "version" in tpl
        assert "system_prompt" in tpl
        assert "user_template" in tpl
        assert "<untrusted_candidate_transcript>" in tpl["user_template"]
        assert "<untrusted_whiteboard_diff>" in tpl["user_template"]


def test_prompt_registry_update_and_hot_reload(tmp_path: Path) -> None:
    registry = PromptRegistry(prompts_dir=tmp_path)
    assert registry.list_prompts() == {}

    initial = {
        "version": "1.0.0",
        "description": "Test prompt",
        "system_prompt": "Hello {name}",
        "user_template": "<untrusted_candidate_transcript>{text}</untrusted_candidate_transcript>",
    }
    registry.update_prompt("custom_prompt", initial)
    assert (tmp_path / "custom_prompt.yaml").exists()
    assert registry.render_text("custom_prompt", "system_prompt", name="Alex") == "Hello Alex"

    updated = {
        "version": "1.0.1",
        "description": "Updated prompt",
        "system_prompt": "Hi {name}!",
        "user_template": "<untrusted_candidate_transcript>{text}</untrusted_candidate_transcript>",
    }
    res = registry.update_prompt("custom_prompt", updated)
    assert res["version"] == "1.0.1"
    assert registry.render_text("custom_prompt", "system_prompt", name="Sam") == "Hi Sam!"


def test_replay_turn_demo_mode_four_turn_types(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "gemini_api_key", "")
    assert settings.demo_mode is True
    storage = Storage()

    async def _run() -> None:
        # 1. Informational note-taking -> backchannel
        resp1 = await replay_turn(
            EvalReplayRequest(
                case_id="sokin-api-vs-mcp-prioritisation",
                candidate_transcript="Let me jot down the key tension here: $90M to $120M run-rate, API debt, and MCP demand.",
                elapsed_seconds=90,
            ),
            storage,
        )
        assert resp1.route == "backchannel"
        assert resp1.is_backchannel is True
        assert resp1.drift_status == "on_track"
        assert resp1.metrics.api_status_code == 200

        # 2. Phase 1 clarifying question on capacity -> kb_fastpath
        resp2 = await replay_turn(
            EvalReplayRequest(
                case_id="sokin-api-vs-mcp-prioritisation",
                candidate_transcript="What is our engineering capacity and squad headcount for the next two quarters?",
                elapsed_seconds=180,
            ),
            storage,
        )
        assert resp2.phase == PhaseId.BRIEF_CLARIFY
        assert resp2.route == "kb_fastpath"
        assert resp2.is_backchannel is False
        assert resp2.drift_status == "on_track"
        assert "5 engineers" in resp2.reply

        # 3. Out-of-scope drift turn
        resp3 = await replay_turn(
            EvalReplayRequest(
                case_id="sokin-api-vs-mcp-prioritisation",
                candidate_transcript="What if we pivot to a retail consumer mobile app with NFT rewards?",
                elapsed_seconds=480,
            ),
            storage,
        )
        assert resp3.drift_status == "out_of_scope_drift"
        assert resp3.route == "full_llm"

        # 4. Phase 3 architecture deep dive
        resp4 = await replay_turn(
            EvalReplayRequest(
                case_id="sokin-api-vs-mcp-prioritisation",
                candidate_transcript="I want to separate Core Platform gateway spend limits from the Application DX sandbox simulator.",
                elapsed_seconds=960,
                force_full_llm=True,
            ),
            storage,
        )
        assert resp4.phase == PhaseId.DEEP_DIVE
        assert resp4.route == "full_llm"
        assert resp4.drift_status == "on_track"

    asyncio.run(_run())


def test_replay_turn_missing_case_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "gemini_api_key", "")
    storage = Storage()
    with pytest.raises(ValueError, match="not found"):
        asyncio.run(
            replay_turn(
                EvalReplayRequest(
                    case_id="non-existent-case",
                    candidate_transcript="Hello?",
                ),
                storage,
            )
        )


def test_eval_turns_cli_suite_subprocess() -> None:
    script = PROJECT_ROOT / "scripts" / "eval_turns.py"
    suite = PROJECT_ROOT / "evals" / "sample_turns.yaml"
    env = {**os.environ, "GEMINI_API_KEY": ""}
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--suite",
            str(suite),
            "--models",
            "gemini-2.5-flash-lite,gemini-2.5-flash",
            "--thinking-budgets",
            "0,512",
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"STDERR:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}"
    assert "| case | model | thinking_budget | route | drift_status |" in proc.stdout
    assert "informational_note_taking" in proc.stdout
    assert "phase1_clarifying_capacity" in proc.stdout
    assert "out_of_scope_drift_turn" in proc.stdout
    assert "phase3_architecture_deep_dive" in proc.stdout
    assert "p50=" in proc.stdout
    assert "p95=" in proc.stdout
