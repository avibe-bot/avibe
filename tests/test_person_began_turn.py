"""Whose message opened a Turn: only a person's own new one may put a question to a resting provider."""

import asyncio
import json

import pytest
from sqlalchemy import update

from core.im_input import admit_room_input
from core.session_turns import DeliveryRequest
from core.show_session_events import SHOW_TRIGGER_KIND
from storage import message_deliveries as store
from storage.models import message_deliveries
from tests.backend_failure_retry_helpers import reserve_failure_retry, seed_failed_notice
from tests.test_quota_continuation import SID, _claim, _evidence, _observe
from tests.test_quota_retry_completion import _accept
from tests.test_session_delivery_fsm import _activate, _context, _fsm_schema_template, _seed_session, managers  # noqa: F401
from tests.test_turn_input_handoff import _end, _merge, _start_next


def _deliver(gate, text="words", **request):
    return asyncio.run(gate.deliver(
        DeliveryRequest(session_id=SID, priority="p3", content=text, **request), context=_context(),
    )).turn_id


HARNESS = {"source": "harness", "author": "harness", "message_type": "harness"}


def test_only_a_new_message_of_a_person_opens_a_question(managers):
    gate, _, engine, _, _ = managers
    letter = _deliver(gate, **HARNESS)
    assert not gate.person_began_turn(letter)
    assert not gate.person_began_turn("no-such-turn")
    with engine.begin() as conn:
        _accept(conn, letter)
    # His message joins the running Turn: that Turn was still opened by the letter.
    _merge(gate, "me too", harness=False)
    with engine.connect() as conn:
        joined, = [row for row in store.deliveries_for_turn(conn, letter) if row["turn_role"] == "steer"]
        assert store.sent_by_person(conn, joined) and not store.person_began_turn(conn, letter)
        # Opened together, one message of a person is enough.
        batch = [*store.initial_deliveries_for_turn(conn, letter), joined]
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(store, "initial_deliveries_for_turn", lambda *_args: batch)
            assert store.person_began_turn(conn, letter)


def test_a_message_that_a_turns_end_sent_again_is_no_new_one(managers):
    gate, _, engine, _, _ = managers
    # What he does on a page of ours arrives as a Harness input with the page's name.
    turn = _deliver(gate, **HARNESS, author_name=next(iter(SHOW_TRIGGER_KIND.values())))
    assert gate.person_began_turn(turn)
    with engine.begin() as conn:
        _accept(conn, turn)
        _end(conn, turn, kind="network", notice=False)
        carried = _start_next(conn)
        row, = store.initial_deliveries_for_turn(conn, carried)
        assert store.sent_by_person(conn, row) and not store.person_began_turn(conn, carried)


def test_an_emoji_opens_no_question(managers):
    gate, _, engine, _, _ = managers
    turn, _ = asyncio.run(_activate(gate))
    assert gate.person_began_turn(turn)
    with engine.begin() as conn:
        row, = store.initial_deliveries_for_turn(conn, turn)
        payload = store.execution_delivery_payload(conn, row)
        payload["metadata"] = {**(payload.get("metadata") or {}), "reaction": 1}
        assert store.sent_by_person(conn, row, payload=payload)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(store, "execution_delivery_payload", lambda *_args: payload)
        assert not gate.person_began_turn(turn)


def test_a_message_from_a_room_is_a_persons(managers):
    _, _, engine, _, _ = managers
    origin = {"platform": "slack", "room": "slack::channel::C1", "channel_id": "C1", "message_id": "1.1",
              "sender_id": "U1", "sender_name": "Ann", "role": "owner", "is_reply": False, "body_chars": 5}
    with engine.begin() as conn:
        admitted = admit_room_input(conn, SID, origin, "native-1", "words", store.new_delivery_id())
        assert store.sent_by_person(conn, store.get_delivery(conn, admitted.delivery["id"]))


def test_neither_the_continuation_nor_a_press_on_retry_is_a_new_message(managers):
    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        notice, _, _ = seed_failed_notice(conn, session_id=SID, evidence=_evidence())
    trial = _claim(gate, _observe(gate))
    assert trial and not gate.person_began_turn(trial)
    _seed_session(engine, "retry")
    with engine.begin() as conn:
        other, _, _ = seed_failed_notice(conn, session_id="retry")
        retry = reserve_failure_retry(conn, other)
        assert store.sent_by_person(conn, retry)
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(store, "initial_deliveries_for_turn", lambda *_args: [retry])
            assert not store.person_began_turn(conn, "turn-retry")
