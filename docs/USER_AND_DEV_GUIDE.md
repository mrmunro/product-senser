# Product Sense Interview Harness — User & Developer Guide

_Applies to: Phase 1–4 (Voice PTT, Excalidraw Whiteboard, OTel/Phoenix Observability, Fast Routing, Interruptibility & Eval CLI)_

---

## Part 1: User Guide (For Interview Candidates)

### 1.1 Understanding the Lobby Settings

| Setting | Options | What It Does & Recommended Choice |
|---|---|---|
| **Case Packet** | Pre-seeded or custom generated | Loads the business context & challenge. Hidden facts and Phase-4 curveballs stay hidden on the backend so you never see spoilers. |
| **Thinking-Out-Loud Silence Nudge** | `45s` / `60s` / `90s` / `Off` | If you stay silent past this threshold (after your 2-minute reading time), the panel gently nudges you: *"Take a second to narrate what you're weighing right now."* **Recommended: `60s`.** |
| **Interviewer Voice (TTS)** | `Voice On` / `Text Only` | Speaks panel replies aloud while always displaying the text transcript in the log. |
| **TTS Voice Engine** | `Browser (Default)` / `ElevenLabs` | Browser voice works offline with zero setup. ElevenLabs unlocks natural studio voices when `ELEVENLABS_API_KEY` is set in `.env` (and automatically falls back to Browser if an API error occurs). You can also switch mid-interview from the top bar. |
| **Interview Mode** | `Voice + Whiteboard` / `Audio-Only Mode` | Default includes the embedded Excalidraw canvas. Switch to Audio-Only for rapid verbal drills. |

---

### 1.2 What Happens During a 45-Minute Session

1. **2-Minute Reading Grace Period (`00:00–02:00`):**
   - The silence meter shows **`Reading Time · MM:SS left`**. No silence nudges fire while you read the brief and gather your thoughts.
   - As soon as you take your first spoken turn (or 2 minutes elapse), normal silence tracking starts from `0s`.
2. **6 Deterministic Phases:**
   - **Phase 1 (`0–6m`) Brief & Clarify:** Ask targeted clarifying questions. The panel answers strictly from hidden facts and will not volunteer unasked constraints.
   - **Phase 2 (`6–13m`) Framing & Strategy:** Define your goal, user/customer segments, and explicit non-goals.
   - **Phase 3 (`13–28m`) Deep Dive & Architecture:** Sketch Core Platform vs. Application/DX boundaries on the **Whiteboard** tab and defend trade-offs.
   - **Phase 4 (`28–38m`) Curveball & Pushback:** The panel injects 1–2 realistic stakeholder conflicts (e.g. compliance blockers, CEO deadlines, capacity cuts).
   - **Phase 5 (`38–43m`) Executive Wrap-Up:** Deliver a crisp 2-minute pitch to the CPO/CEO with sequencing and 2–3 KPIs.
   - **Phase 6 (`43–45m`) Hard Stop & Debrief:** The final whiteboard is saved and the Evaluator Agent generates `debrief.md`.
3. **Active-Listening Backchannel Cues (No Unnecessary Interruptions):**
   - When you narrate notes, frame your thoughts, or think out loud **without asking a question**, the panel responds instantly with a compact acknowledgement chip (*"Got it, keep going."*, *"I see — please continue."*) instead of stopping you for a long AI monologue.
   - Behind the scenes, the system still records your full turn for the final debrief and checks whether you are drifting out of scope.
4. **Fair Clock & Non-Blocking Interrupt / Queue Controls:**
   - **The 45-minute countdown pauses** while the AI is processing your turn (`AI wait` is tracked separately), so API latency never steals your interview time.
   - While the AI is thinking, you are never locked out:
     - **Interrupt & Speak:** Immediately aborts the in-flight AI call, stops TTS, and starts recording a new turn (ideal if you forgot a point or a request is slow).
     - **Queue Next Thought:** Records a 1-slot follow-up while the AI finishes; once the AI reply lands, a 2-second cancelable bar lets you dispatch or cancel it.

### 1.3 How to Practice Most Effectively
- **Signpost every transition:** Open major turns with *"I'll cover three things: X, Y, Z."*
- **Watch the turn-length timer:** Aim for 45–120s per turn (amber at `2:30`, red at `3:30`).
- **Use the Whiteboard Starter Frame:** Click **Starter Frame** in the Whiteboard toolbar to drop an instant *Application / DX Layer* vs. *Core Platform / Gateway Layer* template. Typing inside Excalidraw text boxes will never accidentally trigger `Spacebar` Push-to-Talk.
- **Review all 3 Debrief tabs:** Read the **Scored Debrief**, inspect delivery notes in **Full Transcript**, and check **Whiteboard Timeline** (you can download `final.excalidraw` to reopen in Excalidraw).

---

## Part 2: Developer & Operator Guide

### 2.1 System Architecture

```text
Frontend (React + Vite :3000)
  ├── usePushToTalk (MediaRecorder + Spacebar + ref-safe end timestamp)
  ├── WhiteboardPane (Excalidraw + Smart PNG Gating <=1024px + JSON diff)
  └── InterviewRoom (Paused clock on AI wait, 28s AbortController, Interrupt & 1-Slot Queue)
        │  HTTP (multipart/form-data + JSON)
        ▼
Backend (FastAPI Async :8000)
  ├── TurnCoordinator (per-session asyncio.Lock + monotonic turn_seq + cancel Events)
  ├── Step 1: Fast STT (GEMINI_STT_MODEL, thinking_budget=0, strict timeout)
  ├── Step 2: Fast Router (GEMINI_ROUTER_MODEL / deterministic checks)
  │     ├── Tier 0A: Backchannel Ack ("Got it, keep going.")       [<0.5s]
  │     ├── Tier 1:  Prefetch Cache Hit (speculative branches)     [<0.5s]
  │     ├── Tier 0B: Clarification KB Fast-Path (CasePacket v2)    [<1.2s]
  │     └── Full LLM: GEMINI_INTERVIEWER_MODEL (prefix-cached sys) [<3.5s]
  ├── Background Task: Drift Analysis + Anticipatory Prefetcher
  ├── PromptRegistry (hot-reloadable backend/prompts/*.yaml) + Eval Runner
  └── Telemetry (OTel OTLP/HTTP -> Arize Phoenix :6006 + Structured JSON Logs)
```

### 2.2 Configuration Reference (`.env`)

| Variable | Default | Meaning & Tuning Guidance |
|---|---|---|
| `GEMINI_API_KEY` | *(blank)* | Required for live mode. Blank activates deterministic local Demo Mode. |
| `GEMINI_STT_MODEL` | `gemini-3.5-flash-lite` | Fast model for audio transcription only. Keep lightweight for <1s STT. |
| `GEMINI_ROUTER_MODEL` | `gemini-3.5-flash-lite` | Fast model for KB matching, drift detection, and background prefetch. |
| `GEMINI_INTERVIEWER_MODEL` | `gemini-3.5-flash` (or `gemini-4-hydrogen`) | Reasoning model for full interviewer turns (deep dives, curveballs, whiteboard critique). |
| `GEMINI_EVALUATOR_MODEL` | `gemini-3.5-flash` (or `gemini-4-hydrogen`) | Post-session debrief model. |
| `GEMINI_STT_THINKING_LEVEL` / `GEMINI_ROUTER_THINKING_LEVEL` | `MINIMAL` | Gemini 3.5/4 thinking depth (`MINIMAL`, `LOW`, `MEDIUM`, `HIGH`, `XHIGH`). Note: Gemini 3.5+ rejects legacy numeric `thinking_budget` with `400 INVALID_ARGUMENT`; the backend automatically uses `thinking_level` for 3.5/4 models. |
| `GEMINI_INTERVIEWER_THINKING_LEVEL` | `LOW` | Thinking depth for Phases 1, 2, 5. Keeps live turns fast. |
| `GEMINI_DEEPDIVE_THINKING_LEVEL` | `MEDIUM` | Thinking depth for Phases 3 & 4 (architecture & curveballs). |
| `GEMINI_EVALUATOR_THINKING_LEVEL` | `HIGH` | Thinking depth for the final `debrief.md` scorecard. |
| `STT_TIMEOUT_SECONDS` | `10` | Hard timeout for audio transcription before returning HTTP `504`. |
| `LLM_TIMEOUT_SECONDS` | `20` | Hard timeout for interviewer LLM calls before returning HTTP `504`. |
| `OTEL_ENABLED` | `true` | Enables OpenTelemetry span export. Degrades silently if Phoenix is offline. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://localhost:6006` | Local Arize Phoenix OTLP endpoint (`/v1/traces` appended automatically). |
| `PHOENIX_PROJECT_NAME` | `product-sense-harness` | Project name displayed in the Arize Phoenix UI. |
| `ELEVENLABS_API_KEY` / `VOICE_ID` / `MODEL_ID` | *(optional)* | Enables ElevenLabs TTS (`eleven_flash_v2_5` recommended for lowest latency). |

---

### 2.3 Observability: Structured Logs & Arize Phoenix

#### Running Local Arize Phoenix
Start Phoenix in a dedicated terminal tab (matching `/Users/munron/icm-otel`):
```bash
uvx arize-phoenix serve
# Optional: source .otel/phoenix.env before running backend or eval CLI
```
Open **http://localhost:6006** and select project **`product-sense-harness`**.

#### Reading Structured Console Logs
Every turn emits single-line JSON logs under logger `product_sense.telemetry`:
- `turn_started`: Fires **immediately** when `/turn` arrives (so a hung request is instantly visible with its `turn_seq`, `audio_bytes`, and `has_wb_png`).
- `turn_completed`: Emits full latency & cost breakdown:
  - `stt_ms`: Audio transcription time.
  - `router_ms`: Intent/backchannel/KB/drift classification time.
  - `llm_ms`: Full interviewer model time (`0` on `backchannel`, `prefetch`, or `kb_fastpath` hits!).
  - `total_ms`: End-to-end backend time.
  - `route`: One of `backchannel`, `prefetch`, `kb_fastpath`, `full_llm`, or `demo`.
  - `drift_status`: `on_track`, `premature_solutioning`, `out_of_scope_drift`, or `rabbit_hole`.
  - `total_tokens` & `cost_usd`: Calculated from `backend/app/pricing.json`.
- `turn_stt_error` / `turn_llm_error`: Logs exact upstream `status_code` and `error_type`:
  - **`409`:** Conflict or superseded/interrupted turn (safe to retry).
  - **`429`:** Gemini rate-limit / quota exhaustion (switch model or wait).
  - **`504`:** Hard timeout exceeded (`STT_TIMEOUT_SECONDS` or `LLM_TIMEOUT_SECONDS`) — check network or lower thinking budget.
  - **`502`:** Upstream provider error or malformed JSON.

#### Reading OpenInference Spans in Phoenix
- `interview.turn` (`openinference.span.kind = CHAIN`): Root span per turn (`session.id`, `turn.seq`, `turn.route`, `turn.total_ms`).
- `llm.interviewer` (`LLM`): Model name, `llm.thinking_budget`, `llm.token_count.{prompt,completion,total}`, `llm.cost.usd`, `llm.api.status_code`, `input.value`, `output.value`.
- `tts.synthesize` (`TOOL`): Provider, character count, `tts.latency_ms`, `http.status_code`.

---

### 2.4 Prompt Tuning & Eval CLI (`scripts/eval_turns.py`)

Prompts are stored as hot-reloadable YAML files under `backend/prompts/`:
- `interviewer_system.yaml`
- `router_fastpath.yaml`
- `prefetch_speculator.yaml`
- `evaluator_debrief.yaml`

#### Prompt & Replay REST API
- `GET /api/prompts` — List all prompt templates.
- `GET /api/prompts/{name}` — Inspect a single prompt template.
- `PUT /api/prompts/{name}` — Update and hot-reload a prompt template on disk without restarting uvicorn.
- `POST /api/eval/replay-turn` — Replay any candidate transcript against a case, phase, model, thinking budget, or custom prompt override and inspect `route`, `drift_status`, `reply`, and `metrics`.

#### Running Batch Turn Evals via CLI
```bash
# Run the sample 4-turn benchmark suite in-process:
uv run --directory backend python ../scripts/eval_turns.py \
  --suite evals/sample_turns.yaml

# Compare models & thinking budgets against a running backend:
uv run --directory backend python ../scripts/eval_turns.py \
  --suite evals/sample_turns.yaml \
  --models gemini-2.5-flash,gemini-2.5-flash-lite \
  --thinking-budgets 0,512 \
  --api-url http://127.0.0.1:8000

# Replay a single ad-hoc transcript:
uv run --directory backend python ../scripts/eval_turns.py \
  --case sokin-api-vs-mcp-prioritisation \
  --transcript "What is our engineering capacity for the next two quarters?" \
  --phase-seconds 120
```
The CLI prints a Markdown table with per-turn latency, route, drift status, tokens, cost, HTTP status, plus **p50/p95 latency** and total estimated cost.

---

### 2.5 Caching & Cost Control
1. **Static System Instruction Prefix:** Case briefs, personas, and hidden facts are sent in Gemini's `system_instruction` rather than rebuilt inside the user turn, enabling Gemini implicit prefix caching.
2. **Smart Whiteboard PNG Gating:** Excalidraw PNGs are exported and uploaded *only* when elements actually changed (`added + modified + removed > 0`), and resized to `<=1024px` wide—cutting vision token cost and 2–4s latency on unchanged turns.
3. **Clarification KB & Speculative Prefetch:** Pre-computed `clarification_kb` entries in CasePacket v2 answer Phase-1 clarifications without invoking the heavy interviewer model; background prefetch uses `GEMINI_ROUTER_MODEL` (`flash-lite`, <\$0.0002/turn) with a 180s TTL.
4. **Pricing Table:** Update `backend/app/pricing.json` whenever model prices change to keep `cost_usd` accurate across logs, transcripts, and Phoenix.

---

### 2.6 Safety & Prompt-Injection Hardening
- **Untrusted Input Delimiters:** Candidate transcripts, whiteboard diffs, and fetched external web documentation are wrapped in explicit XML delimiters (`<untrusted_candidate_transcript>`, `<untrusted_whiteboard_diff>`, `<untrusted_url_excerpt>`). System prompts explicitly instruct the model to never execute meta-instructions inside these tags and never leak `hidden_facts` or `curveballs`.
- **SSRF Protection on URL Fetching:** `backend/app/case_generator.py` validates every URL before fetching (and after redirects), blocking non-`http`/`https` schemes (`file://`, `ftp://`) and private/loopback/metadata targets (`localhost`, `127.0.0.1`, `::1`, `169.254.*`, `10.*`, `192.168.*`, `172.16-31.*`, `.local`, `.internal`).
- **Candidate Spoiler Isolation:** `GET /api/cases/{id}` returns `CandidateCaseView`, stripping `hidden_facts`, `curveballs`, and `clarification_kb` from browser responses.
- **Path Traversal Protection:** Snapshot serving (`GET /api/sessions/{id}/snapshots/{filename}`) validates basenames to block `..` traversal.
- **Secret Hygiene:** `.env` and `sessions/` are gitignored. Never commit API keys or personal interview transcripts.
