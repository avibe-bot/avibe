"""Delivery admission is the local/represented boundary, including across a downgrade."""

from __future__ import annotations

import json

import pytest

from core.delivery_authority import record_authority
from storage import message_deliveries as store
from storage.db import create_sqlite_engine
from storage.models import metadata as schema
from tests.test_message_delivery_authority import _seed_session


KEY = "resource_user_context"
MEMBER = {"sub": "caller", "vibe_instance_role": "member", "vibe_group_ids": ["a"]}
OTHER = {**MEMBER, "vibe_group_ids": ["b"]}


@pytest.mark.parametrize(
    "author,kind,source,platform,user,top,nested,expected",
    [
        ("harness", "harness", "harness", "slack", "task", None, {KEY: MEMBER}, MEMBER),
        ("harness", "harness", "harness", "avibe", None, {KEY: MEMBER}, None, MEMBER),
        ("harness", "harness", "harness", "avibe", "task", {KEY: MEMBER}, {KEY: OTHER}, {}),
        ("harness", "harness", "harness", "avibe", "task", {KEY: None}, {KEY: MEMBER}, {}),
        ("harness", "harness", "harness", "avibe", "task", None, None, None),
        ("harness", "annotation", "harness", "avibe", "event", {KEY: MEMBER}, {KEY: OTHER}, MEMBER),
        ("harness", "agent_initiated", "harness", "avibe", "remote:caller", {KEY: MEMBER}, {KEY: OTHER}, MEMBER),
        ("user", "user", "user", "avibe", "remote:caller", {KEY: {"sub": "wrong"}}, None, {}),
        ("user", "user", "user", "avibe", "workbench", None, {KEY: OTHER}, None),
        ("user", "user", "user", "slack", "remote:caller", {KEY: MEMBER}, None, None),
        ("user", "user", "user", "avibe", None, {"_memory_user_id": "remote:caller", KEY: MEMBER}, None, MEMBER),
    ],
)
def test_released_authority_requires_evidence_from_the_admitted_operation(
    author, kind, source, platform, user, top, nested, expected
):
    metadata = dict(top or {})
    if nested is not None:
        metadata["scheduled_provenance"] = {"platform_specific": {"message_metadata": nested}}
    record = {
        "platform": platform,
        "author": author,
        "source": source,
        "type": kind,
        "author_id": user,
        "metadata_json": json.dumps(metadata),
    }
    assert record_authority(record).snapshot == expected


@pytest.mark.parametrize("top", [{}, {KEY: MEMBER}])
@pytest.mark.parametrize("broken", [None, {"platform_specific": []}, {"platform_specific": {"message_metadata": ""}}])
def test_released_scheduler_does_not_ignore_a_damaged_container(top, broken):
    record = {"platform": "slack", "author": "harness", "source": "harness", "type": "harness"}
    assert record_authority({**record, "metadata_json": json.dumps(top)}).snapshot == top.get(KEY)
    assert record_authority({**record, "metadata_json": json.dumps({**top, "scheduled_provenance": broken})}).snapshot == {}
    assert record_authority({**record, "metadata_json": ""}).snapshot == {}


def test_lifecycle_append_preserves_refused_admission(tmp_path):
    """Recording a retry hold may append an event, but cannot repair its authority envelope."""
    from core.delivery_authority import REFUSED

    engine = create_sqlite_engine(tmp_path / "history.sqlite")
    schema.create_all(engine)
    with engine.begin() as conn:
        _seed_session(conn)
        queued = store.enqueue_queued(conn, scope_id=None, session_id="ses_authority", text="fixture")
        row = store.get_delivery(conn, queued["id"])
        original = json.loads(row["delivery_history_json"])
        # A missing version is representable on the released schema. Other
        # invalid versions can be rejected by SQLite before any append.
        original.pop("version")
        original["extension"] = "keep"
        damaged = store.cas_delivery(conn, row["id"], expected_version=row["version"], expected_states=("queued",),
                                     values={"delivery_history_json": json.dumps(original)})
        assert store.execution_authority(conn, damaged) == REFUSED
        hold = {"kind": "start", "outcome": "not_written", "receipt": {"requires_explicit_retry": True}}
        after = store.cas_delivery(conn, row["id"], expected_version=damaged["version"], expected_states=("queued",),
                                   values={}, history_event=hold)
        saved = json.loads(after["delivery_history_json"])
        assert {**saved, "events": saved["events"][:-1]} == original
        assert store.requires_explicit_start_retry(after)
        assert store.execution_authority(conn, store.get_delivery(conn, row["id"])) == REFUSED
    engine.dispose()


@pytest.mark.parametrize("version", [False, 2])
def test_history_codec_never_rewrites_an_unrecognized_version(version):
    prior = {"version": version, "events": [{"kind": "submitted"}], "other": 3}
    result = json.loads(store._append_history_value(json.dumps(prior), {"kind": "queued"}))
    assert type(result["version"]) is type(version) and result["version"] == version
    assert {**result, "events": result["events"][:-1]} == prior


def test_restart_checks_all_accepted_members_in_order_including_single_steer(tmp_path):
    from storage.models import messages

    engine = create_sqlite_engine(tmp_path / "merged.sqlite")
    schema.create_all(engine)
    session = "ses_authority"
    with engine.begin() as conn:
        _seed_session(conn)
        def submit(key):
            return store.insert_delivery(conn, delivery_id=key, session_id=session, priority="p3", state="queued",
                snapshot=store.message_snapshot(scope_id=None, session_id=session, platform="avibe", author="harness",
                    source="harness", message_type="harness", text=key, metadata={KEY: MEMBER}), dispatch_text=key)
        inputs = [submit(key) for key in ("a", "b", "c")]
        store.claim_start_batch(conn, turn_id="turn", session_id=session, backend="vibey", deliveries=inputs,
                                dispatch_text="a b c")
        turn = store.get_turn(conn, "turn")
        assert store.bind_native_start(conn, "turn", expected_version=turn["version"], runtime_key="run",
                                       runtime_turn_id="native", native_turn_id="vibey:native:1")
        assert len(store.materialize_start_acceptance(conn, turn_id="turn", evidence={"kind": "native_start"})) == 3
        steer = submit("d")
        assert store.open_steer_attempt(conn, "d", expected_version=steer["version"], turn_id="turn",
                                        attempt_id="steer", expected_native_turn_id="vibey:native:1")
        assert store.materialize_acceptance(conn, delivery_id="d", expected_attempt_id="steer", turn_id="turn",
                                            evidence={"kind": "steer"})
    with engine.begin() as conn:
        turn = store.get_turn(conn, "turn")
        assert store.turn_authority(conn, turn).snapshot == MEMBER
        assert store.execution_authority(conn, store.get_delivery(conn, "d")).snapshot == MEMBER
        second = store.get_delivery(conn, "b")
        assert store.execution_authority(conn, second).snapshot == MEMBER
        message = store.message_for_delivery(conn, second)
        metadata = json.loads(message["metadata_json"])
        for changed in (["a", "b"], ["a", "c", "b"], ["a", "b", "d"]):
            conn.execute(messages.update().where(messages.c.id == "a").values(
                metadata_json=json.dumps({**metadata, "merged_delivery_ids": changed})))
            assert store.turn_authority(conn, turn).snapshot == {}
            assert store.execution_authority(conn, second).snapshot == {}
    engine.dispose()


@pytest.mark.parametrize("represented", [False, True])
def test_origin_survives_released_history_append_and_materialization(tmp_path, represented):
    engine = create_sqlite_engine(tmp_path / "receipt.sqlite")
    schema.create_all(engine)
    with engine.begin() as conn:
        _seed_session(conn)
        row = store.insert_delivery(
            conn,
            delivery_id="input",
            session_id="ses_authority",
            priority="p3",
            state="queued",
            snapshot=store.message_snapshot(
                scope_id=None,
                session_id="ses_authority",
                platform="avibe",
                author="harness",
                source="harness",
                message_type="harness",
                text="test",
                metadata={KEY: MEMBER} if represented else {},
            ),
            dispatch_text="test",
            history_event={"kind": "failure_retry_admission"},
        )
        # A released appender rebuilds the outer v1 object, but keeps each existing event.
        events = json.loads(row["delivery_history_json"])["events"]
        assert events[0]["authority_origin"] == ("represented" if represented else "local")
        history = json.dumps({"version": 1, "events": [*events, {"kind": "released_append"}]})
        row = store.cas_delivery(
            conn,
            row["id"],
            expected_version=row["version"],
            expected_states=("queued",),
            values={"delivery_history_json": history},
        )
        assert store.execution_authority(conn, row).snapshot == (MEMBER if represented else None)
        store.claim_start_batch(
            conn,
            turn_id="turn",
            session_id="ses_authority",
            backend="opencode",
            deliveries=[row],
            dispatch_text="test",
            attempt_id="attempt",
        )
        turn = store.get_turn(conn, "turn")
        assert store.bind_native_start(
            conn,
            "turn",
            expected_version=turn["version"],
            runtime_key="run",
            runtime_turn_id="native",
            native_turn_id="opencode:native:1",
        )
        assert store.materialize_start_acceptance(conn, turn_id="turn", evidence={"kind": "native_start"})
        accepted = store.get_delivery(conn, row["id"])
        assert accepted["snapshot_json"] is None
        assert store.execution_authority(conn, accepted).snapshot == (MEMBER if represented else None)
    # Restart resolves the accepted Turn, not a restored native poll's environment.
    with engine.connect() as conn:
        turn = store.get_turn(conn, "turn")
        assert store.turn_authority(conn, turn).snapshot == (MEMBER if represented else None)
    with engine.begin() as conn:
        for event in (
            {"authority_schema": 1},
            {"authority_origin": "local"},
            {"authority_schema": True, "authority_origin": "local"},
            {"authority_schema": 1, "authority_origin": "represented" if not represented else "local"},
        ):
            broken = {**accepted, "delivery_history_json": json.dumps({"version": 1, "events": [event]})}
            assert store.execution_authority(conn, broken).snapshot == {}
        if represented:
            from storage.models import messages

            conn.execute(messages.update().where(messages.c.id == accepted["message_id"]).values(metadata_json="{}"))
            assert store.execution_authority(conn, accepted).snapshot == {}
    engine.dispose()
