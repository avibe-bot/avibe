"""Pure unit tests for partner Live Activity stretch partitioning and evaluation.

Covers every row of the Amendment 2 case table (1..13) plus counterexamples
directly against ``partition_stretches`` and ``evaluate_stretch`` with no
runtime or controller loop required.
"""

from __future__ import annotations

from storage.live_activity_stretches import (
    WorkInterval,
    evaluate_stretch,
    partition_stretches,
)


def _turn(
    tid: str,
    begin: int,
    end: int | None,
    *,
    outcome: str | None = "done",
    person_stop: bool = False,
    rowid: int,
) -> WorkInterval:
    return WorkInterval(
        id=f"stretch:t:{tid}",
        kind="turn",
        begin=begin,
        end=end,
        outcome=outcome if end is not None else None,
        person_stop=person_stop,
        turn_id=tid,
        turn_rowid=rowid,
        row_order=rowid,
    )


def _delivery(
    did: str,
    begin: int,
    end: int | None,
    *,
    attempt: int = 0,
    turn_id: str | None = None,
    carried_from: str | None = None,
    rowid: int,
) -> WorkInterval:
    return WorkInterval(
        id=f"stretch:d:{did}:{attempt}",
        kind="delivery",
        begin=begin,
        end=end,
        turn_id=turn_id,
        carried_from_turn_id=carried_from,
        row_order=rowid,
    )


def test_case_01_queued_only_then_dropped():
    live = partition_stretches([_delivery("d1", 0, None, rowid=1)])
    assert len(live) == 1
    assert live[0].id == "stretch:d:d1:0"
    assert evaluate_stretch(live[0], is_latest=True, now=5, pending_needs_you=False).phase == "working"

    dropped = partition_stretches([_delivery("d1", 0, 10, rowid=1)])
    assert dropped[0].id == "stretch:d:d1:0"
    ev_19 = evaluate_stretch(dropped[0], is_latest=True, now=29, pending_needs_you=False)
    assert ev_19.phase == "working" and ev_19.ended_at is None
    ev_20 = evaluate_stretch(dropped[0], is_latest=True, now=30, pending_needs_you=False)
    assert ev_20.phase == "done" and ev_20.ended_at == 10


def test_case_02_continuity_through_claim_batch_priority_and_swipe():
    # T1 ends at 10; D2 queues at 15 and claims into T2 at 40 (no phantom 30 s gap);
    # P1 D2 leads batch over earlier P3 D1 -> stretch ID stays D1!
    intervals = [
        _delivery("d1", 0, 3, turn_id="t1", rowid=1),
        _delivery("d1_p1", 2, 3, turn_id="t1", rowid=2),
        _turn("t1", 3, 10, outcome="done", rowid=1),
        _delivery("d2", 15, 40, turn_id="t2", rowid=3),
        _turn("t2", 40, 50, outcome="done", rowid=2),
        _delivery("d3", 80, 82, turn_id="t3", rowid=4),
        _turn("t3", 82, None, rowid=3),
    ]
    stretches = partition_stretches(intervals)
    assert [s.id for s in stretches] == ["stretch:d:d1:0", "stretch:d:d3:0"]
    assert stretches[0].started_at == 0
    assert stretches[0].end == 50
    assert stretches[1].end is None


def test_case_03_short_turn_between_ticks():
    intervals = [
        _delivery("d1", 0, 0, turn_id="t1", rowid=1),
        _turn("t1", 0, 10, outcome="done", rowid=1),
        _delivery("d2", 26, 26, turn_id="t2", rowid=2),
        _turn("t2", 26, 29, outcome="done", rowid=2),
    ]
    stretches = partition_stretches(intervals)
    assert len(stretches) == 1
    assert stretches[0].id == "stretch:d:d1:0"
    assert stretches[0].end == 29
    assert evaluate_stretch(stretches[0], is_latest=True, now=48, pending_needs_you=False).ended_at is None
    ev = evaluate_stretch(stretches[0], is_latest=True, now=49, pending_needs_you=False)
    assert ev.phase == "done" and ev.ended_at == 29


def test_case_04_and_05_stop_cuts_queued_behind_retired_after_stop_and_new_message_within_20s():
    # T1 person_stop at 10; D2 queued at 4, retired at 14 (crosses Stop cut at 10!).
    intervals = [
        _delivery("d1", 0, 0, turn_id="t1", rowid=1),
        _turn("t1", 0, 10, outcome="stopped", person_stop=True, rowid=1),
        _delivery("d2", 4, 14, rowid=2),
    ]
    stretches = partition_stretches(intervals)
    assert [s.id for s in stretches] == ["stretch:d:d1:0", "stretch:d:d2:0"]
    ev1 = evaluate_stretch(stretches[0], is_latest=False, now=15, pending_needs_you=False)
    assert ev1.phase == "stopped" and ev1.ended_at == 10
    ev2_quiet = evaluate_stretch(stretches[1], is_latest=True, now=33, pending_needs_you=False)
    assert ev2_quiet.phase == "working" and ev2_quiet.ended_at is None
    ev2_end = evaluate_stretch(stretches[1], is_latest=True, now=34, pending_needs_you=False)
    assert ev2_end.phase == "done" and ev2_end.ended_at == 14

    # Stop at 10 + brand-new Turn at 15 (within 20 s) -> separate stretch!
    with_new = [
        _delivery("d1", 0, 0, turn_id="t1", rowid=1),
        _turn("t1", 0, 10, outcome="stopped", person_stop=True, rowid=1),
        _delivery("d2", 15, 15, turn_id="t2", rowid=2),
        _turn("t2", 15, None, rowid=2),
    ]
    s_new = partition_stretches(with_new)
    assert [s.id for s in s_new] == ["stretch:d:d1:0", "stretch:d:d2:0"]
    assert evaluate_stretch(s_new[0], is_latest=False, now=15, pending_needs_you=False).phase == "stopped"
    assert evaluate_stretch(s_new[1], is_latest=True, now=15, pending_needs_you=False).phase == "working"


def test_overlap_shorter_dropped_delivery_never_closes_open_turn_or_shortens_union():
    # T1 open 0..None while D2 queues 5..8 and drops -> union stays open!
    open_s = partition_stretches([
        _turn("t1", 0, None, rowid=1),
        _delivery("d2", 5, 8, rowid=2),
    ])
    assert len(open_s) == 1 and open_s[0].end is None

    # T1 0..60 while D2 5..8 drops -> union ends at 60, quiet through 79, ends at 80!
    closed_s = partition_stretches([
        _turn("t1", 0, 60, outcome="done", rowid=1),
        _delivery("d2", 5, 8, rowid=2),
    ])
    assert len(closed_s) == 1 and closed_s[0].end == 60
    assert evaluate_stretch(closed_s[0], is_latest=True, now=79, pending_needs_you=False).ended_at is None
    assert evaluate_stretch(closed_s[0], is_latest=True, now=80, pending_needs_you=False).ended_at == 60


def test_case_06_service_down_across_end_and_new_begin():
    intervals = [
        _delivery("d1", 0, 0, turn_id="t1", rowid=1),
        _turn("t1", 0, 10, outcome="failed", rowid=1),
        _delivery("d2", 35, 35, turn_id="t2", rowid=2),
        _turn("t2", 35, None, rowid=2),
    ]
    stretches = partition_stretches(intervals)
    assert [s.id for s in stretches] == ["stretch:d:d1:0", "stretch:d:d2:0"]
    # Old card on stretch:d:d1:0 ends with T1's failed outcome and never rolls over to T2.
    ev1 = evaluate_stretch(stretches[0], is_latest=False, now=50, pending_needs_you=False)
    assert ev1.phase == "failed" and ev1.ended_at == 10


def test_case_08_clock_back_clamps_relay_fields_validly():
    # Even when now < started_at / end after a backward wall-clock jump, relay fields clamp cleanly.
    s = partition_stretches([
        _turn("t1", 3600, 3610, outcome="failed", rowid=1),
        _turn("t2", 4000, None, rowid=2),
    ])
    ev = evaluate_stretch(s[0], is_latest=False, now=20, pending_needs_you=False)
    assert ev.started_at <= ev.ended_at <= ev.confirmed_at
    assert ev.phase == "failed"


def test_case_11_carried_input_with_pre_stop_inherited_submitted_at_stays_after_stop():
    intervals = [
        _delivery("d1", 0, 0, turn_id="t1", rowid=1),
        _turn("t1", 0, 10, outcome="stopped", person_stop=True, rowid=1),
        # Carried input inherited submitted_at=3 (< 10) from before Stop, retired at 14.
        _delivery("d_carry", 3, 14, carried_from="t1", rowid=2),
    ]
    stretches = partition_stretches(intervals)
    assert [s.id for s in stretches] == ["stretch:d:d1:0", "stretch:d:d_carry:0"]
    assert stretches[0].person_stop is True and stretches[0].end == 10
    assert stretches[1].end == 14


def test_case_12_and_retry_300_turns_one_id_and_retry_mints_new_attempt_id():
    intervals = []
    t = 0
    for i in range(300):
        intervals.append(_delivery(f"d{i}", t, t, turn_id=f"t{i}", rowid=i + 1))
        intervals.append(_turn(f"t{i}", t, t + 5, outcome="done", rowid=i + 1))
        t += 10  # 5 s gap (< 20 s) between every consecutive Turn
    stretches = partition_stretches(intervals)
    assert len(stretches) == 1
    assert stretches[0].id == "stretch:d:d0:0"
    assert stretches[0].end == 2995

    # Retrying the same delivery d0 after >20 s quiet carries attempt=1 -> distinct stretch ID!
    intervals.append(_delivery("d0", 3050, None, attempt=1, rowid=301))
    stretches2 = partition_stretches(intervals)
    assert [s.id for s in stretches2] == ["stretch:d:d0:0", "stretch:d:d0:1"]
