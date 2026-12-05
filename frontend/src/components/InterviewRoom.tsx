import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  AlertTriangle,
  BookOpen,
  Clock,
  Image as ImageIcon,
  Layers,
  Loader2,
  Mic,
  MicOff,
  Square,
  StopCircle,
  Volume2,
  VolumeX,
  X,
} from 'lucide-react';
import { api } from '../api';
import { usePushToTalk } from '../hooks/usePushToTalk';
import { useTTS } from '../hooks/useTTS';
import type { PhaseInfo, SessionState, TranscriptTurn } from '../types';
import { WhiteboardPane, type WhiteboardPaneHandle } from './WhiteboardPane';

interface InterviewRoomProps {
  initialSession: SessionState;
  elevenlabsAvailable: boolean;
  onSessionCompleted: (completed: SessionState) => void;
  onExitToLobby: () => void;
}

const TURN_TIMEOUT_MS = 28_000;
const SLOW_HINT_SECONDS = 8;
const QUEUE_DISPATCH_DELAY_MS = 2_000;

interface QueuedTurn {
  blob: Blob;
  durationSeconds: number;
}

function formatClock(totalSeconds: number): string {
  const clamped = Math.max(0, Math.floor(totalSeconds));
  const m = Math.floor(clamped / 60);
  const s = clamped % 60;
  return `${m.toString().padStart(2, '0')}:${s.toString().padStart(2, '0')}`;
}

function getPhaseForElapsed(phases: PhaseInfo[], elapsedSeconds: number): PhaseInfo {
  const elapsedMin = elapsedSeconds / 60;
  for (const p of phases) {
    if (elapsedMin < p.end_minute) return p;
  }
  return phases[phases.length - 1];
}

export function InterviewRoom({
  initialSession,
  elevenlabsAvailable,
  onSessionCompleted,
  onExitToLobby,
}: InterviewRoomProps) {
  const [session, setSession] = useState<SessionState>(initialSession);
  const [elapsedSeconds, setElapsedSeconds] = useState<number>(initialSession.elapsed_seconds);
  const [aiWaitSeconds, setAiWaitSeconds] = useState<number>(initialSession.ai_wait_seconds ?? 0);
  const [silenceSeconds, setSilenceSeconds] = useState<number>(0);
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [submitWaitSeconds, setSubmitWaitSeconds] = useState<number>(0);
  const [isQueueRecording, setIsQueueRecording] = useState<boolean>(false);
  const [queuedTurn, setQueuedTurn] = useState<QueuedTurn | null>(null);
  const [queueDispatchPending, setQueueDispatchPending] = useState<boolean>(false);
  const [ending, setEnding] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [audioOnlyMode, setAudioOnlyMode] = useState<boolean>(!initialSession.whiteboard_enabled);
  const [leftTab, setLeftTab] = useState<'brief' | 'whiteboard'>('brief');

  const logEndRef = useRef<HTMLDivElement | null>(null);
  const whiteboardRef = useRef<WhiteboardPaneHandle | null>(null);
  const nudgeInFlightRef = useRef(false);
  const hasEndedRef = useRef(false);
  const spokeOpeningRef = useRef(false);
  const submittingRef = useRef(false);
  const abortControllerRef = useRef<AbortController | null>(null);
  const abortReasonRef = useRef<'timeout' | 'interrupt' | null>(null);
  const activeTurnSeqRef = useRef<number>(initialSession.active_turn_seq ?? 0);
  const queueModeRef = useRef<boolean>(false);
  const queuedTurnRef = useRef<QueuedTurn | null>(null);
  const queueSendTimerRef = useRef<number | null>(null);

  const tts = useTTS(
    initialSession.tts_enabled,
    initialSession.tts_provider ?? 'browser',
    elevenlabsAvailable,
  );

  const totalDurationSeconds = session.duration_minutes * 60;
  const remainingSeconds = Math.max(0, totalDurationSeconds - elapsedSeconds);
  const readingGraceSeconds = session.reading_grace_seconds ?? 120;
  const hasSpokenOnce = useMemo(
    () => session.turns.some((t) => t.role === 'candidate'),
    [session.turns],
  );
  const isInReadingGrace = !hasSpokenOnce && elapsedSeconds < readingGraceSeconds;
  const readingRemainingSeconds = Math.max(0, readingGraceSeconds - elapsedSeconds);
  const currentPhase = useMemo(
    () => getPhaseForElapsed(session.phases, elapsedSeconds),
    [session.phases, elapsedSeconds],
  );

  // Speak opening turn once on mount
  useEffect(() => {
    if (!spokeOpeningRef.current && session.turns.length > 0) {
      spokeOpeningRef.current = true;
      const last = session.turns[session.turns.length - 1];
      if (last.role === 'interviewer') {
        tts.speak(last.text);
      }
    }
  }, [session.turns, tts]);

  // Auto-scroll conversation log
  useEffect(() => {
    logEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [session.turns.length, submitting]);

  const handleEndSession = useCallback(async () => {
    if (hasEndedRef.current) return;
    hasEndedRef.current = true;
    if (queueSendTimerRef.current !== null) {
      window.clearTimeout(queueSendTimerRef.current);
      queueSendTimerRef.current = null;
    }
    abortReasonRef.current = 'interrupt';
    abortControllerRef.current?.abort();
    tts.stop();
    setEnding(true);
    setError(null);
    try {
      if (!audioOnlyMode && whiteboardRef.current) {
        const finalCapture = await whiteboardRef.current.captureSnapshot(true).catch(() => null);
        if (finalCapture) {
          await api
            .saveFinalWhiteboard({
              sessionId: session.session_id,
              elapsedSeconds,
              elementCount: finalCapture.elementCount,
              whiteboardPng: finalCapture.pngBlob,
              whiteboardScene: finalCapture.sceneJson,
            })
            .catch(() => null);
        }
      }
      const completed = await api.endSession(session.session_id, elapsedSeconds);
      onSessionCompleted(completed);
    } catch (err) {
      hasEndedRef.current = false;
      setEnding(false);
      setError(err instanceof Error ? err.message : 'Failed to generate debrief');
    }
  }, [audioOnlyMode, elapsedSeconds, onSessionCompleted, session.session_id, tts]);

  const clearQueuedTurn = useCallback(() => {
    if (queueSendTimerRef.current !== null) {
      window.clearTimeout(queueSendTimerRef.current);
      queueSendTimerRef.current = null;
    }
    queuedTurnRef.current = null;
    setQueuedTurn(null);
    setQueueDispatchPending(false);
  }, []);

  const dispatchTurnRef = useRef<(blob: Blob, durationSeconds: number) => Promise<void>>(
    async () => {},
  );

  const scheduleQueuedDispatch = useCallback(() => {
    const next = queuedTurnRef.current;
    if (!next) return;
    if (queueSendTimerRef.current !== null) {
      window.clearTimeout(queueSendTimerRef.current);
    }
    setQueueDispatchPending(true);
    queueSendTimerRef.current = window.setTimeout(() => {
      queueSendTimerRef.current = null;
      const toSend = queuedTurnRef.current;
      queuedTurnRef.current = null;
      setQueuedTurn(null);
      setQueueDispatchPending(false);
      if (toSend && !hasEndedRef.current) {
        void dispatchTurnRef.current(toSend.blob, toSend.durationSeconds);
      }
    }, QUEUE_DISPATCH_DELAY_MS);
  }, []);

  const dispatchTurn = useCallback(
    async (blob: Blob, durationSeconds: number) => {
      submittingRef.current = true;
      setSubmitting(true);
      setSubmitWaitSeconds(0);
      setError(null);
      setSilenceSeconds(0);

      activeTurnSeqRef.current += 1;
      const seq = activeTurnSeqRef.current;

      const controller = new AbortController();
      abortControllerRef.current = controller;
      abortReasonRef.current = null;

      const timeoutId = window.setTimeout(() => {
        abortReasonRef.current = 'timeout';
        controller.abort();
      }, TURN_TIMEOUT_MS);

      try {
        const wbCapture =
          !audioOnlyMode && whiteboardRef.current
            ? await whiteboardRef.current.captureSnapshot(false).catch(() => null)
            : null;

        const res = await api.submitTurn({
          sessionId: session.session_id,
          audioBlob: blob,
          elapsedSeconds,
          speakingDurationSeconds: durationSeconds,
          whiteboardPng: wbCapture?.pngBlob ?? null,
          whiteboardDiff: wbCapture
            ? (wbCapture.diff as unknown as Record<string, unknown>)
            : null,
          whiteboardScene: wbCapture?.sceneJson ?? null,
          turnSeq: seq,
          signal: controller.signal,
        });

        // Discard late response if superseded by barge-in/interrupt
        if (abortReasonRef.current === 'interrupt' || seq !== activeTurnSeqRef.current) {
          return;
        }

        setSession((prev) => ({
          ...prev,
          current_phase: res.current_phase,
          elapsed_seconds: res.elapsed_seconds,
          active_turn_seq: res.turn_seq ?? seq,
          curveballs_injected: res.curveballs_injected,
          whiteboard_snapshots: res.whiteboard_snapshot
            ? [...prev.whiteboard_snapshots, res.whiteboard_snapshot]
            : prev.whiteboard_snapshots,
          turns: [...prev.turns, res.candidate_turn, res.interviewer_turn],
        }));

        tts.speak(res.interviewer_turn.text);

        if (res.should_hard_stop) {
          window.setTimeout(() => {
            void handleEndSession();
          }, 2500);
        }
      } catch (err) {
        const isAbort =
          controller.signal.aborted ||
          (err instanceof DOMException && err.name === 'AbortError');
        if (isAbort) {
          if (abortReasonRef.current === 'timeout') {
            setError(
              'Response timed out after 28s. Click Start Speaking or Interrupt to continue.',
            );
          }
        } else {
          setError(err instanceof Error ? err.message : 'Failed to process your spoken turn');
        }
      } finally {
        window.clearTimeout(timeoutId);
        if (abortControllerRef.current === controller) {
          abortControllerRef.current = null;
          submittingRef.current = false;
          setSubmitting(false);
          setSubmitWaitSeconds(0);
          setSilenceSeconds(0);
          if (queuedTurnRef.current && abortReasonRef.current !== 'interrupt' && !hasEndedRef.current) {
            scheduleQueuedDispatch();
          }
        }
      }
    },
    [audioOnlyMode, elapsedSeconds, handleEndSession, scheduleQueuedDispatch, session.session_id, tts],
  );

  dispatchTurnRef.current = dispatchTurn;

  const handleRecordingComplete = useCallback(
    (blob: Blob, durationSeconds: number) => {
      if (queueModeRef.current || submittingRef.current) {
        queueModeRef.current = false;
        setIsQueueRecording(false);
        const nextQueued: QueuedTurn = { blob, durationSeconds };
        queuedTurnRef.current = nextQueued;
        setQueuedTurn(nextQueued);
        if (!submittingRef.current) {
          scheduleQueuedDispatch();
        }
        return;
      }
      void dispatchTurn(blob, durationSeconds);
    },
    [dispatchTurn, scheduleQueuedDispatch],
  );

  const ptt = usePushToTalk({
    disabled: ending || remainingSeconds <= 0,
    onRecordingStart: () => {
      tts.stop();
      setSilenceSeconds(0);
      if (submittingRef.current && !queueModeRef.current) {
        queueModeRef.current = true;
        setIsQueueRecording(true);
      }
    },
    onRecordingComplete: handleRecordingComplete,
  });

  const handleInterruptAndSpeak = useCallback(() => {
    if (ending || remainingSeconds <= 0) return;
    abortReasonRef.current = 'interrupt';
    abortControllerRef.current?.abort();
    abortControllerRef.current = null;
    void api.cancelTurn(session.session_id, activeTurnSeqRef.current).catch(() => null);
    tts.stop();
    clearQueuedTurn();
    submittingRef.current = false;
    setSubmitting(false);
    setSubmitWaitSeconds(0);
    queueModeRef.current = false;
    setIsQueueRecording(false);
    setError(null);
    void ptt.startRecording();
  }, [clearQueuedTurn, ending, ptt, remainingSeconds, session.session_id, tts]);

  const handleStartQueueRecording = useCallback(() => {
    if (ending || remainingSeconds <= 0 || ptt.isRecording) return;
    queueModeRef.current = true;
    setIsQueueRecording(true);
    void ptt.startRecording();
  }, [ending, ptt, remainingSeconds]);

  // Cleanup timers and in-flight requests on unmount
  useEffect(() => {
    return () => {
      if (queueSendTimerRef.current !== null) {
        window.clearTimeout(queueSendTimerRef.current);
      }
      abortReasonRef.current = 'interrupt';
      abortControllerRef.current?.abort();
    };
  }, []);

  // Main 1-second session clock & silence nudge tracker
  // Clock Fairness: pause elapsedSeconds while submitting === true, and track aiWaitSeconds separately.
  useEffect(() => {
    if (ending || session.status !== 'active') return;

    const id = window.setInterval(() => {
      if (submitting) {
        setAiWaitSeconds((prev) => prev + 1);
        setSubmitWaitSeconds((prev) => prev + 1);
        return;
      }

      setElapsedSeconds((prev) => {
        const next = prev + 1;
        if (next >= totalDurationSeconds && !hasEndedRef.current) {
          void handleEndSession();
        }
        return next;
      });

      if (!isInReadingGrace && !ptt.isRecording && session.silence_nudge_seconds > 0) {
        setSilenceSeconds((prev) => prev + 1);
      }
    }, 1000);

    return () => window.clearInterval(id);
  }, [ending, handleEndSession, isInReadingGrace, ptt.isRecording, session.silence_nudge_seconds, session.status, submitting, totalDurationSeconds]);

  // Trigger Thinking-Out-Loud silence nudge when threshold reached
  useEffect(() => {
    if (
      isInReadingGrace ||
      session.silence_nudge_seconds <= 0 ||
      ptt.isRecording ||
      submitting ||
      ending ||
      nudgeInFlightRef.current
    ) {
      return;
    }

    if (silenceSeconds >= session.silence_nudge_seconds) {
      nudgeInFlightRef.current = true;
      setSilenceSeconds(0);
      api
        .recordNudge(session.session_id, elapsedSeconds)
        .then((nudgeTurn: TranscriptTurn) => {
          setSession((prev) => ({
            ...prev,
            turns: [...prev.turns, nudgeTurn],
          }));
          tts.speak(nudgeTurn.text);
        })
        .catch(() => {
          // Non-fatal
        })
        .finally(() => {
          nudgeInFlightRef.current = false;
        });
    }
  }, [
    elapsedSeconds,
    ending,
    isInReadingGrace,
    ptt.isRecording,
    session.session_id,
    session.silence_nudge_seconds,
    silenceSeconds,
    submitting,
    tts,
  ]);

  const timerUrgency =
    remainingSeconds <= 120 ? 'critical' : remainingSeconds <= 420 ? 'warning' : 'normal';

  return (
    <div className="room-shell">
      <header className="room-topbar">
        <div className="room-title-block">
          <button type="button" className="ghost-btn" onClick={onExitToLobby} disabled={ending}>
            ← Lobby
          </button>
          <div>
            <div className="room-case-title">{session.title}</div>
            <div className="room-case-sub">
              {session.company} · {session.role}
              {session.demo_mode && <span className="inline-demo-badge">Demo Mode</span>}
            </div>
          </div>
        </div>

        <div className="room-topbar-right">
          <div
            className={`countdown-chip ${timerUrgency} ${submitting ? 'paused' : ''}`}
            title={
              submitting
                ? `Clock paused while AI responds · AI wait: ${formatClock(aiWaitSeconds)}`
                : `Remaining interview time · AI wait: ${formatClock(aiWaitSeconds)}`
            }
          >
            <Clock size={16} />
            <span>{formatClock(remainingSeconds)}</span>
            <small>/ {session.duration_minutes}:00</small>
            {submitting && <span className="clock-paused-tag">Paused</span>}
            {!submitting && aiWaitSeconds > 0 && (
              <span className="ai-wait-tag" title="Total time spent waiting for AI responses">
                +{aiWaitSeconds}s AI
              </span>
            )}
          </div>

          <button
            type="button"
            className="ghost-btn"
            onClick={() => tts.setEnabled(!tts.enabled)}
            title={tts.enabled ? 'Mute interviewer voice' : 'Unmute interviewer voice'}
          >
            {tts.enabled ? <Volume2 size={16} /> : <VolumeX size={16} />}
            <span>{tts.enabled ? 'Voice On' : 'Muted'}</span>
          </button>

          {tts.enabled && elevenlabsAvailable && (
            <button
              type="button"
              className="ghost-btn"
              onClick={() =>
                tts.setProvider(tts.provider === 'elevenlabs' ? 'browser' : 'elevenlabs')
              }
              title="Toggle between Browser default voice and ElevenLabs voice"
            >
              <span>{tts.provider === 'elevenlabs' ? 'Voice: ElevenLabs' : 'Voice: Browser'}</span>
            </button>
          )}

          <button
            type="button"
            className="danger-btn"
            disabled={ending}
            onClick={() => void handleEndSession()}
          >
            {ending ? <Loader2 size={15} className="spin" /> : <StopCircle size={15} />}
            <span>{ending ? 'Generating Debrief…' : 'End & Debrief'}</span>
          </button>
        </div>
      </header>

      <div className="phase-strip">
        {session.phases.map((p) => {
          const isCurrent = p.id === currentPhase.id;
          const isDone = elapsedSeconds / 60 >= p.end_minute;
          return (
            <div
              key={p.id}
              className={`phase-pill ${isCurrent ? 'active' : isDone ? 'done' : ''}`}
              title={`${p.name} (${p.start_minute}–${p.end_minute}m): ${p.objective}`}
            >
              <span className="phase-num">{p.number}</span>
              <span className="phase-name">{p.name}</span>
              <span className="phase-window">
                {Math.round(p.start_minute)}–{Math.round(p.end_minute)}m
              </span>
            </div>
          );
        })}
      </div>

      <div className="room-panes">
        {/* LEFT PANE: Case Brief + Embedded Excalidraw Whiteboard */}
        <section className="left-pane">
          <div className="pane-tabs pane-tabs-between">
            <div className="pane-tabs-group">
              <button
                type="button"
                className={`tab-btn ${leftTab === 'brief' ? 'active' : ''}`}
                onClick={() => setLeftTab('brief')}
              >
                <BookOpen size={15} /> Case Brief
              </button>
              {!audioOnlyMode && (
                <button
                  type="button"
                  className={`tab-btn ${leftTab === 'whiteboard' ? 'active' : ''}`}
                  onClick={() => setLeftTab('whiteboard')}
                >
                  <Layers size={15} /> Whiteboard
                  {session.whiteboard_snapshots.length > 0 && (
                    <span className="phase2-pill">{session.whiteboard_snapshots.length}</span>
                  )}
                </button>
              )}
            </div>

            <button
              type="button"
              className={`wb-mode-toggle ${audioOnlyMode ? 'audio-only' : ''}`}
              onClick={() => {
                setAudioOnlyMode((prev) => {
                  const next = !prev;
                  if (next) setLeftTab('brief');
                  return next;
                });
              }}
              title="Toggle between Voice + Whiteboard and Audio-Only Mode"
            >
              {audioOnlyMode ? 'Audio-Only Mode (Enable Whiteboard)' : 'Switch to Audio-Only'}
            </button>
          </div>

          <div
            className="brief-scroll markdown-body"
            style={{ display: leftTab === 'brief' || audioOnlyMode ? 'block' : 'none' }}
          >
            <ReactMarkdown remarkPlugins={[remarkGfm]}>
              {session.candidate_brief_markdown}
            </ReactMarkdown>
          </div>

          {!audioOnlyMode && (
            <div
              className="whiteboard-tab-host"
              style={{ display: leftTab === 'whiteboard' ? 'flex' : 'none' }}
            >
              <WhiteboardPane ref={whiteboardRef} />
            </div>
          )}
        </section>

        {/* RIGHT PANE: Interview Console */}
        <section className="right-pane">
          <div className="phase-objective-bar">
            <div>
              <strong>
                Phase {currentPhase.number}: {currentPhase.name}
              </strong>
              <p>{currentPhase.objective}</p>
            </div>
            {session.silence_nudge_seconds > 0 && (
              isInReadingGrace ? (
                <div
                  className="silence-meter reading-grace"
                  title="2-minute reading grace period before the silence nudge starts — start speaking whenever you're ready"
                >
                  <span>Reading Time</span>
                  <strong>{formatClock(readingRemainingSeconds)} left</strong>
                </div>
              ) : (
                <div className="silence-meter" title="Silence nudge countdown">
                  <span>Silence</span>
                  <strong>
                    {silenceSeconds}s / {session.silence_nudge_seconds}s
                  </strong>
                </div>
              )
            )}
          </div>

          <div className="transcript-scroll">
            {session.turns.map((turn) => {
              if (turn.is_backchannel) {
                return (
                  <div
                    key={turn.id}
                    className="turn-bubble interviewer backchannel-chip"
                    title={
                      turn.metrics
                        ? `${turn.metrics.route} · ${Math.round(turn.metrics.total_ms)}ms`
                        : undefined
                    }
                  >
                    <span className="backchannel-dot" />
                    <span className="backchannel-speaker">{turn.speaker_name}:</span>
                    <span className="backchannel-text">{turn.text || 'Noted — continue'}</span>
                    <span className="turn-meta">{formatClock(turn.elapsed_seconds)}</span>
                    {turn.metrics && (
                      <span className="latency-pill">
                        {turn.metrics.route} · {Math.round(turn.metrics.total_ms)}ms
                      </span>
                    )}
                  </div>
                );
              }

              return (
                <div
                  key={turn.id}
                  className={`turn-bubble ${turn.role} ${turn.is_nudge ? 'nudge' : ''} ${
                    turn.curveball_index !== null ? 'curveball' : ''
                  }`}
                >
                  <div className="turn-header">
                    <div className="turn-speaker">
                      <strong>{turn.speaker_name}</strong>
                      {turn.speaker_role && <span className="muted"> · {turn.speaker_role}</span>}
                      {turn.is_nudge && <span className="mini-tag nudge-tag">Thinking-Out-Loud Nudge</span>}
                      {turn.curveball_index !== null && (
                        <span className="mini-tag curveball-tag">Curveball</span>
                      )}
                    </div>
                    <div className="turn-meta">
                      <span>{formatClock(turn.elapsed_seconds)}</span>
                      {turn.speaking_duration_seconds > 0 && (
                        <span>· {Math.round(turn.speaking_duration_seconds)}s</span>
                      )}
                      {turn.metrics && (
                        <span
                          className="latency-pill"
                          title={`Model: ${turn.metrics.model || 'n/a'} · Route: ${turn.metrics.route}`}
                        >
                          {turn.metrics.route} · {Math.round(turn.metrics.total_ms)}ms
                        </span>
                      )}
                      {turn.role === 'interviewer' && tts.supported && (
                        <button
                          type="button"
                          className="icon-btn"
                          onClick={() => tts.speak(turn.text, true)}
                          title="Replay interviewer audio"
                        >
                          <Volume2 size={13} />
                        </button>
                      )}
                    </div>
                  </div>
                  <p className="turn-text">{turn.text}</p>
                  {turn.whiteboard_snapshot && (
                    <div className="turn-wb-badge">
                      <ImageIcon size={13} />
                      <span>
                        Whiteboard captured: {turn.whiteboard_diff_summary || turn.whiteboard_snapshot}
                      </span>
                    </div>
                  )}
                </div>
              );
            })}

            {submitting && (
              <div className="turn-bubble system">
                <Loader2 size={15} className="spin" />
                <span>
                  Transcribing your answer and waiting for the panel…
                  {submitWaitSeconds >= SLOW_HINT_SECONDS && (
                    <span className="slow-hint">
                      {' '}
                      Taking longer than usual? Click Interrupt to re-ask.
                    </span>
                  )}
                </span>
              </div>
            )}
            <div ref={logEndRef} />
          </div>

          <div className="ptt-dock">
            {(error || ptt.micError || tts.ttsWarning) && (
              <div className="error-banner">
                <AlertTriangle size={15} />
                <span>{error || ptt.micError || tts.ttsWarning}</span>
              </div>
            )}

            {queueDispatchPending && (
              <div className="queued-dispatch-bar">
                <span>Sending queued follow-up…</span>
                <button
                  type="button"
                  className="queued-cancel-btn"
                  onClick={clearQueuedTurn}
                >
                  <X size={13} /> Cancel
                </button>
              </div>
            )}

            {submitting && queuedTurn && !isQueueRecording && !queueDispatchPending && (
              <div className="queued-ready-bar">
                <span>
                  Follow-up queued ({Math.round(queuedTurn.durationSeconds)}s) — will send when panel finishes
                </span>
                <button
                  type="button"
                  className="queued-cancel-btn"
                  onClick={clearQueuedTurn}
                >
                  <X size={13} /> Discard
                </button>
              </div>
            )}

            <div className="ptt-row">
              {submitting && !ptt.isRecording ? (
                <div className="ptt-barge-row">
                  <button
                    type="button"
                    className="ptt-btn interrupt-btn"
                    disabled={ending || remainingSeconds <= 0}
                    onClick={handleInterruptAndSpeak}
                  >
                    <MicOff size={18} />
                    <span>Interrupt &amp; Speak</span>
                  </button>
                  <button
                    type="button"
                    className="ptt-btn queue-btn"
                    disabled={ending || remainingSeconds <= 0}
                    onClick={handleStartQueueRecording}
                  >
                    <Mic size={18} />
                    <span>{queuedTurn ? 'Re-record Queued Thought' : 'Queue Next Thought'}</span>
                  </button>
                </div>
              ) : (
                <button
                  type="button"
                  className={`ptt-btn ${ptt.isRecording ? `recording ${ptt.turnLengthStatus}` : ''}`}
                  disabled={ending || remainingSeconds <= 0}
                  onClick={ptt.toggleRecording}
                >
                  {ptt.isRecording ? (
                    <>
                      <Square size={18} />
                      <span>{isQueueRecording ? 'Done Queuing Thought' : 'Done Speaking'}</span>
                      <span className={`turn-timer ${ptt.turnLengthStatus}`}>
                        {formatClock(ptt.recordingSeconds)}
                      </span>
                    </>
                  ) : (
                    <>
                      <Mic size={18} />
                      <span>Start Speaking (or Hold Spacebar)</span>
                    </>
                  )}
                </button>
              )}
            </div>

            <div className="ptt-hints">
              <span>Voice-only enforced (no typing)</span>
              <span>
                Turn length: <strong className="amber-text">2:30 amber</strong> ·{' '}
                <strong className="red-text">3:30 red</strong>
              </span>
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
