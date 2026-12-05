from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response

from app.agents.evaluator import generate_debrief
from app.agents.interviewer import (
    InterviewerAPIError,
    build_opening_turn,
    run_interviewer_turn_async,
    transcribe_audio_fast,
)
from app.case_generator import generate_case_packet
from app.config import settings
from app.eval_runner import replay_turn
from app.models import (
    CancelTurnResponse,
    CandidateCaseView,
    CaseSummary,
    CreateSessionRequest,
    EndSessionRequest,
    EvalReplayRequest,
    EvalReplayResponse,
    GenerateCaseRequest,
    GenerateCaseResponse,
    NudgeRequest,
    PhaseId,
    PromptUpdateRequest,
    SessionState,
    SessionSummary,
    TranscriptTurn,
    TTSRequest,
    TurnMetrics,
    TurnResponse,
    WhiteboardSnapshotMeta,
)
from app.phase_machine import get_phase_for_elapsed, should_inject_curveball
from app.prefetch import PrefetchCache, run_background_analysis_and_prefetch
from app.prompt_registry import prompt_registry
from app.router import route_turn
from app.storage import Storage
from app.telemetry import (
    compute_cost_usd,
    get_tracer,
    init_telemetry,
    log_structured,
    record_llm_attributes,
    record_tool_span,
    start_turn_span,
)
from app.tts import synthesize_elevenlabs
from app.turn_coordinator import turn_coordinator

app = FastAPI(
    title="Product Sense Interview Harness API",
    version="0.4.0",
    description="Voice-first Product Sense interview simulator with OTel tracing, fast routing, and eval CLI.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

init_telemetry()
storage = Storage()
prefetch_cache = PrefetchCache()


@app.get("/api/health")
def health() -> dict[str, object]:
    return {
        "status": "ok",
        "demo_mode": settings.demo_mode,
        "stt_model": settings.gemini_stt_model,
        "router_model": settings.gemini_router_model,
        "interviewer_model": settings.gemini_interviewer_model,
        "evaluator_model": settings.gemini_evaluator_model,
        "otel_enabled": settings.otel_enabled,
        "elevenlabs_available": settings.elevenlabs_configured,
        "elevenlabs_voice_id": settings.elevenlabs_voice_id if settings.elevenlabs_configured else None,
    }


@app.post("/api/tts")
async def text_to_speech(payload: TTSRequest) -> Response:
    if not settings.elevenlabs_configured:
        raise HTTPException(
            status_code=400,
            detail="ElevenLabs TTS is not configured. Set ELEVENLABS_API_KEY in .env.",
        )
    t0 = time.perf_counter()
    with record_tool_span(
        "tts.synthesize",
        session_id="global",
        attributes={"tts.provider": "elevenlabs", "tts.chars": len(payload.text)},
    ) as span:
        try:
            audio_bytes = await synthesize_elevenlabs(text=payload.text, voice_id=payload.voice_id)
            tts_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            span.set_attribute("tts.latency_ms", tts_ms)
            span.set_attribute("http.status_code", 200)
            log_structured("tts_completed", provider="elevenlabs", chars=len(payload.text), tts_ms=tts_ms, status_code=200)
        except RuntimeError as exc:
            tts_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            span.set_attribute("http.status_code", 502)
            log_structured("tts_failed", provider="elevenlabs", tts_ms=tts_ms, status_code=502, error=str(exc))
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    return Response(content=audio_bytes, media_type="audio/mpeg")


@app.get("/api/cases", response_model=list[CaseSummary])
def list_cases() -> list[CaseSummary]:
    return storage.list_cases()


@app.get("/api/cases/{case_id}", response_model=CandidateCaseView)
def get_case(case_id: str) -> CandidateCaseView:
    view = storage.get_candidate_case_view(case_id)
    if not view:
        raise HTTPException(status_code=404, detail=f"Case '{case_id}' not found")
    return view


@app.post("/api/cases/generate", response_model=GenerateCaseResponse)
async def generate_case(payload: GenerateCaseRequest) -> GenerateCaseResponse:
    if not payload.source_markdown.strip() and not any(u.strip() for u in payload.urls):
        raise HTTPException(
            status_code=400,
            detail="Provide role-prep/JD markdown text or at least one public documentation URL.",
        )
    try:
        result = await generate_case_packet(
            source_markdown=payload.source_markdown,
            urls=payload.urls,
            topic=payload.topic,
            company=payload.company,
            role=payload.role,
            duration_minutes=payload.duration_minutes,
            case_id=payload.case_id,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Case generation failed: {exc}") from exc

    packet = result.case_packet
    storage.save_case(packet)
    summary = CaseSummary(
        id=packet.id,
        title=packet.title,
        company=packet.company,
        role=packet.role,
        duration_minutes=packet.duration_minutes,
        difficulty=packet.difficulty,
        tags=packet.tags,
        interviewers=packet.interviewers,
        evaluation_focus=packet.evaluation_focus,
    )
    return GenerateCaseResponse(
        case=summary,
        warnings=result.warnings,
        used_demo_mode=result.used_demo_mode,
    )


# --- Prompt Registry & Eval Replay API ---


@app.get("/api/prompts")
def list_prompts() -> dict[str, dict[str, object]]:
    return prompt_registry.list_prompts()


@app.get("/api/prompts/{name}")
def get_prompt(name: str) -> dict[str, object]:
    try:
        return prompt_registry.get_prompt(name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Prompt '{name}' not found") from exc


@app.put("/api/prompts/{name}")
def update_prompt(name: str, payload: PromptUpdateRequest) -> dict[str, object]:
    return prompt_registry.update_prompt(name, payload.content)


@app.post("/api/eval/replay-turn", response_model=EvalReplayResponse)
async def eval_replay_turn(payload: EvalReplayRequest) -> EvalReplayResponse:
    try:
        return await replay_turn(payload, storage)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Eval replay failed: {exc}") from exc


# --- Sessions ---


@app.get("/api/sessions", response_model=list[SessionSummary])
def list_sessions() -> list[SessionSummary]:
    return storage.list_sessions()


@app.post("/api/sessions", response_model=SessionState)
def create_session(payload: CreateSessionRequest) -> SessionState:
    case_packet = storage.get_case(payload.case_id)
    if not case_packet:
        raise HTTPException(status_code=404, detail=f"Case '{payload.case_id}' not found")

    tts_provider = (
        payload.tts_provider
        if (payload.tts_provider == "elevenlabs" and settings.elevenlabs_configured)
        else "browser"
    )
    session = storage.create_session(
        case_packet=case_packet,
        reading_grace_seconds=payload.reading_grace_seconds,
        silence_nudge_seconds=payload.silence_nudge_seconds,
        tts_enabled=payload.tts_enabled,
        tts_provider=tts_provider,
        whiteboard_enabled=payload.whiteboard_enabled,
        demo_mode=settings.demo_mode,
    )

    speaker_name, speaker_role, opening_text = build_opening_turn(case_packet)
    opening_turn = TranscriptTurn(
        id=uuid.uuid4().hex[:10],
        role="interviewer",
        speaker_name=speaker_name,
        speaker_role=speaker_role,
        text=opening_text,
        phase=session.current_phase.id,
        elapsed_seconds=0,
        timestamp=datetime.now(timezone.utc),
    )
    session.turns.append(opening_turn)
    storage.save_session(session)
    log_structured("session_started", session_id=session.session_id, case_id=case_packet.id, demo_mode=settings.demo_mode)
    return session


@app.get("/api/sessions/{session_id}", response_model=SessionState)
def get_session(session_id: str) -> SessionState:
    session = storage.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")
    return session


@app.post("/api/sessions/{session_id}/turns/cancel", response_model=CancelTurnResponse)
def cancel_in_flight_turn(session_id: str, seq: Optional[int] = None) -> CancelTurnResponse:
    cancelled_seq, active_seq = turn_coordinator.cancel(session_id, seq=seq)
    log_structured(
        "turn_cancelled",
        session_id=session_id,
        cancelled_seq=cancelled_seq,
        active_turn_seq=active_seq,
    )
    return CancelTurnResponse(
        session_id=session_id,
        cancelled_seq=cancelled_seq,
        active_turn_seq=active_seq,
    )


@app.post("/api/sessions/{session_id}/turn", response_model=TurnResponse)
async def submit_turn(
    session_id: str,
    elapsed_seconds: int = Form(..., ge=0),
    speaking_duration_seconds: float = Form(0.0, ge=0.0),
    audio: Optional[UploadFile] = File(None),
    demo_transcript: Optional[str] = Form(None),
    whiteboard_png: Optional[UploadFile] = File(None),
    whiteboard_diff: Optional[str] = Form(None),
    whiteboard_scene: Optional[str] = Form(None),
    turn_seq: Optional[int] = Form(None),
) -> TurnResponse:
    turn_t0 = time.perf_counter()
    session = storage.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")
    if session.status != "active":
        raise HTTPException(status_code=409, detail="Session has already ended")

    case_packet = storage.get_session_case_packet(session_id)
    if not case_packet:
        raise HTTPException(status_code=404, detail="Case packet for session not found")

    audio_bytes: Optional[bytes] = None
    audio_mime = "audio/webm"
    if audio is not None:
        audio_bytes = await audio.read()
        if audio.content_type:
            audio_mime = audio.content_type.split(";")[0].strip()

    if not settings.demo_mode and not audio_bytes and not demo_transcript:
        raise HTTPException(status_code=400, detail="Audio recording is required")

    wb_png_bytes: Optional[bytes] = None
    if whiteboard_png is not None:
        raw_png = await whiteboard_png.read()
        if raw_png:
            wb_png_bytes = raw_png

    wb_diff_parsed: Optional[dict[str, object]] = None
    wb_diff_summary: Optional[str] = None
    wb_element_count = 0
    has_visual_wb_change = bool(wb_png_bytes)
    if whiteboard_diff:
        try:
            wb_diff_parsed = json.loads(whiteboard_diff)
            if isinstance(wb_diff_parsed, dict):
                wb_diff_summary = str(wb_diff_parsed.get("summary") or "").strip() or None
                wb_element_count = int(wb_diff_parsed.get("element_count") or 0)
                changed = (
                    int(wb_diff_parsed.get("added_count") or 0)
                    + int(wb_diff_parsed.get("modified_count") or 0)
                    + int(wb_diff_parsed.get("removed_count") or 0)
                )
                has_visual_wb_change = bool(wb_png_bytes) and (changed > 0)
        except Exception:
            wb_diff_summary = whiteboard_diff[:300]

    seq, cancel_event = turn_coordinator.next_seq(session_id)
    phase = get_phase_for_elapsed(elapsed_seconds, session.duration_minutes)

    log_structured(
        "turn_started",
        session_id=session_id,
        case_id=case_packet.id,
        turn_seq=seq,
        client_turn_seq=turn_seq,
        phase=phase.id.value,
        elapsed_seconds=elapsed_seconds,
        audio_bytes=len(audio_bytes or b""),
        has_wb_png=bool(wb_png_bytes),
    )

    with start_turn_span(session_id, case_packet.id, seq, phase.id.value) as turn_span:
        # 1. Fast decoupled STT
        try:
            stt_res = await transcribe_audio_fast(
                audio_bytes=audio_bytes,
                audio_mime_type=audio_mime,
                speaking_duration_seconds=speaking_duration_seconds,
                transcript_override=demo_transcript,
            )
        except InterviewerAPIError as exc:
            turn_span.set_attribute("http.status_code", exc.status_code)
            log_structured(
                "turn_stt_error",
                session_id=session_id,
                turn_seq=seq,
                status_code=exc.status_code,
                error_type=exc.error_type,
                detail=str(exc),
            )
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        if cancel_event.is_set() or turn_coordinator.is_superseded(session_id, seq):
            turn_span.set_attribute("turn.interrupted", True)
            raise HTTPException(status_code=409, detail="Turn was interrupted by a newer request.")

        curveball_idx = should_inject_curveball(
            phase=phase,
            curveballs_injected=session.curveballs_injected,
            total_curveballs=len(case_packet.curveballs),
            elapsed_seconds=elapsed_seconds,
            duration_minutes=session.duration_minutes,
        )

        # 2. Fast Router (Tier 0A Backchannel / Tier 1 Prefetch / Tier 0B KB / Full LLM)
        decision = await route_turn(
            case_packet=case_packet,
            session=session,
            phase=phase,
            candidate_transcript=stt_res.transcript,
            elapsed_seconds=elapsed_seconds,
            has_visual_wb_change=has_visual_wb_change,
            prefetch_cache=prefetch_cache,
            curveball_pending=(curveball_idx is not None),
        )

        total_prompt_tokens = stt_res.prompt_tokens + decision.prompt_tokens
        total_completion_tokens = stt_res.completion_tokens + decision.completion_tokens
        llm_ms = 0.0
        api_status_code = 200
        used_model = decision.model or settings.gemini_router_model
        applied_curveball: Optional[int] = None

        if decision.route in ("backchannel", "prefetch", "kb_fastpath") and decision.reply:
            lead = case_packet.interviewers[0]
            speaker_name = decision.speaker_name or lead.name
            speaker_role = decision.speaker_role or lead.role
            reply_text = decision.reply
            is_backchannel = decision.route == "backchannel"
        else:
            is_backchannel = False
            tracer = get_tracer()
            with tracer.start_as_current_span("llm.interviewer") as llm_span:
                try:
                    llm_res = await run_interviewer_turn_async(
                        case_packet=case_packet,
                        session=session,
                        phase=phase,
                        elapsed_seconds=elapsed_seconds,
                        speaking_duration_seconds=speaking_duration_seconds,
                        curveball_to_inject=curveball_idx,
                        candidate_transcript=stt_res.transcript,
                        delivery_notes=stt_res.delivery_notes,
                        whiteboard_png_bytes=wb_png_bytes if has_visual_wb_change else None,
                        whiteboard_diff=wb_diff_parsed,
                        drift_nudge=decision.drift_nudge,
                    )
                    llm_ms = llm_res.llm_ms
                    total_prompt_tokens += llm_res.prompt_tokens
                    total_completion_tokens += llm_res.completion_tokens
                    api_status_code = llm_res.api_status_code
                    used_model = llm_res.model or settings.gemini_interviewer_model
                    speaker_name = llm_res.speaker_name
                    speaker_role = llm_res.speaker_role
                    reply_text = llm_res.reply
                    applied_curveball = llm_res.curveball_index
                    record_llm_attributes(
                        llm_span,
                        model=used_model,
                        thinking_budget=settings.gemini_deepdive_thinking_budget
                        if phase.id in (PhaseId.DEEP_DIVE, PhaseId.CURVEBALL)
                        else settings.gemini_interviewer_thinking_budget,
                        prompt_tokens=llm_res.prompt_tokens,
                        completion_tokens=llm_res.completion_tokens,
                        api_status_code=200,
                        input_preview=stt_res.transcript[:300],
                        output_preview=reply_text[:300],
                    )
                except InterviewerAPIError as exc:
                    record_llm_attributes(
                        llm_span,
                        model=settings.gemini_interviewer_model,
                        thinking_budget=None,
                        prompt_tokens=0,
                        completion_tokens=0,
                        api_status_code=exc.status_code,
                        input_preview=stt_res.transcript[:300],
                        error_type=exc.error_type,
                    )
                    turn_span.set_attribute("http.status_code", exc.status_code)
                    log_structured(
                        "turn_llm_error",
                        session_id=session_id,
                        turn_seq=seq,
                        status_code=exc.status_code,
                        error_type=exc.error_type,
                        detail=str(exc),
                    )
                    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        total_ms = round((time.perf_counter() - turn_t0) * 1000.0, 1)
        cost_usd = compute_cost_usd(used_model, total_prompt_tokens, total_completion_tokens)
        metrics = TurnMetrics(
            stt_ms=stt_res.stt_ms,
            router_ms=round(decision.router_ms, 1),
            llm_ms=round(llm_ms, 1),
            total_ms=total_ms,
            prompt_tokens=total_prompt_tokens,
            completion_tokens=total_completion_tokens,
            total_tokens=total_prompt_tokens + total_completion_tokens,
            cost_usd=cost_usd,
            model=used_model,
            stt_model=stt_res.model or settings.gemini_stt_model,
            route="demo" if (settings.demo_mode and decision.route == "full_llm") else decision.route,
            api_status_code=api_status_code,
            drift_status=decision.drift_status,
            interrupted=False,
        )

        # 3. Concurrency-safe commit under per-session lock
        async with turn_coordinator.get_lock(session_id):
            if cancel_event.is_set() or turn_coordinator.is_superseded(session_id, seq):
                turn_span.set_attribute("turn.interrupted", True)
                log_structured("turn_discarded_superseded", session_id=session_id, turn_seq=seq)
                raise HTTPException(status_code=409, detail="Turn was superseded by a newer request.")

            # Reload fresh state under lock
            fresh_session = storage.get_session(session_id) or session
            now = datetime.now(timezone.utc)
            candidate_turn_id = uuid.uuid4().hex[:10]

            snapshot_meta: Optional[WhiteboardSnapshotMeta] = None
            if wb_png_bytes:
                snap_index = len(fresh_session.whiteboard_snapshots) + 1
                mins = elapsed_seconds // 60
                secs = elapsed_seconds % 60
                snap_filename = f"turn-{snap_index:02d}-{mins:02d}m{secs:02d}s.png"
                storage.save_whiteboard_snapshot(session_id, snap_filename, wb_png_bytes)
                snapshot_meta = WhiteboardSnapshotMeta(
                    filename=snap_filename,
                    turn_id=candidate_turn_id,
                    phase=phase.id,
                    elapsed_seconds=elapsed_seconds,
                    element_count=wb_element_count,
                    diff_summary=wb_diff_summary,
                    timestamp=now,
                )
                fresh_session.whiteboard_snapshots.append(snapshot_meta)

            if whiteboard_scene:
                storage.save_whiteboard_scene(session_id, whiteboard_scene)
                fresh_session.has_final_excalidraw = True

            candidate_turn = TranscriptTurn(
                id=candidate_turn_id,
                role="candidate",
                speaker_name="You",
                speaker_role="Candidate",
                text=stt_res.transcript,
                phase=phase.id,
                elapsed_seconds=elapsed_seconds,
                speaking_duration_seconds=round(speaking_duration_seconds, 1),
                timestamp=now,
                delivery_notes=stt_res.delivery_notes,
                whiteboard_snapshot=snapshot_meta.filename if snapshot_meta else None,
                whiteboard_diff_summary=wb_diff_summary,
                turn_seq=seq,
                drift_status=decision.drift_status,
            )
            interviewer_turn = TranscriptTurn(
                id=uuid.uuid4().hex[:10],
                role="interviewer",
                speaker_name=speaker_name,
                speaker_role=speaker_role,
                text=reply_text,
                phase=phase.id,
                elapsed_seconds=elapsed_seconds,
                timestamp=now,
                curveball_index=applied_curveball,
                turn_seq=seq,
                route=metrics.route,
                is_backchannel=is_backchannel,
                drift_status=decision.drift_status,
                metrics=metrics,
            )

            fresh_session.turns.append(candidate_turn)
            fresh_session.turns.append(interviewer_turn)
            fresh_session.elapsed_seconds = max(fresh_session.elapsed_seconds, elapsed_seconds)
            fresh_session.active_turn_seq = max(fresh_session.active_turn_seq, seq)
            fresh_session.current_phase = phase
            if applied_curveball is not None and applied_curveball not in fresh_session.curveballs_injected:
                fresh_session.curveballs_injected.append(applied_curveball)

            storage.save_session(fresh_session)

        turn_span.set_attribute("turn.route", metrics.route)
        turn_span.set_attribute("turn.total_ms", total_ms)
        turn_span.set_attribute("http.status_code", 200)
        log_structured(
            "turn_completed",
            session_id=session_id,
            turn_seq=seq,
            phase=phase.id.value,
            route=metrics.route,
            drift_status=decision.drift_status,
            stt_ms=metrics.stt_ms,
            router_ms=metrics.router_ms,
            llm_ms=metrics.llm_ms,
            total_ms=total_ms,
            total_tokens=metrics.total_tokens,
            cost_usd=cost_usd,
            status_code=200,
        )

        # 4. Fire background anticipatory prefetch (non-blocking)
        asyncio.create_task(
            run_background_analysis_and_prefetch(
                case_packet=case_packet,
                session=fresh_session,
                phase=phase,
                last_transcript=stt_res.transcript,
                prefetch_cache=prefetch_cache,
            )
        )

        return TurnResponse(
            candidate_turn=candidate_turn,
            interviewer_turn=interviewer_turn,
            current_phase=phase,
            elapsed_seconds=fresh_session.elapsed_seconds,
            curveballs_injected=fresh_session.curveballs_injected,
            whiteboard_snapshot=snapshot_meta,
            turn_seq=seq,
            route=metrics.route,
            is_backchannel=is_backchannel,
            drift_status=decision.drift_status,
            drift_nudge=decision.drift_nudge,
            metrics=metrics,
            should_hard_stop=(phase.id == PhaseId.HARD_STOP),
        )


@app.post("/api/sessions/{session_id}/whiteboard", response_model=Optional[WhiteboardSnapshotMeta])
async def save_final_whiteboard(
    session_id: str,
    elapsed_seconds: int = Form(..., ge=0),
    element_count: int = Form(0, ge=0),
    whiteboard_png: Optional[UploadFile] = File(None),
    whiteboard_scene: Optional[str] = Form(None),
) -> Optional[WhiteboardSnapshotMeta]:
    session = storage.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")

    snapshot_meta: Optional[WhiteboardSnapshotMeta] = None
    if whiteboard_png is not None:
        png_bytes = await whiteboard_png.read()
        if png_bytes:
            phase = get_phase_for_elapsed(elapsed_seconds, session.duration_minutes)
            filename = "final.png"
            storage.save_whiteboard_snapshot(session_id, filename, png_bytes)
            snapshot_meta = WhiteboardSnapshotMeta(
                filename=filename,
                phase=phase.id,
                elapsed_seconds=elapsed_seconds,
                element_count=element_count,
                diff_summary="Final whiteboard state captured at session end.",
                timestamp=datetime.now(timezone.utc),
            )
            session.whiteboard_snapshots = [
                s for s in session.whiteboard_snapshots if s.filename != filename
            ]
            session.whiteboard_snapshots.append(snapshot_meta)

    if whiteboard_scene:
        storage.save_whiteboard_scene(session_id, whiteboard_scene)
        session.has_final_excalidraw = True

    storage.save_session(session)
    return snapshot_meta


@app.get("/api/sessions/{session_id}/snapshots/{filename}")
def get_whiteboard_snapshot(session_id: str, filename: str) -> FileResponse:
    path = storage.get_whiteboard_file(session_id, filename)
    if not path:
        raise HTTPException(status_code=404, detail="Whiteboard snapshot not found")
    media_type = "application/json" if filename.endswith(".excalidraw") else "image/png"
    return FileResponse(path=path, media_type=media_type, filename=filename)


@app.post("/api/sessions/{session_id}/nudge", response_model=TranscriptTurn)
def record_silence_nudge(session_id: str, payload: NudgeRequest) -> TranscriptTurn:
    session = storage.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")
    if session.status != "active":
        raise HTTPException(status_code=409, detail="Session has already ended")

    phase = get_phase_for_elapsed(payload.elapsed_seconds, session.duration_minutes)
    lead = session.interviewers[0] if session.interviewers else None
    nudge_turn = TranscriptTurn(
        id=uuid.uuid4().hex[:10],
        role="interviewer",
        speaker_name=lead.name if lead else "Interviewer",
        speaker_role=lead.role if lead else "Panel",
        text="Take a second to narrate what you're weighing right now — even if it's rough.",
        phase=phase.id,
        elapsed_seconds=payload.elapsed_seconds,
        timestamp=datetime.now(timezone.utc),
        is_nudge=True,
    )
    session.turns.append(nudge_turn)
    session.elapsed_seconds = max(session.elapsed_seconds, payload.elapsed_seconds)
    session.current_phase = phase
    storage.save_session(session)
    return nudge_turn


@app.post("/api/sessions/{session_id}/end", response_model=SessionState)
def end_session(session_id: str, payload: EndSessionRequest) -> SessionState:
    session = storage.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")

    if session.status == "completed" and session.debrief_markdown:
        return session

    case_packet = storage.get_session_case_packet(session_id)
    if not case_packet:
        raise HTTPException(status_code=404, detail="Case packet for session not found")

    session.elapsed_seconds = max(session.elapsed_seconds, payload.elapsed_seconds)
    session.current_phase = get_phase_for_elapsed(session.elapsed_seconds, session.duration_minutes)
    session.status = "completed"
    session.ended_at = datetime.now(timezone.utc)
    milestone_snapshots = storage.read_milestone_snapshots(session_id, max_count=4)
    session.debrief_markdown = generate_debrief(
        case_packet,
        session,
        whiteboard_snapshots=milestone_snapshots,
    )

    storage.save_session(session)
    prefetch_cache.clear(session_id)
    turn_coordinator.reset(session_id)
    log_structured("session_ended", session_id=session_id, elapsed_seconds=session.elapsed_seconds)
    return session
