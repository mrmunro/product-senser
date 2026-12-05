from __future__ import annotations

import asyncio

import pytest

from app.turn_coordinator import TurnCoordinator, turn_coordinator


@pytest.fixture(autouse=True)
def clean_sessions():
    yield
    for sid in ("s1", "s2", "s-race", "s-lock", "s-reset"):
        turn_coordinator.reset(sid)


def test_singleton_identity():
    c1 = TurnCoordinator()
    c2 = TurnCoordinator()
    assert c1 is c2
    assert c1 is turn_coordinator


def test_monotonic_seq_and_session_isolation():
    async def scenario():
        seq1, ev1 = turn_coordinator.next_seq("s1")
        seq2, ev2 = turn_coordinator.next_seq("s1")
        other_seq, other_ev = turn_coordinator.next_seq("s2")

        assert seq1 == 1
        assert seq2 == 2
        assert other_seq == 1
        assert not ev1.is_set()
        assert not ev2.is_set()
        assert not other_ev.is_set()
        assert turn_coordinator.is_superseded("s1", seq1) is True
        assert turn_coordinator.is_superseded("s1", seq2) is False
        assert turn_coordinator.is_superseded("s2", other_seq) is False

    asyncio.run(scenario())


def test_cancel_signals_event_and_bumps_active_seq():
    async def scenario():
        seq, cancel_event = turn_coordinator.next_seq("s1")
        assert seq == 1
        assert not cancel_event.is_set()
        assert turn_coordinator.is_superseded("s1", seq) is False

        cancelled_seq, active_seq = turn_coordinator.cancel("s1")
        assert cancelled_seq == 1
        assert active_seq == 2
        assert cancel_event.is_set()
        assert turn_coordinator.is_superseded("s1", 1) is True

        # Next turn after cancel gets seq 3
        next_seq, next_ev = turn_coordinator.next_seq("s1")
        assert next_seq == 3
        assert not next_ev.is_set()
        assert turn_coordinator.is_superseded("s1", 3) is False

    asyncio.run(scenario())


def test_is_superseded_race_safety_late_cancel_on_old_seq():
    async def scenario():
        seq1, ev1 = turn_coordinator.next_seq("s-race")
        seq2, ev2 = turn_coordinator.next_seq("s-race")
        assert seq1 == 1
        assert seq2 == 2

        # Late cancel arrives specifically for seq=1 while seq=2 is active
        cancelled_seq, active_seq = turn_coordinator.cancel("s-race", seq=1)
        assert cancelled_seq == 1
        assert active_seq == 2
        assert ev1.is_set()
        assert not ev2.is_set()
        assert turn_coordinator.is_superseded("s-race", 1) is True
        assert turn_coordinator.is_superseded("s-race", 2) is False

    asyncio.run(scenario())


def test_concurrent_lock_serialization():
    async def scenario():
        lock = turn_coordinator.get_lock("s-lock")
        assert lock is turn_coordinator.get_lock("s-lock")

        events: list[str] = []

        async def worker(name: str, delay: float) -> None:
            async with turn_coordinator.get_lock("s-lock"):
                events.append(f"{name}:enter")
                await asyncio.sleep(delay)
                events.append(f"{name}:exit")

        await asyncio.gather(worker("a", 0.03), worker("b", 0.01))

        # Must not interleave enter/exit
        assert events in (
            ["a:enter", "a:exit", "b:enter", "b:exit"],
            ["b:enter", "b:exit", "a:enter", "a:exit"],
        )

    asyncio.run(scenario())


def test_reset_clears_session_state():
    async def scenario():
        old_lock = turn_coordinator.get_lock("s-reset")
        seq1, ev1 = turn_coordinator.next_seq("s-reset")
        assert seq1 == 1

        turn_coordinator.reset("s-reset")

        new_lock = turn_coordinator.get_lock("s-reset")
        assert new_lock is not old_lock
        seq_after, ev_after = turn_coordinator.next_seq("s-reset")
        assert seq_after == 1
        assert ev_after is not ev1

    asyncio.run(scenario())
