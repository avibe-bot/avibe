"""A quota wait is one inert, Session-owned Delivery on the outage lane."""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.engine import Connection, Engine

from core.agent_input import format_harness_time
from core.input_admission import HarnessFact, InputEnvelope, InputProvenance, InputSender, decide_admission, reserve_input
from storage import message_deliveries as store
from storage.models import agent_events, message_deliveries

KIND = "quota_continuation"
_CLOCK_MARGIN = timedelta(minutes=1)
# So often in a row a chat may fail while others get through. Then it is its own request, not the provider. Until then
# it keeps its own distances, or it would put the provider to rest for everybody again and again.
_TRIES_BESIDE_OTHERS = 8
_PRESSED = "quota_pressed"
Row = dict[str, Any]


def pending(conn: Connection, session_id: str) -> Row | None:
    row = store.get_delivery_by_dedupe(conn, f"quota:{session_id}")
    return row if row and row["session_id"] == session_id and row["state"] in ("queued", "claimed") else None


def record_closed(conn: Connection, row: Row, run_ids: list[str], reason: str) -> None:
    """Keep references, never prompts; the later recovery renderer resolves them."""
    owner = pending(conn, row["session_id"])
    if owner is None or owner["id"] == row["id"]:
        return
    saved = store.cas_delivery(
        conn, owner["id"], expected_version=owner["version"], expected_states=(owner["state"],), values={},
        history_event={"kind": "quota_closed_input", "delivery_id": row["id"], "run_ids": run_ids,
                       "written_at": row["submitted_at"], "disposition": reason},
    )
    if not saved:
        raise RuntimeError("lost quota closure record")


def cancel_queued(
    engine: Engine, session_id: str, delivery_id: str | None = None, *, stopped_by: str | None = None,
    matches: Callable[[Row], bool] | None = None,
) -> bool:
    from storage.agent_session_rows import reserve_write_lock

    # Ordinary Session Stop should not contend with unrelated SQLite writers.
    with engine.connect() as conn:
        observed = pending(conn, session_id)
    if not observed or observed["state"] != "queued" or (delivery_id is not None and observed["id"] != delivery_id):
        return False
    if matches and not matches(observed):
        return False
    from storage.background import run_update_event_transaction
    from storage.db import SQLITE_WRITE_RETRY_DELAYS, _is_sqlite_busy

    # Session Stop only. Keep the observed identity across the retry and never
    # retry commit or post-commit notifications, even on a BUSY exception.
    for attempt in range(2):
        writing = False
        try:
            with run_update_event_transaction(engine) as conn:
                writing = True
                reserve_write_lock(conn)
                row = pending(conn, session_id)
                # A later quota cut can reuse this very Delivery. Recheck its
                # newest source while holding the same writer as retirement.
                if (not row or row["state"] != "queued" or row["id"] != observed["id"]
                        or (matches and not matches(row))):
                    writing = False
                    return False
                retired = store.retire_not_written(
                    conn, session_id, row["id"], reason="quota_continuation_stopped", stopped_by=stopped_by,
                )
                if matches and not retired:
                    raise RuntimeError("pinned quota wait retirement lost")
                writing = False
            break
        except Exception as exc:
            if delivery_id is not None or attempt or not writing or not _is_sqlite_busy(exc):
                raise
            time.sleep(SQLITE_WRITE_RETRY_DELAYS[0])
    if retired:
        from storage import quota_notices

        quota_notices.publish(engine, row["id"])
    return retired


def canceled(engine: Engine, session_id: str, delivery_id: str) -> bool:
    """An exact repeat is harmless, but not a cancellation of a successor."""
    with engine.connect() as conn:
        if pending(conn, session_id):
            return False
        row = store.get_delivery(conn, delivery_id)
        if not row or row["session_id"] != session_id or row["state"] != "retired" or not cuts(row):
            return False
        last = store._history(row["delivery_history_json"])["events"][-1]
        return last.get("kind") == "retire" and last.get("reason") == "quota_continuation_stopped"


def wake(controller: Any) -> None:
    from core.runtime_work import RuntimeWorkLane

    supervisor = getattr(controller, "runtime_work_supervisor", None)
    if supervisor is not None:
        supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES, reset_cursor=True)


def try_now(conn: Connection, owner: Row) -> None:
    """He pressed Retry: his chat is the next to try, at once. A provider that is away may be back at any moment; a quota is not.

    The Hub's own rest after the last failure is lifted where the press arrives (``try_away_route_now``).
    """
    cut, route = current_cut(conn, owner), store.outage_route(conn, owner)
    if cut and cut.get("away") and route and owner["state"] == "queued":
        store.forget_quota_distance(conn, route)
        store.cas_delivery(conn, owner["id"], expected_version=owner["version"], expected_states=("queued",), values={},
                           history_event={"kind": _PRESSED, "at": store.turn_now_iso()})


def away_route(engine: Engine, owner_id: str) -> tuple[str, str] | None:
    with engine.connect() as conn:
        owner = store.get_delivery(conn, owner_id)
        # Another model chosen, or any change of the Session, wakes the wait on the same road as his press.
        cut = current_cut(conn, owner) if owner and owner["state"] == "queued" and pressed(owner) else None
        return store.outage_route(conn, owner) if cut and cut.get("away") else None


def try_wake(controller: Any, *, turn_id: str | None = None) -> None:
    """A missed hint is covered by the regular delivery scan."""
    try:
        wake(controller)
    except Exception:
        logging.getLogger(__name__).warning("Quota wake failed for Turn=%s", turn_id or "-")


async def native_selection(controller: Any, session_id: str, route: tuple[str, str], channel: str) -> bool | None:
    import asyncio

    from core.scheduled_tasks import UnresolvableSessionTarget

    def matches():
        scheduler = getattr(controller, "scheduled_task_service", None)
        runtime = getattr(controller, "model_hub_runtime", None)
        if scheduler is None or runtime is None:
            return None
        selected = scheduler._failure_notice_route(session_id)
        if channel == "direct":
            return selected == route and runtime.turn_mode(route[0]) == "direct"
        return selected[0] == route[0] and runtime.turn_mode(route[0]) == "hub"

    try:
        return await asyncio.to_thread(matches)
    except UnresolvableSessionTarget:
        return None


async def selected_route(controller: Any, session_id: str) -> tuple[str, str] | None:
    import asyncio

    from core.scheduled_tasks import UnresolvableSessionTarget

    scheduler = getattr(controller, "scheduled_task_service", None)
    resolve = getattr(getattr(controller, "model_hub_service", None), "_managed_recovery_route", None)
    if scheduler is None or resolve is None:
        return None
    try:
        selected = await asyncio.to_thread(scheduler._failure_notice_route, session_id)
    except UnresolvableSessionTarget:
        return None
    current = await resolve(*selected)
    return (current.backend, current.requested_model) if current else None


def cuts(row: Row) -> list[Row]:
    return [event for event in store._history(row.get("delivery_history_json"))["events"]
            if isinstance(event, dict) and event.get("kind") == KIND]


def pressed(row: Row) -> bool:
    """Whether he pressed Retry since the last cut."""
    kinds = [event.get("kind") for event in store._history(row.get("delivery_history_json"))["events"] if isinstance(event, dict)]
    return next((kind for kind in reversed(kinds) if kind in (KIND, _PRESSED)), None) == _PRESSED


def rests_alone(row: Row) -> bool:
    """It failed while others got through: its next try is its own matter, and nobody waits for it."""
    history = cuts(row) if store.is_quota_row(row) else []
    beside = history[-1].get("failed_beside_others") if history else 0
    if not beside or pressed(row):
        return False
    if (store.current_parked_carry(row) or {}).get("outage_route") != history[-1]["original_route"]:
        return False  # He chose another model since. What failed on the old one says nothing about it.
    rest = timedelta(minutes=store.AWAY_MINUTES[min(beside, len(store.AWAY_MINUTES)) - 1])
    # A clock set back must not make it longer.
    return timedelta(0) <= store._utc_instant(store.turn_now_iso()) - store._utc_instant(history[-1]["at"]) < rest


def failed_before(conn: Connection, turn_id: str, route: tuple[str, str]) -> datetime | None:
    """When the work of this Turn last failed here because its provider was away. None once the Turn is any further:
    then it asks for something else."""
    from storage import quota_episode

    last = [cut for row in store.initial_deliveries_for_turn(conn, turn_id) for cut in cuts(row)[-1:]]
    times = [store._utc_instant(cut["at"]) for cut in last
             if "failed_beside_others" in cut and cut["original_route"] == list(route)]
    return max(times) if times and not quota_episode._progress(conn, {"id": turn_id}, {}, room=True) else None


def turns_behind(conn: Connection, owner: Row) -> set[str]:
    """Every Turn whose work this wait goes on with: the cut ones, the tries between them, and those whose work was
    carried into one of them (an answer that broke off as the outage began)."""
    turns, seen, rows = set(), set(), [owner]
    while rows:
        row = rows.pop()
        if row is None or row["id"] in seen:
            continue
        seen.add(row["id"])
        for event in store._history(row["delivery_history_json"])["events"]:
            if not isinstance(event, dict):
                continue
            if event.get("kind") == KIND:
                turns.add(event["cut_turn_id"])
                rows += [store.get_delivery(conn, each) for each in event["input_ids"]]
            elif event.get("kind") == store.TURN_CARRY_HISTORY_KIND and (source := event.get("source_turn_id")):
                turns.add(source)
                rows += store.deliveries_for_turn(conn, source)
    return turns


def latest_cut_turn_id(row: Row) -> str | None:
    history = cuts(row)
    return history[-1]["cut_turn_id"] if history else None


def native_wait(row: Row) -> Row:
    history = cuts(row) if store.is_quota_row(row) else []
    return history[-1] if history and history[-1].get("native_channel") else {}


def deferred(row: Row, spaced: bool) -> bool:
    # A provider's named reset binds this wait, even after verified recovery
    # on another Session or hop. Neither inherit nor clear Hub route pacing.
    if wait := native_wait(row):
        try:
            return store._utc_instant(wait["not_before"]) + _CLOCK_MARGIN > store._utc_instant(store.turn_now_iso())
        except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
            return True  # A damaged marker cannot authorize a launch.
    return spaced and store.is_quota_row(row)


def ending(conn: Connection, turn: Row, facts: Row, at: str) -> Row | None:
    from core.restart_resume import stop_requested

    if (facts.get("cause") != "quota_exhausted" or facts.get("backend") != turn["backend"]
            or turn["start_receipt_outcome"] != "accepted" or stop_requested(conn, turn)):
        return None
    if channel := facts.get("native_channel"):
        from core.handlers.model_hub.retry import provider_quota_reset
        from storage.quota_notices import future_reset

        now = store._utc_instant(at)
        reset = future_reset(facts, now)
        if (not reset or reset.utcoffset() != timedelta(0) or not provider_quota_reset(reset, None, now)
                or channel not in ("native_cli", "direct") or not facts.get("native_sign_in")):
            return None
    counts = Counter(conn.scalars(select(agent_events.c.event_type).where(
        agent_events.c.turn_id == turn["id"], agent_events.c.event_type.in_(("tool_call", "tool_result")),
    )))
    return {
        **facts, "cause": "quota_cut", "at": at, "turn_id": turn["id"],
        "reply": store.turn_last_reply(conn, turn["id"]) is not None,
        "tool_calls": counts["tool_call"], "tool_results": counts["tool_result"],
    }


def reserve(conn: Connection, turn: Row, inputs: list[Row], cut: Row) -> str | None:
    """Called only after winning the terminal CAS, before carry/Run settlement."""
    accepted = [row for row in inputs if row["state"] == "accepted"]
    from storage import quota_callers, quota_episode, turn_speech

    runs = quota_callers.candidates(conn, accepted)
    if not accepted or runs is None:
        return None
    marked = turn_speech.marked(conn, turn['id'])
    if not marked and all(row['id'].startswith(store.TOPIC_INPUT) for row in accepted):
        # Only a marked continuation keeps its final out of the shared chat.
        return None
    payloads = [store.execution_delivery_payload(conn, row) for row in accepted]
    first = payloads[0]
    if not first["message_id"] or not first["platform"]:
        return None
    metadata = first["metadata"]
    # A scheduled fire may have authority only in its original admitted
    # envelope, not on the Run or the first member's merged Message.
    grants = []
    for row in accepted:
        envelope = next((event["carry_envelope"] for event in store._history(row["delivery_history_json"])["events"]
                         if "carry_envelope" in event), None)
        grants.append(store.admitted_authority(envelope[0] if envelope else store.message_for_delivery(conn, row)))
    authority = grants[0]
    if any(grant != authority for grant in grants):
        return None
    sid = turn["session_id"]
    route = (cut["backend"], cut["requested_model"])
    owner = pending(conn, sid)
    previous = cuts(owner) if owner else cuts(accepted[0])
    event = {
        "kind": KIND, "version": 1, "cut_turn_id": turn["id"], "original_route": list(route),
        "input_ids": [row["id"] for row in accepted], "at": cut["at"],
        "episode_turn_id": previous[0]["episode_turn_id"] if previous else turn["id"],
    }
    if previous and (owner or (cut.get("native_channel") and not quota_episode._progress(conn, turn, cut))
                     or cut.get("model_output_possible") is False
                     and not (cut["reply"] or cut["tool_calls"] or cut["tool_results"])):
        # An empty attempt retains the last work. A new input (including a
        # steer into a trial) also needs an answer, even after another retry.
        last = previous[-1]
        event["work_turn_id"] = last.get("work_turn_id") or last["cut_turn_id"]
        if not marked and (owner or any(row["turn_role"] != "initial" for row in accepted)
                           or store.turn_has_unresolved_steer(conn, turn["id"])):
            event["unanswered"] = turn["id"]
        elif not marked and last.get("unanswered"):
            event["unanswered"] = last["unanswered"]
    if cut.get("away"):
        beside, state = 0, store.outage_route_state(conn, route)
        # room: the mark that every silent ending in a chat app leaves is no progress. What the route remembers at a
        # first failure is from an earlier outage.
        if previous and previous[-1]["original_route"] == list(route) and not quota_episode._progress(conn, turn, cut, room=True):
            beside = previous[-1].get("failed_beside_others", 0) + bool(
                cut.get("alone") or state.get("verified") or state.get("others_got_through"))
        if beside > _TRIES_BESIDE_OTHERS:
            return None
        event["failed_beside_others"] = beside
    previous_wait = native_wait(owner) if owner else {}
    if owner and (previous_wait or cut.get("native_channel")):
        # Never move earlier work or shorten its reset because B failed too.
        if (previous_wait.get("native_channel") != cut.get("native_channel")
                or previous_wait.get("original_route") != list(route)
                or previous_wait.get("native_sign_in") != cut.get("native_sign_in")):
            return None
        if store._utc_instant(cut["reset_at"]) < store._utc_instant(previous_wait["not_before"]):
            cut["reset_at"] = previous_wait["not_before"]
    if channel := cut.get("native_channel"):
        event.update(native_channel=channel, not_before=cut["reset_at"], native_sign_in=cut["native_sign_in"])
    # Do not turn a private reply into a cross-Session quote merely because
    # this new input is Harness-authored. Inherit the restriction on re-cuts.
    from storage.session_delegations import turn_took_person_input

    if marked and turn_speech.private_retry(conn, turn['id']):
        event['retry_owner_only'] = True
    if turn_took_person_input(conn, turn["id"]) or store.turn_has_unresolved_steer(conn, turn["id"]):
        event["quota_person_input"] = True
    if isinstance(authority, dict) and store.WEB_BOT_CONVERSATION in authority:
        # Preserve classification only from an existing authorized Web input;
        # a Harness snapshot with copied metadata is not a Bot conversation.
        if not all(store.web_bot_conversation_identity({**row, **payload}) is not None
                   for row, payload in zip(accepted, payloads, strict=True)):
            return None
        event["web_bot_input"] = True
    if owner:
        if owner["state"] != "queued" or store.delivery_payload(owner)["metadata"].get("resource_user_context") != authority:
            return None
        owner = store.cas_delivery(conn, owner["id"], expected_version=owner["version"], expected_states=("queued",),
                                   values={}, history_event=event)
        if owner is None:
            raise RuntimeError("lost pending quota owner")
    else:
        preserved = {key: metadata[key] for key in ("resource_user_context", "delegated_memory_owner") if key in metadata}
        if authority is not None:
            preserved["resource_user_context"] = authority
        preserved["scheduled_provenance"] = {"platform_specific": {"task_trigger_kind": KIND}}
        envelope = InputEnvelope(
            session_id=sid, scope_id=first["scope_id"], sender=InputSender("harness", name=KIND), kind="harness",
            provenance=InputProvenance("harness", platform=first["platform"], origin="harness", trigger=KIND),
            metadata=preserved, requested_intent="queue",
        )
        # Keep unfinished work ahead of queued automation, even if a P1 passed
        # an older queue. .000000Z sorts before the ordinary whole-second Z.
        c = message_deliveries.c
        oldest = conn.scalar(select(func.min(c.submitted_at)).where(c.session_id == sid, c.state == "queued"))
        submitted = accepted[0]["submitted_at"]
        place = min(submitted, oldest or submitted)[:19] + ".000000Z"
        if oldest and place >= oldest:
            # A subsecond queue can have an exact .000000Z tie; ~quota_ loses
            # the id tie-break. Move once, not another second on every trial.
            place = (store._utc_instant(place) - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        owner = reserve_input(conn, envelope, decide_admission(envelope), delivery_id="~quota_" + store.new_delivery_id(),
                              dedupe_key=f"quota:{sid}", history=event)
        if conn.execute(update(message_deliveries).where(c.id == owner["id"]).values(submitted_at=place)).rowcount != 1:
            raise RuntimeError("lost quota reservation")
        owner["submitted_at"] = place
    quota_callers.transfer(conn, owner, runs, cut)
    store.park_outage_action_delivery(conn, owner["id"], route, state=owner["state"])
    if not cut.get("native_channel") and not cut.get("alone"):  # Who else waits here need not wait for that.
        store.record_quota_distance(conn, route, cut, trial=store.is_outage_trial(accepted[0], turn["id"]),
                                    person=any(p["author"] == "user" for p in payloads))
    return owner["id"]


def fact(cut: Row, available: datetime, callers: tuple[str, ...] = (), *, marked: bool = False) -> HarnessFact:
    at = format_harness_time(datetime.fromisoformat(cut["at"].replace("Z", "+00:00")).astimezone())
    source = " ".join(cut["source_label"].splitlines())
    parts = ["written output"] if cut["reply"] else []
    done = cut["tool_results"]
    if done:
        parts.append(f"completed {done} tool call{'s' if done != 1 else ''}")
    pending = max(0, cut["tool_calls"] - done)
    if pending and cut.get("backend", "vibey") != "vibey":
        # Of any other program only the calls are recorded here. What came of them stands in its own history, and a
        # finished command that is called unknown invites it to run that again. But that history can be missing: he
        # changed the program while it waited, or its record was lost.
        parts.append(f"made {pending} tool call{'s' if pending != 1 else ''}; a result missing from your history is unknown")
    elif pending:
        noun = "more" if done else "tool call" if pending == 1 else "tool calls"
        unknown = "result is" if pending == 1 else "results are"
        parts.append(f"started {pending} {noun} whose {unknown} not known")
    activity = "may have begun to write" if cut.get("model_output_possible", True) else "had written nothing"
    if parts:
        activity = "had " + (", ".join(parts[:-1]) + " and " if len(parts) > 1 else "") + parts[-1]
    position = "earlier" if cut.get("intervening_work") or cut.get("unanswered") else "last"
    if marked:
        from core.speaking_texts import T22_QUOTA_CONTINUATION_DONE
        tail = T22_QUOTA_CONTINUATION_DONE
    else:
        tail = ("Messages that came after it were cut too and are not answered yet." if cut.get("unanswered") else
                "If that work is done by now, output only `<silent>reason</silent>`.")
    why = f"{source} was not available, so it did not finish" if cut.get("away") else (
        f"the quota of {source} ran out before it finished")
    text = (
        f"Your {position} Turn was cut at {at}: {why}. "
        f"Before the cut it {activity}. {tail}\n"
        f"The route is available again since {format_harness_time(available.astimezone())}."
    )
    for caller in callers:
        text += f"\n#<{caller}> is still waiting for the result of this work."
    return HarnessFact(model_text=text, display_key="harness.quotaContinuation")


def executable(owner: Row, payload: Row) -> bool:
    """A parked marker or transcript-only resume is never a quota input."""
    provenance = store.scheduled_delivery_provenance(payload) or {}
    return bool(
        payload["author"] == payload["type"] == payload["source"] == "harness"
        and provenance.get("platform_specific", {}).get("task_trigger_kind") == KIND
        and payload["text"] and (owner.get("dispatch_text") or "").strip()
    )


def current_ending(conn: Connection, owner: Row, *, for_notice: bool = False) -> tuple[Row, Row] | None:
    """Validate the exact recorded ending, including while its trial is claimed."""
    history = cuts(owner)
    if not history:
        return None
    latest = history[-1]
    turn = store.get_turn(conn, latest.get("cut_turn_id"))
    if (not turn or turn["session_id"] != owner["session_id"] or turn["state"] != "terminal"
            or turn["terminal_outcome"] != "failed" or turn["start_receipt_outcome"] != "accepted"
            or turn["settled_by"] in {"stopped", "canceled", "replaced"}):
        return None
    facts = store._json_object(turn["terminal_evidence_json"])
    cut = facts.get("ending")
    if (not isinstance(cut, dict) or cut.get("cause") != "quota_cut" or cut.get("turn_id") != turn["id"]
            or cut.get("at") != turn["terminal_at"] or cut.get("at") != latest.get("at")
            or [cut.get("backend"), cut.get("requested_model")] != latest.get("original_route")
            or (not cut.get("source_id") and cut.get("native_channel") != "direct") or not cut.get("source_label")
            or latest.get("native_channel") != cut.get("native_channel")
            or (cut.get("native_channel") and (cut.get("reset_at") != latest.get("not_before")
                                               or cut.get("native_sign_in") != latest.get("native_sign_in")))):
        return None
    if cut.get("quota_delivery_id") != owner["id"]:
        return None
    # Only a person's Stop supersedes an unused wait. Ordinary accepted work
    # changes the description, never the owner. Empty trials are not new work.
    anchor = latest.get("work_turn_id") or turn["id"]
    later = conn.scalar(text("""SELECT MAX(CASE
            WHEN later.terminal_outcome IS NULL THEN 2
            WHEN later.terminal_outcome='canceled' AND later.settled_by='stopped'
                AND json_extract(later.terminal_evidence_json,'$.ending.cause')='person_stop' THEN 2
            WHEN later.start_receipt_outcome='accepted' AND later.initial_delivery_id NOT GLOB '~quota_*' THEN 1
            ELSE 0 END) FROM session_turns AS cut
        CROSS JOIN session_turns AS later INDEXED BY ix_session_turns_session_outcome
        WHERE cut.id=:tid AND cut.session_id=:sid AND later.rowid > cut.rowid AND later.session_id=:sid
        AND (:marked OR later.initial_delivery_id NOT LIKE :topic) AND (:claim OR later.terminal_outcome IS NOT NULL)
    """), {"tid": anchor, "sid": owner["session_id"], "claim": not for_notice, "topic": store.TOPIC_INPUT + "%",
           "marked": facts.get("speaks_by_send") is True})
    if later == 2:
        return None
    return turn, {**cut, "intervening_work": later == 1}


def current_cut(conn: Connection, owner: Row) -> Row | None:
    """Only a proven, still eligible cut can be claimed."""
    ending = current_ending(conn, owner)
    return ending[1] if ending else None


def _still_unanswered(conn: Connection, cut_turn: str | None) -> bool:
    """A finished Turn of the person saw the cut messages too. The note must not ask for them again."""
    from storage.session_delegations import turn_took_person_input

    if not cut_turn:
        return False
    later = conn.scalars(text("""SELECT later.id FROM session_turns AS cut
        CROSS JOIN session_turns AS later INDEXED BY ix_session_turns_session_outcome
        WHERE cut.id=:tid AND later.session_id=cut.session_id AND later.terminal_outcome='completed'
        AND later.rowid > cut.rowid AND later.initial_delivery_id NOT LIKE :topic
    """), {"tid": cut_turn, "topic": store.TOPIC_INPUT + "%"}).all()
    return not any(turn_took_person_input(conn, tid) for tid in later)


def render(conn: Connection, owner: Row, language: str) -> Row | None:
    """Materialize only under the trial claim writer, never on a queue read."""
    cut = current_cut(conn, owner)
    if not cut:
        store.retire_not_written(conn, owner["session_id"], owner["id"], reason="quota_ending_superseded")
        return None
    from storage import quota_callers, turn_speech

    history = cuts(owner)
    latest = history[-1]
    marked = turn_speech.speaks_in_snapshot(
        turn_speech.snapshot(
            conn, owner['session_id'], cut['backend'],
            delivery_ids=[owner['id'], *quota_callers.participants(owner)],
        )
    )
    if any(event.get('retry_owner_only') for event in history) and not turn_speech.keeps_topics(conn, owner['session_id'], cut['backend']):
        store.retire_not_written(conn, owner['session_id'], owner['id'], reason='quota_participant_lost')
        return None
    if work := latest.get("work_turn_id"):
        turn = store.get_turn(conn, work)
        ending = store._json_object(turn["terminal_evidence_json"]).get("ending") if turn else None
        if (turn and turn["session_id"] == owner["session_id"] and isinstance(ending, dict)
                and ending.get("cause") == "quota_cut" and ending.get("turn_id") == work):
            cut = {**ending, "intervening_work": cut["intervening_work"],
                   "unanswered": not marked and _still_unanswered(conn, latest.get("unanswered"))}
    from storage.quota_callers import callers

    value = fact(cut, datetime.fromisoformat(store.turn_now_iso().replace("Z", "+00:00")), callers(conn, owner), marked=marked)
    return body(owner, value.model_text, value.display_text(language))


def body(owner: Row, text: str = "", display: str | None = None) -> Row:
    snapshot = store._verified_snapshot(owner)
    snapshot["content_text"] = display
    snapshot["content_json"] = store._canonical_json({"text": display} if display else {})
    saved = store._canonical_json(snapshot)
    return {"snapshot_json": saved, "snapshot_sha256": store._sha256_text(saved),
            "dispatch_text": text, "dispatch_sha256": store._sha256_text(text)}
