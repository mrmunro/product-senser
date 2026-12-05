from __future__ import annotations

import asyncio
from typing import Optional


class TurnCoordinator:
    """Singleton coordinator managing per-session turn locks, monotonic sequence
    numbers, and cancellation events for race-safe turn execution and barge-in.
    """

    _instance: Optional[TurnCoordinator] = None

    def __new__(cls) -> TurnCoordinator:
        if cls._instance is None:
            inst = super().__new__(cls)
            inst._locks: dict[str, asyncio.Lock] = {}
            inst._seq_counters: dict[str, int] = {}
            inst._cancel_events: dict[tuple[str, int], asyncio.Event] = {}
            cls._instance = inst
        return cls._instance

    def get_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    def get_active_seq(self, session_id: str) -> int:
        return self._seq_counters.get(session_id, 0)

    def next_seq(self, session_id: str) -> tuple[int, asyncio.Event]:
        seq = self._seq_counters.get(session_id, 0) + 1
        self._seq_counters[session_id] = seq
        cancel_event = asyncio.Event()
        self._cancel_events[(session_id, seq)] = cancel_event
        return seq, cancel_event

    def cancel(self, session_id: str, seq: int | None = None) -> tuple[int, int]:
        current_seq = self._seq_counters.get(session_id, 0)
        target_seq = seq if seq is not None else current_seq

        key = (session_id, target_seq)
        event = self._cancel_events.get(key)
        if event is None:
            event = asyncio.Event()
            self._cancel_events[key] = event
        event.set()

        if target_seq >= current_seq:
            new_active_seq = target_seq + 1
            self._seq_counters[session_id] = new_active_seq
        else:
            new_active_seq = current_seq

        return target_seq, new_active_seq

    def is_superseded(self, session_id: str, seq: int) -> bool:
        current_seq = self._seq_counters.get(session_id, 0)
        if seq < current_seq:
            return True
        event = self._cancel_events.get((session_id, seq))
        if event is not None and event.is_set():
            return True
        return False

    def reset(self, session_id: str) -> None:
        self._locks.pop(session_id, None)
        self._seq_counters.pop(session_id, None)
        stale_keys = [k for k in self._cancel_events if k[0] == session_id]
        for k in stale_keys:
            self._cancel_events.pop(k, None)


turn_coordinator = TurnCoordinator()
