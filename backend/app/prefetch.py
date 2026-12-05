from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Optional

from app.config import settings
from app.models import CasePacket, PhaseInfo, SessionState

logger = logging.getLogger(__name__)

_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "could",
    "do", "does", "for", "from", "get", "got", "has", "have", "how", "i",
    "if", "in", "into", "is", "it", "its", "just", "let", "like", "me",
    "more", "my", "no", "not", "of", "on", "or", "our", "out", "should",
    "so", "some", "tell", "than", "that", "the", "their", "them", "then",
    "there", "these", "they", "this", "to", "us", "was", "we", "what",
    "when", "where", "which", "who", "why", "will", "with", "would", "you",
    "your",
}


def tokenize_keywords(text: str) -> set[str]:
    """Extract normalized alphanumeric tokens (>=3 chars) excluding common stopwords."""
    raw = re.findall(r"[a-z0-9]+", text.lower())
    return {tok for tok in raw if len(tok) >= 3 and tok not in _STOPWORDS}


@dataclass
class PrefetchBranch:
    branch_key: str
    trigger_summary: str
    keywords: list[str]
    speaker_name: str
    speaker_role: str
    draft_reply: str
    created_at: float = field(default_factory=time.time)


class PrefetchCache:
    """In-memory per-session TTL cache for anticipatory interviewer branches."""

    def __init__(self, ttl_seconds: float = 180.0) -> None:
        self._ttl_seconds = ttl_seconds
        self._store: dict[str, list[PrefetchBranch]] = {}

    def _prune_expired(self, session_id: str, now: Optional[float] = None) -> list[PrefetchBranch]:
        ts = now if now is not None else time.time()
        branches = self._store.get(session_id, [])
        active = [b for b in branches if (ts - b.created_at) <= self._ttl_seconds]
        if active:
            self._store[session_id] = active
        else:
            self._store.pop(session_id, None)
        return active

    def put(self, session_id: str, branches: list[PrefetchBranch]) -> None:
        now = time.time()
        stamped: list[PrefetchBranch] = []
        for b in branches:
            if not b.created_at:
                b.created_at = now
            stamped.append(b)
        self._store[session_id] = stamped

    def match(
        self,
        session_id: str,
        transcript: str,
        threshold: float = 0.45,
    ) -> Optional[PrefetchBranch]:
        active = self._prune_expired(session_id)
        if not active or not transcript.strip():
            return None

        transcript_tokens = tokenize_keywords(transcript)
        if not transcript_tokens:
            return None

        best_branch: Optional[PrefetchBranch] = None
        best_score = 0.0

        for branch in active:
            kw_tokens: set[str] = set()
            for kw in branch.keywords:
                kw_tokens.update(tokenize_keywords(kw))
            if not kw_tokens:
                kw_tokens = tokenize_keywords(branch.trigger_summary)
            if not kw_tokens:
                continue

            overlap = len(transcript_tokens & kw_tokens)
            score = overlap / len(kw_tokens)
            if score >= threshold and score > best_score:
                best_score = score
                best_branch = branch

        return best_branch

    def clear(self, session_id: str) -> None:
        self._store.pop(session_id, None)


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


def _deterministic_predict_branches(
    case_packet: CasePacket,
    session: SessionState,
    last_transcript: str,
) -> list[PrefetchBranch]:
    """Build 2-3 likely next branches from uncovered clarification_kb or hidden_facts."""
    prior_text = " ".join(t.text for t in session.turns[-8:]) + " " + last_transcript
    prior_tokens = tokenize_keywords(prior_text)
    now = time.time()
    branches: list[PrefetchBranch] = []

    for entry in case_packet.clarification_kb:
        entry_tokens = tokenize_keywords(entry.category + " " + " ".join(entry.likely_questions))
        # Prefer entries not yet heavily discussed
        already_covered = len(entry_tokens & prior_tokens) >= max(2, len(entry_tokens) // 2)
        if already_covered and len(case_packet.clarification_kb) > 3:
            continue

        speaker_name, speaker_role = _resolve_speaker(case_packet, entry.speaker)
        keywords = sorted(tokenize_keywords(entry.category + " " + " ".join(entry.likely_questions[:2])))[:6]
        reply = entry.canonical_answer
        if entry.follow_up_hook:
            reply = f"{reply} {entry.follow_up_hook}"

        branches.append(
            PrefetchBranch(
                branch_key=f"kb:{entry.id}",
                trigger_summary=entry.likely_questions[0] if entry.likely_questions else entry.category,
                keywords=keywords or [entry.category.lower()],
                speaker_name=speaker_name,
                speaker_role=speaker_role,
                draft_reply=reply,
                created_at=now,
            )
        )
        if len(branches) >= 3:
            return branches

    # Fallback to hidden_facts if clarification_kb didn't yield 3 branches
    for fact_key, fact_val in case_packet.hidden_facts.items():
        if len(branches) >= 3:
            break
        key_clean = fact_key.replace("_", " ")
        keywords = sorted(tokenize_keywords(key_clean + " " + fact_val))[:5]
        speaker_name, speaker_role = _resolve_speaker(case_packet)
        branches.append(
            PrefetchBranch(
                branch_key=f"fact:{fact_key}",
                trigger_summary=f"Questions about {key_clean}",
                keywords=keywords or [key_clean],
                speaker_name=speaker_name,
                speaker_role=speaker_role,
                draft_reply=fact_val,
                created_at=now,
            )
        )

    return branches


async def run_background_analysis_and_prefetch(
    case_packet: CasePacket,
    session: SessionState,
    phase: PhaseInfo,
    last_transcript: str,
    prefetch_cache: PrefetchCache,
) -> None:
    """Safely predict 2-3 likely follow-up branches and store them in prefetch_cache."""
    try:
        if settings.demo_mode:
            branches = _deterministic_predict_branches(case_packet, session, last_transcript)
            if branches:
                prefetch_cache.put(session.session_id, branches)
            return

        from google import genai
        from google.genai import types

        kb_summary = "\n".join(
            f"- [{e.id}] {e.category} ({e.speaker}): {e.canonical_answer}"
            for e in case_packet.clarification_kb[:10]
        )
        facts_summary = "\n".join(f"- {k}: {v}" for k, v in case_packet.hidden_facts.items())
        personas = ", ".join(f"{p.name} ({p.role})" for p in case_packet.interviewers)

        prompt = (
            f"You are anticipating the next 2-3 likely candidate questions or topics in a PM interview.\n"
            f"Phase: {phase.name} ({phase.id.value})\n"
            f"Interviewers: {personas}\n"
            f"Candidate just said: \"{last_transcript[:1500]}\"\n\n"
            f"Clarification KB:\n{kb_summary or '(none)'}\n\n"
            f"Hidden Facts:\n{facts_summary or '(none)'}\n\n"
            "Return ONLY a JSON array of 2-3 objects with keys: "
            "branch_key, trigger_summary, keywords (3-6 lowercase keywords), "
            "speaker_name, draft_reply (concise 1-2 sentence interviewer reply)."
        )

        def _call_gemini() -> str:
            from app.llm_config import build_thinking_config

            client = genai.Client(api_key=settings.gemini_api_key)
            resp = client.models.generate_content(
                model=settings.gemini_router_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.2,
                    thinking_config=build_thinking_config(
                        settings.gemini_router_model,
                        level=settings.gemini_router_thinking_level,
                        budget=0,
                        default_level="MINIMAL",
                    ),
                ),
            )
            return (resp.text or "").strip()

        raw = await asyncio.wait_for(asyncio.to_thread(_call_gemini), timeout=6.0)
        items = json.loads(raw)
        if not isinstance(items, list):
            raise ValueError("Expected JSON list from prefetch predictor")

        now = time.time()
        branches: list[PrefetchBranch] = []
        for idx, item in enumerate(items[:3]):
            if not isinstance(item, dict):
                continue
            speaker_name, speaker_role = _resolve_speaker(
                case_packet, str(item.get("speaker_name") or "")
            )
            kws = [str(k).strip().lower() for k in (item.get("keywords") or []) if str(k).strip()]
            draft = str(item.get("draft_reply") or "").strip()
            if not draft or not kws:
                continue
            branches.append(
                PrefetchBranch(
                    branch_key=str(item.get("branch_key") or f"llm_branch_{idx}"),
                    trigger_summary=str(item.get("trigger_summary") or ""),
                    keywords=kws,
                    speaker_name=speaker_name,
                    speaker_role=speaker_role,
                    draft_reply=draft,
                    created_at=now,
                )
            )

        if not branches:
            branches = _deterministic_predict_branches(case_packet, session, last_transcript)
        if branches:
            prefetch_cache.put(session.session_id, branches)
    except Exception as exc:
        logger.debug("Background prefetch failed safely: %s", exc)
        try:
            fallback = _deterministic_predict_branches(case_packet, session, last_transcript)
            if fallback:
                prefetch_cache.put(session.session_id, fallback)
        except Exception:
            pass
