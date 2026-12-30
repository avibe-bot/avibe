"""Surface requests reserve ordinary inputs; committed room rows own their output."""

from __future__ import annotations

import json
import re

from sqlalchemy import bindparam, select, text as sql_text

from core import surface_v1 as wire
from core.bots import bot_session_id
from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
from storage import device_surface_registry as registry, message_deliveries as deliveries
from storage import workbench_sessions_service as sessions
from storage.models import MESSAGE_TURN_ID_SQL, device_surface_requests as requests
from vibe.authorization import instance_owner_context

FACT = "surface_request"
OUTPUT_PAGE_ROWS = 16
OUTPUT_PAGE_CHARS = 30000


def _key(link, request_id):
    return (requests.c.surface_id == link.surface_id) & (requests.c.request_id == request_id)


def reserve(link: registry.Link, request_id: str, text: str) -> tuple[dict, bool]:
    """Claim and attach the Delivery atomically, before the controller is woken."""
    with registry.request_transaction(link) as conn:
        return reserve_in(conn, link, request_id, text)


def reserve_in(conn, link, request_id: str, text: str, *, origin: dict | None = None) -> tuple[dict, bool]:
    """Reserve inside the caller's authenticated binding transaction.

    Surface bearer and managed hardware have distinct binding lifetimes. They
    share request identity, admission, output attribution and Delivery ownership.
    """
    sid = bot_session_id(link.bot)
    claim = registry.claim_request(conn, link, request_id, target=wire.target(link.bot),
                                   payload={"type": "input.text", "text": text})
    if not claim.created:
        return _status(conn, link, request_id), False
    if sessions.is_session_archived(conn, sid):
        raise wire.SurfaceError("session_unavailable", 409)
    try:
        session = sessions.require_session_chat_access(conn, sid, authorization_context=instance_owner_context())
    except (LookupError, PermissionError, ValueError):
        raise wire.SurfaceError("session_unavailable", 409) from None
    if session.get("agent_id") != link.bot_agent_id:
        raise wire.SurfaceError("bot_unavailable", 409)
    envelope = InputEnvelope(
        session_id=sid, scope_id=session.get("scope_id"), sender=InputSender("user"),
        kind="user", provenance=InputProvenance(source="surface"),
        dispatch_text=text, text=text, metadata={"input": "voice", "surface_merge_id": link.surface_id},
        message_kind="original", to_bot=True,
    )
    row = admit_input(conn, envelope, delivery_id=deliveries.new_delivery_id(),
                      admission_context={FACT: {
                          "surface_id": link.surface_id, "request_id": request_id,
                          "kind": link.kind, "display_name": link.display_name,
                          **(origin or {}),
                      }}).delivery
    conn.execute(requests.update().where(_key(link, request_id)).values(delivery_id=row["id"]))
    sessions.touch_session(conn, sid)
    return _status(conn, link, request_id), True


def _origin(conn, row) -> tuple[str, str] | None:
    """Only the immutable admission and its matching registry row attest a Surface."""
    event = deliveries.initial_delivery_event(row)
    fact = (event.get("context") or {}).get(FACT) if event.get("kind") == "admission" else None
    if not isinstance(fact, dict):
        return None
    sid, rid = fact.get("surface_id"), fact.get("request_id")
    saved = conn.execute(select(requests.c.delivery_id).where(
        requests.c.surface_id == sid, requests.c.request_id == rid,
    )).scalar_one_or_none()
    carry = deliveries.turn_carry(row)
    original = carry.get("original_id") if carry else row["id"]
    return (sid, rid) if saved == original else None


def hardware_opening(conn, session_id: str, turn_id: str, delivery_id: str) -> bool:
    """One original managed admission, never a merged leader, carry or dictated Web message."""
    rows = deliveries.initial_deliveries_for_turn(conn, turn_id)
    if len(rows) != 1:
        return False
    row = rows[0]
    if row["id"] != delivery_id or row["session_id"] != session_id or deliveries.turn_carry(row):
        return False
    event = deliveries.initial_delivery_event(row)
    context = event.get("context")
    fact = context.get(FACT) if isinstance(context, dict) else None
    return (isinstance(fact, dict) and fact.get("kind") == fact.get("origin") == "voice_hardware"
            and fact.get("policy") == "can_act"
            and all(isinstance(fact.get(key), str) and fact[key] for key in ("surface_id", "request_id", "launch_id"))
            and _origin(conn, row) is not None)


def _current_delivery(conn, original):
    """Follow only the existing carry owner's deterministic, attested successor."""
    row = original
    for _ in range(32):
        successor = deliveries.get_delivery(conn, row["id"] + "~carry")
        if successor is None:
            return row
        fact = deliveries.turn_carry(successor) or {}
        if (fact.get("original_id") != original["id"]
                or fact.get("source_turn_id") != row["turn_id"]
                or successor["session_id"] != original["session_id"]):
            raise wire.SurfaceError("request_unavailable", 503)
        row = successor
    raise wire.SurfaceError("request_unavailable", 503)


def _status(conn, link, request_id) -> dict:
    request = conn.execute(select(requests).where(_key(link, request_id))).mappings().one_or_none()
    if request is None:
        raise wire.SurfaceError("request_not_found", 404)
    delivery = deliveries.get_delivery(conn, request["delivery_id"]) if request["delivery_id"] else None
    if delivery is None or delivery["session_id"] != bot_session_id(link.bot):
        raise wire.SurfaceError("request_unavailable", 503)
    original = delivery
    delivery = _current_delivery(conn, original)
    # A current_target_turn_id is only an attempted native write, never acceptance.
    tid = delivery["turn_id"] if delivery["state"] == "accepted" else None
    turn = deliveries.get_turn(conn, tid) if tid else None
    anchor = None
    if turn:
        initial = deliveries.get_delivery(conn, turn["initial_delivery_id"])
        origin = _origin(conn, initial) if initial else None
        if origin and origin[0] == link.surface_id:
            anchor = origin[1]
    history = json.loads(delivery["delivery_history_json"]).get("events", [])
    last = next((event for event in reversed(history) if event.get("kind") in {"retire", "start", "steer"}), {})
    reason = None
    if delivery["state"] == "retired":
        reason = ("dispatch_unconfirmed" if last.get("outcome") in {
            deliveries.START_UNCONFIRMED, deliveries.STEER_UNCONFIRMED,
        } else "not_delivered")
    return {
        "request_id": request_id, "delivery_id": delivery["id"], "state": delivery["state"],
        "original_delivery_id": original["id"],
        "carried": delivery["id"] != original["id"],
        **({"turn_id": tid, "stream_request_id": anchor} if tid else {}),
        "dispatch_pending": delivery["state"] == "reserved",
        "completed": bool(turn and turn["state"] == "terminal") or delivery["state"] == "retired",
        "outcome": turn["terminal_outcome"] if turn else None,
        "reason": reason,
    }


def lifecycle(link: registry.Link, request_id: str) -> dict:
    """Authoritative request state never reads or materializes output."""
    with registry.request_reader(link) as conn:
        return _status(conn, link, request_id)


def presentation(link: registry.Link) -> str | None:
    """Optional current presentation, independently of durable request lifecycle."""
    with registry.request_reader(link) as conn:
        try:
            name = registry.current_display_name(conn, link)
        except (ValueError, TypeError, LookupError):
            return None
        return name if isinstance(name, str) and name.strip() else None


_MAIL_MENTION_RE = re.compile(r"@<mail:([^>]+)>")


def mail_names_in(conn, outputs) -> dict[str, str | None]:
    """Optional contact names for speech projection of *outputs*, never blocking output delivery."""
    addrs = [
        match[1].strip()
        for row in outputs
        if isinstance(row.get("text"), str) and "@<mail:" in row["text"]
        for match in _MAIL_MENTION_RE.finditer(row["text"])
        if match[1].strip()
    ]
    if not addrs:
        return {}
    from core import mail_box

    try:
        return mail_box.shown_names(conn, addrs)
    except Exception:
        return {}


def mail_names(link: registry.Link, outputs) -> dict[str, str | None]:
    """Optional contact names for speech projection, never blocking output delivery."""
    if not any(isinstance(row.get("text"), str) and "@<mail:" in row["text"] for row in outputs):
        return {}
    with registry.request_reader(link) as conn:
        return mail_names_in(conn, outputs)


def output_page(link: registry.Link, request_id: str, turn_id: str | None, after: int = 0) -> dict:
    """A bounded authorized page, separate from the always-readable lifecycle.

    Positions stay inside the Controller. Wire cursors are connection-local
    opaque references issued only after an authorized output has been returned.
    """
    with registry.request_reader(link) as conn:
        status = _status(conn, link, request_id)
        if status.get("turn_id") != turn_id:
            raise wire.SurfaceError("output_context_changed", 409)
        return {**_output_page(conn, link, status, after), "lifecycle": status}


def _output_page(conn, link, status, after):
    tid = status.get("turn_id")
    if not tid:
        return {"outputs": [], "outputs_complete": True, "after": 0}
    rows = deliveries.deliveries_for_turn(conn, tid)
    members = [row for row in rows if row["state"] == "accepted"
               or row["state"] in ("steering", "reconciling_steer")]
    origins = {row["id"]: _origin(conn, row) for row in members}
    recipients = {}
    for row in members:
        ids = {row["message_id"]}
        carry = deliveries.turn_carry(row)
        if carry and origins[row["id"]]:
            original = deliveries.get_delivery(conn, carry["original_id"])
            if original:
                ids.add(original["message_id"])
        for mid in ids - {None}:
            recipients.setdefault(mid, []).append(origins[row["id"]])
    sole = bool(members) and all(value and value[0] == link.surface_id for value in origins.values())
    sid = bot_session_id(link.bot)
    parents = [mid for mid, values in recipients.items()
               if all(value and value[0] == link.surface_id for value in values)
               and values[0][1] == status["request_id"]]
    unaddressed = sole and status.get("stream_request_id") == status["request_id"]
    # Filter recipients BEFORE LIMIT. A page/cursor reveals neither unrelated
    # output identities nor their counts. The existing expression index also
    # orders matching rowids without sorting or scanning other Turns.
    committed = conn.execute(sql_text(
        "SELECT rowid AS position, id, content_text, content_json, created_at "
        "FROM messages INDEXED BY ix_messages_turn_id "
        f"WHERE ({MESSAGE_TURN_ID_SQL}) = :turn AND session_id = :session "
        "AND platform = 'avibe' AND author = 'agent' AND source = 'agent' "
        "AND type = 'result' AND rowid > :after "
        "AND coalesce(json_extract(metadata_json, '$.delivery_suppressed'), 0) = 0 "
        "AND coalesce(json_extract(metadata_json, '$.detached'), 0) = 0 "
        "AND json_extract(content_json, '$.kind') NOT IN ('', 0) "
        "AND (json_extract(metadata_json, '$.answer_to') IN :parents "
        "OR (:unaddressed AND coalesce(json_extract(metadata_json, '$.answer_to'), '') = '')) "
        "ORDER BY rowid LIMIT :limit"
    ).bindparams(bindparam("parents", expanding=True)), {
        "turn": tid, "session": sid, "after": after, "parents": parents,
        "unaddressed": bool(unaddressed), "limit": OUTPUT_PAGE_ROWS + 1,
    }).mappings().all()
    output = []
    total = 0
    for row in committed[:OUTPUT_PAGE_ROWS]:
        content = json.loads(row["content_json"] or "{}")
        text = "" if content.get("withdrawn") else row["content_text"] or ""
        # A producer already bounds a single result. The first row always moves
        # the cursor; a page budget must never make a request unobservable.
        if output and total + len(text) > OUTPUT_PAGE_CHARS:
            break
        total += len(text)
        after = row["position"]
        output.append({"output_id": row["id"], "request_id": status["request_id"], "text": text,
                       "created_at": row["created_at"]})
    return {"outputs": output, "outputs_complete": len(output) == len(committed),
            "after": after}
