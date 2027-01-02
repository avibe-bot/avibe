"""Transfer browser custody at the durable accepted-input boundary."""

from contextlib import closing
from datetime import timezone
from heapq import merge
from itertools import chain, groupby
import time

from sqlalchemy import select

from config.json_time import parse_iso_datetime
from core import device_channel_release
from storage import browser_handover_grants as grants, device_channel_registry as registry, message_deliveries as deliveries
from storage.models import agent_sessions, browser_account_links, message_deliveries


def qualifying_reply(db, row, *, started_at, account_subject, owner_subject, instance_id):
    timestamp = row["submitted_at"]
    if not isinstance(timestamp, str):
        return False
    try:
        submitted = parse_iso_datetime(timestamp)
    except ValueError:
        return False
    if submitted.tzinfo is None or submitted < started_at:
        return False
    # Batching shares a Message, but submission times remain per Delivery.
    reply = deliveries.execution_delivery_payload(db, row)
    if (reply["platform"], reply["source"], reply["author"]) != ("avibe", "user", "user"):
        return False
    if not deliveries.has_substantive_input(reply["text"], has_attachments=bool(reply["content"].get("attachments"))):
        return False
    remote = reply["metadata"].get("resource_user_context")
    if reply["author_id"] == "local":
        return remote is None and account_subject == owner_subject
    return (reply["author_id"] == f"remote:{account_subject}" and isinstance(remote, dict)
            and remote.get("sub") == account_subject and remote.get("vibe_instance_id") == instance_id)


def _owner_subject(db, grant):
    from storage.device_registry import pairing_retired

    links = registry.links.c
    now = int(time.time())
    matching = registry.read_links(
        db, (links.epoch == grant["link_epoch"]) & (links.device_id == grant["device_id"])
        & (links.subject == grant["account_id"]) & (links.pairing_epoch == grant["pairing_epoch"]),
        now, expected_epoch=grant["link_epoch"],
    )
    link = matching[0] if matching else None
    if not link or link["link_state"] != "usable" or link["instance_id"] != grant["instance_id"]:
        return None
    if pairing_retired(db, binding=link["binding"], epoch=link["pairing_epoch"]):
        return None
    account = db.execute(select(browser_account_links).where(
        browser_account_links.c.link_epoch == grant["link_epoch"],
    )).mappings().one_or_none()
    if (account is None or account["account_session_id"] != grant["account_session_id"]
            or account["binding_id"] != grant["binding_id"]):
        return None
    observations = registry.observations.c
    return db.scalar(select(observations.subject).where(
        observations.binding == link["binding"], observations.instance_id == link["instance_id"],
        observations.pairing_epoch == link["pairing_epoch"], observations.applied > 0,
    ))


def has_grant_storage(db) -> bool:
    if not device_channel_release.SHIPS_V1:
        return False
    # Match SQLite reflection's main-then-temp lookup, never an attached DB.
    # Under the writer we need only the first column, not one Python row for
    # every column. Check this transaction's schema, without a process cache.
    for schema in ("main", "temp"):
        with db.exec_driver_sql(f'PRAGMA {schema}.table_info("{grants.grants.name}")') as columns:
            if columns.returns_rows and columns.first() is not None:
                return True
    return False


def parked_wait_exists(db, session_id):
    if not has_grant_storage(db):
        return False
    table = grants.grants
    return db.scalar(select(table.c.id).where(
        table.c.session_id == session_id, table.c.ended_reason.is_(None), table.c.wait_started_at.is_not(None),
    ).limit(1)) is not None


def _wait_candidates(session_id, start):
    submitted = message_deliveries.c.submitted_at
    return select(message_deliveries).where(
        message_deliveries.c.session_id == session_id, message_deliveries.c.state == "accepted",
        submitted >= start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
        message_deliveries.c.turn_role.in_(("steer", "initial")),
    ).order_by(submitted, message_deliveries.c.id)


def _receipt_order(row):
    stamp = row["submitted_at"]
    # Sort old whole seconds as zero microseconds, breaking ties by ID.
    return (stamp[:19] + ".000000Z" if len(stamp) == 20 else stamp, row["id"])


def _second_rows(db, candidates, rows):
    for second, bucket in groupby(rows, key=lambda row: row["submitted_at"][:19]):
        first = next(bucket)
        if len(first["submitted_at"]) == 20:
            yield from chain((first,), bucket)
            continue
        # A raw index puts old whole-second rows after that second's
        # fractions. Seek just the old timestamp and merge both ordered
        # cursors lazily. Even a large bucket can stop at its first match.
        old_stamp = second + "Z"
        with db.execute(candidates.where(message_deliveries.c.submitted_at == old_stamp)) as whole_seconds:
            fractions = chain((first,), (row for row in bucket if row["submitted_at"] != old_stamp))
            yield from merge(fractions, whole_seconds.mappings(), key=_receipt_order)


def _first_wait_receipt(db, grant, owner):
    """Use the existing session/state/time index, including already-ended Turns."""
    start = parse_iso_datetime(grant["wait_started_at"])
    candidates = _wait_candidates(grant["session_id"], start)
    with (
        db.execute(candidates) as result,
        closing(_second_rows(db, candidates, result.mappings())) as ordered,
    ):
        for receipt in ordered:
            if not qualifying_reply(
                db, receipt, started_at=start, account_subject=grant["account_id"],
                owner_subject=owner, instance_id=grant["instance_id"],
            ):
                continue
            target = deliveries.get_turn(db, receipt["turn_id"])
            if target is not None and target["session_id"] == grant["session_id"]:
                return target
    return None


def _active_target(db, target):
    from core.restart_resume import stop_requested

    return (target["state"] == "active" and not stop_requested(db, target)
            and db.scalar(select(agent_sessions.c.id).where(
                agent_sessions.c.id == target["session_id"], agent_sessions.c.status != "archived",
            )) is not None)


def _settle_wait(db, grant, owner, turn):
    from core.restart_resume import stop_requested

    while grant is not None and not grant["ended_reason"] and grant["wait_started_at"] is not None:
        target = _first_wait_receipt(db, grant, owner)
        if target is None:
            return
        if target["id"] == turn["id"] and turn["state"] == "active":
            # When called inside terminalize_turn, this is the snapshot before
            # its terminal CAS. The caller settles the exact resulting grant.
            target = turn
        if _active_target(db, target):
            grants.transfer(db, grant, target["id"])
            return
        if target["state"] not in ("active", "terminal"):
            return  # Wait for proof; a later Turn may not consume this reply.
        if (target.get("terminal_evidence_kind") == "restart_runtime_missing"
                and target.get("terminal_outcome") == "failed" and target.get("start_receipt_outcome") == "accepted"
                and not stop_requested(db, target)):
            # Exact restart proof is the same exception used by settle_turn.
            # Advance the wait before considering a subsequent accepted reply.
            cutoff = parse_iso_datetime(target["terminal_at"])
            if cutoff > parse_iso_datetime(grant["wait_started_at"]) and grants.transfer(db, grant, target["id"]):
                transferred = grants.find(db, hold_id=grant["id"])
                if grants.change(db, transferred, wait_started_at=target["terminal_at"]):
                    grant = grants.find(db, hold_id=grant["id"])
                    continue
        grants.end(db, grant, "round_finished", int(time.time()))
        return


def materialize(db, turn, rows):
    """The Delivery writer owns both acceptance and any proven custody change."""
    if not has_grant_storage(db):
        return
    live = grants.active_for_session(db, turn["session_id"])
    if not live:
        return
    rows = [row for row in rows if (row["state"] == "accepted" and row["turn_id"] == turn["id"]
                                   and row["session_id"] == turn["session_id"]
                                   and row["turn_role"] in ("steer", "initial"))]
    for grant in live:
        owner = _owner_subject(db, grant)
        if not owner:
            continue
        if grant["wait_started_at"] is not None:
            _settle_wait(db, grant, owner, turn)
            continue
        if not rows or turn["state"] not in ("active", "terminal"):
            continue
        prior = deliveries.get_turn(db, grant["owner_turn_id"])
        if prior is None or prior["state"] != "terminal" or prior["id"] == turn["id"]:
            continue
        run_ids = [run_id for row in rows if deliveries.execution_delivery_payload(db, row)["source"] == "harness"
                   for run_id in deliveries.agent_run_ids_for_delivery(db, row)]
        if grants.matches_accepted_successor(db, grant, run_ids):
            if _active_target(db, turn):
                grants.transfer(db, grant, turn["id"])
            else:
                grants.end(db, grant, "round_finished", int(time.time()))
        elif not grants.has_pending_successor(db, grant):
            grants.end(db, grant, "round_finished", int(time.time()))


def reconcile(turn_id, *, engine=None):
    """Repair the exact accepted Turn before projecting custody or serving work."""
    if not device_channel_release.SHIPS_V1:
        return
    if engine is None:
        with registry.settings_writer() as db:
            reconcile_in_transaction(db, turn_id)
    else:
        with engine.connect() as db:
            if not has_grant_storage(db):
                return
            turn = deliveries.get_turn(db, turn_id)
            if turn is None or not grants.active_for_session(db, turn["session_id"]):
                return
        with engine.begin() as db:
            db.exec_driver_sql("BEGIN IMMEDIATE")
            reconcile_in_transaction(db, turn_id)


def reconcile_in_transaction(db, turn_id):
    turn = deliveries.get_turn(db, turn_id)
    if turn is not None:
        materialize(db, turn, deliveries.deliveries_for_turn(db, turn_id))
