"""Bounded storage inputs for the canonical tool activity projection.

No trace is removed here. Reader-first writers link their compatibility trace to
its marked response, while this service reads the canonical row/result instead.
"""
from __future__ import annotations

from collections import Counter
import json
import re
from typing import Any, Iterable, Mapping
from urllib.parse import unquote

from sqlalchemy import bindparam, literal, select, text, union_all

from core.tool_activity import PROJECTION_KEY, capability, linked_step, object_value, project_response
from storage import archive_reads
from storage.archive_writes import rehydrate
from storage import media_service
from storage.agent_session_rows import bot_handle_for_session, may_be_bot_session
from storage.agent_transcript import RESPONSE_TYPES
from storage.db import try_read_index
from storage.models import agent_events, media_objects, messages, session_turns
from storage.payload_blobs import hydrate_event_rows


# Keep each compound SELECT and its bindings below SQLite's portable limits.
_READ_BATCH_SIZE = 64
_MESSAGE_PK = "sqlite_autoindex_messages_1"


def _response_results(conn, rows: list[Mapping[str, Any]]) -> dict[str, list[dict]]:
    """Batch bounded seeks, never join against a Session's entire result history.

    The next response may be unmarked, opaque, or outside the retained window.
    Each result interval still has its own LIMIT (the number of requested calls),
    including the final open interval. UNION ALL combines those independent seeks
    without a window-function sort or a scan over unrelated historical results.
    """
    counts = {}
    for row in rows:
        message = object_value(object_value(row.get("content_json")).get("model")).get("message")
        blocks = object_value(message).get("content")
        count = sum(isinstance(block, dict) and block.get("type") == "tool_call" for block in blocks) if isinstance(blocks, list) else 0
        if count:
            counts[row["id"]] = count
    wanted = [row for row in rows if row["id"] in counts]
    results: dict[str, list[dict]] = {row["id"]: [] for row in rows}
    if not wanted:
        return results
    next_response = messages.alias("next_response")
    following = select(next_response.c.context_seq).where(
        next_response.c.session_id == messages.c.session_id,
        next_response.c.context_seq > messages.c.context_seq,
        next_response.c.author == "agent", next_response.c.type.in_(RESPONSE_TYPES),
    ).order_by(next_response.c.context_seq).limit(1).correlate(messages).scalar_subquery()
    with conn.begin_nested():
        for start in range(0, len(wanted), _READ_BATCH_SIZE):
            batch = wanted[start:start + _READ_BATCH_SIZE]
            boundaries = dict(conn.execute(select(messages.c.id, following).where(
                messages.c.id.in_([row["id"] for row in batch]),
            )).all())
            queries = []
            for row in batch:
                if row["id"] not in boundaries:
                    # A concurrent delete may retire a response after the window was
                    # read. Missing is not an open interval: never borrow a retry's
                    # result when that response can no longer bound its own calls.
                    continue
                query = select(
                    literal(row["id"]).label("response_id"), agent_events.c.id,
                    agent_events.c.content_json, agent_events.c.metadata_json,
                    agent_events.c.created_at, agent_events.c.context_seq,
                ).where(
                    agent_events.c.session_id == row["session_id"],
                    agent_events.c.context_seq > row["context_seq"],
                    agent_events.c.event_type == "tool_result", agent_events.c.visibility == "context",
                )
                end = boundaries.get(row["id"])
                if end is not None:
                    query = query.where(agent_events.c.context_seq < end)
                queries.append(select(query.order_by(agent_events.c.context_seq).limit(counts[row["id"]]).subquery()))
            if not queries:
                continue
            for result in conn.execute(union_all(*queries)).mappings():
                value = dict(result)
                results[value.pop("response_id")].append(value)
        flat = [value for values in results.values() for value in values]
        if flat:
            hydrated = hydrate_event_rows(conn, flat, tool_result_only=False)
            for orig, updated in zip(flat, hydrated):
                if updated is not orig:
                    orig["content_json"] = updated["content_json"]
    for values in results.values():
        values.sort(key=lambda value: value["context_seq"])
    return results


def response_results(conn, row: Mapping[str, Any]) -> list[dict]:
    """The call batch's result interval, not the first matching id in all history."""
    return _response_results(conn, [row])[row["id"]]


def _media_urls(event: dict, media_by_token: Mapping[str, Any]) -> dict:
    """Use the canonical registration; do not mint capabilities during a read."""
    card = event["content"].get("hosted")
    if event.get("platform") != "avibe" or not card or not card.get("images"):
        return event
    images = []
    for image in card["images"]:
        token = event.get("_media_tokens", {}).get(image.get("path"))
        media = media_by_token.get(token) if isinstance(token, str) else None
        if (media is None or media["session_id"] != event["session_id"]
                or media["scope_id"] != event.get("scope_id") or media_service.is_closed(media)):
            images.append(image)
            continue
        url = f"/api/media/{media['token']}"
        if media["width_px"] and media["height_px"]:
            url += f"?w={media['width_px']}&h={media['height_px']}"
        images.append({**image, "media_url": url, **({"bytes": media["size_bytes"]} if media["size_bytes"] is not None else {})})
    return {**event, "content": {**event["content"], "hosted": {**card, "images": images}}}


def _retained_messages(conn, session_id: str, ids: tuple[str, ...]):
    # Seek the retained IDs; the session/context index otherwise visits historical
    # rows to filter by ID. Keep both eligibility checks in the database.
    retained = text(f"""
        SELECT * FROM messages INDEXED BY {_MESSAGE_PK}
        WHERE id IN :ids AND session_id = :session AND context_seq IS NOT NULL
    """).bindparams(bindparam("ids", expanding=True))
    with try_read_index(_MESSAGE_PK):
        return conn.execute(retained, {"ids": ids, "session": session_id})
    return conn.execute(select(messages).where(
        messages.c.session_id == session_id, messages.c.id.in_(ids), messages.c.context_seq.is_not(None),
    ))


@archive_reads.session
def response_steps(conn, *, session_id: str, response_ids: Iterable[str]) -> list[dict]:
    """Project exactly the caller's retained message window (one response live)."""
    ids = tuple(response_ids)
    if not ids:
        return []
    rows = [dict(row) for row in _retained_messages(conn, session_id, ids).mappings()]
    # These caches belong to this projection only: no connection/global cache can
    # safely retain a pending result, a Turn state, or a revoked media capability.
    for row in rows:
        row["content_json"] = object_value(row["content_json"])
        row["metadata_json"] = object_value(row["metadata_json"])
    turn_ids = {row["metadata_json"].get("turn_id") for row in rows}
    turns = {row["id"]: dict(row) for row in conn.execute(select(session_turns).where(
        session_turns.c.id.in_([value for value in turn_ids if isinstance(value, str)]),
        session_turns.c.session_id == session_id,
    )).mappings()}
    latest = {}
    for row in rows:
        turn_id = object_value(row["metadata_json"]).get("turn_id")
        if turn_id and object_value(object_value(object_value(row["content_json"]).get("model")).get("message")).get("role") == "assistant":
            latest[turn_id] = max(latest.get(turn_id, -1), row["context_seq"])
    capable = [row for row in rows if capability(row["metadata_json"]) is not None]
    results = _response_results(conn, capable)
    formatters = {}
    result = []
    for row in capable:
        metadata = object_value(row["metadata_json"])
        cap = capability(metadata)
        if cap is None:
            continue
        turn_id = metadata.get("turn_id")
        if turn_id and latest.get(turn_id, -1) > row["context_seq"]:
            row["metadata_json"] = {**metadata, PROJECTION_KEY: {**cap, "retried": True}}
        result.extend(project_response(row, results[row["id"]], turns.get(turn_id), formatters=formatters))
    tokens = sorted({
        token for event in result if event.get("platform") == "avibe"
        for image in (event["content"].get("hosted") or {}).get("images", [])
        if isinstance(token := event.get("_media_tokens", {}).get(image.get("path")), str) and token
    })
    media_by_token = {}
    for start in range(0, len(tokens), _READ_BATCH_SIZE):
        # Query only the unique token key. Adding a Session predicate lets SQLite
        # prefer its nonunique Session index for an IN batch and walk all historical
        # media. _media_urls still checks Session, scope and revocation before use.
        media_by_token.update({row["token"]: row for row in conn.execute(select(media_objects).where(
            media_objects.c.token.in_(tokens[start:start + _READ_BATCH_SIZE]),
        )).mappings()})
    own = own_words(conn, session_id, result)
    return [{**_media_urls(event, media_by_token), **({OWN_WORDS: True} if own and event["id"] in own else {})} for event in result]


#: On a step that only said something in a room of this Session. It can be read there, so no reader of Activity counts or
#: shows it.
OWN_WORDS = "own_words"
#: How an answer of ``vibe send`` begins when it was done (``vibe/cli_send.py``). A changed word has no record that names its
#: call. Only the beginning counts: a refusal begins with "Not" and gives the words back, which can hold anything.
_DONE = re.compile(r"(?:Sent as|Changed) \S+/[0-9]+\b|\S+ is on \S+/[0-9]+\b|\S+/[0-9]+ says that already")


@archive_reads.session
def own_words(conn, session_id: str, steps: Iterable[Mapping[str, Any]]) -> set[str]:
    """The steps that did nothing but say something in a room of this Session, and did.

    What the user can read in one of its rooms is no step: new words, a changed message, an emoji. A person does not note in
    one room that it spoke in another (Product, 2026-12-27). A sending that failed stays, and so does a letter to anybody
    else: he sees that nowhere. While the command still runs it is not shown, or every answer would begin with a flicker.

    New words are on record with their Turn and response; that record decides, and only where it does not add up the answers
    of the commands are read. The pluses keep SQLite on the few words of these Turns, not on all that was ever said here.
    """
    topics = may_be_bot_session(conn.engine, session_id)
    here = (bot_handle_for_session(conn, session_id) if topics else None) or session_id
    by_response: dict[tuple[str, int], list[Mapping[str, Any]]] = {}
    unclear = set()  # Responses in which another command ran too: a word on record can be its, as the first of a new topic.
    for step in steps:
        if not (said := step.get("says")) or not step.get("turn_id"):
            continue
        if said.how == "more":
            unclear.add(step["response_id"])
        elif said.to == here or topics and said.in_topic:
            by_response.setdefault((step["response_id"], step["context_seq"]), []).append(step)
    if not by_response:
        return set()
    turns = {step["turn_id"] for group in by_response.values() for step in group}
    words = Counter(conn.execute(text("""
        SELECT w.call_seq FROM json_each(:turns) t CROSS JOIN agent_messages w ON w.sender_turn_id = t.value
        WHERE +w.sender_session_id = :sid AND +w.room_message_id IS NOT NULL"""),
        {"turns": json.dumps(sorted(turns)), "sid": session_id}).scalars())
    own, open_ = set(), {}
    for (response_id, seq), group in by_response.items():
        if words[seq] >= len(group) and response_id not in unclear:
            own.update(step["id"] for step in group)
        else:
            open_[response_id] = group
    if open_:
        rows = [dict(row) for row in _retained_messages(conn, session_id, tuple(open_)).mappings()]
        live = set(conn.execute(select(session_turns.c.id).where(session_turns.c.id.in_(turns), session_turns.c.state != "terminal")).scalars())
        for response_id, results in _response_results(conn, rows).items():
            told = {}
            for result in results:
                message = object_value(object_value(result.get("content_json")).get("message"))
                told[message.get("tool_call_id")] = "".join(
                    str(block.get("text") or "") for block in message.get("content") or () if isinstance(block, dict))
            for step in open_[response_id]:
                answer = told.get(unquote(step["id"].rpartition(":")[2]))
                if answer is None and step["turn_id"] in live or answer is not None and _DONE.match(answer):
                    own.add(step["id"])
    return own


def merge_steps(events: list[dict], projected: list[dict]) -> list[dict]:
    """Deduplicate only a verified call instance; never match tool names/arguments. A step that was only words goes with its
    trace."""
    ids = {event["id"] for event in projected}
    return [event for event in events if linked_step(event.get("metadata")) not in ids] + [
        event for event in projected if not event.get(OWN_WORDS)]


def record_display_facts(conn, *, session_id: str, response_id: str, call_id: str | None = None, **facts: Any) -> bool:
    """Compact execution/display evidence on the response; no copied text or args.

    This runs under the caller's write transaction. Only the small metadata column
    is read/updated, not the immutable canonical response. Unsupported rows retain
    the compatibility trace path.
    """
    rehydrate(conn, session_id)
    raw = conn.execute(select(messages.c.metadata_json).where(
        messages.c.id == response_id, messages.c.session_id == session_id, messages.c.context_seq.is_not(None),
    )).scalar()
    metadata = object_value(raw)
    cap = capability(metadata)
    if cap is None:
        return False
    if call_id is None:
        cap = {**cap, **facts}
    else:
        calls = object_value(cap.get("calls"))
        cap = {**cap, "calls": {**calls, call_id: {**object_value(calls.get(call_id)), **facts}}}
    conn.execute(messages.update().where(messages.c.id == response_id, messages.c.session_id == session_id).values(
        metadata_json=json.dumps({**metadata, PROJECTION_KEY: cap}, ensure_ascii=False, separators=(",", ":")),
    ))
    return True
