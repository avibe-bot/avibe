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
from sqlalchemy import select, text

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
        conn.execute(
            message_deliveries.insert().values(
                id="deliv_live",
                session_id="ses_stale_open",
                message_id="m_stale_open",
                priority="p1",
                state="accepted",
                snapshot_sha256="0" * 64,
                dispatch_text=None,
                dispatch_sha256="0" * 64,
                turn_id="turn_live",
                turn_role="initial",
                turn_position=0,
                submitted_at=_iso(stale_at),
                updated_at=_iso(stale_at),
                materialized_at=_iso(stale_at),
            )
        )
        conn.execute(
            session_turns.insert().values(
                id="turn_live",
                session_id="ses_stale_open",
                initial_delivery_id="deliv_live",
                state="active",
                backend="vibey",
                start_attempt_id="att_1",
                start_receipt_outcome="accepted",
                dispatch_text="go",
                dispatch_sha256="0" * 64,
                created_at=_iso(stale_at),
                updated_at=_iso(stale_at),
            )
        )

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


def test_offline_compact_drops_only_orphan_indexes_enables_incremental_and_shrinks_online(slim_db) -> None:
    engine, db_path = slim_db
    with engine.begin() as conn:
        # Simulate historical DB with the 3 orphan legacy indexes on agent_runs.
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_background_runs_session_created ON agent_runs (session_id, created_at)"
        )
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_background_runs_task_created ON agent_runs (definition_id, created_at)"
        )
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_background_runs_status ON agent_runs (status)"
        )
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
    assert sorted(plan["orphan_legacy_indexes"]) == sorted(sqlite_slimming.ORPHAN_LEGACY_INDEXES)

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
    assert sorted(comp["dropped_indexes"]) == sorted(sqlite_slimming.ORPHAN_LEGACY_INDEXES)
    assert comp["reclaimed_bytes"] > 0
    assert db_path.stat().st_size < size_before_compact

    with engine.connect() as conn:
        indexes = {
            row[0]
            for row in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
        }
        # All 3 orphan legacy indexes gone, while ix_messages_session_created MUST remain!
        for orphan in sqlite_slimming.ORPHAN_LEGACY_INDEXES:
            assert orphan not in indexes
        assert "ix_messages_session_created" in indexes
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


def test_retention_maybe_compact_also_upgrades_auto_vacuum_to_incremental(slim_db) -> None:
    engine, _ = slim_db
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


def test_pass_b_runs_on_epoch_4_and_skips_vault_when_high_water_missing(slim_db, monkeypatch) -> None:
    from core import device_channel_release

    engine, _ = slim_db
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    with engine.begin() as conn:
        conn.execute(
            state_meta.update()
            .where(state_meta.c.key == compatibility.COMPATIBILITY_EPOCH_KEY)
            .values(value_json="4")
        )
        conn.execute(state_meta.delete().where(state_meta.c.key == vault_snapshots.HIGH_WATER_KEY))
        _insert_session(conn, "ses_ep4", status="active", visibility="foreground", last_active_at=_NOW)
        _insert_message(
            conn,
            "m_ep4",
            "ses_ep4",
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

    plan = sqlite_slimming.plan_slim(engine, now=_NOW)
    assert plan["compact_backfill_eligible"] is True
    assert plan["compatibility_epoch"] == 4
    assert plan["categories"]["cache_baselines"]["eligible_rows"] == 1
    assert plan["categories"]["vault_audit_snapshots"]["skipped_reason"] == "vault_snapshot_high_water_uninitialized"

    res = sqlite_slimming.run_slim(engine, compact=False, now=_NOW)
    assert res["status"] == "ok"
    assert res["categories"]["cache_baselines"]["modified_rows"] == 1
    assert res["categories"]["vault_audit_snapshots"]["modified_rows"] == 0
    assert res["categories"]["vault_audit_snapshots"]["skipped_reason"] == "vault_snapshot_high_water_uninitialized"


def test_offline_compact_defers_on_low_disk_without_dropping_orphan_indexes(slim_db) -> None:
    engine, _ = slim_db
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


def test_incremental_vacuum_steps_full_page_budget_and_open_turn_plan_uses_partial_indexes(slim_db) -> None:
    engine, _ = slim_db
    # 1. Pin EXPLAIN QUERY PLAN for the in-transaction open-turn check so it
    # never scans session_turns history while holding SQLite's write lock.
    with engine.connect() as conn:
        for index_name, predicate in sqlite_slimming._OPEN_TURN_QUERIES:
            plan = [
                str(row[3])
                for row in conn.exec_driver_sql(
                    f"EXPLAIN QUERY PLAN SELECT session_id FROM session_turns "
                    f"INDEXED BY {index_name} WHERE {predicate} AND session_id IN ('s1', 's2')"
                ).fetchall()
            ]
            assert any("SEARCH session_turns USING" in step and index_name in step for step in plan), plan

    # 2. Switch DB to INCREMENTAL, allocate >100 free pages, and verify a single
    # run_incremental_vacuum(max_pages=50) reclaims all 50 pages (not just 1).
    res = sqlite_slimming.run_slim(engine, compact=True, free_space_margin_bytes=0, now=_NOW)
    assert res["compaction"]["auto_vacuum_after"] == 2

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
