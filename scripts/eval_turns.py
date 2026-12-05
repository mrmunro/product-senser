#!/usr/bin/env python3
"""Batch & single-turn Eval CLI client for the Product Sense Interview Harness.

Examples:
  backend/.venv/bin/python scripts/eval_turns.py --suite evals/sample_turns.yaml
  backend/.venv/bin/python scripts/eval_turns.py --suite evals/sample_turns.yaml --models gemini-2.5-flash-lite,gemini-2.5-flash --thinking-budgets 0,512
  backend/.venv/bin/python scripts/eval_turns.py --case sokin-api-vs-mcp-prioritisation --transcript "What is our engineering capacity?" --phase-seconds 180
  backend/.venv/bin/python scripts/eval_turns.py --suite evals/sample_turns.yaml --api-url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import asyncio
import math
import sys
from pathlib import Path
from typing import Any, Optional

import httpx
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = PROJECT_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import settings  # noqa: E402
from app.eval_runner import replay_turn  # noqa: E402
from app.models import EvalReplayRequest, EvalReplayResponse  # noqa: E402
from app.storage import Storage  # noqa: E402


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return ordered[idx]


def _load_suite(suite_path: Path) -> list[dict[str, Any]]:
    raw = yaml.safe_load(suite_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("turns"), list):
        return raw["turns"]
    if isinstance(raw, list):
        return raw
    raise ValueError(f"Invalid eval suite format in {suite_path}")


async def _run_single(
    req: EvalReplayRequest,
    storage: Storage,
    api_url: Optional[str],
) -> EvalReplayResponse:
    if api_url:
        endpoint = api_url.rstrip("/") + "/api/eval/replay-turn"
        async with httpx.AsyncClient(timeout=settings.llm_timeout_seconds + 10.0) as client:
            resp = await client.post(endpoint, json=req.model_dump())
            resp.raise_for_status()
            return EvalReplayResponse.model_validate(resp.json())
    return await replay_turn(req, storage)


async def _run_batch(args: argparse.Namespace) -> int:
    storage = Storage()

    prompt_override: Optional[str] = None
    if args.prompt_file:
        prompt_path = Path(args.prompt_file)
        if not prompt_path.exists():
            print(f"Error: prompt file not found: {prompt_path}", file=sys.stderr)
            return 1
        prompt_override = prompt_path.read_text(encoding="utf-8")

    turns: list[dict[str, Any]]
    if args.suite:
        suite_path = Path(args.suite)
        if not suite_path.exists():
            print(f"Error: suite file not found: {suite_path}", file=sys.stderr)
            return 1
        turns = _load_suite(suite_path)
    else:
        if not args.case or not args.transcript:
            print("Error: provide either --suite <yaml> or both --case <id> and --transcript <text>.", file=sys.stderr)
            return 1
        turns = [
            {
                "name": "single_turn",
                "case_id": args.case,
                "candidate_transcript": args.transcript,
                "elapsed_seconds": args.phase_seconds,
                "speaking_duration_seconds": 20.0,
            }
        ]

    models = (
        [m.strip() for m in args.models.split(",") if m.strip()]
        if args.models
        else [settings.gemini_interviewer_model]
    )
    budgets: list[Optional[int]] = (
        [int(b.strip()) for b in args.thinking_budgets.split(",") if b.strip()]
        if args.thinking_budgets
        else [None]
    )

    rows: list[dict[str, Any]] = []
    latencies: list[float] = []
    total_cost = 0.0

    for turn in turns:
        for model_name in models:
            for budget in budgets:
                req = EvalReplayRequest(
                    case_id=str(turn["case_id"]),
                    candidate_transcript=str(turn["candidate_transcript"]),
                    elapsed_seconds=int(turn.get("elapsed_seconds", args.phase_seconds)),
                    speaking_duration_seconds=float(turn.get("speaking_duration_seconds", 20.0)),
                    history=list(turn.get("history", [])),
                    whiteboard_diff=turn.get("whiteboard_diff"),
                    model_override=model_name,
                    thinking_budget_override=budget,
                    prompt_override=prompt_override,
                    force_full_llm=bool(turn.get("force_full_llm", False)),
                )
                resp = await _run_single(req, storage, args.api_url)
                m = resp.metrics
                latency = m.llm_ms if m.llm_ms > 0 else m.total_ms
                latencies.append(latency)
                total_cost += m.cost_usd
                case_label = turn.get("name") or resp.case_id
                rows.append(
                    {
                        "case": case_label,
                        "model": m.model or model_name,
                        "thinking_budget": "-" if budget is None else str(budget),
                        "route": resp.route,
                        "drift_status": resp.drift_status,
                        "latency_ms": f"{latency:.2f}",
                        "tokens": str(m.total_tokens),
                        "cost_usd": f"${m.cost_usd:.6f}",
                        "status_code": str(m.api_status_code),
                    }
                )

    print("| case | model | thinking_budget | route | drift_status | latency_ms | tokens | cost_usd | status_code |")
    print("| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: |")
    for r in rows:
        print(
            f"| {r['case']} | {r['model']} | {r['thinking_budget']} | {r['route']} | "
            f"{r['drift_status']} | {r['latency_ms']} | {r['tokens']} | {r['cost_usd']} | {r['status_code']} |"
        )

    p50 = _percentile(latencies, 50)
    p95 = _percentile(latencies, 95)
    print(f"\nSummary: runs={len(rows)} | p50={p50:.2f}ms | p95={p95:.2f}ms | total_cost=${total_cost:.6f}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Batch & single-turn Eval Replay CLI")
    parser.add_argument("--suite", type=str, help="Path to YAML eval suite (e.g. evals/sample_turns.yaml)")
    parser.add_argument("--case", type=str, help="Case ID for single-turn replay")
    parser.add_argument("--transcript", type=str, help="Candidate transcript for single-turn replay")
    parser.add_argument("--phase-seconds", type=int, default=180, help="Elapsed seconds into the interview (default: 180)")
    parser.add_argument("--models", type=str, help="Comma-separated model overrides (e.g. gemini-2.5-flash-lite,gemini-2.5-flash)")
    parser.add_argument("--thinking-budgets", type=str, help="Comma-separated thinking budgets (e.g. 0,512)")
    parser.add_argument("--api-url", type=str, help="Optional live backend URL (e.g. http://127.0.0.1:8000)")
    parser.add_argument("--prompt-file", type=str, help="Optional YAML prompt override file")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return asyncio.run(_run_batch(args))


if __name__ == "__main__":
    raise SystemExit(main())
