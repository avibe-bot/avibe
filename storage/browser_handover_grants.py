"""Transaction helpers for browser consent and its execution owner."""

import json

from sqlalchemy import delete, insert, select, update

from storage.models import agent_runs, device_channel_links, device_channel_observations, run_definitions, session_turns
from storage.models import browser_handover_grants as grants
from storage.models import browser_handover_successors as successors
from storage.rooms import open_topic

WATCH_CYCLE_KEY = "browser_watch_cycle_started_at"
WATCH_SETTLED_CYCLE_KEY = "browser_watch_cycle_settled_at"
_WATCH_RUN_KEY = "watch_follow_up_run_id"
_TARGET_FIELDS = ("session_id", "session_policy", "legacy_session_key", "post_to", "deliver_key")
_LIVE_RUN_STATES = {"queued", "running"}
_SUCCESSOR_LIMIT = 16


def create(conn, values):
    conn.execute(insert(grants).values(**values))


def find(conn, *, hold_id=None, request_id=None):
    if hold_id is not None:
        condition = grants.c.id == hold_id
    elif request_id is not None:
        condition = grants.c.request_id == request_id
    else:
        raise ValueError("A grant identifier is required")
    return conn.execute(select(grants).where(condition)).mappings().one_or_none()


def active_for_device(conn, device_id):
    return conn.execute(select(grants).where(
        grants.c.device_id == device_id, grants.c.ended_reason.is_(None),
    )).mappings().one_or_none()


def active_for_session(conn, session_id, room=None):
    """The live grants of a Session: those whose card stands in ``room`` (a topic of its partner, or its own chat), or all."""
    rows = conn.execute(select(grants).where(
        grants.c.session_id == session_id, grants.c.ended_reason.is_(None),
    )).mappings().all()
    return rows if room is None else [row for row in rows if (open_topic(conn, session_id, row["topic_id"]) or session_id) == room]


def for_owner(conn, session_id, turn_id, *, live_only=False):
    condition = (grants.c.owner_turn_id == turn_id) & (grants.c.session_id == session_id)
    if live_only:
        condition &= grants.c.ended_reason.is_(None)
    return conn.execute(select(grants).where(condition)).mappings().all()


def change(conn, grant, **values):
    return conn.execute(update(grants).where(
        grants.c.id == grant["id"], grants.c.revision == grant["revision"], grants.c.ended_reason.is_(None),
    ).values(**values, revision=grant["revision"] + 1)).rowcount == 1


def end(conn, grant, reason, now):
    if not change(conn, grant, ended_reason=reason, ended_at=now):
        return False
    conn.execute(delete(successors).where(successors.c.hold_id == grant["id"]))
    return True


def transfer(conn, grant, turn_id):
    if not change(conn, grant, owner_turn_id=turn_id, wait_started_at=None):
        return False
    conn.execute(delete(successors).where(successors.c.hold_id == grant["id"]))
    return True


def _end_matching(conn, predicate, reason, now):
    live_grants = predicate & grants.c.ended_reason.is_(None)
    conn.execute(delete(successors).where(successors.c.hold_id.in_(
        select(grants.c.id).where(live_grants),
    )))
    conn.execute(update(grants).where(live_grants).values(
        ended_reason=reason, ended_at=now, revision=grants.c.revision + 1,
    ))


def end_session(conn, session_id, now):
    _end_matching(conn, grants.c.session_id == session_id, "round_finished", now)


def _object(raw):
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def _refs(conn, hold_id):
    rows = conn.execute(select(successors.c.definition_id, successors.c.reference).where(
        successors.c.hold_id == hold_id,
    ))
    return [dict(json.loads(reference), definition=definition_id) for definition_id, reference in rows]


def _reference(ref):
    return json.dumps(
        {key: value for key, value in ref.items() if key != "definition"}, sort_keys=True, separators=(",", ":"),
    )


def _target(row):
    return [row[field] or "" for field in _TARGET_FIELDS]


def _subject_matches(row, grant, local_subject):
    remote = _object(row["metadata_json"]).get("resource_user_context")
    if remote is None:
        return grant["account_id"] == local_subject
    return isinstance(remote, dict) and (remote.get("sub"), remote.get("vibe_instance_id")) == (
        grant["account_id"], grant["instance_id"],
    )


def _definition(conn, definition_id):
    return conn.execute(select(run_definitions).where(
        run_definitions.c.id == definition_id, run_definitions.c.deleted_at.is_(None),
    )).mappings().one_or_none()


def _run(conn, run_id):
    return conn.execute(select(agent_runs).where(agent_runs.c.id == run_id)).mappings().one_or_none()


def _eligible_run(run, grant, local_subject):
    return (run is not None and run["definition_id"] and run["status"] in _LIVE_RUN_STATES
            and not run["cancel_requested"] and run["session_id"] == grant["session_id"]
            and run["session_policy"] == "existing"
            and ((run["run_type"] == "watch" and run["source_kind"] == "watch"
                  and _subject_matches(run, grant, local_subject)
                  and _object(run["metadata_json"]).get("watch_hook_outcome") == "event")
                 or (run["run_type"] == "scheduled" and run["source_kind"] == "scheduler")))


def _occurrence(definition):
    if definition["definition_type"] == "watch" and definition["last_started_at"]:
        started = definition["last_started_at"]
        settled = max(definition["last_finished_at"] or "", definition["last_event_at"] or "")
        if settled < started and _object(definition["metadata_json"]).get(WATCH_SETTLED_CYCLE_KEY) != started:
            return ["watch", started]
    if definition["definition_type"] == "scheduled" and definition["schedule_type"] == "at":
        if not definition["shell_command"] and not definition["command_json"]:
            return ["task", definition["run_at"], definition["timezone"], definition["updated_at"]]
    return None


def register_successor(conn, grant, occurrence_id):
    """Pin a durable Run or the current armed occurrence of a definition."""
    local_subject = _local_subject(conn, grant)
    run = _run(conn, occurrence_id)
    run_id = None
    if _eligible_run(run, grant, local_subject):
        definition = _definition(conn, run["definition_id"])
        run_id = occurrence_id
    else:
        definition = _definition(conn, occurrence_id)
    if (definition is None or definition["session_id"] != grant["session_id"]
            or definition["session_policy"] != "existing"
            or not _subject_matches(definition, grant, local_subject)):
        return False
    if run_id and (_target(run) != _target(definition)
                   or run["run_type"] != definition["definition_type"]):
        return False
    occurrence = None if run_id else _occurrence(definition)
    if not run_id and (not definition["enabled"] or definition["retired_at"] or occurrence is None):
        return False
    ref = {"definition": definition["id"], "target": _target(definition), "run": run_id, "occurrence": occurrence}
    refs = _refs(conn, grant["id"])
    if ref in refs:
        return True
    if len(refs) >= _SUCCESSOR_LIMIT:
        return False
    if not change(conn, grant):
        return False
    conn.execute(insert(successors).values(
        hold_id=grant["id"], definition_id=ref["definition"], reference=_reference(ref),
    ))
    return True


def _run_matches_occurrence(run, ref):
    if ref["run"]:
        return run["id"] == ref["run"]
    metadata = _object(run["metadata_json"])
    kind, *identity = ref["occurrence"]
    if kind == "watch":
        return metadata.get(WATCH_CYCLE_KEY) == identity[0]
    from storage.background import task_schedule_generation

    generation = task_schedule_generation(metadata)
    return generation is not None and [generation[key] for key in ("run_at", "timezone", "updated_at")] == identity


def _valid_refs(conn, grant, local_subject, refs):
    for ref in refs:
        definition = _definition(conn, ref["definition"])
        if (definition is None or _target(definition) != ref["target"]
                or not _subject_matches(definition, grant, local_subject)):
            continue
        yield ref, definition


def _local_subject(conn, grant):
    links = device_channel_links.c
    observations = device_channel_observations.c
    return conn.scalar(select(observations.subject).select_from(device_channel_links.join(
        device_channel_observations,
        (observations.binding == links.binding) & (observations.instance_id == links.instance_id),
    )).where(
        links.epoch == grant["link_epoch"], links.device_id == grant["device_id"], links.subject == grant["account_id"],
        links.instance_id == grant["instance_id"], links.pairing_epoch == grant["pairing_epoch"], links.revoked_at.is_(None),
        observations.pairing_epoch == grant["pairing_epoch"], observations.applied > 0,
    ))


def _pending_refs(conn, grant, refs):
    if not refs:
        return []
    local_subject = _local_subject(conn, grant)
    pending = []
    for ref, definition in _valid_refs(conn, grant, local_subject, refs):
        if (not ref["run"] and definition["enabled"] and not definition["retired_at"]
                and ref["occurrence"] == _occurrence(definition)):
            pending.append(ref)
            continue
        run_id = ref["run"] or (
            _object(definition["metadata_json"]).get(_WATCH_RUN_KEY)
            if definition["definition_type"] == "watch" else definition["last_run_id"]
        )
        if run_id:
            run = _run(conn, run_id)
            if (_eligible_run(run, grant, local_subject) and _target(run) == ref["target"]
                    and _run_matches_occurrence(run, ref)):
                pending.append(ref)
    return pending


def has_pending_successor(conn, grant):
    return bool(_pending_refs(conn, grant, _refs(conn, grant["id"])))


def _reconciliation_query(definition_id, device_id):
    statement = select(grants, session_turns.c.state.label("owner_state")).join(
        session_turns, session_turns.c.id == grants.c.owner_turn_id,
    ).where(grants.c.ended_reason.is_(None))
    if definition_id is not None:
        return statement.where(grants.c.id.in_(
            select(successors.c.hold_id).where(successors.c.definition_id == definition_id),
        ))
    if device_id is not None:
        return statement.where(grants.c.device_id == device_id)
    raise ValueError("Reconciliation requires a definition or device")


def reconcile_successors(conn, now, *, definition_id=None, device_id=None):
    """Retire invalidated registrations after a committed Harness decision."""
    from storage.browser_handover_receipts import has_grant_storage

    if not has_grant_storage(conn):
        return
    for grant in conn.execute(_reconciliation_query(definition_id, device_id)).mappings().all():
        refs = _refs(conn, grant["id"])
        if not refs:
            continue
        pending = _pending_refs(conn, grant, refs)
        if not pending and grant["owner_state"] == "terminal" and grant["wait_started_at"] is None:
            end(conn, grant, "round_finished", now)
        elif pending != refs and change(conn, grant):
            for ref in refs:
                if ref not in pending:
                    conn.execute(delete(successors).where(
                        successors.c.hold_id == grant["id"],
                        successors.c.definition_id == ref["definition"],
                        successors.c.reference == _reference(ref),
                    ))


def matches_accepted_successor(conn, grant, run_ids):
    if not run_ids:
        return False
    local_subject = _local_subject(conn, grant)
    for ref, _ in _valid_refs(conn, grant, local_subject, _refs(conn, grant["id"])):
        for run_id in run_ids:
            run = _run(conn, run_id)
            if (_eligible_run(run, grant, local_subject) and run["definition_id"] == ref["definition"]
                    and _target(run) == ref["target"] and _run_matches_occurrence(run, ref)):
                return True
    return False


def end_links(conn, registry_links, predicate, now, *, reason="device_removed"):
    """Record definitive removal while the registry generation is still present."""
    retired = select(registry_links.c.epoch).where(predicate)
    _end_matching(conn, grants.c.link_epoch.in_(retired), reason, now)


def settle_turn(conn, turn, *, terminal_at, now, restart_cut, cancelled):
    """Apply lifecycle settlement in the transaction that ends the exact owner."""
    from storage.models import agent_sessions

    rows = for_owner(conn, turn["session_id"], turn["id"], live_only=True)
    if not rows:
        return []
    status = conn.scalar(select(agent_sessions.c.status).where(agent_sessions.c.id == turn["session_id"]))
    parked = []
    for row in rows:
        if cancelled or status != "active":
            end(conn, row, "round_finished", now)
        elif row["wait_started_at"] is None:
            if restart_cut:
                if change(conn, row, wait_started_at=terminal_at):
                    parked.append(row["id"])
            elif not has_pending_successor(conn, row):
                end(conn, row, "round_finished", now)
    return parked
