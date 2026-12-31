"""Pure partner Live Activity stretch evaluator and bounded SQLite readers.

A partner stretch is a pure function of what is already durably written in
``session_turns`` and ``message_deliveries`` — no mutable stretch table and no
writes on the message/Turn path.

Rules (docs/plans/2026-11-20-ios-live-activity-contract.md, Amendment 2):
- Busy is the union of all eligible Turn and Delivery intervals (including the
  queued wait of a delivery before it was claimed, for every batch member).
- An open interval (``end is None``) keeps the union open regardless of shorter
  intervals that end inside it.
- A user-pressed Stop (``person_stop``) cuts the timeline at its moment:
  anything that crosses it or was carried over it belongs strictly after the cut.
- Outcome is the newest Turn's outcome in the stretch, kept separate from the
  union end time.
- A Retry of the same delivery after 20 s produces a distinct stretch ID via
  the delivery's retry attempt counter.
- Standing cards look up their anchor ID directly and walk FORWARD; new offers
  walk BACKWARD in pages up to 2,000 eligible rows (excluding non-runnable rows)
  and offer nothing if no gap or Stop is found within that bound.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
from typing import Any, Literal

from sqlalchemy import literal_column, select, text

from storage import message_deliveries
from storage.models import (
    DELIVERY_SESSION_ORDER_PREDICATE,
    message_deliveries as deliveries_table,
    session_turns,
)

PHASE_MAP = {"completed": "done", "failed": "failed", "not_written": "failed", "canceled": "stopped"}
PARTNER_QUIET_SECONDS = 20
MAX_WALK_ELIGIBLE_ROWS = 2000
WALK_PAGE_SIZE = 200
STRETCH_DELIVERY_PREFIX = "stretch:d:"
STRETCH_TURN_PREFIX = "stretch:t:"

_RETRY_EVENT_KINDS = frozenset({message_deliveries.FAILURE_RETRY_HISTORY_KIND, "retry_dispatch"})
_PREQUEUE_REFUSAL_REASONS = frozenset({
    "empty_or_invalid_reserved_submission",
    "invalid_input_before_fifo_claim",
    "invalid_input",
    "remote_chat_access_forbidden",
    "remote_project_access_forbidden",
    "remote_session_or_agent_not_found",
    "remote_agent_access_forbidden",
})


def unix(value: str) -> int:
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def _iso_from_unix(ts: int) -> str:
    return datetime.fromtimestamp(max(0, ts), tz=datetime.now().astimezone().tzinfo).astimezone(
        datetime.fromisoformat("1970-01-01T00:00:00+00:00").tzinfo
    ).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class WorkInterval:
    """One durable Turn or Delivery work interval fed into the pure evaluator."""

    id: str
    kind: Literal["delivery", "turn"]
    begin: int
    end: int | None
    outcome: str | None = None
    person_stop: bool = False
    turn_id: str | None = None
    turn_rowid: int | None = None
    carried_from_turn_id: str | None = None
    row_order: int = 0


@dataclass(frozen=True)
class PartnerStretch:
    """One maximal continuous stretch of partner work."""

    id: str
    started_at: int
    end: int | None
    outcome: str | None
    person_stop: bool
    newest_turn_rowid: int | None = None


@dataclass(frozen=True)
class StretchEvaluation:
    """Point-in-time evaluation of a single ``PartnerStretch`` at ``now``."""

    stretch_id: str
    phase: str
    started_at: int
    ended_at: int | None
    confirmed_at: int
    live_now: bool


def is_person_stop_turn(turn: dict[str, Any]) -> bool:
    """Whether ``turn`` ended because the user explicitly pressed Stop."""
    if turn.get("terminal_outcome") != "canceled":
        return False
    try:
        evidence = json.loads(turn.get("terminal_evidence_json") or "{}")
    except (TypeError, ValueError):
        evidence = {}
    if isinstance(evidence, dict):
        ending = evidence.get("ending")
        if isinstance(ending, dict) and ending.get("cause") == "person_stop":
            return True
    return bool(message_deliveries.person_stop_origin(turn))


def _delivery_history_events(row: dict[str, Any]) -> list[dict[str, Any]]:
    raw = row.get("delivery_history_json")
    if not raw:
        return []
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    events = parsed.get("events") if isinstance(parsed, dict) else None
    return [e for e in events if isinstance(e, dict)] if isinstance(events, list) else []


def delivery_attempt_info(row: dict[str, Any]) -> tuple[int, int]:
    """Return ``(attempt_number, attempt_begin_unix)`` for a delivery row.

    Retry events (``backend_failure_retry`` / ``retry_dispatch``) bump the attempt
    counter and advance the interval's begin time so a Retry after 20 s forms a
    distinct stretch with a distinct ID.
    """
    submitted = unix(row["submitted_at"])
    attempt = 0
    begin = submitted
    for event in _delivery_history_events(row):
        if event.get("kind") in _RETRY_EVENT_KINDS:
            attempt += 1
            at = event.get("at")
            if isinstance(at, str) and at:
                try:
                    begin = max(begin, unix(at))
                except ValueError:
                    pass
    if attempt > 0 and begin == submitted and row.get("updated_at"):
        try:
            begin = max(begin, unix(row["updated_at"]))
        except ValueError:
            pass
    return attempt, begin


def delivery_carried_from_turn_id(row: dict[str, Any]) -> str | None:
    """Source Turn ID if this delivery was created as a Turn carry."""
    for event in _delivery_history_events(row):
        if event.get("kind") == message_deliveries.TURN_CARRY_HISTORY_KIND:
            src = event.get("source_turn_id")
            if isinstance(src, str) and src:
                return src
    return None


def _is_prequeue_rejected_retired(row: dict[str, Any]) -> bool:
    """Exclude retired rows that were rejected before ever entering partner work."""
    for event in reversed(_delivery_history_events(row)):
        if event.get("web_unsent") is True:
            return True
        if event.get("reason") in _PREQUEUE_REFUSAL_REASONS:
            return True
        if event.get("outcome") in ("invalid_input", "refused"):
            return True
        if event.get("kind") in ("retire", "start", "steer"):
            return False
    return False


def is_runnable_live_delivery(conn, row: dict[str, Any]) -> bool:
    """Whether a live/queued delivery represents active or runnable partner work."""
    state = row["state"]
    if state in ("reserved", "pending_steer", "steering", "reconciling_steer"):
        return True
    if state == "claimed":
        return True
    if state == "queued":
        if message_deliveries.requires_explicit_start_retry(row):
            return False
        if message_deliveries.waiting_for_external_input(row):
            return message_deliveries.outage_route(conn, row) is not None
        return True
    return False


def partition_stretches(
    intervals: list[WorkInterval],
    *,
    quiet_seconds: int = PARTNER_QUIET_SECONDS,
) -> list[PartnerStretch]:
    """Pure function partitioning work intervals into maximal continuous stretches.

    - Cuts strictly at every ``person_stop`` Turn: any later Turn, any delivery
      carried from that Stop Turn, and any unowned delivery crossing that Stop
      cut belongs strictly to the post-Stop segment.
    - Within each Stop-separated segment, takes the interval union: an open
      interval keeps the union open; adjacent intervals merge iff
      ``next.begin - current_end < quiet_seconds``.
    - Outcome tracks the newest Turn (by ``turn_rowid``) independently of end.
    """
    if not intervals:
        return []

    stop_turns = sorted(
        (item for item in intervals if item.kind == "turn" and item.person_stop and item.end is not None),
        key=lambda t: (t.turn_rowid if t.turn_rowid is not None else t.row_order, t.begin, t.id),
    )
    turn_by_id = {
        item.turn_id or item.id: item
        for item in intervals
        if item.kind == "turn"
    }

    # Assign each interval to its Stop-separated segment (0 .. len(stop_turns)).
    # Segment k holds items at/before stop_turns[k] (for k < len(stop_turns)),
    # and after stop_turns[k - 1] (for k > 0).
    segments: list[list[tuple[int, WorkInterval]]] = [[] for _ in range(len(stop_turns) + 1)]
    for item in intervals:
        seg = 0
        eff_begin = item.begin
        if item.kind == "turn":
            t_ord = item.turn_rowid if item.turn_rowid is not None else item.row_order
            for idx, st in enumerate(stop_turns):
                st_ord = st.turn_rowid if st.turn_rowid is not None else st.row_order
                if t_ord > st_ord:
                    seg = idx + 1
                    eff_begin = max(eff_begin, st.end or eff_begin)
        else:
            owner_turn = turn_by_id.get(item.turn_id) if item.turn_id else None
            if owner_turn is not None:
                o_ord = owner_turn.turn_rowid if owner_turn.turn_rowid is not None else owner_turn.row_order
                for idx, st in enumerate(stop_turns):
                    st_ord = st.turn_rowid if st.turn_rowid is not None else st.row_order
                    if o_ord > st_ord:
                        seg = idx + 1
                        eff_begin = max(eff_begin, st.end or eff_begin)
            else:
                for idx, st in enumerate(stop_turns):
                    cut_t = st.end
                    assert cut_t is not None
                    st_tid = st.turn_id or st.id
                    carried_over = item.carried_from_turn_id == st_tid
                    crosses_or_after = (item.end is None) or (item.end > cut_t) or (item.begin > cut_t)
                    if carried_over or crosses_or_after:
                        seg = idx + 1
                        eff_begin = max(eff_begin, cut_t)
        segments[seg].append((eff_begin, item))

    stretches: list[PartnerStretch] = []
    for seg_idx, entries in enumerate(segments):
        if not entries:
            continue
        # Order within a segment: effective begin ascending; deliveries before turns at
        # equal timestamp so the originating delivery leads; row_order tie-breaker.
        entries.sort(
            key=lambda pair: (
                pair[0],
                0 if pair[1].kind == "delivery" else 1,
                pair[1].turn_rowid if pair[1].turn_rowid is not None else pair[1].row_order,
                pair[1].id,
            )
        )
        cur_id: str | None = None
        cur_started = 0
        cur_end: int | None = None
        cur_outcome: str | None = None
        cur_newest_turn_rowid: int | None = None
        cur_person_stop = False

        for eff_begin, item in entries:
            if cur_id is None:
                cur_id = item.id
                cur_started = eff_begin
                cur_end = item.end
                if item.kind == "turn":
                    cur_outcome = item.outcome
                    cur_newest_turn_rowid = item.turn_rowid if item.turn_rowid is not None else item.row_order
                    cur_person_stop = item.person_stop
                else:
                    cur_outcome = None
                    cur_newest_turn_rowid = None
                    cur_person_stop = False
                continue

            if cur_end is not None and (eff_begin - cur_end) >= quiet_seconds:
                stretches.append(
                    PartnerStretch(
                        id=cur_id,
                        started_at=cur_started,
                        end=cur_end,
                        outcome=cur_outcome,
                        person_stop=cur_person_stop,
                        newest_turn_rowid=cur_newest_turn_rowid,
                    )
                )
                cur_id = item.id
                cur_started = eff_begin
                cur_end = item.end
                if item.kind == "turn":
                    cur_outcome = item.outcome
                    cur_newest_turn_rowid = item.turn_rowid if item.turn_rowid is not None else item.row_order
                    cur_person_stop = item.person_stop
                else:
                    cur_outcome = None
                    cur_newest_turn_rowid = None
                    cur_person_stop = False
                continue

            # Merge into current stretch (interval union).
            if cur_end is None or item.end is None:
                cur_end = None
            else:
                cur_end = max(cur_end, item.end)
            if item.kind == "turn":
                t_ord = item.turn_rowid if item.turn_rowid is not None else item.row_order
                if cur_newest_turn_rowid is None or t_ord >= cur_newest_turn_rowid:
                    cur_newest_turn_rowid = t_ord
                    cur_outcome = item.outcome
                    cur_person_stop = item.person_stop

        if cur_id is not None:
            # Segment closed by stop_turns[seg_idx] marks its final stretch person_stop.
            if seg_idx < len(stop_turns):
                cur_person_stop = True
                cur_outcome = "stopped"
            stretches.append(
                PartnerStretch(
                    id=cur_id,
                    started_at=cur_started,
                    end=cur_end,
                    outcome=cur_outcome,
                    person_stop=cur_person_stop,
                    newest_turn_rowid=cur_newest_turn_rowid,
                )
            )

    return stretches


def evaluate_stretch(
    stretch: PartnerStretch,
    *,
    is_latest: bool,
    now: int,
    pending_needs_you: bool,
    started_at_override: int | None = None,
    quiet_seconds: int = PARTNER_QUIET_SECONDS,
) -> StretchEvaluation:
    """Evaluate a stretch at ``now``, clamping relay timestamps cleanly."""
    started = started_at_override if started_at_override is not None else stretch.started_at
    confirmed = max(started, now)

    if not is_latest:
        phase = "stopped" if stretch.person_stop else (stretch.outcome or "done")
        ended = max(started, stretch.end if stretch.end is not None else now)
        return StretchEvaluation(
            stretch_id=stretch.id,
            phase=phase,
            started_at=started,
            ended_at=ended,
            confirmed_at=max(confirmed, ended),
            live_now=False,
        )

    if stretch.person_stop:
        ended = max(started, stretch.end if stretch.end is not None else now)
        return StretchEvaluation(
            stretch_id=stretch.id,
            phase="stopped",
            started_at=started,
            ended_at=ended,
            confirmed_at=max(confirmed, ended),
            live_now=False,
        )

    if stretch.end is None:
        return StretchEvaluation(
            stretch_id=stretch.id,
            phase="needsYou" if pending_needs_you else "working",
            started_at=started,
            ended_at=None,
            confirmed_at=confirmed,
            live_now=True,
        )

    if now - stretch.end < quiet_seconds:
        return StretchEvaluation(
            stretch_id=stretch.id,
            phase="working",
            started_at=started,
            ended_at=None,
            confirmed_at=confirmed,
            live_now=False,
        )

    ended = max(started, stretch.end)
    return StretchEvaluation(
        stretch_id=stretch.id,
        phase=stretch.outcome or "done",
        started_at=started,
        ended_at=ended,
        confirmed_at=max(confirmed, ended),
        live_now=False,
    )


def parse_stretch_anchor(stretch_id: str) -> tuple[Literal["delivery", "turn"], str, int] | None:
    """Parse ``stretch:d:<delivery_id>:<attempt>`` or ``stretch:t:<turn_id>``."""
    if stretch_id.startswith(STRETCH_DELIVERY_PREFIX):
        rest = stretch_id[len(STRETCH_DELIVERY_PREFIX):]
        parts = rest.rsplit(":", 1)
        if len(parts) != 2 or not parts[0] or not parts[1].isdigit():
            return None
        return "delivery", parts[0], int(parts[1])
    if stretch_id.startswith(STRETCH_TURN_PREFIX):
        turn_id = stretch_id[len(STRETCH_TURN_PREFIX):]
        if not turn_id:
            return None
        return "turn", turn_id, 0
    return None


def _build_intervals(
    conn,
    turns: list[dict[str, Any]],
    deliveries: list[dict[str, Any]],
) -> list[WorkInterval]:
    """Convert raw ``session_turns`` and ``message_deliveries`` rows into ``WorkInterval``s."""
    turn_intervals_by_id: dict[str, WorkInterval] = {}
    intervals: list[WorkInterval] = []

    for row in turns:
        if row["state"] == "waiting":
            continue
        begin = unix(row["started_at"] or row["created_at"])
        terminal = row["state"] == "terminal"
        end = max(begin, unix(row["terminal_at"])) if terminal else None
        outcome = PHASE_MAP[row["terminal_outcome"]] if terminal else None
        t_item = WorkInterval(
            id=f"{STRETCH_TURN_PREFIX}{row['id']}",
            kind="turn",
            begin=begin,
            end=end,
            outcome=outcome,
            person_stop=is_person_stop_turn(row),
            turn_id=row["id"],
            turn_rowid=row["_rowid"],
            row_order=row["_rowid"],
        )
        turn_intervals_by_id[row["id"]] = t_item
        intervals.append(t_item)

    seen_deliveries: set[str] = set()
    for row in deliveries:
        did = row["id"]
        if did in seen_deliveries:
            continue
        seen_deliveries.add(did)
        state = row["state"]
        attempt, begin = delivery_attempt_info(row)
        carried_from = delivery_carried_from_turn_id(row)
        did_stretch_id = f"{STRETCH_DELIVERY_PREFIX}{did}:{attempt}"

        if state in ("claimed", "accepted", "interrupt_waiting"):
            tid = row.get("turn_id")
            owner = turn_intervals_by_id.get(tid) if tid else None
            # Keep the queued interval [attempt_begin, turn.begin] for every batch member
            # so claiming never erases queued wait time or flips the stretch ID.
            if owner is not None:
                end = max(begin, owner.begin)
            elif state in ("claimed", "interrupt_waiting"):
                end = None
            else:
                mat = row.get("materialized_at") or row.get("updated_at") or row["submitted_at"]
                end = max(begin, unix(mat))
            intervals.append(
                WorkInterval(
                    id=did_stretch_id,
                    kind="delivery",
                    begin=begin,
                    end=end,
                    turn_id=tid,
                    carried_from_turn_id=carried_from,
                    row_order=row["_rowid"],
                )
            )
        elif state == "retired":
            if _is_prequeue_rejected_retired(row):
                continue
            drop_at = row.get("retired_at") or row.get("updated_at") or row["submitted_at"]
            end = max(begin, unix(drop_at))
            intervals.append(
                WorkInterval(
                    id=did_stretch_id,
                    kind="delivery",
                    begin=begin,
                    end=end,
                    carried_from_turn_id=carried_from,
                    row_order=row["_rowid"],
                )
            )
        else:
            if not is_runnable_live_delivery(conn, row):
                continue
            intervals.append(
                WorkInterval(
                    id=did_stretch_id,
                    kind="delivery",
                    begin=begin,
                    end=None,
                    carried_from_turn_id=carried_from,
                    row_order=row["_rowid"],
                )
            )

    return intervals


_LIVE_DELIVERY_SQL = text(
    "SELECT id, session_id, state, turn_id, submitted_at, updated_at, materialized_at, "
    "retired_at, delivery_history_json, rowid AS _rowid "
    "FROM message_deliveries "
    f"WHERE session_id = :session_id AND ({DELIVERY_SESSION_ORDER_PREDICATE}) "
    "ORDER BY submitted_at, id"
)


def _load_live_deliveries(conn, person: str, *, max_eligible: int = MAX_WALK_ELIGIBLE_ROWS) -> list[dict[str, Any]]:
    """Load eligible live/queued deliveries; excluded rows never consume the page budget."""
    result = conn.execute(_LIVE_DELIVERY_SQL, {"session_id": person})
    rows: list[dict[str, Any]] = []
    try:
        for mapping in result.mappings():
            row = dict(mapping)
            if not is_runnable_live_delivery(conn, row):
                continue
            rows.append(row)
            if len(rows) >= max_eligible:
                break
    finally:
        result.close()
    return rows


def _load_batch_deliveries_for_turns(conn, turn_ids: list[str]) -> list[dict[str, Any]]:
    if not turn_ids:
        return []
    rows: list[dict[str, Any]] = []
    for offset in range(0, len(turn_ids), 200):
        chunk = turn_ids[offset:offset + 200]
        batch = conn.execute(
            select(
                deliveries_table.c.id,
                deliveries_table.c.session_id,
                deliveries_table.c.state,
                deliveries_table.c.turn_id,
                deliveries_table.c.submitted_at,
                deliveries_table.c.updated_at,
                deliveries_table.c.materialized_at,
                deliveries_table.c.retired_at,
                deliveries_table.c.delivery_history_json,
                literal_column("message_deliveries.rowid").label("_rowid"),
            ).where(deliveries_table.c.turn_id.in_(chunk))
        ).mappings().all()
        rows.extend(dict(r) for r in batch)
    return rows


def _load_retired_page_desc(
    conn,
    person: str,
    *,
    before: tuple[str, str] | None,
    min_submitted_at: str | None,
    limit: int,
) -> tuple[list[dict[str, Any]], tuple[str, str] | None, bool]:
    """Load eligible retired deliveries backward on ``ix_message_deliveries_session_state``."""
    eligible: list[dict[str, Any]] = []
    cursor = before
    has_more = False
    while len(eligible) < limit:
        q = select(
            deliveries_table.c.id,
            deliveries_table.c.session_id,
            deliveries_table.c.state,
            deliveries_table.c.turn_id,
            deliveries_table.c.submitted_at,
            deliveries_table.c.updated_at,
            deliveries_table.c.materialized_at,
            deliveries_table.c.retired_at,
            deliveries_table.c.delivery_history_json,
            literal_column("message_deliveries.rowid").label("_rowid"),
        ).where(
            deliveries_table.c.session_id == person,
            deliveries_table.c.state == "retired",
        )
        if min_submitted_at is not None:
            q = q.where(deliveries_table.c.submitted_at >= min_submitted_at)
        if cursor is not None:
            q = q.where(
                (deliveries_table.c.submitted_at < cursor[0])
                | ((deliveries_table.c.submitted_at == cursor[0]) & (deliveries_table.c.id < cursor[1]))
            )
        batch = [
            dict(r)
            for r in conn.execute(
                q.order_by(deliveries_table.c.submitted_at.desc(), deliveries_table.c.id.desc()).limit(limit + 1)
            ).mappings().all()
        ]
        if not batch:
            has_more = False
            break
        has_more = len(batch) > limit
        page = batch[:limit]
        cursor = (page[-1]["submitted_at"], page[-1]["id"])
        for row in page:
            if row.get("turn_id") is None and not _is_prequeue_rejected_retired(row):
                eligible.append(row)
                if len(eligible) >= limit:
                    break
        if not has_more:
            break
    return eligible, cursor, has_more


def offer_current_stretch(
    conn,
    person: str,
    now: int,
    pending_needs_you: bool,
    *,
    max_eligible: int = MAX_WALK_ELIGIBLE_ROWS,
    page_size: int = WALK_PAGE_SIZE,
) -> StretchEvaluation | None:
    """Compute the current partner stretch offer for ``GET /turn?scope=partner``.

    Runs inside the caller's single SQLite transaction snapshot. Checks O(1)
    live work first; only when busy, walks backward in pages up to
    ``max_eligible`` eligible rows until a 20 s gap or ``person_stop`` boundary
    is proven. Returns ``None`` if idle or if no boundary is found within the
    cap (never offering a sliding stretch ID).
    """
    live_turn = message_deliveries.active_turn(conn, person)
    live_deliveries = _load_live_deliveries(conn, person, max_eligible=max_eligible)
    if live_turn is None and not live_deliveries:
        return None

    turns_by_id: dict[str, dict[str, Any]] = {}
    if live_turn is not None:
        live_row = conn.execute(
            select(session_turns, literal_column("session_turns.rowid").label("_rowid"))
            .where(session_turns.c.id == live_turn["id"])
            .limit(1)
        ).mappings().first()
        if live_row:
            turns_by_id[live_row["id"]] = dict(live_row)

    deliveries_by_id: dict[str, dict[str, Any]] = {d["id"]: d for d in live_deliveries}
    turn_cursor: tuple[str, str] | None = None
    retired_cursor: tuple[str, str] | None = None
    prev_min_sub: str | None = None
    turns_more = True
    retired_more = True
    eligible_count = len(live_deliveries) + len(turns_by_id)

    while True:
        added_turns: list[dict[str, Any]] = []
        if turns_more and eligible_count < max_eligible:
            budget = min(page_size, max_eligible - eligible_count)
            q = select(session_turns, literal_column("session_turns.rowid").label("_rowid")).where(
                session_turns.c.session_id == person
            )
            if turn_cursor is not None:
                q = q.where(
                    (session_turns.c.created_at < turn_cursor[0])
                    | ((session_turns.c.created_at == turn_cursor[0]) & (session_turns.c.id < turn_cursor[1]))
                )
            batch = [
                dict(r)
                for r in conn.execute(
                    q.order_by(session_turns.c.created_at.desc(), session_turns.c.id.desc()).limit(budget + 1)
                ).mappings().all()
            ]
            turns_more = len(batch) > budget
            page = batch[:budget]
            if page:
                turn_cursor = (page[-1]["created_at"], page[-1]["id"])
                for r in page:
                    if r["state"] != "waiting" and r["id"] not in turns_by_id:
                        turns_by_id[r["id"]] = r
                        added_turns.append(r)
                        eligible_count += 1
            else:
                turns_more = False

        if added_turns:
            for d in _load_batch_deliveries_for_turns(conn, [t["id"] for t in added_turns]):
                if d["id"] not in deliveries_by_id:
                    deliveries_by_id[d["id"]] = d

        # Load retired deliveries back to the oldest loaded Turn (or unbounded when no Turns exist).
        min_sub = None
        if turns_by_id:
            oldest_turn_ts = min(unix(t["started_at"] or t["created_at"]) for t in turns_by_id.values())
            min_sub = _iso_from_unix(oldest_turn_ts - PARTNER_QUIET_SECONDS - 60)
        if prev_min_sub is not None and (min_sub is None or min_sub < prev_min_sub):
            retired_more = True
        prev_min_sub = min_sub
        if retired_more and eligible_count < max_eligible:
            budget = min(page_size, max_eligible - eligible_count)
            retired_page, retired_cursor, retired_more = _load_retired_page_desc(
                conn, person, before=retired_cursor, min_submitted_at=min_sub, limit=budget
            )
            for d in retired_page:
                if d["id"] not in deliveries_by_id:
                    deliveries_by_id[d["id"]] = d
                    eligible_count += 1

        intervals = _build_intervals(conn, list(turns_by_id.values()), list(deliveries_by_id.values()))
        stretches = partition_stretches(intervals)
        if not stretches:
            return None
        newest = stretches[-1]
        if newest.end is not None or newest.person_stop:
            return None

        # Boundary proven if:
        # (a) there is an earlier stretch before `newest` (meaning a >=20 s gap or Stop
        #     already separates `newest` from older history) AND retired rows back to
        #     `newest.started_at - 20 s` were scanned, OR
        # (b) no older turns and no older retired deliveries remain at all.
        earlier_boundary_found = len(stretches) >= 2 and not retired_more
        exhausted_history = (not turns_more) and (not retired_more)
        if earlier_boundary_found or exhausted_history:
            return evaluate_stretch(
                newest, is_latest=True, now=now, pending_needs_you=pending_needs_you
            )

        if eligible_count >= max_eligible:
            # Cap hit with older history still uninspected and no boundary found:
            # refuse rather than issuing a sliding stretch ID.
            return None


def follow_stretch(
    conn,
    person: str,
    stretch_id: str,
    now: int,
    pending_needs_you: bool,
    *,
    started_at_override: int | None = None,
    max_eligible: int = MAX_WALK_ELIGIBLE_ROWS,
    page_size: int = WALK_PAGE_SIZE,
) -> StretchEvaluation | None:
    """Evaluate a standing card's stretch by starting at its anchor ID and walking FORWARD.

    Never walks backward; handles arbitrarily long stretches (300+ Turns) and
    7h59m-old Turns without losing the anchor's identity.
    """
    parsed = parse_stretch_anchor(stretch_id)
    if parsed is None:
        # Legacy concrete turn_id passed under scope=partner (defensive support).
        anchor_kind: Literal["delivery", "turn"] = "turn"
        anchor_id = stretch_id
        anchor_attempt = 0
    else:
        anchor_kind, anchor_id, anchor_attempt = parsed

    anchor_begin: int | None = None
    turns_by_id: dict[str, dict[str, Any]] = {}
    deliveries_by_id: dict[str, dict[str, Any]] = {}

    if anchor_kind == "delivery":
        d_row = conn.execute(
            select(
                deliveries_table.c.id,
                deliveries_table.c.session_id,
                deliveries_table.c.state,
                deliveries_table.c.turn_id,
                deliveries_table.c.submitted_at,
                deliveries_table.c.updated_at,
                deliveries_table.c.materialized_at,
                deliveries_table.c.retired_at,
                deliveries_table.c.delivery_history_json,
                literal_column("message_deliveries.rowid").label("_rowid"),
            ).where(
                deliveries_table.c.id == anchor_id,
                deliveries_table.c.session_id == person,
            ).limit(1)
        ).mappings().first()
        if d_row is None:
            return None
        d_dict = dict(d_row)
        attempt, attempt_begin = delivery_attempt_info(d_dict)
        if parsed is not None and attempt > anchor_attempt:
            # This delivery was retried into a newer attempt (forming a newer stretch).
            # Resolve the prior attempt's terminal Turn before the retry, if any.
            prior_begin = unix(d_dict["submitted_at"])
            prior_turn = conn.execute(
                select(session_turns)
                .where(
                    session_turns.c.session_id == person,
                    session_turns.c.initial_delivery_id == anchor_id,
                    session_turns.c.state == "terminal",
                )
                .order_by(session_turns.c.created_at.desc(), session_turns.c.id.desc())
                .limit(1)
            ).mappings().first()
            started = started_at_override if started_at_override is not None else prior_begin
            if prior_turn is not None:
                phase = PHASE_MAP[prior_turn["terminal_outcome"]]
                ended = max(started, unix(prior_turn["terminal_at"]))
            else:
                phase = "done"
                ended = max(started, min(now, attempt_begin))
            return StretchEvaluation(
                stretch_id=stretch_id,
                phase=phase,
                started_at=started,
                ended_at=ended,
                confirmed_at=max(started, now, ended),
                live_now=False,
            )
        anchor_begin = attempt_begin
        deliveries_by_id[d_dict["id"]] = d_dict
        carried_from = delivery_carried_from_turn_id(d_dict)
        if carried_from:
            src_row = conn.execute(
                select(session_turns, literal_column("session_turns.rowid").label("_rowid"))
                .where(session_turns.c.id == carried_from, session_turns.c.session_id == person)
                .limit(1)
            ).mappings().first()
            if src_row:
                src_dict = dict(src_row)
                turns_by_id[src_dict["id"]] = src_dict
                if src_dict.get("terminal_at"):
                    anchor_begin = max(anchor_begin, unix(src_dict["terminal_at"]))
        if d_dict.get("turn_id"):
            t_row = conn.execute(
                select(session_turns, literal_column("session_turns.rowid").label("_rowid"))
                .where(session_turns.c.id == d_dict["turn_id"], session_turns.c.session_id == person)
                .limit(1)
            ).mappings().first()
            if t_row:
                turns_by_id[t_row["id"]] = dict(t_row)
    else:
        t_row = conn.execute(
            select(session_turns, literal_column("session_turns.rowid").label("_rowid"))
            .where(session_turns.c.id == anchor_id, session_turns.c.session_id == person)
            .limit(1)
        ).mappings().first()
        if t_row is None or t_row["state"] == "waiting":
            return None
        t_dict = dict(t_row)
        anchor_begin = unix(t_dict["started_at"] or t_dict["created_at"])
        turns_by_id[t_dict["id"]] = t_dict

    assert anchor_begin is not None
    # Load any live/queued deliveries right now (small O(live) partial index).
    for d in _load_live_deliveries(conn, person, max_eligible=max_eligible):
        deliveries_by_id.setdefault(d["id"], d)

    # Walk FORWARD from anchor_begin - 60 s (small margin for clock skew / batch start).
    start_iso = _iso_from_unix(anchor_begin - 60)
    turn_cursor: tuple[str, str] | None = None
    retired_cursor: tuple[str, str] | None = None
    turns_more = True
    retired_more = True
    eligible_count = len(turns_by_id) + len(deliveries_by_id)

    while True:
        added_turns: list[dict[str, Any]] = []
        if turns_more and eligible_count < max_eligible:
            budget = min(page_size, max_eligible - eligible_count)
            q = select(session_turns, literal_column("session_turns.rowid").label("_rowid")).where(
                session_turns.c.session_id == person,
                session_turns.c.created_at >= start_iso,
            )
            if turn_cursor is not None:
                q = q.where(
                    (session_turns.c.created_at > turn_cursor[0])
                    | ((session_turns.c.created_at == turn_cursor[0]) & (session_turns.c.id > turn_cursor[1]))
                )
            batch = [
                dict(r)
                for r in conn.execute(
                    q.order_by(session_turns.c.created_at.asc(), session_turns.c.id.asc()).limit(budget + 1)
                ).mappings().all()
            ]
            turns_more = len(batch) > budget
            page = batch[:budget]
            if page:
                turn_cursor = (page[-1]["created_at"], page[-1]["id"])
                for r in page:
                    if r["state"] != "waiting" and r["id"] not in turns_by_id:
                        turns_by_id[r["id"]] = r
                        added_turns.append(r)
                        eligible_count += 1
            else:
                turns_more = False

        if added_turns:
            for d in _load_batch_deliveries_for_turns(conn, [t["id"] for t in added_turns]):
                deliveries_by_id.setdefault(d["id"], d)

        if retired_more and eligible_count < max_eligible:
            budget = min(page_size, max_eligible - eligible_count)
            q = select(
                deliveries_table.c.id,
                deliveries_table.c.session_id,
                deliveries_table.c.state,
                deliveries_table.c.turn_id,
                deliveries_table.c.submitted_at,
                deliveries_table.c.updated_at,
                deliveries_table.c.materialized_at,
                deliveries_table.c.retired_at,
                deliveries_table.c.delivery_history_json,
                literal_column("message_deliveries.rowid").label("_rowid"),
            ).where(
                deliveries_table.c.session_id == person,
                deliveries_table.c.state == "retired",
                deliveries_table.c.submitted_at >= start_iso,
            )
            if retired_cursor is not None:
                q = q.where(
                    (deliveries_table.c.submitted_at > retired_cursor[0])
                    | ((deliveries_table.c.submitted_at == retired_cursor[0]) & (deliveries_table.c.id > retired_cursor[1]))
                )
            batch = [
                dict(r)
                for r in conn.execute(
                    q.order_by(deliveries_table.c.submitted_at.asc(), deliveries_table.c.id.asc()).limit(budget + 1)
                ).mappings().all()
            ]
            retired_more = len(batch) > budget
            page = batch[:budget]
            if page:
                retired_cursor = (page[-1]["submitted_at"], page[-1]["id"])
                for r in page:
                    if r.get("turn_id") is None and not _is_prequeue_rejected_retired(r):
                        if r["id"] not in deliveries_by_id:
                            deliveries_by_id[r["id"]] = r
                            eligible_count += 1
            else:
                retired_more = False

        # Ensure batch deliveries for the initial anchor turn are loaded too.
        if turns_by_id:
            for d in _load_batch_deliveries_for_turns(conn, list(turns_by_id.keys())):
                deliveries_by_id.setdefault(d["id"], d)

        intervals = _build_intervals(conn, list(turns_by_id.values()), list(deliveries_by_id.values()))
        stretches = partition_stretches(intervals)
        target_idx = next(
            (i for i, s in enumerate(stretches) if s.id == stretch_id),
            None,
        )
        # Fallback for legacy concrete turn_id (not prefixed with stretch:).
        if target_idx is None and parsed is None:
            target_idx = next(
                (i for i, s in enumerate(stretches) if s.id == f"{STRETCH_TURN_PREFIX}{anchor_id}"),
                None,
            )
            if target_idx is None and stretches:
                target_idx = 0

        if target_idx is not None:
            target = stretches[target_idx]
            is_latest = target_idx == len(stretches) - 1
            # Stop walking forward as soon as our stretch is superseded or hit a person_stop,
            # OR no further rows remain forward.
            if (not is_latest) or target.person_stop or (not turns_more and not retired_more):
                return evaluate_stretch(
                    target,
                    is_latest=is_latest,
                    now=now,
                    pending_needs_you=pending_needs_you,
                    started_at_override=started_at_override,
                )

        if (not turns_more and not retired_more) or eligible_count >= max_eligible:
            if target_idx is not None:
                target = stretches[target_idx]
                return evaluate_stretch(
                    target,
                    is_latest=(target_idx == len(stretches) - 1),
                    now=now,
                    pending_needs_you=pending_needs_you,
                    started_at_override=started_at_override,
                )
            return None
