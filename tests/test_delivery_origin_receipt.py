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


@pytest.mark.parametrize("represented", [False, True])
def test_origin_survives_released_history_append_and_materialization(tmp_path, represented, monkeypatch):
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
    # An independently restored native poll names this exact Turn, Session and attempt.
    from modules.agents.opencode.caller_context import reconcile_poll_authority

    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda: engine)
    link = dict(
        target_session_id="ses_authority", logical_turn_id="turn", attempt_id="attempt", native_session_id="native"
    )
    repaired = reconcile_poll_authority({}, **link)
    assert repaired.get("AVIBE_CALLER_REMOTE") == ("1" if represented else None)
    if represented:
        assert json.loads(repaired["AVIBE_CALLER_RESOURCE_CONTEXT"]) == MEMBER
    for mismatch in (
        {"attempt_id": "other"},
        {"target_session_id": "elsewhere"},
        {"logical_turn_id": "absent"},
        {"native_session_id": "successor"},
    ):
        rejected = reconcile_poll_authority({}, **{**link, **mismatch})
        assert rejected["AVIBE_CALLER_REMOTE"] == "1" and json.loads(rejected["AVIBE_CALLER_RESOURCE_CONTEXT"]) == {}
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
