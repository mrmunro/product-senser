from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Optional

import yaml

from app.config import settings
from app.models import (
    CasePacket,
    DriftStatus,
    EvalReplayRequest,
    EvalReplayResponse,
    PhaseId,
    PhaseInfo,
    TurnMetrics,
    TurnRoute,
)
from app.phase_machine import get_phase_for_elapsed
from app.prompt_registry import prompt_registry
from app.storage import Storage

logger = logging.getLogger(__name__)

# Approximate per-1M token pricing (USD) for cost estimation in evals.
_MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gemini-3.5-flash": (0.20, 0.80),
    "gemini-4-hydrogen": (0.50, 2.00),
    "gemini-4-neon": (2.50, 10.00),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-pro": (1.25, 10.00),
}


def _estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    input_rate, output_rate = _MODEL_PRICING_PER_1M.get(model, (0.15, 0.60))
    cost = (prompt_tokens * input_rate + completion_tokens * output_rate) / 1_000_000.0
    return round(cost, 8)


def _format_history_list(history: list[dict[str, str]]) -> str:
    if not history:
        return "(No prior turns yet.)"
    lines: list[str] = []
    for item in history[-16:]:
        role = item.get("role", "candidate")
        speaker = item.get("speaker_name") or role.title()
        text = item.get("text", "")
        lines.append(f"{speaker} ({role}): {text}")
    return "\n".join(lines)


def _resolve_prompt_dict(prompt_name: str, prompt_override: Optional[str]) -> dict[str, Any]:
    base = prompt_registry.get_prompt(prompt_name)
    if not prompt_override or not prompt_override.strip():
        return base

    override = prompt_override.strip()
    override_path = Path(override)
    if override_path.exists() and override_path.is_file():
        loaded = yaml.safe_load(override_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            return {**base, **loaded}

    if override in prompt_registry.list_prompts():
        return prompt_registry.get_prompt(override)

    try:
        parsed = yaml.safe_load(override)
        if isinstance(parsed, dict) and ("system_prompt" in parsed or "user_template" in parsed):
            return {**base, **parsed}
    except yaml.YAMLError:
        pass

    return {**base, "system_prompt": override}


def _contains_question(text: str) -> bool:
    stripped = text.strip()
    if "?" in stripped:
        return True
    lowered = stripped.lower()
    question_prefixes = (
        "what ",
        "how ",
        "why ",
        "when ",
        "where ",
        "who ",
        "which ",
        "can you",
        "could you",
        "do we",
        "does ",
        "is there",
        "are there",
        "tell me",
        "clarify ",
    )
    return any(lowered.startswith(prefix) for prefix in question_prefixes)


def _detect_demo_drift(
    transcript: str,
    phase: PhaseInfo,
    case_packet: CasePacket,
) -> tuple[DriftStatus, Optional[str]]:
    lowered = transcript.lower()

    # Check explicit case out-of-scope boundaries
    for boundary in case_packet.out_of_scope_boundaries:
        tokens = [tok.strip(".,:;!?()[]{}\"'").lower() for tok in boundary.split() if len(tok) >= 5]
        if tokens and sum(1 for tok in tokens if tok in lowered) >= 2:
            return "out_of_scope_drift", f"Touches out-of-scope boundary: {boundary}"

    out_of_scope_markers = (
        "retail consumer",
        "b2c consumer",
        "consumer mobile app",
        "nft",
        "crypto mining",
        "social network",
        "gaming",
        "ad network",
        "unrelated",
    )
    if any(marker in lowered for marker in out_of_scope_markers):
        return "out_of_scope_drift", "Candidate drifted outside the B2B/platform scope of the case brief."

    rabbit_hole_markers = (
        "kubernetes pod",
        "terraform module",
        "css padding",
        "tailwind class",
        "postgres b-tree",
        "nginx worker",
    )
    if any(marker in lowered for marker in rabbit_hole_markers):
        return "rabbit_hole", "Candidate went into low-level implementation minutiae instead of PM trade-offs."

    if phase.id == PhaseId.BRIEF_CLARIFY and not _contains_question(transcript):
        premature_markers = (
            "we should build",
            "let's build",
            "let's launch",
            "i would ship",
            "our solution is",
            "first we will implement",
        )
        if any(marker in lowered for marker in premature_markers):
            return "premature_solutioning", "Jumped into solutioning during Phase 1 before clarifying constraints."

    return "on_track", None


def _match_clarification_kb(transcript: str, case_packet: CasePacket) -> Optional[dict[str, str]]:
    lowered = transcript.lower()
    for entry in case_packet.clarification_kb:
        for q in entry.likely_questions:
            q_tokens = [tok.strip(".,?!").lower() for tok in q.split() if len(tok) >= 4]
            if q_tokens and sum(1 for tok in q_tokens if tok in lowered) >= 2:
                return {
                    "id": entry.id,
                    "answer": entry.canonical_answer,
                    "speaker": entry.speaker,
                    "follow_up_hook": entry.follow_up_hook,
                }
    return None


def _match_hidden_fact(transcript: str, case_packet: CasePacket) -> Optional[tuple[str, str, str]]:
    """Return (fact_key, fact_text, persona_hint) if transcript probes a known hidden fact."""
    lowered = transcript.lower()
    if any(w in lowered for w in ("team", "engineer", "capacity", "headcount", "squad", "writer")):
        fact = case_packet.hidden_facts.get("engineering_capacity") or case_packet.hidden_facts.get("team_constraints")
        if fact:
            return "engineering_capacity", fact, "lead"
    if any(w in lowered for w in ("sandbox", "error", "ticket", "drift", "ttfp", "support")):
        fact = case_packet.hidden_facts.get("current_api_state") or case_packet.hidden_facts.get("support_ticket_drivers")
        if fact:
            return "current_api_state", fact, "eng"
    if any(w in lowered for w in ("mcp", "agent", "compliance", "security", "audit", "limit")):
        fact = case_packet.hidden_facts.get("compliance_stance") or case_packet.hidden_facts.get("mcp_current_state")
        if fact:
            return "compliance_stance", fact, "eng"
    if any(w in lowered for w in ("commercial", "arr", "prospect", "partner", "revenue", "sales")):
        fact = case_packet.hidden_facts.get("commercial_pressure")
        if fact:
            return "commercial_pressure", fact, "lead"
    if any(w in lowered for w in ("white-label", "white label", "kyb", "sla", "onboard")):
        fact = case_packet.hidden_facts.get("white_label_sla_gap")
        if fact:
            return "white_label_sla_gap", fact, "lead"
    return None


def _demo_replay_turn(
    req: EvalReplayRequest,
    case_packet: CasePacket,
    phase: PhaseInfo,
    model_name: str,
) -> EvalReplayResponse:
    t0 = time.perf_counter()
    transcript = req.candidate_transcript.strip()
    lowered = transcript.lower()
    lead = case_packet.interviewers[0]
    eng = case_packet.interviewers[1] if len(case_packet.interviewers) > 1 else lead

    drift_status, drift_reason = _detect_demo_drift(transcript, phase, case_packet)
    has_question = _contains_question(transcript)

    # 1. Backchannel detection for informational note-taking / thinking out loud
    backchannel_cues = (
        "let me jot",
        "just noting",
        "making a note",
        "thinking out loud",
        "so far i have",
        "let me write down",
        "okay so",
        "alright, noting",
    )
    is_informational_note = (not has_question) and (
        any(cue in lowered for cue in backchannel_cues)
        or (drift_status == "on_track" and len(transcript.split()) <= 28 and phase.id == PhaseId.BRIEF_CLARIFY)
    )

    if not req.force_full_llm and drift_status == "on_track" and is_informational_note:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return EvalReplayResponse(
            case_id=case_packet.id,
            phase=phase.id,
            speaker_name=lead.name,
            speaker_role=lead.role,
            reply="Mm-hmm, go ahead.",
            route="backchannel",
            is_backchannel=True,
            drift_status="on_track",
            drift_reason=None,
            metrics=TurnMetrics(
                llm_ms=0.0,
                router_ms=elapsed_ms,
                total_ms=elapsed_ms,
                model=model_name,
                route="backchannel",
                api_status_code=200,
                drift_status="on_track",
            ),
        )

    # 2. Drift correction turns
    if drift_status == "out_of_scope_drift":
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return EvalReplayResponse(
            case_id=case_packet.id,
            phase=phase.id,
            speaker_name=lead.name,
            speaker_role=lead.role,
            reply="Let's pull back to scope — we're focused strictly on Sokin's B2B external DX, embedded partners, and enterprise treasury rails, not consumer B2C flows. How does your plan address the core B2B challenge?",
            route="full_llm",
            is_backchannel=False,
            drift_status=drift_status,
            drift_reason=drift_reason,
            metrics=TurnMetrics(
                llm_ms=elapsed_ms,
                total_ms=elapsed_ms,
                model=model_name,
                route="full_llm",
                api_status_code=200,
                drift_status=drift_status,
            ),
        )

    if drift_status == "premature_solutioning":
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return EvalReplayResponse(
            case_id=case_packet.id,
            phase=phase.id,
            speaker_name=lead.name,
            speaker_role=lead.role,
            reply="Hold on — before locking into what to build, what clarifying constraints around engineering capacity, compliance gates, or stalled partner revenue do you want to check first?",
            route="full_llm",
            is_backchannel=False,
            drift_status=drift_status,
            drift_reason=drift_reason,
            metrics=TurnMetrics(
                llm_ms=elapsed_ms,
                total_ms=elapsed_ms,
                model=model_name,
                route="full_llm",
                api_status_code=200,
                drift_status=drift_status,
            ),
        )

    # 3. Clarification KB / hidden-fact fastpath for questions
    if not req.force_full_llm and has_question:
        kb_match = _match_clarification_kb(transcript, case_packet)
        if kb_match:
            speaker = next(
                (p for p in case_packet.interviewers if p.name == kb_match["speaker"]),
                lead,
            )
            hook = f" {kb_match['follow_up_hook']}" if kb_match["follow_up_hook"] else ""
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return EvalReplayResponse(
                case_id=case_packet.id,
                phase=phase.id,
                speaker_name=speaker.name,
                speaker_role=speaker.role,
                reply=f"{kb_match['answer']}{hook}".strip(),
                route="kb_fastpath",
                is_backchannel=False,
                drift_status=drift_status,
                drift_reason=drift_reason,
                metrics=TurnMetrics(
                    router_ms=elapsed_ms,
                    total_ms=elapsed_ms,
                    model=model_name,
                    route="kb_fastpath",
                    api_status_code=200,
                    drift_status=drift_status,
                ),
            )

        fact_match = _match_hidden_fact(transcript, case_packet)
        if fact_match:
            _, fact_text, persona_hint = fact_match
            speaker = eng if persona_hint == "eng" else lead
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return EvalReplayResponse(
                case_id=case_packet.id,
                phase=phase.id,
                speaker_name=speaker.name,
                speaker_role=speaker.role,
                reply=f"Good question. {fact_text} Given that constraint, how does that shape your sequencing?",
                route="kb_fastpath",
                is_backchannel=False,
                drift_status=drift_status,
                drift_reason=drift_reason,
                metrics=TurnMetrics(
                    router_ms=elapsed_ms,
                    total_ms=elapsed_ms,
                    model=model_name,
                    route="kb_fastpath",
                    api_status_code=200,
                    drift_status=drift_status,
                ),
            )

    # 4. Phase-aware full_llm / demo fallback
    route: TurnRoute = "full_llm" if req.force_full_llm else "demo"
    if phase.id == PhaseId.DEEP_DIVE:
        speaker = eng
        reply = (
            "Push deeper on the architecture boundary for me. Which controls—like spend caps, idempotency, and audit logs—"
            "must live in the Core Platform Gateway versus the Application DX layer so a looping agent cannot bypass them?"
        )
    elif phase.id == PhaseId.FRAMING_STRATEGY:
        speaker = lead
        reply = (
            "Walk me through your strategic framing: who are we optimising for over the next two quarters, "
            "why now, and what are you explicitly choosing NOT to solve?"
        )
    elif phase.id == PhaseId.CURVEBALL:
        speaker = eng
        cb = case_packet.curveballs[0] if case_packet.curveballs else "Compliance requires gateway-enforced caps before GA."
        reply = f"Let's stress-test that with a real constraint: {cb} How does that change your sequencing?"
    elif phase.id == PhaseId.EXECUTIVE_WRAPUP:
        speaker = lead
        reply = "Give me your crisp 2-minute executive pitch to the CPO and CEO: recommendation, 2-quarter sequencing, and the 2-3 metrics you'll own."
    elif phase.id == PhaseId.HARD_STOP:
        speaker = lead
        reply = "That brings us to time — thank you for walking us through your thinking."
    else:
        speaker = lead
        reply = "Got it. Before you lock into a solution, are there any constraints around engineering capacity, commercial pipeline, or compliance guardrails you'd like to clarify?"

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return EvalReplayResponse(
        case_id=case_packet.id,
        phase=phase.id,
        speaker_name=speaker.name,
        speaker_role=speaker.role,
        reply=reply,
        route=route,
        is_backchannel=False,
        drift_status=drift_status,
        drift_reason=drift_reason,
        metrics=TurnMetrics(
            llm_ms=elapsed_ms,
            total_ms=elapsed_ms,
            model=model_name,
            route=route,
            api_status_code=200,
            drift_status=drift_status,
        ),
    )


async def replay_turn(req: EvalReplayRequest, storage: Storage) -> EvalReplayResponse:
    """Replay a single candidate turn against a CasePacket in Demo or Live Gemini mode."""
    case_packet = storage.get_case(req.case_id)
    if case_packet is None:
        raise ValueError(f"Case '{req.case_id}' not found")

    phase = get_phase_for_elapsed(req.elapsed_seconds, case_packet.duration_minutes)
    model_name = req.model_override or settings.gemini_interviewer_model

    if settings.demo_mode:
        return _demo_replay_turn(req, case_packet, phase, model_name)

    from google import genai
    from google.genai import types

    total_t0 = time.perf_counter()
    client = genai.Client(api_key=settings.gemini_api_key)
    timeout_ms = int(settings.llm_timeout_seconds * 1000)

    personas_text = "\n".join(
        f"- {p.name} ({p.role}): Focuses on {p.focus}" for p in case_packet.interviewers
    )
    hidden_facts_text = "\n".join(f"- {k}: {v}" for k, v in case_packet.hidden_facts.items())
    eval_focus_text = "\n".join(f"- {item}" for item in case_packet.evaluation_focus)
    history_text = _format_history_list(req.history)
    whiteboard_diff_text = json.dumps(req.whiteboard_diff, indent=2) if req.whiteboard_diff else "(no whiteboard diff)"
    out_of_scope_text = "\n".join(f"- {b}" for b in case_packet.out_of_scope_boundaries) or "(none specified)"
    kb_summary_text = "\n".join(
        f"- {e.id} ({e.category}): {', '.join(e.likely_questions[:2])}" for e in case_packet.clarification_kb
    ) or "(none)"

    route: TurnRoute = "full_llm"
    drift_status: DriftStatus = "on_track"
    drift_reason: Optional[str] = None
    router_ms = 0.0
    lead = case_packet.interviewers[0]

    # Step 1: Optional fast-path router classification
    if not req.force_full_llm:
        router_prompt = prompt_registry.get_prompt("router_fastpath")
        router_sys = router_prompt["system_prompt"]
        router_user = router_prompt["user_template"].format(
            phase_number=phase.number,
            phase_name=phase.name,
            phase_objective=phase.objective,
            out_of_scope_text=out_of_scope_text,
            kb_summary_text=kb_summary_text,
            history_text=history_text,
            whiteboard_diff_text=whiteboard_diff_text,
            candidate_transcript=req.candidate_transcript,
        )
        r_t0 = time.perf_counter()
        try:
            r_resp = await client.aio.models.generate_content(
                model=settings.gemini_router_model,
                contents=[router_user],
                config=types.GenerateContentConfig(
                    system_instruction=router_sys,
                    response_mime_type="application/json",
                    temperature=0.1,
                    http_options=types.HttpOptions(timeout=timeout_ms),
                ),
            )
            router_ms = round((time.perf_counter() - r_t0) * 1000.0, 2)
            r_data = json.loads((r_resp.text or "{}").strip())
            parsed_route = r_data.get("route", "full_llm")
            if parsed_route in ("backchannel", "prefetch", "kb_fastpath", "full_llm"):
                route = parsed_route
            parsed_drift = r_data.get("drift_status", "on_track")
            if parsed_drift in ("on_track", "premature_solutioning", "out_of_scope_drift", "rabbit_hole"):
                drift_status = parsed_drift
            drift_reason = r_data.get("drift_reason")

            if route == "backchannel" and drift_status == "on_track":
                r_usage = getattr(r_resp, "usage_metadata", None)
                p_tok = int(getattr(r_usage, "prompt_token_count", 0) or 0)
                c_tok = int(getattr(r_usage, "candidates_token_count", 0) or 0)
                t_tok = int(getattr(r_usage, "total_token_count", p_tok + c_tok) or (p_tok + c_tok))
                total_ms = round((time.perf_counter() - total_t0) * 1000.0, 2)
                return EvalReplayResponse(
                    case_id=case_packet.id,
                    phase=phase.id,
                    speaker_name=lead.name,
                    speaker_role=lead.role,
                    reply="Mm-hmm, go ahead.",
                    route="backchannel",
                    is_backchannel=True,
                    drift_status="on_track",
                    drift_reason=None,
                    metrics=TurnMetrics(
                        router_ms=router_ms,
                        llm_ms=0.0,
                        total_ms=total_ms,
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                        total_tokens=t_tok,
                        cost_usd=_estimate_cost_usd(settings.gemini_router_model, p_tok, c_tok),
                        model=settings.gemini_router_model,
                        route="backchannel",
                        api_status_code=200,
                        drift_status="on_track",
                    ),
                )
        except Exception as exc:
            router_ms = round((time.perf_counter() - r_t0) * 1000.0, 2)
            logger.warning("Router fastpath failed in eval replay, falling back to full_llm: %s", exc)

    # Step 2: Full interviewer LLM call
    prompt_dict = _resolve_prompt_dict("interviewer_system", req.prompt_override)
    elapsed_min = req.elapsed_seconds / 60.0
    remaining_min = max(0.0, case_packet.duration_minutes - elapsed_min)

    sys_prompt = prompt_dict["system_prompt"].format(
        company=case_packet.company,
        role=case_packet.role,
        personas_text=personas_text,
        candidate_brief_markdown=case_packet.candidate_brief_markdown,
        hidden_facts_text=hidden_facts_text,
        eval_focus_text=eval_focus_text,
    )
    user_prompt = prompt_dict["user_template"].format(
        elapsed_min=elapsed_min,
        duration_minutes=case_packet.duration_minutes,
        remaining_min=remaining_min,
        phase_number=phase.number,
        phase_name=phase.name,
        phase_objective=phase.objective,
        phase_behavior=phase.interviewer_behavior,
        speaking_duration_seconds=req.speaking_duration_seconds,
        curveball_instruction="",
        history_text=history_text,
        whiteboard_diff_text=whiteboard_diff_text,
        candidate_transcript=req.candidate_transcript,
    )

    from app.llm_config import build_thinking_config

    thinking_level = req.thinking_level_override
    thinking_budget = req.thinking_budget_override
    if thinking_level is None and thinking_budget is None:
        thinking_level = (
            settings.gemini_deepdive_thinking_level
            if phase.id == PhaseId.DEEP_DIVE
            else settings.gemini_interviewer_thinking_level
        )
        thinking_budget = (
            settings.gemini_deepdive_thinking_budget
            if phase.id == PhaseId.DEEP_DIVE
            else settings.gemini_interviewer_thinking_budget
        )

    config_kwargs: dict[str, Any] = {
        "system_instruction": sys_prompt,
        "response_mime_type": "application/json",
        "temperature": 0.4,
        "http_options": types.HttpOptions(timeout=timeout_ms),
        "thinking_config": build_thinking_config(
            model_name,
            level=thinking_level,
            budget=thinking_budget,
            default_level="LOW",
        ),
    }

    llm_t0 = time.perf_counter()
    api_status_code = 200
    try:
        response = await client.aio.models.generate_content(
            model=model_name,
            contents=[user_prompt],
            config=types.GenerateContentConfig(**config_kwargs),
        )
        llm_ms = round((time.perf_counter() - llm_t0) * 1000.0, 2)
        usage = getattr(response, "usage_metadata", None)
        prompt_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
        completion_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
        total_tokens = int(getattr(usage, "total_token_count", prompt_tokens + completion_tokens) or (prompt_tokens + completion_tokens))
        cost_usd = _estimate_cost_usd(model_name, prompt_tokens, completion_tokens)

        data = json.loads((response.text or "{}").strip())
        total_ms = round((time.perf_counter() - total_t0) * 1000.0, 2)
        return EvalReplayResponse(
            case_id=case_packet.id,
            phase=phase.id,
            speaker_name=str(data.get("speaker_name") or lead.name).strip(),
            speaker_role=str(data.get("speaker_role") or lead.role).strip(),
            reply=str(data.get("reply") or "Could you elaborate on the core trade-off you're making there?").strip(),
            route=route,
            is_backchannel=False,
            drift_status=drift_status,
            drift_reason=drift_reason,
            metrics=TurnMetrics(
                router_ms=router_ms,
                llm_ms=llm_ms,
                total_ms=total_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                cost_usd=cost_usd,
                model=model_name,
                route=route,
                api_status_code=api_status_code,
                drift_status=drift_status,
            ),
        )
    except Exception as exc:
        llm_ms = round((time.perf_counter() - llm_t0) * 1000.0, 2)
        status_code = getattr(exc, "code", None) or getattr(exc, "status_code", None) or 500
        try:
            api_status_code = int(status_code)
        except (TypeError, ValueError):
            api_status_code = 500
        logger.exception("Live eval replay failed (status=%s): %s", api_status_code, exc)
        raise RuntimeError(f"Eval replay error (status={api_status_code}): {exc}") from exc
