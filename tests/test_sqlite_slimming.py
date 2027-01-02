"""Focused contract tests for SQLite slimming, orphan index cleanup, and incremental auto_vacuum."""

from __future__ import annotations

import asyncio
import json
import threading
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select, text

from config import paths
from core.agent_core.harness.cache_detail import BASELINE_FIELDS
from core.agent_core.messages import AssistantMessage, ThinkingBlock, message_from_dict
from storage import (
    agent_events_retention,
    agent_events_service,
    agent_runtime_transcript,
    compatibility,
    db,
    importer,
    resource_access_service,
    skill_catalogs,
    skill_observability,
    sqlite_slimming,
    vault_service,
    vault_snapshots,
)
from storage.agent_transcript import SQLiteTranscriptStore
from storage.models import (
    agent_events,
    agent_sessions,
    message_deliveries,
    messages,
    session_cache_state,
    session_turns,
    skill_catalogs as skill_catalogs_table,
    state_meta,
    vault_audit,
    vault_audit_access_snapshots,
    vault_secrets,
)
from storage.vault_crypto import Sealed
from vibe import cli, runtime

_NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


@pytest.fixture
def slim_db(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    importer.reset_ensured_sqlite_state()
    db.dispose_cached_sqlite_engines()
    importer.ensure_sqlite_state()
    engine = db.create_sqlite_engine()
    yield engine, paths.get_sqlite_state_path()
    engine.dispose()
    db.dispose_cached_sqlite_engines()
    importer.reset_ensured_sqlite_state()


def _insert_session(
    conn,
    session_id: str,
    *,
    status: str = "active",
    visibility: str = "foreground",
    agent_status: str = "idle",
    last_active_at: datetime = _NOW,
    metadata: dict | None = None,
) -> None:
    stamp = _iso(last_active_at)
    conn.execute(
        agent_sessions.insert().values(
            id=session_id,
            scope_id=None,
            agent_id=None,
            agent_name="vibey",
            agent_backend="vibey",
            agent_variant="vibey",
            session_anchor=f"anchor-{session_id}",
            native_session_id=f"native-{session_id}",
            title=f"Session {session_id}",
            status=status,
            visibility=visibility,
            pinned=0,
            agent_status=agent_status,
            metadata_json=json.dumps(metadata or {}),
            created_at=stamp,
            updated_at=stamp,
            last_active_at=stamp,
        )
    )


def _response_content_json(
    *,
    thinking_sig: str | None = "S" * 512,
    redacted_sig: str | None = None,
    tool_sig: str | None = None,
    answer_text: str = "answer text",
    cache: dict | None = None,
) -> str:
    blocks: list[dict] = []
    if thinking_sig is not None:
        blocks.append({"type": "thinking", "text": "chain of thought", "signature": thinking_sig})
    if redacted_sig is not None:
        blocks.append({"type": "thinking", "text": "", "signature": redacted_sig, "redacted": True})
    if tool_sig is not None:
        blocks.append(
            {
                "type": "tool_call",
                "id": "call_1",
                "name": "read",
                "arguments": {"path": "a.py"},
                "signature": tool_sig,
            }
        )
    blocks.append({"type": "text", "text": answer_text})
    model_payload: dict = {
        "version": 1,
        "message": {
            "role": "assistant",
            "content": blocks,
            "origin": {"provider": "anthropic", "api": "anthropic", "model": "claude-sonnet"},
            "stop_reason": "stop",
        },
    }
    if cache is not None:
        model_payload["cache"] = cache
    return json.dumps({"model": model_payload})


def _insert_message(
    conn,
    msg_id: str,
    session_id: str,
    *,
    context_seq: int | None,
    content_json: str,
    content_text: str = "answer text",
    metadata_json: str = '{"turn_id": "t1"}',
    msg_type: str = "result",
    created_at: datetime = _NOW,
) -> None:
    stamp = _iso(created_at)
    conn.execute(
        messages.insert().values(
            id=msg_id,
            scope_id=None,
            session_id=session_id,
            platform="avibe",
            author="agent",
            type=msg_type,
            source="agent",
            content_text=content_text,
            content_json=content_json,
            metadata_json=metadata_json,
            created_at=stamp,
            updated_at=stamp,
            context_seq=context_seq,
        )
    )


def _insert_compaction(
    conn,
    event_id: str,
    session_id: str,
    *,
    context_seq: int,
    first_kept_seq: int,
    summary: str = "Compacted summary of earlier turns.",
    mode: str = "normal",
    metadata: dict | None = None,
) -> None:
    payload = {
        "version": 1,
        "mode": mode,
        "reason": "threshold",
        "summary": summary,
        "checkpoint": "checkpoint text",
        "state": ["state line"],
        "first_kept_seq": first_kept_seq,
        "summarized_to_seq": max(first_kept_seq - 1, 0),
        "files_read": [],
        "files_read_omitted": False,
        "files_modified": [],
        "files_modified_omitted": False,
        "skills": [],
        "skills_omitted": False,
        "tokens_before": 10000,
        "tokens_after_estimate": 1500,
        "threshold": 8000,
        "kept_inputs": [],
    }
    stamp = _iso(_NOW)
    conn.execute(
        agent_events.insert().values(
            id=event_id,
            scope_id=None,
            session_id=session_id,
            platform="avibe",
            event_type="context_compaction",
            visibility="context",
            context_seq=context_seq,
            content_text=summary,
            content_json=json.dumps(payload),
            metadata_json=json.dumps(metadata or {}),
            created_at=stamp,
            updated_at=stamp,
        )
    )


def _cache_record(*, started_at: float, context_seq: int, provider: str = "anthropic", model: str = "claude-sonnet"):
    return {
        "version": 1,
        "started_at": started_at,
        "provider": provider,
        "protocol": "anthropic",
        "model": model,
        "source_id": "src_12345678",
        "via_hub": False,
        "route": "r" * 64,
        "route_hashes": ["h" * 64 for _ in range(9)],
        "prefix": [["sys", 0, 128], ["u1", 1, 512]],
        "tool_hashes": {"read": "t" * 64, "write": "u" * 64},
        "context_seq": context_seq,
        "lifetime_s": 300,
        "input_tokens": 1200,
        "causes": [],
        "writes_by_ttl": {},
        "cache_write_basis": "reported",
    }


def _insert_active_turn(conn, sid, mid, stamp=_NOW):
    conn.execute(message_deliveries.insert().values(
        id="deliv_live", session_id=sid, message_id=mid, priority="p1", state="accepted",
        snapshot_sha256="0" * 64, dispatch_sha256="0" * 64, turn_id="turn_live", turn_role="initial",
        turn_position=0, submitted_at=_iso(stamp), updated_at=_iso(stamp), materialized_at=_iso(stamp),
    ))
    conn.execute(session_turns.insert().values(
        id="turn_live", session_id=sid, initial_delivery_id="deliv_live", state="active", backend="vibey",
        start_attempt_id="att_1", start_receipt_outcome="accepted", dispatch_text="go", dispatch_sha256="0" * 64,
        created_at=_iso(stamp), updated_at=_iso(stamp),
    ))


def test_pass_a_strips_dead_thinking_signatures_and_preserves_live_and_redacted(slim_db) -> None:
    engine, _ = slim_db
    stale_at = _NOW - timedelta(days=45)
    recent_at = _NOW - timedelta(days=5)

    with engine.begin() as conn:
        # 1. Active foreground session with clean compaction at seq=10, first_kept_seq=6.
        _insert_session(conn, "ses_compacted", status="active", visibility="foreground", last_active_at=recent_at)
        _insert_message(
            conn,
            "m_pre",
            "ses_compacted",
            context_seq=2,
            content_json=_response_content_json(
                thinking_sig="SIG_PRE_" + "a" * 400,
                redacted_sig="REDACTED_MUST_STAY_" + "r" * 100,
                tool_sig="TOOL_SIG_MUST_STAY",
            ),
        )
        _insert_message(
            conn,
            "m_kept_window",
            "ses_compacted",
            context_seq=6,
            content_json=_response_content_json(thinking_sig="SIG_KEPT_" + "b" * 400),
        )
        _insert_compaction(conn, "ev_cmp", "ses_compacted", context_seq=10, first_kept_seq=6)
        _insert_message(
            conn,
            "m_post",
            "ses_compacted",
            context_seq=11,
            content_json=_response_content_json(thinking_sig="SIG_POST_" + "c" * 400),
        )

        # 2. Archived session -> all messages stripped.
        _insert_session(conn, "ses_archived", status="archived", visibility="foreground", last_active_at=recent_at)
        _insert_message(
            conn,
            "m_arch",
            "ses_archived",
            context_seq=1,
            content_json=_response_content_json(thinking_sig="SIG_ARCH_" + "d" * 400),
        )

        # 3. Stale background session without open turns -> stripped.
        _insert_session(conn, "ses_stale_bg", status="active", visibility="background", last_active_at=stale_at)
        _insert_message(
            conn,
            "m_stale_bg",
            "ses_stale_bg",
            context_seq=1,
            content_json=_response_content_json(thinking_sig="SIG_STALE_BG_" + "e" * 400),
        )

        # 4. Stale background session WITH an open active turn -> preserved!
        _insert_session(conn, "ses_stale_open", status="active", visibility="background", last_active_at=stale_at)
        _insert_message(
            conn,
            "m_stale_open",
            "ses_stale_open",
            context_seq=1,
            content_json=_response_content_json(thinking_sig="SIG_OPEN_TURN_" + "f" * 400),
        )
        _insert_active_turn(conn, "ses_stale_open", "m_stale_open", stale_at)

        # 5. Recent background session -> preserved.
        _insert_session(conn, "ses_recent_bg", status="active", visibility="background", last_active_at=recent_at)
        _insert_message(
            conn,
            "m_recent_bg",
            "ses_recent_bg",
            context_seq=1,
            content_json=_response_content_json(thinking_sig="SIG_RECENT_BG_" + "g" * 400),
        )

        # 6. Archived parent inherited by an active uncompacted fork child -> protected!
        _insert_session(conn, "ses_fork_parent", status="archived", visibility="foreground", last_active_at=stale_at)
        _insert_message(
            conn,
            "m_fork_parent",
            "ses_fork_parent",
            context_seq=3,
            content_json=_response_content_json(thinking_sig="SIG_FORK_PARENT_" + "h" * 400),
        )
        _insert_session(
            conn,
            "ses_fork_child",
            status="active",
            visibility="foreground",
            last_active_at=recent_at,
            metadata={"fork_source_session_id": "ses_fork_parent", "fork_source_context_seq": 5},
        )

        # 7. Compacted active session with an in-flight running turn -> skipped until settled!
        _insert_session(
            conn,
            "ses_compacted_running",
            status="active",
            visibility="foreground",
            agent_status="running",
            last_active_at=recent_at,
        )
        _insert_message(
            conn,
            "m_running_pre",
            "ses_compacted_running",
            context_seq=2,
            content_json=_response_content_json(thinking_sig="SIG_RUNNING_PRE_" + "j" * 400),
        )
        _insert_compaction(conn, "ev_cmp_run", "ses_compacted_running", context_seq=6, first_kept_seq=5)

    # A restored durable owner vetoes non-idle work on battery, not on AC.
    scheduled = sqlite_slimming.run_scheduled_online_slim(
        engine, policy=agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False), now=_NOW,
        on_battery=True,
    )
    assert scheduled["status"] == "busy"
    with engine.connect() as conn:
        assert sqlite_slimming.get_last_run(conn) is None
        assert sqlite_slimming._read_meta(conn, sqlite_slimming.SLIM_LEASE_KEY) is None

    plan = sqlite_slimming.plan_slim(engine, inactive_background_days=30, now=_NOW)
    assert plan["categories"]["thinking_signatures"]["eligible_rows"] == 3
    assert plan["categories"]["thinking_signatures"]["eligible_sessions"] == 3
    assert plan["categories"]["thinking_signatures"]["reclaimable_bytes"] > 1000

    res = sqlite_slimming.run_slim(engine, inactive_background_days=30, compact=False, now=_NOW)
    assert res["status"] == "ok"
    assert res["categories"]["thinking_signatures"]["modified_rows"] == 3
    assert res["categories"]["thinking_signatures"]["saved_bytes"] > 1000

    with engine.connect() as conn:
        rows = {
            row["id"]: row
            for row in conn.execute(
                select(messages.c.id, messages.c.content_json, messages.c.content_text, messages.c.metadata_json, messages.c.context_seq)
            ).mappings()
        }

        # Pre-compaction row: non-redacted thinking signature stripped, redacted & tool_call signatures kept.
        pre_payload = json.loads(rows["m_pre"]["content_json"])
        pre_msg = message_from_dict(pre_payload["model"]["message"])
        assert isinstance(pre_msg, AssistantMessage)
        thinking_blocks = [b for b in pre_msg.content if isinstance(b, ThinkingBlock)]
        assert len(thinking_blocks) == 2
        normal_tb = next(b for b in thinking_blocks if not b.redacted)
        redacted_tb = next(b for b in thinking_blocks if b.redacted)
        assert normal_tb.signature is None
        assert normal_tb.text == "chain of thought"
        assert redacted_tb.signature == "REDACTED_MUST_STAY_" + "r" * 100
        assert pre_msg.tool_calls[0].signature == "TOOL_SIG_MUST_STAY"
        assert rows["m_pre"]["content_text"] == "answer text"
        assert rows["m_pre"]["metadata_json"] == '{"turn_id": "t1"}'
        assert rows["m_pre"]["context_seq"] == 2

        # Compaction event untouched and runtime transcript round-trips cleanly.
        cmp_row = conn.execute(select(agent_events).where(agent_events.c.id == "ev_cmp")).mappings().one()
        assert json.loads(cmp_row["content_json"])["summary"] == "Compacted summary of earlier turns."
        transcript, _pubs = agent_runtime_transcript.read_runtime(conn, "ses_compacted")
        assert any(e.row_id == "m_post" for e in transcript.entries)

        # Kept window, post-compaction, open-turn stale bg, recent bg, fork parent, and running compacted session preserved!
        for preserved_id in ("m_kept_window", "m_post", "m_stale_open", "m_recent_bg", "m_fork_parent", "m_running_pre"):
            parsed = message_from_dict(json.loads(rows[preserved_id]["content_json"])["model"]["message"])
            tbs = [b for b in parsed.content if isinstance(b, ThinkingBlock)]
            assert tbs[0].signature is not None, preserved_id

        # Archived and stale background stripped cleanly and round-trip through message_from_dict.
        for stripped_id in ("m_arch", "m_stale_bg"):
            parsed = message_from_dict(json.loads(rows[stripped_id]["content_json"])["model"]["message"])
            tbs = [b for b in parsed.content if isinstance(b, ThinkingBlock)]
            assert tbs[0].signature is None, stripped_id

    # Idempotent second run modifies 0 rows.
    second = sqlite_slimming.run_slim(engine, inactive_background_days=30, compact=False, now=_NOW)
    assert second["status"] == "ok"
    assert second["modified_rows"] == 0
    assert second["saved_bytes"] == 0


def test_pass_b_backfills_cache_skills_and_vault_audit_cleanly(slim_db) -> None:
    engine, _ = slim_db
    with engine.begin() as conn:
        # Hold DB at epoch 3 (the currently proven compact-writer boundary on master).
        conn.execute(
            state_meta.update()
            .where(state_meta.c.key == compatibility.COMPATIBILITY_EPOCH_KEY)
            .values(value_json="3")
        )
        _insert_session(conn, "ses_cache", status="active", visibility="foreground", last_active_at=_NOW)
        older_cache = _cache_record(started_at=1000.0, context_seq=1)
        newer_cache = _cache_record(started_at=2000.0, context_seq=2)
        newer_cache["prefix"] = [["sys", 0, 128], ["u1", 1, 512], ["u2", 2, 1024]]

        # Insert newer first and older second (IDs ordered so older is visited after newer!)
        # to prove session_cache._upsert timestamp-guard preserves the newer record.
        _insert_message(
            conn,
            "m_1_newer",
            "ses_cache",
            context_seq=2,
            content_json=_response_content_json(thinking_sig=None, cache=newer_cache),
        )
        _insert_message(
            conn,
            "m_2_older",
            "ses_cache",
            context_seq=1,
            content_json=_response_content_json(thinking_sig=None, cache=older_cache),
        )

        # Inline skill.catalog_result trace event.
        catalog_entries = [
            {"name": f"skill-{i}", "description": f"Detailed description for skill {i} " * 5}
            for i in range(10)
        ]
        conn.execute(
            agent_events.insert().values(
                id="ev_skill_1",
                scope_id=None,
                session_id="ses_cache",
                platform="avibe",
                event_type="skill.catalog_result",
                visibility="trace",
                content_text=None,
                content_json=json.dumps({"entries": catalog_entries, "source": "local"}),
                metadata_json="{}",
                created_at=_iso(_NOW),
                updated_at=_iso(_NOW),
            )
        )

        # Inline vault_audit proxied row with v1 ACL snapshot.
        vault_service.create_secret(conn, name="API_KEY", sealed=Sealed("ct", "nonce", "wrap"))
        secret_id = conn.execute(select(vault_secrets.c.id).where(vault_secrets.c.name == "API_KEY")).scalar_one()
        resource_access_service.ensure_resource_policy(
            conn,
            resource_kind="vault_secret",
            resource_id=secret_id,
            organization_id="org",
            owner_user_id="owner-user",
            access_level="public",
            group_ids=[],
            policy_revision=1,
            last_applied_control_plane_revision=1,
        )
        public_snapshot = vault_service._build_audit_access_snapshot(conn, ["API_KEY"])
        private_snapshot = deepcopy(public_snapshot)
        private_snapshot["resources"][0]["policy"]["access_level"] = "private"

        conn.execute(
            vault_audit.insert(),
            [
                {
                    "id": "vau_public",
                    "ts": _iso(_NOW),
                    "event": "proxied",
                    "secret_name": "API_KEY",
                    "requester": '{"session_id":"ses_cache"}',
                    "delivery": json.dumps(
                        {"host": "api.example.test", "status": 200, "_resource_access_snapshot": public_snapshot}
                    ),
                    "request_id": "req_1",
                    "grant_id": "gr_1",
                },
                {
                    "id": "vau_private",
                    "ts": _iso(_NOW),
                    "event": "proxied",
                    "secret_name": "API_KEY",
                    "requester": '{"session_id":"ses_cache"}',
                    "delivery": json.dumps(
                        {"host": "api.example.test", "status": 200, "_resource_access_snapshot": private_snapshot}
                    ),
                    "request_id": "req_2",
                    "grant_id": "gr_2",
                },
            ],
        )

    plan = sqlite_slimming.plan_slim(engine, now=_NOW)
    assert plan["compact_backfill_eligible"] is True
    assert plan["categories"]["cache_baselines"]["eligible_rows"] == 2
    assert plan["categories"]["skill_catalogs"]["eligible_rows"] == 1
    assert plan["categories"]["vault_audit_snapshots"]["eligible_rows"] == 2

    res = sqlite_slimming.run_slim(engine, compact=False, now=_NOW)
    assert res["status"] == "ok"
    assert res["categories"]["cache_baselines"]["modified_rows"] == 2
    assert res["categories"]["skill_catalogs"]["modified_rows"] == 1
    assert res["categories"]["vault_audit_snapshots"]["modified_rows"] == 2

    # 1. Verify model.cache BASELINE_FIELDS stripped & latest preserved in session_cache_state.
    with engine.connect() as conn:
        for mid in ("m_1_newer", "m_2_older"):
            raw = conn.execute(select(messages.c.content_json).where(messages.c.id == mid)).scalar_one()
            cache_dict = json.loads(raw)["model"]["cache"]
            assert not (BASELINE_FIELDS & set(cache_dict))
        stored_cache = json.loads(
            conn.execute(
                select(session_cache_state.c.record_json).where(session_cache_state.c.session_id == "ses_cache")
            ).scalar_one()
        )
        assert stored_cache == newer_cache

    store = SQLiteTranscriptStore(engine)
    attempts = asyncio.run(store.load_cache_attempts("ses_cache"))
    assert len(attempts) == 1
    assert attempts[0]["started_at"] == 2000.0
    assert attempts[0]["prefix"] == newer_cache["prefix"]

    # 2. Verify skill.catalog_result converted to entries_ref, readable, and GC trigger cleans up on DELETE.
    with engine.connect() as conn:
        ev_row = dict(conn.execute(select(agent_events).where(agent_events.c.id == "ev_skill_1")).mappings().one())
        ev_body = json.loads(ev_row["content_json"])
        assert "entries" not in ev_body
        assert "entries_ref" in ev_body
        hydrated = json.loads(skill_catalogs.read_content(conn, ev_row))
        assert hydrated["entries"] == catalog_entries
        assert len(conn.execute(select(skill_catalogs_table)).all()) == 1
        # Observability reader also works over the compacted event.
        assert skill_observability.status(conn) is not None

    with engine.begin() as conn:
        conn.execute(agent_events.delete().where(agent_events.c.id == "ev_skill_1"))
    with engine.connect() as conn:
        assert conn.execute(select(skill_catalogs_table)).all() == []

    # 3. Verify vault_audit proxied snapshots interned & ACLs match for non-remote member vs private policy.
    with engine.begin() as conn:
        # Even after the live secret is deleted, historical ACL snapshots resolve via ref.
        vault_service.delete_secret(conn, "API_KEY")

    with engine.connect() as conn:
        audit_rows = {
            row["id"]: dict(row)
            for row in conn.execute(select(vault_audit).where(vault_audit.c.event == "proxied")).mappings()
        }
        assert len(conn.execute(select(vault_audit_access_snapshots)).all()) == 2
        assert "ref" in json.loads(audit_rows["vau_public"]["delivery"])["_resource_access_snapshot"]
        assert "ref" in json.loads(audit_rows["vau_private"]["delivery"])["_resource_access_snapshot"]
        assert audit_rows["vau_public"]["request_id"] == "req_1"
        assert audit_rows["vau_public"]["grant_id"] == "gr_1"

        member_ctx = resource_access_service.ResourceUserContext(
            subject="reader",
            organization_id="org",
            organization_member_id="member-1",
            organization_role="member",
            instance_role="member",
            is_remote=False,
            instance_access_source="organization_group",
        )
        visible = {
            row["id"]: row
            for row in vault_service.list_audit(conn, secret_name="API_KEY", user_context=member_ctx)
            if row["event"] == "proxied"
        }
        assert set(visible) == {"vau_public", "vau_private"}
        assert "_resource_access_snapshot" not in json.dumps(visible)
        assert json.loads(visible["vau_public"]["delivery"]) == {"host": "api.example.test", "status": 200}

    # Idempotent second run.
    second = sqlite_slimming.run_slim(engine, compact=False, now=_NOW)
    assert second["modified_rows"] == 0


def test_pass_b_skips_cleanly_on_pre_epoch_3_db(slim_db) -> None:
    engine, _ = slim_db
    with engine.begin() as conn:
        conn.execute(
            state_meta.update()
            .where(state_meta.c.key == compatibility.COMPATIBILITY_EPOCH_KEY)
            .values(value_json="2")
        )
        _insert_session(conn, "ses_ep2", status="archived", last_active_at=_NOW)
        _insert_message(
            conn,
            "m_ep2",
            "ses_ep2",
            context_seq=1,
            content_json=_response_content_json(
                thinking_sig="SIG_" + "x" * 300,
                cache=_cache_record(started_at=1000.0, context_seq=1),
            ),
        )

    plan = sqlite_slimming.plan_slim(engine, now=_NOW)
    assert plan["compact_backfill_eligible"] is False
    assert plan["categories"]["cache_baselines"]["eligible_rows"] == 0
    assert plan["categories"]["thinking_signatures"]["eligible_rows"] == 1

    res = sqlite_slimming.run_slim(engine, compact=False, now=_NOW)
    assert res["status"] == "ok"
    assert res["compact_backfill_eligible"] is False
    assert res["categories"]["thinking_signatures"]["modified_rows"] == 1
    assert res["categories"]["cache_baselines"]["modified_rows"] == 0
    with engine.connect() as conn:
        raw = conn.execute(select(messages.c.content_json).where(messages.c.id == "m_ep2")).scalar_one()
        assert "prefix" in json.loads(raw)["model"]["cache"]


def test_batch_budget_cancellation_and_lease_contention(slim_db) -> None:
    engine, _ = slim_db
    with engine.begin() as conn:
        _insert_session(conn, "ses_batch", status="archived", last_active_at=_NOW)
        for i in range(5):
            _insert_message(
                conn,
                f"m_batch_{i}",
                "ses_batch",
                context_seq=i + 1,
                content_json=_response_content_json(thinking_sig=f"SIG_{i}_" + "z" * 300),
            )

    # Pre-cancelled run modifies 0 rows.
    cancel = threading.Event()
    cancel.set()
    cancelled = sqlite_slimming.run_slim(engine, batch_rows=2, cancel_event=cancel, now=_NOW)
    assert cancelled["status"] == "cancelled"
    assert cancelled["modified_rows"] == 0

    # Active lease blocks concurrent runner.
    with engine.begin() as conn:
        held_token = sqlite_slimming.try_acquire_lease(conn, now=_NOW)
    assert held_token is not None
    busy = sqlite_slimming.run_slim(engine, now=_NOW)
    assert busy["status"] == "busy"
    with engine.begin() as conn:
        sqlite_slimming.release_lease(conn, held_token)

    # max_batches=1 with batch_rows=2 processes exactly 2 rows and reports truncated=True.
    partial = sqlite_slimming.run_slim(engine, batch_rows=2, max_batches=1, now=_NOW)
    assert partial["status"] == "ok"
    assert partial["batches"] == 1
    assert partial["modified_rows"] == 2
    assert partial["truncated"] is True

    # Remaining 3 rows finish on follow-up run.
    rest = sqlite_slimming.run_slim(engine, batch_rows=2, now=_NOW)
    assert rest["status"] == "ok"
    assert rest["modified_rows"] == 3
    assert rest["truncated"] is False


def _set_legacy_auto_vacuum_none(engine) -> None:
    """Convert a fresh INCREMENTAL DB into a legacy auto_vacuum=NONE (0) DB."""
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql("PRAGMA auto_vacuum = NONE")
        conn.exec_driver_sql("VACUUM")
        assert int(conn.exec_driver_sql("PRAGMA auto_vacuum").scalar() or 0) == 0


def test_offline_compact_drops_only_orphan_indexes_enables_incremental_and_shrinks_online(slim_db) -> None:
    engine, db_path = slim_db
    _set_legacy_auto_vacuum_none(engine)
    with engine.begin() as conn:
        # Rename orphans can survive on both tables in a pre-0126 home.
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_background_runs_session_created ON agent_runs (session_id, created_at)"
        )
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_background_runs_task_created ON agent_runs (definition_id, created_at)"
        )
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_background_runs_status ON agent_runs (status)"
        )
        conn.exec_driver_sql(
            "CREATE INDEX ix_background_tasks_type_enabled ON run_definitions (definition_type, enabled)"
        )
        conn.exec_driver_sql("CREATE INDEX ix_background_tasks_session ON run_definitions (session_id)")
        conn.exec_driver_sql("CREATE INDEX ix_background_tasks_updated ON run_definitions (updated_at)")
        _insert_session(conn, "ses_big", status="archived", last_active_at=_NOW)
        for i in range(60):
            _insert_message(
                conn,
                f"m_big_{i}",
                "ses_big",
                context_seq=i + 1,
                content_json=_response_content_json(thinking_sig=f"S{i}_" + "X" * 8000),
            )

    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
        assert int(conn.exec_driver_sql("PRAGMA auto_vacuum").scalar() or 0) == 0
    size_before_compact = db_path.stat().st_size

    plan = sqlite_slimming.plan_slim(engine, now=_NOW)
    assert plan["auto_vacuum"] == 0
    expected = [
        "ix_background_runs_session_created", "ix_background_runs_status", "ix_background_runs_task_created",
        "ix_background_tasks_session", "ix_background_tasks_type_enabled", "ix_background_tasks_updated",
    ]
    assert plan["orphan_legacy_indexes"] == expected

    res = sqlite_slimming.run_slim(
        engine,
        compact=True,
        free_space_margin_bytes=0,
        now=_NOW,
    )
    assert res["status"] == "ok"
    assert res["categories"]["thinking_signatures"]["modified_rows"] == 60
    comp = res["compaction"]
    assert comp["status"] == "vacuumed"
    assert comp["auto_vacuum_before"] == 0
    assert comp["auto_vacuum_after"] == 2
    assert comp["auto_vacuum_mode"] == "INCREMENTAL"
    assert comp["dropped_indexes"] == expected
    assert comp["reclaimed_bytes"] > 0
    assert db_path.stat().st_size < size_before_compact

    with engine.connect() as conn:
        indexes = {
            row[0]
            for row in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
        }
        assert indexes.isdisjoint(expected)
        assert "ix_messages_session_created_id" in indexes
        assert int(conn.exec_driver_sql("PRAGMA auto_vacuum").scalar() or 0) == 2

    # Now grow the DB again with old trace events and prove online retention + incremental_vacuum
    # shrinks the SQLite file size on disk WITHOUT an offline VACUUM!
    old_ts = _iso(_NOW - timedelta(days=90))
    with engine.begin() as conn:
        for i in range(80):
            agent_events_service.append(
                conn,
                scope_id=None,
                session_id=None,
                platform="avibe",
                event_type="tool_call",
                text=f"trace-{i}-" + "Q" * 6000,
                visibility="trace",
            )
        conn.execute(agent_events.update().where(agent_events.c.event_type == "tool_call").values(created_at=old_ts))
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
    size_after_growth = db_path.stat().st_size

    ret = agent_events_retention.run_once(engine, retention_days=30, force=True, compact=False, now=_NOW)
    assert ret["status"] == "ok"
    assert ret["deleted_rows"] == 80
    assert ret["incremental_reclaimed_pages"] > 0
    assert db_path.stat().st_size < size_after_growth


def test_orphan_cleanup_checks_each_owner_and_estimates_its_own_rows(slim_db) -> None:
    engine, _ = slim_db
    with engine.begin() as conn:
        # Simulate two right names on the wrong tables, and a modern pre-0126 index.
        conn.exec_driver_sql("CREATE INDEX ix_background_tasks_session ON agent_runs (session_id)")
        conn.exec_driver_sql("CREATE INDEX ix_background_runs_status ON run_definitions (enabled)")
        conn.exec_driver_sql("CREATE INDEX ix_run_definitions_session ON run_definitions (session_id)")
        conn.exec_driver_sql("CREATE INDEX ix_background_tasks_updated ON run_definitions (updated_at)")
        conn.exec_driver_sql(
            "INSERT INTO run_definitions (rowid, id, definition_type, enabled, created_at, updated_at, metadata_json) "
            "VALUES (1, 'a', 'watch', 1, '1', '1', '{}'), (10000, 'b', 'watch', 1, '2', '2', '{}')"
        )
    plan = sqlite_slimming.plan_slim(engine, now=_NOW)
    assert plan["orphan_legacy_indexes"] == ["ix_background_tasks_updated"]
    assert plan["legacy_indexes_bytes"] > 65536  # Not the one-page minimum for empty agent_runs.
    result = sqlite_slimming.run_slim(engine, compact=True, free_space_margin_bytes=0, now=_NOW)
    assert result["compaction"]["dropped_indexes"] == ["ix_background_tasks_updated"]
    with engine.connect() as conn:
        assert {"ix_background_tasks_session", "ix_background_runs_status", "ix_run_definitions_session"} <= (
            sqlite_slimming._existing_indexes(conn)
        )


def test_retention_maybe_compact_also_upgrades_auto_vacuum_to_incremental(slim_db) -> None:
    engine, _ = slim_db
    _set_legacy_auto_vacuum_none(engine)
    old_ts = _iso(_NOW - timedelta(days=90))
    with engine.begin() as conn:
        for i in range(40):
            agent_events_service.append(
                conn,
                scope_id=None,
                session_id=None,
                platform="avibe",
                event_type="tool_call",
                text=f"ret-{i}-" + "Z" * 4000,
                visibility="trace",
            )
        conn.execute(agent_events.update().values(created_at=old_ts))

    agent_events_retention.run_retention(engine, retention_days=30, now=_NOW)
    comp = agent_events_retention.maybe_compact(engine, min_reclaim_bytes=1, free_space_margin_bytes=0)
    assert comp["status"] == "vacuumed"
    assert comp["auto_vacuum_mode"] == "INCREMENTAL"
    with engine.connect() as conn:
        assert int(conn.exec_driver_sql("PRAGMA auto_vacuum").scalar() or 0) == 2


def test_cli_data_slim_plan_run_validation_and_compact_lock_refusal(slim_db, monkeypatch, capsys) -> None:
    engine, _ = slim_db
    with engine.begin() as conn:
        _insert_session(conn, "ses_cli", status="archived", last_active_at=_NOW)
        _insert_message(
            conn,
            "m_cli",
            "ses_cli",
            context_seq=1,
            content_json=_response_content_json(thinking_sig="SIG_CLI_" + "K" * 400),
        )

    # Validation refuses --inactive-days < 7 and --max-batches < 1 without touching DB.
    assert cli.cmd_data_slim(SimpleNamespace(run=False, compact=False, inactive_days=3, max_batches=None, json=True)) == 1
    assert "--inactive-days" in capsys.readouterr().err

    assert cli.cmd_data_slim(SimpleNamespace(run=True, compact=False, inactive_days=30, max_batches=0, json=True)) == 1
    assert "--max-batches" in capsys.readouterr().err

    # Read-only plan mode.
    assert cli.cmd_data_slim(SimpleNamespace(run=False, compact=False, inactive_days=30, max_batches=None, json=True)) == 0
    plan_payload = json.loads(capsys.readouterr().out)
    assert plan_payload["ok"] is True
    assert plan_payload["kind"] == "data_slim"
    assert plan_payload["mode"] == "plan"
    assert plan_payload["total_eligible_rows"] == 1

    # --compact refuses when offline maintenance lock cannot be acquired (service running) and mutates 0 rows.
    def unavailable():
        raise runtime.OfflineMaintenanceUnavailable("the service is running or starting")

    monkeypatch.setattr(runtime, "offline_maintenance", unavailable)
    assert cli.cmd_data_slim(SimpleNamespace(run=False, compact=True, inactive_days=30, max_batches=None, json=True)) == 1
    err = capsys.readouterr().err
    assert "omit --compact" in err
    assert sqlite_slimming.plan_slim(engine, now=_NOW)["total_eligible_rows"] == 1

    # Online --run succeeds even while offline maintenance is unavailable.
    assert cli.cmd_data_slim(SimpleNamespace(run=True, compact=False, inactive_days=30, max_batches=None, json=True)) == 0
    run_payload = json.loads(capsys.readouterr().out)
    assert run_payload["ok"] is True
    assert run_payload["status"] == "ok"
    assert run_payload["modified_rows"] == 1
    assert cli._CLI_COMMAND_FLOORS[("data", "slim")] == cli._CLI_COMMAND_FLOORS[("data", "retention")]


def test_pass_b_honors_permits_compact_writes_gate_and_skips_missing_vault_high_water(slim_db, monkeypatch) -> None:
    engine, _ = slim_db
    with engine.begin() as conn:
        conn.execute(
            state_meta.update()
            .where(state_meta.c.key == compatibility.COMPATIBILITY_EPOCH_KEY)
            .values(value_json="3")
        )
        conn.execute(state_meta.delete().where(state_meta.c.key == vault_snapshots.HIGH_WATER_KEY))
        _insert_session(conn, "ses_gate", status="active", visibility="foreground", last_active_at=_NOW)
        _insert_message(
            conn,
            "m_gate",
            "ses_gate",
            context_seq=1,
            content_json=_response_content_json(
                thinking_sig=None,
                cache=_cache_record(started_at=3000.0, context_seq=1),
            ),
        )
        conn.execute(
            vault_audit.insert().values(
                id="vau_uninit",
                ts=_iso(_NOW),
                event="proxied",
                secret_name="API_KEY",
                requester="{}",
                delivery=json.dumps(
                    {
                        "host": "example.test",
                        "_resource_access_snapshot": {"version": 1, "resources": []},
                    }
                ),
            )
        )

    # 1. Unproven writer (VERIFIED_COMPACT_WRITER_EPOCH=None) must refuse Pass B even on epoch 3!
    monkeypatch.setattr(compatibility, "VERIFIED_COMPACT_WRITER_EPOCH", None)
    blocked_plan = sqlite_slimming.plan_slim(engine, now=_NOW)
    assert blocked_plan["compact_backfill_eligible"] is False
    assert blocked_plan["categories"]["cache_baselines"]["eligible_rows"] == 0

    blocked_run = sqlite_slimming.run_slim(engine, compact=False, now=_NOW)
    assert blocked_run["compact_backfill_eligible"] is False
    assert blocked_run["categories"]["cache_baselines"]["modified_rows"] == 0

    # 2. In-transaction re-check: if permits_compact_writes flips False before flush, 0 rows mutate.
    monkeypatch.setattr(compatibility, "VERIFIED_COMPACT_WRITER_EPOCH", 3)
    original_permits = compatibility.permits_compact_writes
    with engine.begin() as conn:
        token = sqlite_slimming.try_acquire_lease(conn, now=_NOW)
    assert token is not None
    state = sqlite_slimming._RunState(batch_rows=10, max_batches=None, token=token, cancel_event=None)
    monkeypatch.setattr(compatibility, "permits_compact_writes", lambda _conn: False)
    m, s = sqlite_slimming._flush_cache_baseline_batch(engine, ["m_gate"], state)
    assert (m, s) == (0, 0)
    with engine.begin() as conn:
        sqlite_slimming.release_lease(conn, token)
    monkeypatch.setattr(compatibility, "permits_compact_writes", original_permits)

    # 3. With valid writer proof on epoch 3, cache backfill runs while missing high-water skips vault cleanly.
    plan = sqlite_slimming.plan_slim(engine, now=_NOW)
    assert plan["compact_backfill_eligible"] is True
    assert plan["categories"]["cache_baselines"]["eligible_rows"] == 1
    assert plan["categories"]["vault_audit_snapshots"]["skipped_reason"] == "vault_snapshot_high_water_uninitialized"

    res = sqlite_slimming.run_slim(engine, compact=False, now=_NOW)
    assert res["status"] == "ok"
    assert res["categories"]["cache_baselines"]["modified_rows"] == 1
    assert res["categories"]["vault_audit_snapshots"]["modified_rows"] == 0
    assert res["categories"]["vault_audit_snapshots"]["skipped_reason"] == "vault_snapshot_high_water_uninitialized"


def test_pass_a_toctou_mid_run_fork_invalidated_compaction_and_fail_closed_ancestry(slim_db) -> None:
    engine, _ = slim_db
    stale_at = _NOW - timedelta(days=45)
    recent_at = _NOW - timedelta(days=2)

    with engine.begin() as conn:
        # 1. Fail-closed ancestry: child has invalid fork_source_context_seq -> parent MUST be protected!
        _insert_session(conn, "ses_bad_parent", status="archived", visibility="foreground", last_active_at=stale_at)
        _insert_message(
            conn,
            "m_bad_parent",
            "ses_bad_parent",
            context_seq=1,
            content_json=_response_content_json(thinking_sig="SIG_BAD_PARENT_" + "a" * 300),
        )
        _insert_session(
            conn,
            "ses_bad_child",
            status="active",
            visibility="foreground",
            last_active_at=recent_at,
            metadata={"fork_source_session_id": "ses_bad_parent", "fork_source_context_seq": "corrupt"},
        )

        # 2. Target archived session for mid-run fork TOCTOU test.
        _insert_session(conn, "ses_mid_fork", status="archived", visibility="foreground", last_active_at=stale_at)
        _insert_message(
            conn,
            "m_mid_fork",
            "ses_mid_fork",
            context_seq=2,
            content_json=_response_content_json(thinking_sig="SIG_MID_FORK_" + "b" * 300),
        )

        # 3. Target archived session with a pre-existing archived fork child (unarchived mid-run).
        _insert_session(conn, "ses_unarch_parent", status="archived", visibility="foreground", last_active_at=stale_at)
        _insert_message(
            conn,
            "m_unarch_parent",
            "ses_unarch_parent",
            context_seq=2,
            content_json=_response_content_json(thinking_sig="SIG_UNARCH_PARENT_" + "d" * 300),
        )
        _insert_session(
            conn,
            "ses_unarch_child",
            status="archived",
            visibility="foreground",
            last_active_at=stale_at,
            metadata={"fork_source_session_id": "ses_unarch_parent", "fork_source_context_seq": 4},
        )

        # 4. Target compacted session for mid-run compaction invalidation TOCTOU test.
        _insert_session(conn, "ses_mid_cmp", status="active", visibility="foreground", last_active_at=recent_at)
        _insert_message(
            conn,
            "m_mid_cmp",
            "ses_mid_cmp",
            context_seq=2,
            content_json=_response_content_json(thinking_sig="SIG_MID_CMP_" + "c" * 300),
        )
        _insert_compaction(conn, "ev_mid_cmp", "ses_mid_cmp", context_seq=6, first_kept_seq=5)

    # Verify fail-closed ancestry excluded ses_bad_parent right from planning,
    # and capture the real read-snapshot ForkWatchState before mid-run changes.
    plan = sqlite_slimming.plan_slim(engine, inactive_background_days=30, now=_NOW)
    assert plan["categories"]["thinking_signatures"]["eligible_rows"] == 3
    with engine.connect() as conn:
        tables = sqlite_slimming._existing_tables(conn)
        indexes = sqlite_slimming._existing_indexes(conn)
        _rules, fork_watch = sqlite_slimming._compute_thinking_session_rules(
            conn, cutoff=_NOW - timedelta(days=30), tables=tables, indexes=indexes
        )

    # Simulate TOCTOU: after planning, BEFORE _flush_thinking_batch acquires the write lock:
    # - A new live fork child is inserted pointing to ses_mid_fork (rowid > snapshot_max_rowid).
    # - Pre-existing archived fork child ses_unarch_child is unarchived (watched PK).
    # - ev_mid_cmp becomes invalid (empty non-reset summary).
    with engine.begin() as conn:
        _insert_session(
            conn,
            "ses_new_child",
            status="active",
            visibility="foreground",
            last_active_at=recent_at,
            metadata={"fork_source_session_id": "ses_mid_fork", "fork_source_context_seq": 4},
        )
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == "ses_unarch_child")
            .values(status="active", last_active_at=_iso(recent_at))
        )
        bad_cmp = json.loads(
            conn.execute(select(agent_events.c.content_json).where(agent_events.c.id == "ev_mid_cmp")).scalar_one()
        )
        bad_cmp["summary"] = ""
        conn.execute(
            agent_events.update()
            .where(agent_events.c.id == "ev_mid_cmp")
            .values(content_json=json.dumps(bad_cmp))
        )
        token = sqlite_slimming.try_acquire_lease(conn, now=_NOW)

    assert token is not None
    state = sqlite_slimming._RunState(batch_rows=10, max_batches=None, token=token, cancel_event=None)
    m, s, invalidated = sqlite_slimming._flush_thinking_batch(
        engine,
        [
            ("m_mid_fork", "ses_mid_fork", True, None),
            ("m_unarch_parent", "ses_unarch_parent", True, None),
            ("m_mid_cmp", "ses_mid_cmp", False, 5),
        ],
        state,
        cutoff=_NOW - timedelta(days=30),
        tables=tables,
        indexes=indexes,
        fork_watch=fork_watch,
    )
    with engine.begin() as conn:
        sqlite_slimming.release_lease(conn, token)
    assert (m, s, invalidated) == (0, 0, False)

    # All 4 rows must still retain their thinking signatures.
    with engine.connect() as conn:
        for mid in ("m_bad_parent", "m_mid_fork", "m_unarch_parent", "m_mid_cmp"):
            raw = conn.execute(select(messages.c.content_json).where(messages.c.id == mid)).scalar_one()
            parsed = message_from_dict(json.loads(raw)["model"]["message"])
            tbs = [b for b in parsed.content if isinstance(b, ThinkingBlock)]
            assert tbs[0].signature is not None, mid


def test_pass_a_detects_max_rowid_deletion_and_rowid_reuse_by_new_fork(slim_db) -> None:
    engine, _ = slim_db
    stale_at = _NOW - timedelta(days=45)
    recent_at = _NOW - timedelta(days=1)

    with engine.begin() as conn:
        _insert_session(conn, "ses_target_bg", status="active", visibility="background", last_active_at=stale_at)
        _insert_message(
            conn,
            "m_target_bg",
            "ses_target_bg",
            context_seq=1,
            content_json=_response_content_json(thinking_sig="SIG_TARGET_BG_" + "t" * 300),
        )
        _insert_session(conn, "ses_unrelated_arch", status="archived", visibility="foreground", last_active_at=stale_at)
        _insert_message(
            conn,
            "m_unrelated_arch",
            "ses_unrelated_arch",
            context_seq=1,
            content_json=_response_content_json(thinking_sig="SIG_UNRELATED_" + "u" * 300),
        )
        # Inserted last -> holds the highest rowid sentinel in agent_sessions.
        _insert_session(conn, "ses_highest_ephemeral", status="active", visibility="foreground", last_active_at=recent_at)

    with engine.connect() as conn:
        tables = sqlite_slimming._existing_tables(conn)
        indexes = sqlite_slimming._existing_indexes(conn)
        rules, stale_watch = sqlite_slimming._compute_thinking_session_rules(
            conn, cutoff=_NOW - timedelta(days=30), tables=tables, indexes=indexes
        )
    assert stale_watch.sentinel_id == "ses_highest_ephemeral"

    # Physically delete the highest-rowid session, then insert a live fork of ses_target_bg:
    # SQLite reuses the deleted maximum rowid (<= snapshot_max_rowid)!
    with engine.begin() as conn:
        conn.execute(agent_sessions.delete().where(agent_sessions.c.id == "ses_highest_ephemeral"))
        _insert_session(
            conn,
            "ses_reused_fork_child",
            status="active",
            visibility="foreground",
            last_active_at=recent_at,
            metadata={"fork_source_session_id": "ses_target_bg", "fork_source_context_seq": 2},
        )
        reused_rowid = int(
            conn.exec_driver_sql(
                "SELECT rowid FROM agent_sessions WHERE id = 'ses_reused_fork_child'"
            ).scalar_one()
        )
        assert reused_rowid <= stale_watch.snapshot_max_rowid
        token = sqlite_slimming.try_acquire_lease(conn, now=_NOW)

    assert token is not None
    state = sqlite_slimming._RunState(batch_rows=10, max_batches=None, token=token, cancel_event=None)
    # 1. Direct batch flush detects sentinel loss with 0 mutations and reports invalidated=True.
    m, s, invalidated = sqlite_slimming._flush_thinking_batch(
        engine,
        [("m_target_bg", "ses_target_bg", True, None)],
        state,
        cutoff=_NOW - timedelta(days=30),
        tables=tables,
        indexes=indexes,
        fork_watch=stale_watch,
    )
    assert (m, s, invalidated) == (0, 0, True)

    # 2. Full _run_pass_a_thinking starting from stale_watch refreshes outside the write lock,
    # preserves ses_target_bg (now protected by ses_reused_fork_child), and strips ses_unrelated_arch.
    res = sqlite_slimming._run_pass_a_thinking(
        engine,
        rules,
        state,
        cutoff=_NOW - timedelta(days=30),
        tables=tables,
        indexes=indexes,
        fork_watch=stale_watch,
    )
    with engine.begin() as conn:
        sqlite_slimming.release_lease(conn, token)
    assert res["modified_rows"] == 1
    with engine.connect() as conn:
        target_raw = conn.execute(select(messages.c.content_json).where(messages.c.id == "m_target_bg")).scalar_one()
        target_tbs = [
            b for b in message_from_dict(json.loads(target_raw)["model"]["message"]).content
            if isinstance(b, ThinkingBlock)
        ]
        assert target_tbs[0].signature is not None

        unrel_raw = conn.execute(select(messages.c.content_json).where(messages.c.id == "m_unrelated_arch")).scalar_one()
        unrel_tbs = [
            b for b in message_from_dict(json.loads(unrel_raw)["model"]["message"]).content
            if isinstance(b, ThinkingBlock)
        ]
        assert unrel_tbs[0].signature is None


def test_pass_b2_skips_non_shrinking_empty_catalogs_and_rejects_nan() -> None:
    # Empty entries list would grow if replaced with a 64-char sha256 entries_ref.
    assert sqlite_slimming._prepare_skill_catalog_compaction(json.dumps({"entries": []})) is None
    # Non-JSON NaN values must be rejected cleanly via allow_nan=False.
    assert sqlite_slimming._prepare_skill_catalog_compaction('{"entries": [{"score": NaN, "pad": "' + "x" * 200 + '"}]}') is None


def test_offline_compact_defers_on_low_disk_without_dropping_orphan_indexes(slim_db) -> None:
    engine, _ = slim_db
    _set_legacy_auto_vacuum_none(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_background_runs_status ON agent_runs (status)"
        )

    res = sqlite_slimming.run_slim(
        engine,
        compact=True,
        disk_usage=lambda _path: SimpleNamespace(free=1024),
        now=_NOW,
    )
    assert res["status"] == "ok"
    assert res["compaction"]["status"] == "deferred"
    assert res["compaction"]["reason"] == "insufficient_free_space"
    assert res["compaction"]["dropped_indexes"] == []
    with engine.connect() as conn:
        assert "ix_background_runs_status" in sqlite_slimming._orphan_legacy_indexes_present(conn)
        assert int(conn.exec_driver_sql("PRAGMA auto_vacuum").scalar() or 0) == 0


def test_incremental_vacuum_steps_full_page_budget_and_scale_query_plans(slim_db) -> None:
    engine, _ = slim_db
    # 1. Pin EXPLAIN QUERY PLAN for every production slimming scan (14 GB scale safety).
    with engine.connect() as conn:
        for index_name, predicate in sqlite_slimming._OPEN_TURN_QUERIES:
            batch_plan = [
                str(row[3])
                for row in conn.exec_driver_sql(
                    f"EXPLAIN QUERY PLAN SELECT session_id FROM session_turns "
                    f"INDEXED BY {index_name} WHERE {predicate} AND session_id IN ('s1', 's2')"
                ).fetchall()
            ]
            assert any("SEARCH session_turns USING" in step and index_name in step for step in batch_plan), batch_plan
            assert not any("TEMP B-TREE" in step for step in batch_plan), batch_plan

            all_plan = [
                str(row[3])
                for row in conn.exec_driver_sql(
                    f"EXPLAIN QUERY PLAN SELECT session_id FROM session_turns "
                    f"INDEXED BY {index_name} WHERE {predicate}"
                ).fetchall()
            ]
            assert any(index_name in step for step in all_plan), all_plan

        pass_a_pre = [
            str(row[3])
            for row in conn.execute(
                text("EXPLAIN QUERY PLAN " + sqlite_slimming._PASS_A_PRE_COMPACTION_SQL),
                {"sid": "s1", "before_seq": 100, "last_seq": 0, "limit": 2000},
            ).fetchall()
        ]
        assert any("uq_messages_session_context_seq" in step for step in pass_a_pre), pass_a_pre
        assert not any("TEMP B-TREE" in step for step in pass_a_pre), pass_a_pre

        pass_a_all = [
            str(row[3])
            for row in conn.execute(
                text("EXPLAIN QUERY PLAN " + sqlite_slimming._PASS_A_STRIP_ALL_SQL),
                {"sid": "s1", "last_created": "", "last_id": "", "limit": 2000},
            ).fetchall()
        ]
        assert any("ix_messages_session_created_id" in step and "(created_at,id)>(?,?)" in step for step in pass_a_all), pass_a_all
        assert not any("TEMP B-TREE" in step for step in pass_a_all), pass_a_all

        pass_b1 = [
            str(row[3])
            for row in conn.execute(
                text("EXPLAIN QUERY PLAN " + sqlite_slimming._PASS_B1_CACHE_ROWID_SQL),
                {"lo": 0, "hi": 5000},
            ).fetchall()
        ]
        assert any("INTEGER PRIMARY KEY (rowid>? AND rowid<?)" in step for step in pass_b1), pass_b1
        assert not any("TEMP B-TREE" in step for step in pass_b1), pass_b1

        pass_b2 = [
            str(row[3])
            for row in conn.execute(
                text("EXPLAIN QUERY PLAN " + sqlite_slimming._PASS_B2_SKILL_CATALOG_SQL),
                {"last_created": "", "last_id": "", "limit": 2000},
            ).fetchall()
        ]
        assert any("ix_agent_events_skill_created_id" in step and "(created_at,id)>(?,?)" in step for step in pass_b2), pass_b2
        assert not any("TEMP B-TREE" in step for step in pass_b2), pass_b2

        pass_b2_bounded = [
            str(row[3])
            for row in conn.execute(
                text("EXPLAIN QUERY PLAN " + sqlite_slimming._PASS_B2_SKILL_CATALOG_BOUNDED_SQL),
                {
                    "last_created": "",
                    "last_id": "",
                    "cutoff": _iso(_NOW - timedelta(days=7)),
                    "limit": 2000,
                },
            ).fetchall()
        ]
        assert any(
            "ix_agent_events_skill_created_id" in step
            and "(created_at,id)>(?,?)" in step
            and "created_at<?" in step
            for step in pass_b2_bounded
        ), pass_b2_bounded
        assert not any("TEMP B-TREE" in step for step in pass_b2_bounded), pass_b2_bounded

        pass_b3 = [
            str(row[3])
            for row in conn.execute(
                text("EXPLAIN QUERY PLAN " + sqlite_slimming._PASS_B3_VAULT_ROWID_SQL),
                {"lo": 0, "hi": 5000},
            ).fetchall()
        ]
        assert any("INTEGER PRIMARY KEY (rowid>? AND rowid<?)" in step for step in pass_b3), pass_b3
        assert not any("TEMP B-TREE" in step for step in pass_b3), pass_b3

        new_sessions_plan = [
            str(row[3])
            for row in conn.execute(
                text("EXPLAIN QUERY PLAN " + sqlite_slimming._NEW_SESSIONS_SINCE_ROWID_SQL),
                {"snapshot_max_rowid": 10},
            ).fetchall()
        ]
        assert any("INTEGER PRIMARY KEY (rowid>?)" in step for step in new_sessions_plan), new_sessions_plan
        assert not any("TEMP B-TREE" in step for step in new_sessions_plan), new_sessions_plan

        sentinel_plan = [
            str(row[3])
            for row in conn.execute(
                text("EXPLAIN QUERY PLAN " + sqlite_slimming._SESSION_SENTINEL_BY_ROWID_SQL),
                {"snapshot_max_rowid": 10},
            ).fetchall()
        ]
        assert any("INTEGER PRIMARY KEY (rowid=?)" in step for step in sentinel_plan), sentinel_plan
        assert not any("TEMP B-TREE" in step for step in sentinel_plan), sentinel_plan

        session_page_plan = [
            str(row[3])
            for row in conn.execute(
                text("EXPLAIN QUERY PLAN " + sqlite_slimming._PASS_A_SESSION_PAGE_SQL),
                {"last_id": "", "limit": 50},
            ).fetchall()
        ]
        assert any("SEARCH agent_sessions USING INDEX" in step and "id>?" in step for step in session_page_plan), (
            session_page_plan
        )
        assert not any("TEMP B-TREE" in step for step in session_page_plan), session_page_plan

        fork_rowid_plan = [
            str(row[3])
            for row in conn.execute(
                text("EXPLAIN QUERY PLAN " + sqlite_slimming._FORK_SESSIONS_ROWID_SQL),
                {"lo": 0, "hi": 5000},
            ).fetchall()
        ]
        assert any("INTEGER PRIMARY KEY (rowid>? AND rowid<?)" in step for step in fork_rowid_plan), fork_rowid_plan
        assert not any("TEMP B-TREE" in step for step in fork_rowid_plan), fork_rowid_plan

        latest_msg_plan = [
            str(row[3])
            for row in conn.execute(
                text("EXPLAIN QUERY PLAN " + sqlite_slimming._PASS_A_LATEST_MSG_CREATED_SQL),
                {"sid": "s1"},
            ).fetchall()
        ]
        assert any(
            "COVERING INDEX ix_messages_session_created_id" in step for step in latest_msg_plan
        ), latest_msg_plan
        assert not any("TEMP B-TREE" in step for step in latest_msg_plan), latest_msg_plan

    # Verify Pass B3 SQL skips already-ref'd vault_audit rows directly in SQL.
    with engine.begin() as conn:
        conn.execute(
            vault_audit.insert().values(
                id="vau_already_ref",
                ts=_iso(_NOW),
                event="proxied",
                secret_name="K",
                requester="{}",
                delivery=json.dumps({"host": "h", "_resource_access_snapshot": {"ref": 1}}),
            )
        )
    with engine.connect() as conn:
        assert list(sqlite_slimming._iter_vault_audit_candidates(conn)) == []

    # 2. Brand-new DBs already default to INCREMENTAL (2): allocate >100 free pages
    # without any offline VACUUM, and verify a single run_incremental_vacuum(max_pages=50)
    # reclaims all 50 pages (not just 1).
    with engine.connect() as conn:
        assert int(conn.exec_driver_sql("PRAGMA auto_vacuum").scalar() or 0) == 2

    with engine.begin() as conn:
        for i in range(150):
            agent_events_service.append(
                conn,
                scope_id=None,
                session_id=None,
                platform="avibe",
                event_type="tool_call",
                text=f"inc-{i}-" + "V" * 4000,
                visibility="trace",
            )
    with engine.begin() as conn:
        conn.execute(agent_events.delete().where(agent_events.c.event_type == "tool_call"))

    with engine.connect() as conn:
        freelist_before = int(conn.exec_driver_sql("PRAGMA freelist_count").scalar() or 0)
    assert freelist_before >= 100

    inc = sqlite_slimming.run_incremental_vacuum(engine, max_pages=50)
    assert inc["status"] == "reclaimed"
    assert inc["reclaimed_pages"] == 50
    assert inc["freelist_after"] == freelist_before - 50


def test_fresh_databases_default_to_incremental_and_shrink_online_without_vacuum(
    tmp_path: Path, monkeypatch
) -> None:
    # 1. Brand-new DB created via ensure_sqlite_state / run_migrations starts with INCREMENTAL (2).
    home = tmp_path / "fresh-home"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    importer.reset_ensured_sqlite_state()
    db.dispose_cached_sqlite_engines()
    importer.ensure_sqlite_state()
    db_path = paths.get_sqlite_state_path()
    engine = db.create_sqlite_engine(db_path)
    try:
        with engine.connect() as conn:
            assert int(conn.exec_driver_sql("PRAGMA auto_vacuum").scalar() or 0) == 2

        # Grow the DB with archived thinking signatures and prove online slimming +
        # incremental_vacuum shrinks the SQLite file on disk with ZERO offline VACUUM.
        with engine.begin() as conn:
            _insert_session(conn, "ses_fresh_inc", status="archived", last_active_at=_NOW)
            for i in range(60):
                _insert_message(
                    conn,
                    f"m_fresh_{i}",
                    "ses_fresh_inc",
                    context_seq=i + 1,
                    content_json=_response_content_json(thinking_sig=f"F{i}_" + "X" * 8000),
                )
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
        size_after_growth = db_path.stat().st_size

        def _forbid_offline_compact(*args, **kwargs):
            pytest.fail("online slimming must never run offline VACUUM")

        monkeypatch.setattr(sqlite_slimming, "_offline_compact", _forbid_offline_compact)
        res = sqlite_slimming.run_slim(engine, compact=False, now=_NOW)
        assert res["status"] == "ok"
        assert res["modified_rows"] == 60
        assert res["compaction"]["status"] == "not_attempted"
        assert res["incremental_reclaimed_pages"] > 0
        assert db_path.stat().st_size < size_after_growth
    finally:
        engine.dispose()
        db.dispose_cached_sqlite_engines()
        importer.reset_ensured_sqlite_state()

    # 2. Brand-new DB created directly via create_sqlite_engine (missing or 0-byte) also gets INCREMENTAL (2).
    for name, precreate_empty in (("direct_new.sqlite", False), ("direct_empty.sqlite", True)):
        direct_path = tmp_path / name
        if precreate_empty:
            direct_path.touch()
            assert direct_path.stat().st_size == 0
        direct_engine = db.create_sqlite_engine(direct_path)
        try:
            with direct_engine.begin() as conn:
                conn.exec_driver_sql("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
                conn.exec_driver_sql("INSERT INTO t (body) VALUES ('hello')")
            with direct_engine.connect() as conn:
                assert int(conn.exec_driver_sql("PRAGMA auto_vacuum").scalar() or 0) == 2
        finally:
            direct_engine.dispose()


def test_existing_auto_vacuum_none_db_left_untouched_on_open_and_readonly(slim_db) -> None:
    from storage import migrations

    engine, db_path = slim_db
    _set_legacy_auto_vacuum_none(engine)
    engine.dispose()
    db.dispose_cached_sqlite_engines()

    # Re-running migrations on an already-populated auto_vacuum=0 DB must not touch auto_vacuum.
    migrations.run_migrations(db_path)

    # Opening writable and read-only engines on an existing populated DB must leave auto_vacuum=0 untouched.
    rw_engine = db.create_sqlite_engine(db_path)
    ro_engine = db.create_sqlite_engine(db_path, read_only=True)
    try:
        with rw_engine.connect() as conn:
            assert int(conn.exec_driver_sql("PRAGMA page_count").scalar() or 0) > 0
            assert int(conn.exec_driver_sql("PRAGMA auto_vacuum").scalar() or 0) == 0
        with ro_engine.connect() as conn:
            assert int(conn.exec_driver_sql("PRAGMA query_only").scalar() or 0) == 1
            assert int(conn.exec_driver_sql("PRAGMA auto_vacuum").scalar() or 0) == 0
    finally:
        rw_engine.dispose()
        ro_engine.dispose()


def test_run_scheduled_online_slim_fail_closed_throttle_and_bounded_budget(slim_db, monkeypatch) -> None:
    engine, _ = slim_db
    policy_cls = agent_events_retention.RetentionPolicy

    with engine.begin() as conn:
        # 20-day-old background session (must stay intact when policy.days=7 because floor is 30).
        _insert_session(
            conn,
            "ses_bg_20d",
            status="active",
            visibility="background",
            last_active_at=_NOW - timedelta(days=20),
        )
        _insert_message(
            conn,
            "m_bg_20d",
            "ses_bg_20d",
            context_seq=1,
            content_json=_response_content_json(thinking_sig="KEEP20_" + "A" * 500),
        )
        # 45-day-old background session (eligible when effective inactive_background_days=30,
        # preserved when policy.days=60).
        _insert_session(
            conn,
            "ses_bg_45d",
            status="active",
            visibility="background",
            last_active_at=_NOW - timedelta(days=45),
        )
        _insert_message(
            conn,
            "m_bg_45d",
            "ses_bg_45d",
            context_seq=1,
            content_json=_response_content_json(thinking_sig="SLIM45_" + "B" * 500),
        )

    def _forbid_offline_compact(*args, **kwargs):
        pytest.fail("scheduled online slimming must never run offline VACUUM")

    monkeypatch.setattr(sqlite_slimming, "_offline_compact", _forbid_offline_compact)

    # 1. Fail-closed checks: None, disabled, recovered, malformed days, pre-cancelled.
    assert sqlite_slimming.run_scheduled_online_slim(engine, policy=None, now=_NOW) == {
        "status": "disabled",
        "reason": "policy_unavailable",
    }
    assert sqlite_slimming.run_scheduled_online_slim(
        engine, policy=policy_cls(enabled=False, days=30, recovered=False), now=_NOW
    ) == {"status": "disabled", "reason": "policy_disabled"}
    assert sqlite_slimming.run_scheduled_online_slim(
        engine, policy=policy_cls(enabled=True, days=30, recovered=True), now=_NOW
    ) == {"status": "disabled", "reason": "policy_recovered"}
    for bad_days in ("30", 0, -5, True, 1_000_000):
        assert sqlite_slimming.run_scheduled_online_slim(
            engine,
            policy=SimpleNamespace(enabled=True, days=bad_days, recovered=False),
            now=_NOW,
        ) == {"status": "disabled", "reason": "invalid_policy_days"}

    cancelled = threading.Event()
    cancelled.set()
    assert sqlite_slimming.run_scheduled_online_slim(
        engine,
        policy=policy_cls(enabled=True, days=30, recovered=False),
        now=_NOW,
        cancel_event=cancelled,
    ) == {"status": "cancelled"}

    with engine.connect() as conn:
        assert sqlite_slimming.get_last_run(conn) is None
        assert "SLIM45_" in conn.execute(select(messages.c.content_json).where(messages.c.id == "m_bg_45d")).scalar_one()

    # 2. policy.days=60 -> inactive_background_days=60, so 45-day-old session stays untouched,
    # marker is written, and a repeat within 24h is throttled.
    first = sqlite_slimming.run_scheduled_online_slim(
        engine,
        policy=policy_cls(enabled=True, days=60, recovered=False),
        now=_NOW,
        max_batches=10,
    )
    assert first["status"] == "ok"
    assert first["inactive_background_days"] == 60
    assert first["modified_rows"] == 0
    assert first["compaction"]["status"] == "not_attempted"

    throttled = sqlite_slimming.run_scheduled_online_slim(
        engine,
        policy=policy_cls(enabled=True, days=7, recovered=False),
        now=_NOW + timedelta(hours=23),
        max_batches=10,
    )
    assert throttled["status"] == "throttled"
    assert throttled["last_run"] is not None

    # 3. After 24h with policy.days=7 -> effective inactive_background_days=max(30, 7)=30:
    # 45-day-old background session IS slimmed while 20-day-old stays intact!
    next_day = _NOW + timedelta(hours=24, minutes=1)
    second = sqlite_slimming.run_scheduled_online_slim(
        engine,
        policy=policy_cls(enabled=True, days=7, recovered=False),
        now=next_day,
        max_batches=10,
    )
    assert second["status"] == "ok"
    assert second["inactive_background_days"] == 30
    assert second["modified_rows"] == 1
    with engine.connect() as conn:
        assert "KEEP20_" in conn.execute(select(messages.c.content_json).where(messages.c.id == "m_bg_20d")).scalar_one()
        assert "SLIM45_" not in conn.execute(select(messages.c.content_json).where(messages.c.id == "m_bg_45d")).scalar_one()

    # 4. Bounded budget: max_batches caps work per scheduled run and records truncated=True.
    with engine.begin() as conn:
        _insert_session(conn, "ses_budget", status="archived", last_active_at=_NOW)
        for i in range(5):
            _insert_message(
                conn,
                f"m_budget_{i}",
                "ses_budget",
                context_seq=i + 1,
                content_json=_response_content_json(thinking_sig=f"BUDGET{i}_" + "C" * 500),
            )
    day_three = next_day + timedelta(hours=24, minutes=5)
    real_run_slim = sqlite_slimming.run_slim

    def _small_batch_run_slim(eng, **kwargs):
        kwargs["batch_rows"] = 2
        return real_run_slim(eng, **kwargs)

    monkeypatch.setattr(sqlite_slimming, "run_slim", _small_batch_run_slim)
    bounded = sqlite_slimming.run_scheduled_online_slim(
        engine,
        policy=policy_cls(enabled=True, days=30, recovered=False),
        now=day_three,
        max_batches=1,
    )
    assert bounded["status"] == "ok"
    assert bounded["batches"] == 1
    assert bounded["modified_rows"] == 2
    assert bounded["truncated"] is True
    monkeypatch.setattr(sqlite_slimming, "run_slim", real_run_slim)

    # 5. TOCTOU race: if another runner writes the marker right before lease acquisition,
    # the post-lease recheck throttles cleanly and releases the lease.
    day_four = day_three + timedelta(hours=24, minutes=5)
    real_acquire = sqlite_slimming.try_acquire_lease

    def _acquire_after_peer_finished(conn, *, now=None, **kwargs):
        sqlite_slimming._write_meta(
            conn,
            sqlite_slimming.SLIM_MARKER_KEY,
            {"finished_at": _iso(day_four - timedelta(minutes=1))},
            now=day_four - timedelta(minutes=1),
        )
        return real_acquire(conn, now=now, **kwargs)

    monkeypatch.setattr(sqlite_slimming, "try_acquire_lease", _acquire_after_peer_finished)
    raced = sqlite_slimming.run_scheduled_online_slim(
        engine,
        policy=policy_cls(enabled=True, days=30, recovered=False),
        now=day_four,
    )
    assert raced["status"] == "throttled"
    with engine.connect() as conn:
        assert sqlite_slimming._read_meta(conn, sqlite_slimming.SLIM_LEASE_KEY) is None


def test_idle_slices_advance_inside_a_session_and_preserve_context(slim_db, monkeypatch) -> None:
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=7, recovered=False)
    body = _response_content_json(thinking_sig="strip", redacted_sig="keep", tool_sig="keep tool")
    expected = json.loads(body)
    del expected["model"]["message"]["content"][0]["signature"]
    with engine.begin() as conn:
        _insert_session(conn, "a", status="archived")
        for i in range(35):
            _insert_message(conn, f"m{i:02}", "a", context_seq=i + 1, content_json=body, content_text="original")
        for sid in ("pointed", "returned", "source"):
            _insert_session(conn, sid, status="archived")
            _insert_message(conn, sid, sid, context_seq=1, content_json=body)
        conn.exec_driver_sql("INSERT INTO restore_points VALUES ('p','pointed','v','manual','',?)", (_iso(_NOW),))
        conn.exec_driver_sql("INSERT INTO context_roots(session_id,source_id,version_id,event_id) "
                             "VALUES ('returned','source','v','e')")

    def forbid_vacuum(*args, **kwargs):
        pytest.fail("the idle worker must not run vacuum work")

    monkeypatch.setattr(sqlite_slimming, "run_incremental_vacuum", forbid_vacuum)
    now = _NOW
    for end in ("m15", "m31"):
        result = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=now, max_batches=1)
        assert result["status"] == "ok" and result["truncated"]
        assert result["modified_rows"] == 16
        with engine.connect() as conn:
            # Still matches the SQL LIKE filter because of the redacted signature.
            assert sqlite_slimming._load_cursor(conn)["pass_a"]["msg_last_id"] == end
        assert sqlite_slimming.run_scheduled_online_slim(
            engine, policy=policy, now=now + timedelta(seconds=30)
        )["status"] == "throttled"
        now += timedelta(seconds=61)
    result = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=now)
    assert not result["truncated"] and result["modified_rows"] == 3
    assert result["batches"] == 1  # No empty writer for points, roots or frozen sources.
    assert sqlite_slimming.run_scheduled_online_slim(
        engine, policy=policy, now=now + timedelta(hours=23)
    )["status"] == "throttled"
    with engine.connect() as conn:
        for sid, raw, plain in conn.execute(select(messages.c.session_id, messages.c.content_json, messages.c.content_text)):
            if sid == "a":
                assert json.loads(raw) == expected and plain == "original"
            else:
                assert raw == body


@pytest.mark.parametrize("slow_step", ["_fetch_thinking_chunk", "_advance_resumable_fork_watch"])
def test_slow_pass_a_read_still_advances_and_scan_only_finish_keeps_totals(slim_db, monkeypatch, slow_step) -> None:
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)
    with engine.begin() as conn:
        _insert_session(conn, "a", status="archived")
        for i in range(16):
            _insert_message(conn, f"m{i:02}", "a", context_seq=i + 1, content_json=_response_content_json())

    clock = 0.0
    read = getattr(sqlite_slimming, slow_step)

    def slow_read(*args, **kwargs):
        nonlocal clock
        page = read(*args, **kwargs)
        clock += 4  # longer than the entire scheduled slice
        return page

    with monkeypatch.context() as patch:
        patch.setattr(sqlite_slimming, "time", SimpleNamespace(monotonic=lambda: clock))
        patch.setattr(sqlite_slimming, slow_step, slow_read)
        first = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW)
    assert first["truncated"] and first["modified_rows"] == 16 and first["saved_bytes"] > 0
    with engine.connect() as conn:
        assert sqlite_slimming._load_cursor(conn)["pass_a"]["msg_last_id"] == "m15"

    later = _NOW + timedelta(minutes=2)
    last = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=later)
    assert not last["truncated"] and last["modified_rows"] == last["saved_bytes"] == 0
    with engine.connect() as conn:
        marker = sqlite_slimming.get_last_run(conn)
        assert marker["modified_rows"] == 16 and marker["saved_bytes"] == first["saved_bytes"]
    next_day = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=later + timedelta(hours=25))
    assert next_day["last_run"]["modified_rows"] == next_day["last_run"]["saved_bytes"] == 0


def test_slow_scheduled_transaction_reduces_next_batch_and_keeps_cursor(slim_db, monkeypatch) -> None:
    """A slow write should shrink subsequent transactions, not lose a page."""
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)
    with engine.begin() as conn:
        _insert_session(conn, "a", status="active")
        for seq in range(1, 28):
            _insert_message(conn, f"m{seq}", "a", context_seq=seq, content_json=_response_content_json())
        _insert_compaction(conn, "cmp", "a", context_seq=28, first_kept_seq=27)

    elapsed = 0.0
    sizes = []
    current = 0

    def count_updates(conn, cursor, statement, parameters, context, executemany):
        nonlocal elapsed, current
        if statement.startswith("UPDATE messages SET"):
            current += 1
            if not sizes:
                elapsed += 0.0035  # 56ms for the first transaction, without a real sleep

    def record_size(conn):
        nonlocal current
        if current:
            sizes.append(current)
            current = 0

    monkeypatch.setattr(sqlite_slimming, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=lambda _: None))
    event.listen(engine, "after_cursor_execute", count_updates)
    event.listen(engine, "commit", record_size)
    try:
        result = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW, max_batches=2)
        assert result["truncated"] and sizes == [16, 8]
        with engine.connect() as conn:
            assert sqlite_slimming._load_cursor(conn)["pass_a"]["msg_last_seq"] == 24
        resumed = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW + timedelta(minutes=2))
        assert not resumed["truncated"] and sizes == [16, 8, 2]
        with engine.connect() as conn:
            assert "signature" in conn.execute(select(messages.c.content_json).where(messages.c.id == "m27")).scalar_one()
    finally:
        event.remove(engine, "after_cursor_execute", count_updates)
        event.remove(engine, "commit", record_size)


@pytest.mark.parametrize("interrupt", ["admission", "cancel", "between_batches"])
def test_idle_slim_yields_to_work_without_a_completion_marker(slim_db, monkeypatch, interrupt) -> None:
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)
    with engine.begin() as conn:
        _insert_session(conn, "archived", status="archived")
        for i in range(20):
            _insert_message(conn, f"m{i:02}", "archived", context_seq=i + 1, content_json=_response_content_json())

    active = threading.Event()
    cancel = threading.Event()

    def run():
        return sqlite_slimming.run_scheduled_online_slim(
            engine, policy=policy, now=_NOW, should_stop=active.is_set, cancel_event=cancel,
        )

    writes = []

    def on_write(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE messages SET"):
            writes.append(statement)
            if interrupt == "cancel":
                cancel.set()
            elif interrupt == "admission":
                active.set()

    def on_finish(conn):
        if writes:
            if interrupt == "between_batches":
                active.set()
            # The activity signal is now set. Even a one-step progress handler
            # must no longer interrupt SQLite during commit or rollback.
            conn.connection.driver_connection.execute("SELECT 1").fetchone()

    monkeypatch.setattr(sqlite_slimming, "_PROGRESS_HANDLER_VM_STEPS", 1)
    event.listen(engine, "after_cursor_execute", on_write)
    event.listen(engine, "commit", on_finish)
    event.listen(engine, "rollback", on_finish)
    try:
        active.set()
        assert run()["status"] == "cancelled"
        assert not writes
        active.clear()
        assert run()["status"] == "cancelled"
    finally:
        event.remove(engine, "after_cursor_execute", on_write)
        event.remove(engine, "commit", on_finish)
        event.remove(engine, "rollback", on_finish)
    assert len(writes) == (16 if interrupt == "between_batches" else 1)
    with engine.connect() as conn:
        assert sqlite_slimming.get_last_run(conn) is None
        assert sqlite_slimming._read_meta(conn, sqlite_slimming.SLIM_LEASE_KEY) is None
    # A partial transaction rolls back; a completed one stays done. Neither
    # case leaves a lock, a progress handler or a daily throttle behind.
    cancel.clear()
    active.clear()
    assert run()["modified_rows"] == (4 if interrupt == "between_batches" else 20)


def test_idle_slim_busy_writer_yields_once_and_restores_pool_timeout(slim_db) -> None:
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)
    waits = []
    returned = []

    def on_begin(conn, cursor, statement, parameters, context, executemany):
        if statement == "BEGIN IMMEDIATE":
            waits.append(cursor.connection.execute("PRAGMA busy_timeout").fetchone()[0])

    def on_return(raw, record):
        returned.append(raw.execute("PRAGMA busy_timeout").fetchone()[0])

    with engine.begin() as writer:
        writer.exec_driver_sql("BEGIN IMMEDIATE")
        event.listen(engine, "before_cursor_execute", on_begin)
        event.listen(engine, "checkin", on_return)
        try:
            result = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW)
        finally:
            event.remove(engine, "before_cursor_execute", on_begin)
            event.remove(engine, "checkin", on_return)
        assert result["status"] == "busy"
        assert waits == [0]
        assert returned and set(returned) == {db.SQLITE_BUSY_TIMEOUT_MS}
        assert sqlite_slimming.get_last_run(writer) is None
    assert sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW)["status"] == "ok"


def test_idle_slim_busy_after_first_batch_keeps_committed_rows(slim_db, monkeypatch) -> None:
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)
    with engine.begin() as conn:
        _insert_session(conn, "a", status="archived")
        for i in range(17):
            _insert_message(conn, f"m{i:02}", "a", context_seq=i + 1, content_json=_response_content_json())

    # Take the actual writer slot in the unlocked pause before the second batch.
    with engine.connect() as writer, monkeypatch.context() as patch:
        patch.setattr(sqlite_slimming, "time", SimpleNamespace(
            monotonic=sqlite_slimming.time.monotonic, sleep=lambda _: writer.exec_driver_sql("BEGIN IMMEDIATE"),
        ))
        result = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW)
        assert result["status"] == "ok" and result["truncated"] and result["batches"] == 1
        assert result["modified_rows"] == 16
        original = len(_response_content_json().encode())
        updated = writer.execute(select(messages.c.content_json).where(messages.c.id == "m00")).scalar_one()
        assert result["saved_bytes"] == 16 * (original - len(updated.encode()))
        assert sqlite_slimming._load_cursor(writer)["pass_a"]["msg_last_id"] == "m15"
        assert sqlite_slimming._read_meta(writer, sqlite_slimming.SLIM_DAILY_BUDGET_KEY)["bytes"] == 16 * original
        assert sqlite_slimming.get_last_run(writer) is None
        remaining = writer.execute(select(messages.c.id).where(messages.c.content_json.contains("signature"))).scalars().all()
        assert remaining == ["m16"]
    resumed = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW + timedelta(seconds=61))
    assert resumed["modified_rows"] == 1 and not resumed["truncated"]
    assert resumed["last_run"]["modified_rows"] == 17
    assert resumed["last_run"]["saved_bytes"] == result["saved_bytes"] + resumed["saved_bytes"]


def test_scheduled_online_slim_bounds_read_scans_and_resumes_across_days(slim_db, monkeypatch) -> None:
    """Scheduled online slimming bounds read scans + time even when 0 rows need rewriting,
    resumes paginated session-rule discovery and B1/B2/B3 cursors across days, protects
    live fork ancestors across pages, and avoids rescanning historical B1/B2/B3 rows.
    """
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)

    # Shrink page/window sizes so we exercise multi-page session discovery and multi-window B1
    # scanning deterministically with small fixtures.
    monkeypatch.setattr(sqlite_slimming, "SESSION_DISCOVERY_PAGE", 2)
    monkeypatch.setattr(sqlite_slimming, "ROWID_WINDOW", 2)

    with engine.begin() as conn:
        # 5 sessions across 3 discovery pages:
        # - ses_01: archived ancestor protected by live fork child ses_05 (must NOT be stripped!)
        # - ses_02..ses_04: already-slimmed archived sessions + 1 dirty archived session (ses_04)
        # - ses_05: live forked child of ses_01
        _insert_session(conn, "ses_01", status="archived", last_active_at=_NOW)
        _insert_message(
            conn,
            "m_anc_1",
            "ses_01",
            context_seq=1,
            content_json=_response_content_json(thinking_sig="KEEP_FORK_ANC_" + "A" * 300),
        )
        _insert_session(conn, "ses_02", status="archived", last_active_at=_NOW)
        _insert_message(
            conn,
            "m_clean_2",
            "ses_02",
            context_seq=1,
            content_json=_response_content_json(thinking_sig=None, answer_text="already slim"),
        )
        _insert_session(conn, "ses_03", status="archived", last_active_at=_NOW)
        _insert_message(
            conn,
            "m_clean_3",
            "ses_03",
            context_seq=1,
            content_json=_response_content_json(thinking_sig=None, answer_text="already slim"),
        )
        _insert_session(conn, "ses_04", status="archived", last_active_at=_NOW)
        _insert_message(
            conn,
            "m_dirty_4",
            "ses_04",
            context_seq=1,
            content_json=_response_content_json(thinking_sig="STRIP_ME_4_" + "B" * 300),
        )
        _insert_session(
            conn,
            "ses_05",
            status="active",
            last_active_at=_NOW,
            metadata={"fork_source_session_id": "ses_01", "fork_source_context_seq": 1},
        )
        # Seed a historical (> 7 days old) B1 cache-baseline row on a later message rowid
        # (so B1 spans multiple ROWID_WINDOWs).
        _insert_message(
            conn,
            "m_cache_5",
            "ses_05",
            context_seq=2,
            created_at=_NOW - timedelta(days=8),
            content_json=_response_content_json(
                thinking_sig=None,
                cache=_cache_record(started_at=1700000000.0, context_seq=2),
            ),
        )

    # 1. Zero-second deadline stops immediately with 0 scan chunks and truncated=True.
    t0 = _NOW
    timed_out = sqlite_slimming.run_scheduled_online_slim(
        engine, policy=policy, now=t0, max_batches=10, max_scan_chunks=32, max_seconds=0.0
    )
    assert timed_out["status"] == "ok"
    assert timed_out["scan_chunks"] == 0
    assert timed_out["truncated"] is True

    # 2. Tight read-chunk budget (max_scan_chunks=2) bounds scanning even when 0 rows are modified!
    # Run multiple "days" and verify progress advances step by step until full cycle completes,
    # never exceeding max_scan_chunks=2 on any single day.
    day = t0 + timedelta(hours=25)
    total_modified = 0
    saw_truncated_zero_writes = False
    completed_full_cycle = False
    for _step in range(15):
        res = sqlite_slimming.run_scheduled_online_slim(
            engine,
            policy=policy,
            now=day,
            max_batches=10,
            max_scan_chunks=2,
            max_seconds=30.0,
        )
        assert res["status"] == "ok"
        assert res["scan_chunks"] <= 2
        total_modified += res["modified_rows"]
        if res["truncated"] and res["modified_rows"] == 0:
            saw_truncated_zero_writes = True
        with engine.connect() as conn:
            cursor = sqlite_slimming._load_cursor(conn)
        if not res["truncated"] and cursor["phase"] == "pass_a" and cursor["pass_b1_rowid"] > 0:
            completed_full_cycle = True
            break
        day += timedelta(hours=25)

    assert saw_truncated_zero_writes, "read-chunk budget must cap scanning even when 0 rows need rewriting"
    assert completed_full_cycle, "resumable scheduled passes must complete the full cycle across days"
    assert total_modified == 2  # m_dirty_4 (Pass A) + m_cache_5 (Pass B1)

    # Verify live fork ancestor protection held across paginated Pass A discovery, while ses_04 & m_cache_5 were slimmed.
    with engine.connect() as conn:
        assert "KEEP_FORK_ANC_" in conn.execute(
            select(messages.c.content_json).where(messages.c.id == "m_anc_1")
        ).scalar_one()
        assert "STRIP_ME_4_" not in conn.execute(
            select(messages.c.content_json).where(messages.c.id == "m_dirty_4")
        ).scalar_one()
        cache_json = conn.execute(select(messages.c.content_json).where(messages.c.id == "m_cache_5")).scalar_one()
        assert "prefix" not in cache_json
        cursor_after = sqlite_slimming._load_cursor(conn)
        _, max_msg_rowid = sqlite_slimming._rowid_bounds(conn, "messages")
        assert cursor_after["pass_b1_rowid"] == max_msg_rowid

    # 3. Once caught up on an already-slimmed DB, Pass B1 does ZERO historical rowid scans
    # AND unchanged archived sessions (ses_02, ses_03, ses_04) do ZERO content_json chunk reads!
    b1_queries: list[int] = []
    thinking_fetched_sids: list[str] = []
    real_b1 = sqlite_slimming._run_pass_b1_cache_baselines
    real_fetch = sqlite_slimming._fetch_thinking_chunk

    def _spy_b1(eng, state, **kwargs):
        before_chunks = state.scan_chunks
        out = real_b1(eng, state, **kwargs)
        b1_queries.append(state.scan_chunks - before_chunks)
        return out

    def _spy_fetch(conn, rule, **kwargs):
        thinking_fetched_sids.append(rule.session_id)
        return real_fetch(conn, rule, **kwargs)

    monkeypatch.setattr(sqlite_slimming, "_run_pass_b1_cache_baselines", _spy_b1)
    monkeypatch.setattr(sqlite_slimming, "_fetch_thinking_chunk", _spy_fetch)
    day += timedelta(hours=25)
    steady = sqlite_slimming.run_scheduled_online_slim(
        engine, policy=policy, now=day, max_batches=10, max_scan_chunks=32, max_seconds=30.0
    )
    assert steady["status"] == "ok"
    assert steady["modified_rows"] == 0
    assert b1_queries == [0], f"already-slimmed Pass B1 should scan 0 historical windows, got {b1_queries}"
    assert thinking_fetched_sids == [], (
        f"unchanged archived sessions should not read content_json chunks, got {thinking_fetched_sids}"
    )

    # 4. If an archived session is updated with a new message after the clean watermark,
    # it IS scanned and stripped on the next daily cycle.
    fresh_ts = _iso(day + timedelta(hours=1))
    with engine.begin() as conn:
        conn.execute(
            agent_sessions.update().where(agent_sessions.c.id == "ses_04").values(updated_at=fresh_ts)
        )
        _insert_message(
            conn,
            "m_dirty_4_new",
            "ses_04",
            context_seq=2,
            created_at=day + timedelta(hours=1),
            content_json=_response_content_json(thinking_sig="STRIP_NEW_4_" + "D" * 300),
        )
    day += timedelta(hours=25)
    updated_run = sqlite_slimming.run_scheduled_online_slim(
        engine, policy=policy, now=day, max_batches=10, max_scan_chunks=32, max_seconds=30.0
    )
    assert updated_run["status"] == "ok"
    assert updated_run["modified_rows"] == 1
    assert "ses_04" in thinking_fetched_sids
    with engine.connect() as conn:
        assert "STRIP_NEW_4_" not in conn.execute(
            select(messages.c.content_json).where(messages.c.id == "m_dirty_4_new")
        ).scalar_one()


def test_cancel_event_stops_session_rule_discovery_and_skips_incremental_vacuum(slim_db, monkeypatch) -> None:
    engine, _ = slim_db
    with engine.begin() as conn:
        for i in range(5):
            _insert_session(conn, f"ses_cancel_{i}", status="active", last_active_at=_NOW)

    # 1. cancel_event stops _compute_thinking_session_rules mid-loop.
    cancel = threading.Event()
    visited = 0
    real_floor = sqlite_slimming._latest_clean_compaction_floor

    def _cancel_after_one(*args, **kwargs):
        nonlocal visited
        visited += 1
        cancel.set()
        return real_floor(*args, **kwargs)

    monkeypatch.setattr(sqlite_slimming, "_latest_clean_compaction_floor", _cancel_after_one)
    res = sqlite_slimming.run_slim(engine, compact=False, now=_NOW, cancel_event=cancel)
    assert res["status"] == "cancelled"
    assert visited == 1
    with engine.connect() as conn:
        assert sqlite_slimming.get_last_run(conn) is None

    # 2. cancel_event set right before incremental_vacuum skips vacuum cleanly.
    monkeypatch.setattr(sqlite_slimming, "_latest_clean_compaction_floor", real_floor)
    cancel_before_inc = threading.Event()
    real_write_meta = sqlite_slimming._write_meta

    def _cancel_on_marker(conn, key, payload, *, now):
        real_write_meta(conn, key, payload, now=now)
        if key == sqlite_slimming.SLIM_MARKER_KEY:
            cancel_before_inc.set()

    inc_called = False

    def _forbid_inc(*args, **kwargs):
        nonlocal inc_called
        inc_called = True
        pytest.fail("run_incremental_vacuum must not start after cancel_event is set")

    monkeypatch.setattr(sqlite_slimming, "_write_meta", _cancel_on_marker)
    monkeypatch.setattr(sqlite_slimming, "run_incremental_vacuum", _forbid_inc)
    res2 = sqlite_slimming.run_slim(engine, compact=False, now=_NOW, cancel_event=cancel_before_inc)
    assert res2["status"] == "ok"
    assert res2["incremental_reclaimed_pages"] == 0
    assert not inc_called


def test_lease_heartbeat_during_zero_hit_scans_and_marker_commit_lease_loss(slim_db, monkeypatch) -> None:
    engine, _ = slim_db
    with engine.begin() as conn:
        _insert_session(conn, "ses_zero", status="archived", last_active_at=_NOW)
        for i in range(6):
            _insert_message(
                conn,
                f"m_zero_{i}",
                "ses_zero",
                context_seq=i + 1,
                content_json=_response_content_json(thinking_sig=None, answer_text="clean"),
            )

    # 1. Periodic lease heartbeat during zero-hit read scans detects lease theft and aborts.
    monkeypatch.setattr(sqlite_slimming, "ROWID_WINDOW", 2)
    monkeypatch.setattr(sqlite_slimming, "LEASE_HEARTBEAT_SECONDS", 0)
    renew_calls = 0
    real_renew = sqlite_slimming.renew_lease

    def _steal_on_second_renew(conn, token, **kwargs):
        nonlocal renew_calls
        renew_calls += 1
        if renew_calls == 2:
            # Simulate replacement runner taking over the lease while we were scanning.
            sqlite_slimming._write_meta(
                conn,
                sqlite_slimming.SLIM_LEASE_KEY,
                {"token": "other-owner", "expires_at": _iso(_NOW + timedelta(hours=1))},
                now=_NOW,
            )
        return real_renew(conn, token, **kwargs)

    def _forbid_inc(*args, **kwargs):
        pytest.fail("must not run incremental_vacuum after lease loss")

    monkeypatch.setattr(sqlite_slimming, "renew_lease", _steal_on_second_renew)
    monkeypatch.setattr(sqlite_slimming, "run_incremental_vacuum", _forbid_inc)

    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)
    lost_scan = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW)
    assert lost_scan["status"] == "lease_lost"
    assert renew_calls >= 2
    with engine.connect() as conn:
        assert sqlite_slimming.get_last_run(conn) is None
        assert sqlite_slimming._read_meta(conn, sqlite_slimming.SLIM_CURSOR_KEY) is None
        # Replacement runner's lease must remain untouched.
        assert sqlite_slimming._read_meta(conn, sqlite_slimming.SLIM_LEASE_KEY)["token"] == "other-owner"

    # 2. Lease lost right before SLIM_MARKER_KEY commit on a zero-hit run skips marker/cursor/vacuum.
    with engine.begin() as conn:
        sqlite_slimming.release_lease(conn)
    monkeypatch.setattr(sqlite_slimming, "LEASE_HEARTBEAT_SECONDS", 60)

    def _always_lost(conn, token, **kwargs):
        return False

    monkeypatch.setattr(sqlite_slimming, "renew_lease", _always_lost)
    lost_commit = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW)
    assert lost_commit["status"] == "lease_lost"
    with engine.connect() as conn:
        assert sqlite_slimming.get_last_run(conn) is None
        assert sqlite_slimming._read_meta(conn, sqlite_slimming.SLIM_CURSOR_KEY) is None


@pytest.mark.parametrize("reuse_sentinel", [True, False], ids=["reuse_true", "reuse_false"])
def test_scheduled_pass_a_invalidates_watermark_when_fork_child_deleted(slim_db, reuse_sentinel: bool) -> None:
    """Deleting a fork child invalidates clean_watermark_at on both reuse=True (newer sentinel
    intact) and reuse=False (fork child itself was the sentinel) so its previously capped
    archived ancestor is stripped on the very next scheduled sweep.
    """
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)

    with engine.begin() as conn:
        _insert_session(conn, "ses_anc", status="archived", last_active_at=_NOW - timedelta(days=10))
        _insert_message(
            conn,
            "m_anc",
            "ses_anc",
            context_seq=1,
            created_at=_NOW - timedelta(days=10),
            content_json=_response_content_json(thinking_sig="CAPPED_ANC_" + "A" * 300),
        )
        _insert_session(
            conn,
            "ses_fork_child",
            status="active",
            last_active_at=_NOW - timedelta(days=10),
            metadata={"fork_source_session_id": "ses_anc", "fork_source_context_seq": 1},
        )
        if reuse_sentinel:
            # Add a higher-rowid sentinel session after ses_fork_child so deleting ses_fork_child
            # keeps the sentinel intact (reuse=True path in _advance_resumable_fork_watch).
            _insert_session(conn, "ses_tail_sentinel", status="active", last_active_at=_NOW - timedelta(days=10))

    # Day 1: full clean sweep establishes clean_watermark_at while ses_anc is protected by ses_fork_child.
    day1 = _NOW
    res1 = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=day1)
    assert res1["status"] == "ok"
    assert res1["modified_rows"] == 0
    with engine.connect() as conn:
        assert "CAPPED_ANC_" in conn.execute(select(messages.c.content_json).where(messages.c.id == "m_anc")).scalar_one()
        assert sqlite_slimming._load_cursor(conn)["pass_a"]["clean_watermark_at"] is not None

    # Delete ses_fork_child without touching ses_anc.
    with engine.begin() as conn:
        conn.execute(agent_sessions.delete().where(agent_sessions.c.id == "ses_fork_child"))

    # Day 2: watermark MUST be invalidated immediately in the same sweep so ses_anc is stripped!
    day2 = day1 + timedelta(hours=25)
    res2 = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=day2)
    assert res2["status"] == "ok"
    assert res2["modified_rows"] == 1
    with engine.connect() as conn:
        assert "CAPPED_ANC_" not in conn.execute(select(messages.c.content_json).where(messages.c.id == "m_anc")).scalar_one()


@pytest.mark.parametrize("phase", ["thinking", "cache_baseline", "skill_catalog"])
@pytest.mark.parametrize("moment", ["turn", "fork", "point", "return", "carry", "message", "epoch", "replace", "admission"])
def test_scheduled_rechecks_session_between_scan_and_writer(slim_db, monkeypatch, phase, moment):
    """Race each context writer against a real second connection, not a stale plan.

    A Session-local veto must protect the whole Session, never the cold peer.
    Existing pre-scan and manual tests don't cover the scheduled reservation gap.
    """
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)
    old = _NOW - timedelta(days=40)
    active = set()
    raw = _response_content_json()
    if phase == "cache_baseline":
        raw = _response_content_json(thinking_sig=None, cache=_cache_record(started_at=1700000000.0, context_seq=1))
    if phase == "skill_catalog":
        raw = json.dumps({"entries": [{"name": "demo", "description": "example" * 100}]})
    table = agent_events if phase == "skill_catalog" else messages
    with engine.begin() as conn:
        for sid in ("a_target", "z_cold"):
            _insert_session(conn, sid, status="archived" if phase == "thinking" else "active", last_active_at=old)
            if table is agent_events:
                _insert_message(conn, sid, sid, context_seq=1, content_json="{}", created_at=old)
                conn.execute(agent_events.insert().values(
                    id=sid, session_id=sid, platform="avibe", event_type="skill.catalog_result", visibility="trace",
                    content_json=raw, metadata_json="{}", created_at=_iso(old), updated_at=_iso(old),
                ))
            else:
                _insert_message(conn, sid, sid, context_seq=1, content_json=raw, created_at=old)

    flush = getattr(sqlite_slimming, f"_flush_{phase}_batch")
    armed = False
    raced = False
    reserve = sqlite_slimming.reserve_write_lock

    def after_scan(engine, batch, state, **kwargs):
        nonlocal armed
        armed = True
        return flush(engine, batch, state, **kwargs)

    def before_reservation(writer):
        nonlocal raced
        if armed and not raced:
            raced = True
            with engine.begin() as peer:
                assert peer.connection.driver_connection is not writer.connection.driver_connection
                if moment == "turn":  # Moment 1: restored runtime, no local task or status change.
                    _insert_active_turn(peer, "a_target", "a_target")
                elif moment == "fork":  # Moment 2: transcript ancestry lives in Session metadata.
                    _insert_session(peer, "child", metadata={
                        "fork_source_session_id": "a_target", "fork_source_context_seq": 1,
                    })
                elif moment == "point":  # Moment 3: even before a return creates a root.
                    peer.exec_driver_sql("INSERT INTO context_versions VALUES ('version',X'01',1)")
                    peer.exec_driver_sql("INSERT INTO restore_points VALUES ('p','a_target','version','manual','',?)",
                                         (_iso(_NOW),))
                elif moment == "return":
                    peer.exec_driver_sql("INSERT INTO context_roots VALUES ('a_target','version','event','a_target')")
                elif moment == "carry":  # Moment 4: a carry can precede a successor Turn.
                    peer.execute(message_deliveries.insert().values(
                        id="failed~carry", session_id="a_target", state="queued", priority="p1",
                        snapshot_sha256="0" * 64, dispatch_sha256="0" * 64, submitted_at=_iso(old), updated_at=_iso(_NOW),
                    ))
                elif moment == "message":
                    _insert_message(peer, "carried", "a_target", context_seq=2, content_json=_response_content_json(),
                                    created_at=old - timedelta(days=1))
                elif moment == "epoch":
                    peer.exec_driver_sql("INSERT INTO context_message_epochs VALUES ('a_target','event')")
                elif moment == "replace":
                    peer.execute(table.update().where(table.c.id == "a_target").values(content_json=raw + " "))
                else:
                    active.add("a_target")
        reserve(writer)

    monkeypatch.setattr(sqlite_slimming, flush.__name__, after_scan)
    monkeypatch.setattr(sqlite_slimming, "reserve_write_lock", before_reservation)
    result = sqlite_slimming.run_scheduled_online_slim(
        engine, policy=policy, now=_NOW, active_session_ids=lambda: active,
    )
    assert raced and result["status"] == "ok" and result["modified_rows"] == 1
    with engine.connect() as conn:
        rows = dict(conn.execute(select(table.c.id, table.c.content_json)).all())
        assert rows["a_target"] == (raw + " " if moment == "replace" else raw)
        assert rows["z_cold"] != raw
        if moment == "message":
            assert conn.execute(select(messages.c.content_json).where(messages.c.id == "carried")).scalar_one() == _response_content_json()
        if phase == "cache_baseline":
            assert conn.execute(select(session_cache_state.c.session_id)).scalars().all() == ["z_cold"]
    if moment == "admission":
        active.clear()
        retry = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW + timedelta(hours=25))
        assert retry["modified_rows"] == 1  # No permanent hole behind a watermark.


@pytest.mark.parametrize("owner", ["open", "delivery", "recovery", "claude", "point", "root", "epoch"])
def test_backfill_distinguishes_existing_turn_owners_from_durable_context(slim_db, owner):
    """No append during the slice: exercise the under-lock owner queries themselves."""
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)
    old = _NOW - timedelta(days=40)
    cache = _response_content_json(thinking_sig=None, cache=_cache_record(started_at=1700000000.0, context_seq=1))
    catalog = json.dumps({"entries": [{"name": "demo", "description": "example" * 100}]})
    with engine.begin() as conn:
        _insert_session(conn, "s", last_active_at=old)
        _insert_message(conn, "m", "s", context_seq=1, content_json=cache, created_at=old)
        conn.execute(agent_events.insert().values(
            id="ev", session_id="s", platform="avibe", event_type="skill.catalog_result", visibility="trace",
            content_json=catalog, metadata_json="{}", created_at=_iso(old), updated_at=_iso(old),
        ))
        if owner in ("open", "claude", "recovery"):
            _insert_message(conn, "input", "s", context_seq=2 if owner == "open" else None,
                            msg_type="user", content_json="{}", created_at=old)
            conn.execute(messages.update().where(messages.c.id == "input").values(author="user", source="user"))
            _insert_active_turn(conn, "s", "input", old)
            if owner != "open":
                backend = "claude" if owner == "claude" else "vibey"
                conn.execute(agent_sessions.update().where(agent_sessions.c.id == "s").values(agent_backend=backend))
                conn.execute(session_turns.update().where(session_turns.c.id == "turn_live").values(
                    state="terminal", terminal_outcome="completed", terminal_at=_iso(old), backend=backend,
                ))
        elif owner == "delivery":
            conn.execute(message_deliveries.insert().values(
                id="pending", session_id="s", state="queued", priority="p1", snapshot_sha256="0" * 64,
                dispatch_sha256="0" * 64, submitted_at=_iso(old), updated_at=_iso(old),
            ))
        elif owner == "point":
            conn.exec_driver_sql("INSERT INTO restore_points VALUES ('p','s','v','manual','',?)", (_iso(old),))
        elif owner == "root":
            conn.exec_driver_sql("INSERT INTO context_roots VALUES ('returned','v','event','s')")
        else:
            conn.exec_driver_sql("INSERT INTO context_message_epochs VALUES ('m','event')")
        maximum = conn.exec_driver_sql("SELECT max(rowid) FROM messages").scalar_one()

    first = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW)
    assert first["status"] == "ok" and not first["truncated"]
    transient = owner in ("open", "delivery", "recovery")
    with engine.connect() as conn:
        cursor = sqlite_slimming._load_cursor(conn)
        assert cursor["pass_b1_rowid"] == (0 if transient else maximum)
        assert cursor["pass_b2_created"] == ("" if transient else _iso(_NOW - timedelta(days=7)))
        message = conn.execute(select(messages.c.content_json).where(messages.c.id == "m")).scalar_one()
        trace = conn.execute(select(agent_events.c.content_json).where(agent_events.c.id == "ev")).scalar_one()
        assert (message == cache) == (owner != "claude")
        # An epoch alone belongs to its Message, not an unrelated trace row.
        assert (trace == catalog) == (owner not in ("claude", "epoch"))
    if not transient:
        again = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW + timedelta(hours=25))
        assert again["batches"] == 0  # No daily rewind to durable context.


def test_already_live_compacted_fork_does_not_block_ancestor_or_later_session(slim_db):
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)
    raw = _response_content_json()
    with engine.begin() as conn:
        _insert_session(conn, "a_parent", status="archived")
        _insert_message(conn, "parent", "a_parent", context_seq=1, content_json=raw)
        _insert_session(conn, "child", agent_status="running", metadata={
            "fork_source_session_id": "a_parent", "fork_source_context_seq": 1,
        })
        _insert_message(conn, "own", "child", context_seq=2, content_json=raw)
        _insert_compaction(conn, "cmp", "child", context_seq=4, first_kept_seq=3)
        _insert_session(conn, "z_cold", status="archived")
        _insert_message(conn, "cold", "z_cold", context_seq=1, content_json=raw)

    result = sqlite_slimming.run_scheduled_online_slim(
        engine, policy=policy, now=_NOW, active_session_ids=lambda: {"child"},
    )
    assert result["status"] == "ok" and not result["truncated"] and result["modified_rows"] == 2
    with engine.connect() as conn:
        rows = dict(conn.execute(select(messages.c.id, messages.c.content_json)).all())
        assert rows["own"] == raw
        assert all("signature" not in rows[mid] for mid in ("parent", "cold"))


def test_fork_admission_during_ancestor_rewrite_aborts_before_commit(slim_db):
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)
    raw = _response_content_json()
    with engine.begin() as conn:
        _insert_session(conn, "a", status="archived")
        _insert_message(conn, "m", "a", context_seq=1, content_json=raw)
        _insert_session(conn, "child", visibility="background", last_active_at=_NOW - timedelta(days=45),
                        metadata={"fork_source_session_id": "a", "fork_source_context_seq": 1})
    active = set()

    def admit(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE messages SET"):
            active.add("child")

    event.listen(engine, "after_cursor_execute", admit)
    try:
        result = sqlite_slimming.run_scheduled_online_slim(
            engine, policy=policy, now=_NOW, active_session_ids=lambda: active,
        )
    finally:
        event.remove(engine, "after_cursor_execute", admit)
    assert active == {"child"} and result["status"] == "busy"
    with engine.connect() as conn:
        assert conn.execute(select(messages.c.content_json)).scalar_one() == raw
        assert sqlite_slimming._read_meta(conn, sqlite_slimming.SLIM_DAILY_BUDGET_KEY) is None
        assert sqlite_slimming._read_meta(conn, sqlite_slimming.SLIM_CURSOR_KEY) is None


def test_idle_page_downshifts_at_reservation_without_skipping_busy_tail(slim_db, monkeypatch):
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)
    raw = _response_content_json(thinking_sig="strip", redacted_sig="keep")
    with engine.begin() as conn:
        _insert_session(conn, "a", status="archived")
        for i in range(16):
            _insert_message(conn, f"m{i:02}", "a", context_seq=i + 1, content_json=raw)
    active = set()
    flush = sqlite_slimming._flush_thinking_batch

    def start_other_session(engine, batch, state, **kwargs):
        assert len(batch) == 16
        active.add("other")
        return flush(engine, batch, state, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite_slimming, "_flush_thinking_batch", start_other_session)
        result = sqlite_slimming.run_scheduled_online_slim(
            engine, policy=policy, now=_NOW, active_session_ids=lambda: active,
        )
    assert result["status"] == "ok" and result["truncated"] and result["modified_rows"] == 4
    with engine.connect() as conn:
        assert not sqlite_slimming._load_cursor(conn)["pass_a"]["msg_last_id"]
        assert len(conn.execute(select(messages.c.id).where(messages.c.content_json == raw)).all()) == 12
    resumed = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW + timedelta(seconds=61))
    assert resumed["modified_rows"] == 12 and not resumed["truncated"]
    assert resumed["last_run"]["modified_rows"] == 16


@pytest.mark.parametrize("busy", ["desktop", "durable", "local"])
def test_ac_busy_pacing_limits_writes_without_blocking_cold_sessions(slim_db, busy):
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)
    with engine.begin() as conn:
        for sid in ("a_live", "z_cold"):
            _insert_session(conn, sid, status="archived" if busy != "desktop" or sid == "z_cold" else "active")
        _insert_message(conn, "live", "a_live", context_seq=1, content_json=_response_content_json())
        if busy == "durable":
            _insert_active_turn(conn, "a_live", "live")
        for i in range(10):
            _insert_message(conn, f"cold{i}", "z_cold", context_seq=i + 1, content_json=_response_content_json())
    result = sqlite_slimming.run_scheduled_online_slim(
        engine, policy=policy, now=_NOW, max_batches=1, is_idle=lambda: busy != "desktop",
        active_session_ids=lambda: {"a_live"} if busy == "local" else set(),
    )
    assert result["status"] == "ok" and result["truncated"] and result["modified_rows"] == 4
    with engine.connect() as conn:
        assert conn.execute(select(messages.c.content_json).where(messages.c.id == "live")).scalar_one() == _response_content_json()
        assert sqlite_slimming._load_cursor(conn)["pass_a"]["msg_last_id"] == "cold3"


@pytest.mark.parametrize("interrupt", ["stop", "local_admission"])
def test_racing_activity_inside_writer_rolls_back_only_uncommitted_charge(slim_db, interrupt):
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)
    raw = _response_content_json()
    with engine.begin() as conn:
        _insert_session(conn, "a", status="archived")
        for i in range(5):
            _insert_message(conn, f"m{i}", "a", context_seq=i + 1, content_json=raw)

    # The fifth rewrite has executed but not committed. Stop cancels; a new
    # local owner vetoes the reserved transaction even before its DB admission.
    active = set()
    stop = threading.Event()
    writes = 0

    def on_write(conn, cursor, statement, parameters, context, executemany):
        nonlocal writes
        if statement.startswith("UPDATE messages SET"):
            writes += 1
            if writes == 5:
                if interrupt == "stop":
                    stop.set()
                else:
                    active.add("a")

    event.listen(engine, "after_cursor_execute", on_write)
    try:
        result = sqlite_slimming.run_scheduled_online_slim(
            engine, policy=policy, now=_NOW, is_idle=lambda: False,
            active_session_ids=lambda: active, should_stop=stop.is_set,
        )
    finally:
        event.remove(engine, "after_cursor_execute", on_write)
    assert writes == 5
    if interrupt == "stop":
        assert result["status"] == "cancelled"
    else:
        assert result["status"] == "ok" and result["truncated"] and result["modified_rows"] == 4
    with engine.connect() as conn:
        assert sqlite_slimming._load_cursor(conn)["pass_a"]["msg_last_id"] == "m3"
        assert sqlite_slimming._read_meta(conn, sqlite_slimming.SLIM_DAILY_BUDGET_KEY)["bytes"] == 4 * len(raw.encode())
        assert conn.execute(select(messages.c.content_json).where(messages.c.id == "m4")).scalar_one() == raw
        assert sqlite_slimming._read_meta(conn, sqlite_slimming.SLIM_LEASE_KEY) is None


@pytest.mark.parametrize("remainder", [0, 1])
def test_daily_budget_counts_original_utf8_and_resumes_without_skipping_at_utc_midnight(slim_db, remainder):
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)
    assert sqlite_slimming.DAILY_REWRITE_LIMIT_BYTES == 1024 ** 3
    raw = _response_content_json().replace("answer text", "café")
    size = len(raw.encode())
    before = datetime(2026, 12, 10, 7, 30, tzinfo=timezone(timedelta(hours=8)))
    with engine.begin() as conn:
        _insert_session(conn, "a", status="archived")
        for i in range(3):
            _insert_message(conn, f"m{i}", "a", context_seq=i + 1, content_json=raw)

    def run(minutes):
        return sqlite_slimming.run_scheduled_online_slim(
            engine, policy=policy, now=before + timedelta(minutes=minutes), daily_limit=size * 2 + remainder,
        )

    first = run(0)
    assert first["daily_budget_exhausted"] and first["truncated"] and first["modified_rows"] == 2
    assert run(20)["status"] == "throttled"
    with engine.connect() as conn:
        budget = sqlite_slimming._read_meta(conn, sqlite_slimming.SLIM_DAILY_BUDGET_KEY)
        assert budget["day"] == "2026-12-09" and budget["bytes"] == 2 * size
    second = run(30)
    assert not second["truncated"] and second["modified_rows"] == 1
    assert second["last_run"]["modified_rows"] == 3
    with engine.connect() as conn:
        assert sqlite_slimming._read_meta(conn, sqlite_slimming.SLIM_DAILY_BUDGET_KEY) == {
            "day": "2026-12-10", "bytes": size,
        }


def test_scheduled_pass_a_records_concurrent_open_turn_detected_under_write_lock(slim_db, monkeypatch) -> None:
    """If a session starts a turn between snapshot discovery and _flush_thinking_batch,
    recording it in sweep_skipped_open_sids ensures the next scheduled sweep does NOT
    fast-skip it once the turn completes.
    """
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)

    with engine.begin() as conn:
        _insert_session(conn, "ses_race", status="archived", last_active_at=_NOW - timedelta(days=10))
        _insert_message(
            conn,
            "m_race",
            "ses_race",
            context_seq=1,
            created_at=_NOW - timedelta(days=10),
            content_json=_response_content_json(thinking_sig="RACE_SIG_" + "R" * 300),
        )

    # Simulate a concurrent turn becoming active right before _flush_thinking_batch runs.
    real_flush = sqlite_slimming._flush_thinking_batch
    flipped = {"done": False}

    def _activate_turn_before_flush(eng, batch, state, **kwargs):
        if not flipped["done"]:
            flipped["done"] = True
            with eng.begin() as conn:
                conn.execute(
                    agent_sessions.update()
                    .where(agent_sessions.c.id == "ses_race")
                    .values(agent_status="running")
                )
        return real_flush(eng, batch, state, **kwargs)

    monkeypatch.setattr(sqlite_slimming, "_flush_thinking_batch", _activate_turn_before_flush)
    day1 = _NOW
    res1 = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=day1)
    assert res1["status"] == "ok"
    assert res1["modified_rows"] == 0
    with engine.connect() as conn:
        cursor = sqlite_slimming._load_cursor(conn)
        assert "ses_race" in cursor["pass_a"]["prev_skipped_open_sids"]
        assert "RACE_SIG_" in conn.execute(select(messages.c.content_json).where(messages.c.id == "m_race")).scalar_one()

    # Turn finishes (without changing updated_at): Day 2 MUST NOT fast-skip ses_race and strips m_race!
    monkeypatch.setattr(sqlite_slimming, "_flush_thinking_batch", real_flush)
    with engine.begin() as conn:
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == "ses_race")
            .values(agent_status="idle")
        )
    day2 = day1 + timedelta(hours=25)
    res2 = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=day2)
    assert res2["status"] == "ok"
    assert res2["modified_rows"] == 1
    with engine.connect() as conn:
        assert "RACE_SIG_" not in conn.execute(select(messages.c.content_json).where(messages.c.id == "m_race")).scalar_one()


def test_scheduled_online_slim_preserves_recent_backfill_rows_and_catches_up_after_aging(slim_db, monkeypatch) -> None:
    """Scheduled online slimming must never rewrite recent (< 7 days) Pass B1/B2/B3 rows
    on boot (protecting predecessor-rehearsal/rollback cohorts), must still backfill > 7 day
    rows, must not advance resumable cursors past skipped recent rows, must compact those rows
    once they age past 7 days, and must leave manual run_slim immediate backfill unchanged.
    """
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)

    old_ts = _NOW - timedelta(days=8)
    recent_ts = _NOW - timedelta(hours=1)
    catalog_entries = [
        {"name": f"skill-{i}", "description": f"Long catalog entry description {i} " * 5}
        for i in range(10)
    ]

    with engine.begin() as conn:
        _insert_session(conn, "ses_age_guard", status="active", last_active_at=_NOW)
        _insert_session(conn, "a_archived", status="archived")
        _insert_message(conn, "m_archived", "a_archived", context_seq=1, content_json=_response_content_json())

        # Pass B1: one old (> 7d) and one recent (< 7d) non-compact cache baseline row.
        old_b1_json = _response_content_json(
            thinking_sig=None,
            cache=_cache_record(started_at=1700000000.0, context_seq=1),
        )
        recent_b1_json = _response_content_json(
            thinking_sig=None,
            cache=_cache_record(started_at=1700000100.0, context_seq=2),
        )
        _insert_message(conn, "m_b1_old", "ses_age_guard", context_seq=1, created_at=old_ts, content_json=old_b1_json)
        _insert_message(
            conn, "m_b1_recent", "ses_age_guard", context_seq=2, created_at=recent_ts, content_json=recent_b1_json
        )

        # Pass B2: one old (> 7d) and one recent (< 7d) inline skill.catalog_result row.
        old_b2_json = json.dumps({"entries": catalog_entries, "source": "old"})
        recent_b2_json = json.dumps({"entries": catalog_entries, "source": "recent"})
        conn.execute(
            agent_events.insert(),
            [
                {
                    "id": "ev_b2_old",
                    "scope_id": None,
                    "session_id": "ses_age_guard",
                    "platform": "avibe",
                    "event_type": "skill.catalog_result",
                    "visibility": "trace",
                    "content_text": None,
                    "content_json": old_b2_json,
                    "metadata_json": "{}",
                    "created_at": _iso(old_ts),
                    "updated_at": _iso(old_ts),
                },
                {
                    "id": "ev_b2_recent",
                    "scope_id": None,
                    "session_id": "ses_age_guard",
                    "platform": "avibe",
                    "event_type": "skill.catalog_result",
                    "visibility": "trace",
                    "content_text": None,
                    "content_json": recent_b2_json,
                    "metadata_json": "{}",
                    "created_at": _iso(recent_ts),
                    "updated_at": _iso(recent_ts),
                },
            ],
        )

        # Pass B3: one old (> 7d) and one recent (< 7d, using real vault_service.audit +00:00 ISO format).
        vault_service.create_secret(conn, name="AGE_SECRET", sealed=Sealed("ct", "nonce", "wrap"))
        secret_id = conn.execute(select(vault_secrets.c.id).where(vault_secrets.c.name == "AGE_SECRET")).scalar_one()
        resource_access_service.ensure_resource_policy(
            conn,
            resource_kind="vault_secret",
            resource_id=secret_id,
            organization_id="org",
            owner_user_id="owner-user",
            access_level="public",
            group_ids=[],
            policy_revision=1,
            last_applied_control_plane_revision=1,
        )
        snapshot = vault_service._build_audit_access_snapshot(conn, ["AGE_SECRET"])
        old_b3_delivery = json.dumps({"host": "old.example.test", "status": 200, "_resource_access_snapshot": snapshot})
        recent_b3_delivery = json.dumps(
            {"host": "recent.example.test", "status": 200, "_resource_access_snapshot": snapshot}
        )
        conn.execute(
            vault_audit.insert(),
            [
                {
                    "id": "vau_b3_old",
                    "ts": old_ts.isoformat(),
                    "event": "proxied",
                    "secret_name": "AGE_SECRET",
                    "requester": '{"session_id":"ses_age_guard"}',
                    "delivery": old_b3_delivery,
                    "request_id": "req_old",
                    "grant_id": "gr_old",
                },
                {
                    "id": "vau_b3_recent",
                    "ts": recent_ts.isoformat(),
                    "event": "proxied",
                    "secret_name": "AGE_SECRET",
                    "requester": '{"session_id":"ses_age_guard"}',
                    "delivery": recent_b3_delivery,
                    "request_id": "req_recent",
                    "grant_id": "gr_recent",
                },
            ],
        )

    # 1. Invalid backfill_older_than_days values are rejected.
    for bad_days in (0, -1, True, "7", 1_000_000):
        with pytest.raises(ValueError, match="backfill_older_than_days"):
            sqlite_slimming.run_scheduled_online_slim(
                engine, policy=policy, now=_NOW, backfill_older_than_days=bad_days
            )

    # 2. Day 0 scheduled sweep: compacts all 3 old (> 7d) rows, leaves all 3 recent (< 7d) rows
    # byte-for-byte untouched, completes full phase rotation back to pass_a, and pins cursors
    # strictly before the recent rows.
    # End slices in the middle of each read window. Every next minute must
    # resume after the committed key, not rescan the prefix or skip a phase.
    with monkeypatch.context() as tiny:
        tiny.setattr(sqlite_slimming, "SCHEDULED_BATCH_ROWS", 1)
        for step, category in enumerate(("thinking_signatures", "cache_baselines", "skill_catalogs", "vault_audit_snapshots")):
            result = sqlite_slimming.run_scheduled_online_slim(
                engine, policy=policy, now=_NOW + timedelta(minutes=2 * step), max_batches=1,
            )
            assert result["status"] == "ok" and result["truncated"]
            assert result["modified_rows"] == result["categories"][category]["modified_rows"] == 1
            with engine.connect() as conn:
                cursor = sqlite_slimming._load_cursor(conn)
                if step == 1:
                    assert cursor["pass_b1_rowid"] == conn.exec_driver_sql(
                        "SELECT rowid FROM messages WHERE id='m_b1_old'"
                    ).scalar_one()
                elif step == 2:
                    assert cursor["pass_b2_id"] == "ev_b2_old"
                elif step == 3:
                    assert cursor["pass_b3_rowid"] == conn.exec_driver_sql(
                        "SELECT rowid FROM vault_audit WHERE id='vau_b3_old'"
                    ).scalar_one()
    done = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW + timedelta(minutes=8))
    assert done["status"] == "ok" and not done["truncated"] and done["modified_rows"] == 0

    with engine.connect() as conn:
        # All four passes charge original payloads, not just the net saving.
        daily = sqlite_slimming._read_meta(conn, sqlite_slimming.SLIM_DAILY_BUDGET_KEY)
        assert daily["bytes"] == sum(len(body.encode()) for body in (
            _response_content_json(), old_b1_json, old_b2_json, old_b3_delivery,
        ))
        # Old rows compacted.
        assert "prefix" not in conn.execute(select(messages.c.content_json).where(messages.c.id == "m_b1_old")).scalar_one()
        old_ev_body = json.loads(
            conn.execute(select(agent_events.c.content_json).where(agent_events.c.id == "ev_b2_old")).scalar_one()
        )
        assert "entries_ref" in old_ev_body and "entries" not in old_ev_body
        old_vau_body = json.loads(
            conn.execute(select(vault_audit.c.delivery).where(vault_audit.c.id == "vau_b3_old")).scalar_one()
        )
        assert set(old_vau_body["_resource_access_snapshot"]) == {"ref"}

        # Recent rows remain byte-for-byte untouched!
        assert conn.execute(select(messages.c.content_json).where(messages.c.id == "m_b1_recent")).scalar_one() == recent_b1_json
        assert conn.execute(select(agent_events.c.content_json).where(agent_events.c.id == "ev_b2_recent")).scalar_one() == recent_b2_json
        assert conn.execute(select(vault_audit.c.delivery).where(vault_audit.c.id == "vau_b3_recent")).scalar_one() == recent_b3_delivery

        # Resumable cursors must NOT advance past skipped recent rows, yet phase completes full cycle.
        recent_msg_rowid = int(
            conn.exec_driver_sql("SELECT rowid FROM messages WHERE id = 'm_b1_recent'").scalar_one()
        )
        recent_vau_rowid = int(
            conn.exec_driver_sql("SELECT rowid FROM vault_audit WHERE id = 'vau_b3_recent'").scalar_one()
        )
        cursor_day0 = sqlite_slimming._load_cursor(conn)
        assert cursor_day0["phase"] == "pass_a"
        assert cursor_day0["pass_b1_rowid"] == recent_msg_rowid - 1
        assert cursor_day0["pass_b2_created"] == _iso(_NOW + timedelta(minutes=6) - timedelta(days=7))
        assert cursor_day0["pass_b2_id"] == ""
        assert cursor_day0["pass_b3_rowid"] == recent_vau_rowid - 1

    # 3. Day 3 scheduled sweep: rows are still < 7 days old -> still untouched, B1/B3 cursors stay
    # pinned before the recent rows, while B2 cursor advances across the empty-hit steady-state window!
    day3 = _NOW + timedelta(days=3)
    res_day3 = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=day3)
    assert res_day3["status"] == "ok"
    assert res_day3["modified_rows"] == 0
    with engine.connect() as conn:
        assert conn.execute(select(messages.c.content_json).where(messages.c.id == "m_b1_recent")).scalar_one() == recent_b1_json
        assert conn.execute(select(agent_events.c.content_json).where(agent_events.c.id == "ev_b2_recent")).scalar_one() == recent_b2_json
        assert conn.execute(select(vault_audit.c.delivery).where(vault_audit.c.id == "vau_b3_recent")).scalar_one() == recent_b3_delivery
        cursor_day3 = sqlite_slimming._load_cursor(conn)
        assert cursor_day3["pass_b1_rowid"] == recent_msg_rowid - 1
        assert cursor_day3["pass_b2_created"] == _iso(day3 - timedelta(days=7))
        assert cursor_day3["pass_b2_id"] == ""
        assert cursor_day3["pass_b3_rowid"] == recent_vau_rowid - 1

    # 4. Day 8 scheduled sweep: previously-recent rows have aged past 7 days -> all 3 are now visited
    # and compacted, and cursors advance past them!
    day8 = _NOW + timedelta(days=8)
    res_day8 = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=day8)
    assert res_day8["status"] == "ok"
    assert res_day8["modified_rows"] == 3
    assert res_day8["categories"]["cache_baselines"]["modified_rows"] == 1
    assert res_day8["categories"]["skill_catalogs"]["modified_rows"] == 1
    assert res_day8["categories"]["vault_audit_snapshots"]["modified_rows"] == 1
    with engine.connect() as conn:
        assert "prefix" not in conn.execute(select(messages.c.content_json).where(messages.c.id == "m_b1_recent")).scalar_one()
        aged_ev_body = json.loads(
            conn.execute(select(agent_events.c.content_json).where(agent_events.c.id == "ev_b2_recent")).scalar_one()
        )
        assert "entries_ref" in aged_ev_body and "entries" not in aged_ev_body
        aged_vau_body = json.loads(
            conn.execute(select(vault_audit.c.delivery).where(vault_audit.c.id == "vau_b3_recent")).scalar_one()
        )
        assert set(aged_vau_body["_resource_access_snapshot"]) == {"ref"}
        cursor_day8 = sqlite_slimming._load_cursor(conn)
        assert cursor_day8["phase"] == "pass_a"
        assert cursor_day8["pass_b1_rowid"] == recent_msg_rowid
        assert cursor_day8["pass_b2_created"] == _iso(day8 - timedelta(days=7))
        assert cursor_day8["pass_b2_id"] == ""
        assert cursor_day8["pass_b3_rowid"] == recent_vau_rowid

    # 4b. Day 9 empty-hit steady-state sweep: pass_b2_created keeps advancing to (day9 - 7d).
    day9 = day8 + timedelta(hours=25)
    res_day9 = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=day9)
    assert res_day9["status"] == "ok"
    assert res_day9["modified_rows"] == 0
    with engine.connect() as conn:
        cursor_day9 = sqlite_slimming._load_cursor(conn)
        assert cursor_day9["pass_b2_created"] == _iso(day9 - timedelta(days=7))
        assert cursor_day9["pass_b2_id"] == ""

    # 5. Manual run_slim (default backfill_older_than_days=None) still immediately compacts brand-new rows!
    brand_new_ts = day8
    with engine.begin() as conn:
        _insert_message(
            conn,
            "m_b1_manual",
            "ses_age_guard",
            context_seq=3,
            created_at=brand_new_ts,
            content_json=_response_content_json(
                thinking_sig=None,
                cache=_cache_record(started_at=1700000200.0, context_seq=3),
            ),
        )
        conn.execute(
            agent_events.insert().values(
                id="ev_b2_manual",
                scope_id=None,
                session_id="ses_age_guard",
                platform="avibe",
                event_type="skill.catalog_result",
                visibility="trace",
                content_text=None,
                content_json=json.dumps({"entries": catalog_entries, "source": "manual"}),
                metadata_json="{}",
                created_at=_iso(brand_new_ts),
                updated_at=_iso(brand_new_ts),
            )
        )
        conn.execute(
            vault_audit.insert().values(
                id="vau_b3_manual",
                ts=brand_new_ts.isoformat(),
                event="proxied",
                secret_name="AGE_SECRET",
                requester='{"session_id":"ses_age_guard"}',
                delivery=json.dumps({"host": "manual.example.test", "status": 200, "_resource_access_snapshot": snapshot}),
                request_id="req_manual",
                grant_id="gr_manual",
            )
        )

    manual_res = sqlite_slimming.run_slim(engine, compact=False, now=brand_new_ts)
    assert manual_res["status"] == "ok"
    assert manual_res["categories"]["cache_baselines"]["modified_rows"] == 1
    assert manual_res["categories"]["skill_catalogs"]["modified_rows"] == 1
    assert manual_res["categories"]["vault_audit_snapshots"]["modified_rows"] == 1


def test_scheduled_backfill_edge_cases_backdated_higher_rowid_and_noncanonical_b2_ts(slim_db) -> None:
    """Verify two subtle resumable-cursor edge cases:
    1. A backdated older Pass B1/B3 row at a higher rowid behind a recent uncompacted row is held
       safely without advancing past the recent row, and BOTH rows compact once aged past 7 days.
    2. A Pass B2 row with a non-canonical ``+00:00`` timestamp at the exact cutoff instant sorts
       lexically ``< cutoff_iso`` (``'+' < '.'/'Z'``), exercising the Python ``reached_recent_cutoff``
       fallback so it stays untouched without advancing ``pass_b2_created`` past it, then compacts
       on the next day once strictly older than the cutoff.
    """
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=30, recovered=False)

    recent_ts = _NOW - timedelta(hours=2)
    backdated_old_ts = _NOW - timedelta(days=9)
    exact_cutoff_dt = _NOW - timedelta(days=7)
    # Non-canonical +00:00 ISO format at the exact cutoff instant sorts lexically < "...000000Z".
    noncanonical_cutoff_ts = exact_cutoff_dt.isoformat()
    assert noncanonical_cutoff_ts < _iso(exact_cutoff_dt)

    catalog_entries = [
        {"name": f"edge-skill-{i}", "description": f"Edge catalog entry description {i} " * 5}
        for i in range(10)
    ]
    b2_noncanonical_json = json.dumps({"entries": catalog_entries, "source": "noncanonical"})

    with engine.begin() as conn:
        _insert_session(conn, "ses_edge_cases", status="active", last_active_at=_NOW)

        # Pass B1: recent row at LOWER rowid, backdated older row at HIGHER rowid.
        recent_b1_json = _response_content_json(
            thinking_sig=None,
            cache=_cache_record(started_at=1700001000.0, context_seq=1),
        )
        backdated_b1_json = _response_content_json(
            thinking_sig=None,
            cache=_cache_record(started_at=1700000500.0, context_seq=2),
        )
        _insert_message(
            conn, "m_edge_recent_first", "ses_edge_cases", context_seq=1, created_at=recent_ts, content_json=recent_b1_json
        )
        _insert_message(
            conn,
            "m_edge_backdated_second",
            "ses_edge_cases",
            context_seq=2,
            created_at=backdated_old_ts,
            content_json=backdated_b1_json,
        )

        # Pass B2: non-canonical +00:00 row at exact cutoff instant (lexically < cutoff_iso).
        conn.execute(
            agent_events.insert().values(
                id="ev_b2_noncanonical",
                scope_id=None,
                session_id="ses_edge_cases",
                platform="avibe",
                event_type="skill.catalog_result",
                visibility="trace",
                content_text=None,
                content_json=b2_noncanonical_json,
                metadata_json="{}",
                created_at=noncanonical_cutoff_ts,
                updated_at=noncanonical_cutoff_ts,
            )
        )

        # Pass B3: recent row at LOWER rowid, backdated older row at HIGHER rowid.
        vault_service.create_secret(conn, name="EDGE_SECRET", sealed=Sealed("ct", "nonce", "wrap"))
        secret_id = conn.execute(select(vault_secrets.c.id).where(vault_secrets.c.name == "EDGE_SECRET")).scalar_one()
        resource_access_service.ensure_resource_policy(
            conn,
            resource_kind="vault_secret",
            resource_id=secret_id,
            organization_id="org",
            owner_user_id="owner-user",
            access_level="public",
            group_ids=[],
            policy_revision=1,
            last_applied_control_plane_revision=1,
        )
        snapshot = vault_service._build_audit_access_snapshot(conn, ["EDGE_SECRET"])
        recent_b3_delivery = json.dumps({"host": "recent-edge.test", "status": 200, "_resource_access_snapshot": snapshot})
        backdated_b3_delivery = json.dumps(
            {"host": "backdated-edge.test", "status": 200, "_resource_access_snapshot": snapshot}
        )
        conn.execute(
            vault_audit.insert(),
            [
                {
                    "id": "vau_edge_recent_first",
                    "ts": recent_ts.isoformat(),
                    "event": "proxied",
                    "secret_name": "EDGE_SECRET",
                    "requester": '{"session_id":"ses_edge_cases"}',
                    "delivery": recent_b3_delivery,
                    "request_id": "req_edge_recent",
                    "grant_id": "gr_edge_recent",
                },
                {
                    "id": "vau_edge_backdated_second",
                    "ts": backdated_old_ts.isoformat(),
                    "event": "proxied",
                    "secret_name": "EDGE_SECRET",
                    "requester": '{"session_id":"ses_edge_cases"}',
                    "delivery": backdated_b3_delivery,
                    "request_id": "req_edge_backdated",
                    "grant_id": "gr_edge_backdated",
                },
            ],
        )

    # Day 0: B1/B3 halt at the recent row without advancing past it; B2 Python fallback catches
    # the non-canonical +00:00 row at exact cutoff and does NOT advance pass_b2_created to cutoff_iso.
    res_day0 = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW)
    assert res_day0["status"] == "ok"
    assert res_day0["modified_rows"] == 0
    with engine.connect() as conn:
        recent_msg_rowid = int(
            conn.exec_driver_sql("SELECT rowid FROM messages WHERE id = 'm_edge_recent_first'").scalar_one()
        )
        backdated_msg_rowid = int(
            conn.exec_driver_sql("SELECT rowid FROM messages WHERE id = 'm_edge_backdated_second'").scalar_one()
        )
        recent_vau_rowid = int(
            conn.exec_driver_sql("SELECT rowid FROM vault_audit WHERE id = 'vau_edge_recent_first'").scalar_one()
        )
        backdated_vau_rowid = int(
            conn.exec_driver_sql("SELECT rowid FROM vault_audit WHERE id = 'vau_edge_backdated_second'").scalar_one()
        )
        assert backdated_msg_rowid > recent_msg_rowid
        assert backdated_vau_rowid > recent_vau_rowid

        assert conn.execute(select(messages.c.content_json).where(messages.c.id == "m_edge_recent_first")).scalar_one() == recent_b1_json
        assert conn.execute(select(messages.c.content_json).where(messages.c.id == "m_edge_backdated_second")).scalar_one() == backdated_b1_json
        assert conn.execute(select(agent_events.c.content_json).where(agent_events.c.id == "ev_b2_noncanonical")).scalar_one() == b2_noncanonical_json
        assert conn.execute(select(vault_audit.c.delivery).where(vault_audit.c.id == "vau_edge_recent_first")).scalar_one() == recent_b3_delivery
        assert conn.execute(select(vault_audit.c.delivery).where(vault_audit.c.id == "vau_edge_backdated_second")).scalar_one() == backdated_b3_delivery

        cursor_day0 = sqlite_slimming._load_cursor(conn)
        assert cursor_day0["phase"] == "pass_a"
        assert cursor_day0["pass_b1_rowid"] == recent_msg_rowid - 1
        assert cursor_day0["pass_b2_created"] == ""
        assert cursor_day0["pass_b2_id"] == ""
        assert cursor_day0["pass_b3_rowid"] == recent_vau_rowid - 1

    # Day 1: non-canonical Pass B2 row is now > 7 days old -> compacts cleanly and advances B2 cursor to (day1 - 7d).
    day1 = _NOW + timedelta(hours=25)
    res_day1 = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=day1)
    assert res_day1["status"] == "ok"
    assert res_day1["modified_rows"] == 1
    assert res_day1["categories"]["skill_catalogs"]["modified_rows"] == 1
    with engine.connect() as conn:
        ev_body = json.loads(
            conn.execute(select(agent_events.c.content_json).where(agent_events.c.id == "ev_b2_noncanonical")).scalar_one()
        )
        assert "entries_ref" in ev_body and "entries" not in ev_body
        cursor_day1 = sqlite_slimming._load_cursor(conn)
        assert cursor_day1["pass_b2_created"] == _iso(day1 - timedelta(days=7))
        assert cursor_day1["pass_b2_id"] == ""
        assert cursor_day1["pass_b1_rowid"] == recent_msg_rowid - 1
        assert cursor_day1["pass_b3_rowid"] == recent_vau_rowid - 1

    # Day 8: recent B1/B3 rows have aged past 7 days -> BOTH the aged-out rows AND the higher-rowid
    # backdated rows behind them are compacted with zero rows stranded!
    day8 = _NOW + timedelta(days=8)
    res_day8 = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=day8)
    assert res_day8["status"] == "ok"
    assert res_day8["modified_rows"] == 4
    assert res_day8["categories"]["cache_baselines"]["modified_rows"] == 2
    assert res_day8["categories"]["vault_audit_snapshots"]["modified_rows"] == 2
    with engine.connect() as conn:
        for msg_id in ("m_edge_recent_first", "m_edge_backdated_second"):
            assert "prefix" not in conn.execute(select(messages.c.content_json).where(messages.c.id == msg_id)).scalar_one()
        for vau_id in ("vau_edge_recent_first", "vau_edge_backdated_second"):
            body = json.loads(conn.execute(select(vault_audit.c.delivery).where(vault_audit.c.id == vau_id)).scalar_one())
            assert set(body["_resource_access_snapshot"]) == {"ref"}
        cursor_day8 = sqlite_slimming._load_cursor(conn)
        assert cursor_day8["pass_b1_rowid"] == backdated_msg_rowid
        assert cursor_day8["pass_b3_rowid"] == backdated_vau_rowid


def test_state_meta_false_budget_stops_and_delete_resumes_scheduled_slim(slim_db) -> None:
    """Setting sqlite_slimming.daily_budget to 'false' halts scheduled writes until removed."""
    engine, _ = slim_db
    policy = agent_events_retention.RetentionPolicy(enabled=True, days=7, recovered=False)
    old_ts = _NOW - timedelta(days=20)
    b1_json = _response_content_json(
        thinking_sig=None,
        cache=_cache_record(started_at=1700000500.0, context_seq=1),
    )
    with engine.begin() as conn:
        _insert_session(conn, "ses_stop_switch", status="active", last_active_at=_NOW)
        _insert_message(
            conn,
            "m_stop_switch",
            "ses_stop_switch",
            context_seq=1,
            created_at=old_ts,
            content_json=b1_json,
        )
        conn.execute(
            state_meta.insert().values(
                key=sqlite_slimming.SLIM_DAILY_BUDGET_KEY,
                value_json="false",
                updated_at=_iso(_NOW),
            )
        )

    stopped = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW)
    assert stopped["status"] == "throttled"
    assert stopped["daily_budget_exhausted"] is True
    with engine.connect() as conn:
        assert (
            conn.execute(select(messages.c.content_json).where(messages.c.id == "m_stop_switch")).scalar_one()
            == b1_json
        )

    with engine.begin() as conn:
        conn.execute(state_meta.delete().where(state_meta.c.key == sqlite_slimming.SLIM_DAILY_BUDGET_KEY))

    resumed = sqlite_slimming.run_scheduled_online_slim(engine, policy=policy, now=_NOW)
    assert resumed["status"] == "ok"
    assert resumed["modified_rows"] == 1
    with engine.connect() as conn:
        assert "prefix" not in conn.execute(
            select(messages.c.content_json).where(messages.c.id == "m_stop_switch")
        ).scalar_one()
