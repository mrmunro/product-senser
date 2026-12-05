from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Optional

from app.config import settings
from app.models import (
    CasePacket,
    ClarificationEntry,
    DriftStatus,
    PhaseId,
    PhaseInfo,
    SessionState,
    TurnRoute,
)
from app.prefetch import PrefetchCache, tokenize_keywords

logger = logging.getLogger(__name__)

_BACKCHANNELS: tuple[str, ...] = (
    "Got it, keep going.",
    "I see — please continue.",
    "Makes sense, go on.",
)

_QUESTION_PHRASING_RE = re.compile(
    r"\b("
    r"what|what's|how|why|when|where|who|which|"
    r"can we|do we|are we|is there|are there|could you|would you|"
    r"tell me|clarify|curious if|wondering if|any constraints"
    r")\b",
    re.IGNORECASE,
)

_PREMATURE_SOLUTION_RE = re.compile(
    r"\b("
    r"we should build|we should ship|we should launch|my plan|my recommendation|"
    r"i recommend|i would build|i'd build|let's build|let's ship|in q1 we|phase 1|"
    r"architecture should|roadmap should|solution is"
    r")\b",
    re.IGNORECASE,
)


@dataclass
class RouterDecision:
    route: TurnRoute
    intent: str
    contains_question: bool
    drift_status: DriftStatus = "on_track"
    drift_reason: Optional[str] = None
    drift_nudge: Optional[str] = None
    reply: Optional[str] = None
    speaker_name: Optional[str] = None
    speaker_role: Optional[str] = None
    matched_kb_ids: list[str] = field(default_factory=list)
    matched_prefetch_key: Optional[str] = None
    router_ms: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str = "deterministic"


def _elapsed_ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000.0, 3)


def _detect_question(transcript: str) -> bool:
    if "?" in transcript:
        return True
    return bool(_QUESTION_PHRASING_RE.search(transcript))


def _resolve_speaker(case_packet: CasePacket, preferred_name: str = "") -> tuple[str, str]:
    if not case_packet.interviewers:
        return "Interviewer", "Panelist"
    if preferred_name:
        pref_lower = preferred_name.strip().lower()
        for persona in case_packet.interviewers:
            if persona.name.lower() == pref_lower:
                return persona.name, persona.role
    lead = case_packet.interviewers[0]
    return lead.name, lead.role


def _detect_drift(
    case_packet: CasePacket,
    session: SessionState,
    phase: PhaseInfo,
    transcript: str,
    elapsed_seconds: int,
    contains_question: bool,
) -> tuple[DriftStatus, Optional[str], Optional[str]]:
    transcript_tokens = tokenize_keywords(transcript)
    transcript_lower = transcript.lower()

    # 1. Check explicit out_of_scope_boundaries
    for boundary in case_packet.out_of_scope_boundaries:
        boundary_tokens = tokenize_keywords(boundary)
        if not boundary_tokens:
            continue
        shared = transcript_tokens & boundary_tokens
        ratio = len(shared) / len(boundary_tokens)
        if len(shared) >= 3 or (len(shared) >= 2 and ratio >= 0.25) or boundary.lower() in transcript_lower:
            return (
                "out_of_scope_drift",
                f"Candidate drifted toward out-of-scope boundary: {boundary}",
                f"Let's treat that as out of scope for now ({boundary}) and stay focused on the core problem.",
            )

    # 2. Check Phase 1 premature solutioning (<4 minutes, no clarifying questions yet, pitching solutions)
    if phase.id == PhaseId.BRIEF_CLARIFY and elapsed_seconds < 240 and not contains_question:
        asked_prior_question = any(
            t.role == "candidate" and _detect_question(t.text)
            for t in session.turns
        )
        if not asked_prior_question and _PREMATURE_SOLUTION_RE.search(transcript):
            return (
                "premature_solutioning",
                "Candidate began pitching solutions in Phase 1 before asking clarifying questions.",
                "Before jumping into solutions, what clarifying questions do you have about constraints or priorities?",
            )

    return "on_track", None, None


def _match_clarification_kb(
    case_packet: CasePacket,
    transcript: str,
) -> Optional[tuple[ClarificationEntry, float]]:
    transcript_tokens = tokenize_keywords(transcript)
    if not transcript_tokens:
        return None

    best_entry: Optional[ClarificationEntry] = None
    best_score = 0.0

    for entry in case_packet.clarification_kb:
        candidate_texts = [entry.category, *entry.likely_questions]
        entry_tokens = tokenize_keywords(" ".join(candidate_texts))
        if not entry_tokens:
            continue

        # Score against each likely question individually for higher precision, plus category
        best_q_score = 0.0
        for q in entry.likely_questions:
            q_tokens = tokenize_keywords(q)
            if not q_tokens:
                continue
            overlap = len(transcript_tokens & q_tokens)
            q_score = overlap / len(q_tokens)
            if overlap >= 2 or q_score >= 0.4:
                best_q_score = max(best_q_score, q_score)

        cat_tokens = tokenize_keywords(entry.category)
        cat_overlap = len(transcript_tokens & cat_tokens)
        cat_score = (cat_overlap / len(cat_tokens)) if cat_tokens else 0.0

        score = max(best_q_score, cat_score * 0.9 if cat_overlap >= 1 else 0.0)
        if score >= 0.35 and score > best_score:
            best_score = score
            best_entry = entry

    if best_entry is not None:
        return best_entry, best_score
    return None


def _match_hidden_facts_fallback(
    case_packet: CasePacket,
    transcript: str,
) -> Optional[tuple[str, str]]:
    transcript_tokens = tokenize_keywords(transcript)
    if not transcript_tokens or not case_packet.hidden_facts:
        return None

    best_key: Optional[str] = None
    best_val: Optional[str] = None
    best_overlap = 0

    for key, val in case_packet.hidden_facts.items():
        key_tokens = tokenize_keywords(key.replace("_", " "))
        val_tokens = tokenize_keywords(val)
        key_overlap = len(transcript_tokens & key_tokens)
        total_overlap = len(transcript_tokens & (key_tokens | val_tokens))
        if key_overlap >= 1 and total_overlap >= 2 and total_overlap > best_overlap:
            best_overlap = total_overlap
            best_key = key
            best_val = val

    if best_key is not None and best_val is not None:
        return best_key, best_val
    return None


async def _live_classify_kb(
    case_packet: CasePacket,
    transcript: str,
) -> Optional[tuple[str, int, int]]:
    """Optional Live Mode fast router classification using gemini_router_model (thinking_budget=0, 5s timeout)."""
    if settings.demo_mode or not case_packet.clarification_kb:
        return None
    try:
        from google import genai
        from google.genai import types
        from app.llm_config import build_thinking_config

        kb_lines = "\n".join(
            f"- {e.id}: {e.category} (e.g. {e.likely_questions[0] if e.likely_questions else ''})"
            for e in case_packet.clarification_kb[:10]
        )
        prompt = (
            "Match the candidate's question to at most ONE clarification_kb entry ID, or null if none match well.\n"
            f'Candidate said: "{transcript[:1000]}"\n'
            f"Entries:\n{kb_lines}\n"
            'Return ONLY JSON: {"matched_id": "<id or null>"}'
        )

        def _call() -> tuple[str, int, int]:
            client = genai.Client(api_key=settings.gemini_api_key)
            resp = client.models.generate_content(
                model=settings.gemini_router_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.0,
                    thinking_config=build_thinking_config(
                        settings.gemini_router_model,
                        level=settings.gemini_router_thinking_level,
                        budget=0,
                        default_level="MINIMAL",
                    ),
                ),
            )
            usage = getattr(resp, "usage_metadata", None)
            p_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
            c_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
            return (resp.text or "").strip(), p_tok, c_tok

        raw, p_tok, c_tok = await asyncio.wait_for(asyncio.to_thread(_call), timeout=5.0)
        data = json.loads(raw)
        matched_id = data.get("matched_id")
        if isinstance(matched_id, str) and matched_id.strip():
            return matched_id.strip(), p_tok, c_tok
        return None
    except Exception as exc:
        logger.debug("Live router KB classification fallback: %s", exc)
        return None


async def route_turn(
    case_packet: CasePacket,
    session: SessionState,
    phase: PhaseInfo,
    candidate_transcript: str,
    elapsed_seconds: int,
    has_visual_wb_change: bool,
    prefetch_cache: PrefetchCache | None = None,
    curveball_pending: bool = False,
) -> RouterDecision:
    """Route a candidate turn across Tier 0A (backchannel), Tier 1 (prefetch), Tier 0B (KB), or Full LLM."""
    t0 = time.perf_counter()
    text = (candidate_transcript or "").strip()
    contains_question = _detect_question(text)

    drift_status, drift_reason, drift_nudge = _detect_drift(
        case_packet=case_packet,
        session=session,
        phase=phase,
        transcript=text,
        elapsed_seconds=elapsed_seconds,
        contains_question=contains_question,
    )

    # 1. Forced Full LLM checks: curveball, hard stop, visual whiteboard change, or active drift
    if curveball_pending or phase.id == PhaseId.HARD_STOP or has_visual_wb_change:
        return RouterDecision(
            route="full_llm",
            intent="curveball_or_visual_or_hard_stop",
            contains_question=contains_question,
            drift_status=drift_status,
            drift_reason=drift_reason,
            drift_nudge=drift_nudge,
            router_ms=_elapsed_ms(t0),
            model="deterministic",
        )

    if drift_status != "on_track":
        return RouterDecision(
            route="full_llm",
            intent=f"drift_correction:{drift_status}",
            contains_question=contains_question,
            drift_status=drift_status,
            drift_reason=drift_reason,
            drift_nudge=drift_nudge,
            router_ms=_elapsed_ms(t0),
            model="deterministic",
        )

    # 2. Tier 0A: Active-Listening Backchannel (non-question informational / thinking-out-loud, not Phase 5 wrap-up)
    if not contains_question and phase.id != PhaseId.EXECUTIVE_WRAPUP:
        lead_name, lead_role = _resolve_speaker(case_packet)
        ack = _BACKCHANNELS[len(session.turns) % len(_BACKCHANNELS)]
        return RouterDecision(
            route="backchannel",
            intent="thinking_out_loud",
            contains_question=False,
            drift_status=drift_status,
            drift_reason=drift_reason,
            drift_nudge=drift_nudge,
            reply=ack,
            speaker_name=lead_name,
            speaker_role=lead_role,
            router_ms=_elapsed_ms(t0),
            model="deterministic",
        )

    # 3. Tier 1: Prefetch Cache Hit
    if prefetch_cache is not None:
        branch = prefetch_cache.match(session.session_id, text)
        if branch is not None:
            return RouterDecision(
                route="prefetch",
                intent="prefetch_hit",
                contains_question=contains_question,
                drift_status=drift_status,
                drift_reason=drift_reason,
                drift_nudge=drift_nudge,
                reply=branch.draft_reply,
                speaker_name=branch.speaker_name,
                speaker_role=branch.speaker_role,
                matched_prefetch_key=branch.branch_key,
                router_ms=_elapsed_ms(t0),
                model="prefetch-cache",
            )

    # 4. Tier 0B: Clarification KB Hit (or hidden_facts fallback when clarification_kb is empty)
    if contains_question:
        kb_match = _match_clarification_kb(case_packet, text)
        if kb_match is not None:
            entry, _score = kb_match
            speaker_name, speaker_role = _resolve_speaker(case_packet, entry.speaker)
            reply = entry.canonical_answer
            if entry.follow_up_hook:
                reply = f"{reply} {entry.follow_up_hook}"
            return RouterDecision(
                route="kb_fastpath",
                intent="clarification_question",
                contains_question=True,
                drift_status=drift_status,
                drift_reason=drift_reason,
                drift_nudge=drift_nudge,
                reply=reply,
                speaker_name=speaker_name,
                speaker_role=speaker_role,
                matched_kb_ids=[entry.id],
                router_ms=_elapsed_ms(t0),
                model="deterministic-kb",
            )

        if not case_packet.clarification_kb:
            fact_match = _match_hidden_facts_fallback(case_packet, text)
            if fact_match is not None:
                fact_key, fact_val = fact_match
                speaker_name, speaker_role = _resolve_speaker(case_packet)
                return RouterDecision(
                    route="kb_fastpath",
                    intent="clarification_question",
                    contains_question=True,
                    drift_status=drift_status,
                    drift_reason=drift_reason,
                    drift_nudge=drift_nudge,
                    reply=fact_val,
                    speaker_name=speaker_name,
                    speaker_role=speaker_role,
                    matched_kb_ids=[f"fact:{fact_key}"],
                    router_ms=_elapsed_ms(t0),
                    model="deterministic-hidden-facts",
                )

        # Optional Live Mode fast router classification if deterministic match missed
        if not settings.demo_mode and case_packet.clarification_kb:
            live_res = await _live_classify_kb(case_packet, text)
            if live_res is not None:
                matched_id, p_tok, c_tok = live_res
                for entry in case_packet.clarification_kb:
                    if entry.id == matched_id:
                        speaker_name, speaker_role = _resolve_speaker(case_packet, entry.speaker)
                        reply = entry.canonical_answer
                        if entry.follow_up_hook:
                            reply = f"{reply} {entry.follow_up_hook}"
                        return RouterDecision(
                            route="kb_fastpath",
                            intent="clarification_question",
                            contains_question=True,
                            drift_status=drift_status,
                            drift_reason=drift_reason,
                            drift_nudge=drift_nudge,
                            reply=reply,
                            speaker_name=speaker_name,
                            speaker_role=speaker_role,
                            matched_kb_ids=[entry.id],
                            router_ms=_elapsed_ms(t0),
                            prompt_tokens=p_tok,
                            completion_tokens=c_tok,
                            model=settings.gemini_router_model,
                        )

    # 5. Fallback: Full LLM
    return RouterDecision(
        route="full_llm",
        intent="executive_wrapup" if phase.id == PhaseId.EXECUTIVE_WRAPUP else "deep_reasoning",
        contains_question=contains_question,
        drift_status=drift_status,
        drift_reason=drift_reason,
        drift_nudge=drift_nudge,
        router_ms=_elapsed_ms(t0),
        model="deterministic",
    )
