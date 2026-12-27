"""Atomic admission of a numbered Agent message and its ordinary Run."""

from __future__ import annotations

from contextvars import ContextVar
import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from config.json_time import json_dumps
from storage.background_turn_runs import enqueue_run_in_connection


# Only the controller's admission worker sets this, never Run metadata.
speech_call = ContextVar('speech_call', default=None)


def speech_stamp(conn: Connection, sender: str, number: int) -> None:
    if not (token := speech_call.get()):
        return
    from core.speech_route import TURN, live_shell

    if token == TURN:
        from storage import message_deliveries, turn_speech

        turn = message_deliveries.active_turn(conn, sender)
        if turn and turn['backend'] != 'vibey' and turn_speech.marked(conn, turn['id']):
            conn.exec_driver_sql('UPDATE agent_messages SET sender_turn_id=? WHERE number=? AND sender_session_id=? AND room_message_id IS NULL',
                                 (turn['id'], number, sender))
    elif binding := live_shell(token):
        from storage import message_deliveries, turn_speech

        tid, call = binding
        if (sender == call.session_id and (message_deliveries.active_turn(conn, sender) or {}).get('id') == tid
                and turn_speech.marked(conn, tid)):
            if conn.exec_driver_sql('''UPDATE agent_messages SET sender_turn_id=?, call_seq=?
                WHERE number=? AND sender_session_id=? AND room_message_id IS NULL''',
                (tid, call.response_seq, number, sender)).rowcount != 1:
                raise ValueError('message_run_conflict')


class WrongAnswer(ValueError):
    """No message with this number joins these exact Sessions in reverse."""

    code = 'wrong_answer'


# This is the first write for an ordinary async send. Guard the Run upsert in
# this statement too, including collisions with unnumbered pre-upgrade Runs.
_INSERT = text("""
    INSERT INTO agent_messages
        (run_id, sender_session_id, receiver_session_id, wished, reply_wanted, answers, created_at)
    SELECT :run_id, :sender, :receiver, :wished, :reply_wanted, :answers, :created_at
    WHERE NOT EXISTS (SELECT 1 FROM agent_runs WHERE id = :run_id)
      AND (:answers IS NULL OR EXISTS (
          SELECT 1 FROM agent_messages WHERE number = :answers
            AND sender_session_id = :receiver AND receiver_session_id = :sender
            AND (held_state IS NULL OR held_state = 'read')))
""")


def first_words_of(conn: Connection, number: int) -> str:
    """What a letter is recalled by beside its number. The caller has checked who may read it."""
    from core.first_prompt import first_words
    from storage.shown_words import shown_words

    body = conn.exec_driver_sql("""SELECT COALESCE((SELECT prompt FROM agent_runs WHERE id=run_id),
        (SELECT body FROM agent_message_bodies b WHERE b.number=m.number)) FROM agent_messages m WHERE number=?""", (number,)).scalar()
    return first_words(shown_words(body)) if body else ""


def reserve_number(conn: Connection) -> int:
    """Allocate in the caller's transaction for a record stored elsewhere.

    Only the AUTOINCREMENT high-water mark survives. A rollback undoes the
    allocation together with the caller's record; never publish before commit.
    """
    number = conn.exec_driver_sql(
        "INSERT INTO agent_messages(receiver_session_id, wished, reply_wanted, created_at) "
        "VALUES ('', '', 0, '')"
    ).lastrowid
    conn.exec_driver_sql("DELETE FROM agent_messages WHERE number=?", (number,))
    return number


def enqueue_message_run(conn: Connection, values: dict[str, Any], *, admitted_at: str | None = None) -> int | None:
    """Replace the ordinary upsert inside enqueue_run's run_update_event_transaction.

    The caller has checked live authority and the pinned Agent. Only direct
    Agent/CLI messages get numbers, never callbacks or other scheduler work.
    A failed Run insert must propagate out of that same transaction.
    """
    source = values.get("source_kind")
    sender = values.get("source_actor") if source == "agent" else None
    # A scheduler-originated Run can carry the legacy 'agent' kind without a caller.
    if (values["run_type"] != "agent_run" or source not in ("agent", "cli")
            or not values.get("session_id") or (source == "agent" and not sender)):
        enqueue_run_in_connection(conn, values)
        return None

    if not values["id"]:
        raise ValueError("invalid_message_identity")
    metadata = json.loads(values["metadata_json"])
    answers = metadata.get("answers")
    if answers is not None and (type(answers) is not int or not 0 < answers < 2**63):
        raise WrongAnswer(answers)
    row = conn.execute(_INSERT, {
        "run_id": values["id"], "sender": sender, "receiver": values["session_id"],
        "wished": "next" if metadata.get("delivery_intent") == "queue" else "now",
        "reply_wanted": not metadata.get("no_reply"), "answers": answers, "created_at": admitted_at or values["created_at"],
    })
    if row.rowcount != 1:
        if answers is not None:
            from config.json_time import utc_now
            from storage.agent_mailbox import answer_error

            error = WrongAnswer(answers)
            error.code = answer_error(conn, sender, values['session_id'], answers, utc_now()) or error.code
            raise error
        raise ValueError("message_run_conflict")
    number = row.lastrowid
    speech_stamp(conn, sender, number)
    metadata["message_number"] = number
    if answers is not None:
        metadata["answers_words"] = first_words_of(conn, answers)
    enqueue_run_in_connection(conn, {**values, "metadata_json": json_dumps(metadata)})
    return number
