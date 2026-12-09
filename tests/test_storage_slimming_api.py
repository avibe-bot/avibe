"""Isolated backend contract tests for `/api/storage/slim*` and progress/query-plan invariants."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from config import paths
from config.v2_settings import SettingsStore
from storage import db, importer, sqlite_slimming
from storage.models import agent_sessions, message_deliveries, messages, session_turns
from tests.ui_server_test_helpers import _save_config, csrf_headers, remote_peer, remote_session_cookie
from vibe import remote_access, restart_supervisor, runtime, ui_server

BASE_URL = "https://alex.avibe.bot"
_NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _reset_storage_ui_state() -> None:
    with ui_server._STORAGE_SLIM_LOCK:
        ui_server._invalidate_storage_slim_cache_locked()
        ui_server._STORAGE_SLIM_ONLINE_DB_KEY = None
        ui_server._STORAGE_SLIM_ONLINE_JOB = ui_server._default_storage_online_job()
        ui_server._STORAGE_SLIM_ONLINE_ERROR_META = None
        ui_server._STORAGE_SLIM_ONLINE_CANCEL_EVENT = None
        ui_server._STORAGE_SLIM_ONLINE_THREAD = None
        ui_server._STORAGE_SLIM_SCAN_IN_FLIGHT.clear()


@pytest.fixture
def slim_api(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    importer.reset_ensured_sqlite_state()
    db.dispose_cached_sqlite_engines()
    config = _save_config(tmp_path, paired=True, instance_kind="organization")
    importer.ensure_sqlite_state()
    SettingsStore.reset_instance()
    _reset_storage_ui_state()

    def connect(role="member", *, authenticated=True):
        client = ui_server.app.test_client()
        if authenticated:
            client.set_cookie(
                remote_access.SESSION_COOKIE_NAME,
                remote_session_cookie(
                    config,
                    f"{role}@example.com",
                    role,
                    role=role,
                    access_source="owner" if role == "owner" else "organization_group",
                    organization_id="org-1",
                    organization_member_id=f"membership-{role}",
                    organization_role="owner" if role == "owner" else "member",
                    group_ids=[],
                ),
                domain="alex.avibe.bot",
            )
        headers = csrf_headers(client, base_url=BASE_URL)

        def req(method, route, *, payload=None, csrf=True):
            req_headers = dict(headers) if csrf else {}
            return client.request(
                method,
                route,
                json=payload,
                headers=req_headers,
                base_url=BASE_URL,
                environ_base=remote_peer(),
            )

        return req

    yield connect, paths.get_sqlite_state_path()

    # Wait briefly if any background slim worker is winding down.
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with ui_server._STORAGE_SLIM_LOCK:
            if ui_server._STORAGE_SLIM_ONLINE_JOB["status"] not in ("running", "cancelling"):
                break
        time.sleep(0.02)
    _reset_storage_ui_state()
    SettingsStore.reset_instance()
    db.dispose_cached_sqlite_engines()
    importer.reset_ensured_sqlite_state()


def _seed_archived_thinking_rows(db_path, *, count: int = 3, sig_size: int = 4096) -> None:
    engine = db.create_sqlite_engine(db_path=db_path)
    try:
        stamp = _iso(_NOW)
        with engine.begin() as conn:
            conn.execute(
                agent_sessions.insert().values(
                    id="ses_archived_slim",
                    scope_id=None,
                    agent_id=None,
                    agent_name="vibey",
                    agent_backend="vibey",
                    agent_variant="vibey",
                    session_anchor="anchor-ses_archived_slim",
                    native_session_id="native-ses_archived_slim",
                    title="Archived session",
                    status="archived",
                    visibility="foreground",
                    pinned=0,
                    agent_status="idle",
                    metadata_json="{}",
                    created_at=stamp,
                    updated_at=stamp,
                    last_active_at=stamp,
                )
            )
            for idx in range(count):
                payload = json.dumps(
                    {
                        "model": {
                            "version": 1,
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "thinking", "text": "thought", "signature": "S" * sig_size},
                                    {"type": "text", "text": f"reply {idx}"},
                                ],
                                "origin": {"provider": "anthropic", "api": "anthropic", "model": "claude-sonnet"},
                                "stop_reason": "stop",
                            },
                        }
                    }
                )
                conn.execute(
                    messages.insert().values(
                        id=f"msg_slim_{idx:03d}",
                        scope_id=None,
                        session_id="ses_archived_slim",
                        platform="avibe",
                        author="agent",
                        type="assistant",
                        content_text=f"reply {idx}",
                        content_json=payload,
                        metadata_json="{}",
                        created_at=stamp,
                        updated_at=stamp,
                        context_seq=idx + 1,
                    )
                )
    finally:
        engine.dispose()


def _seed_cache_baseline_row(db_path, *, baseline_size: int = 2048) -> None:
    engine = db.create_sqlite_engine(db_path=db_path)
    try:
        stamp = _iso(_NOW)
        with engine.begin() as conn:
            conn.execute(
                agent_sessions.insert().values(
                    id="ses_cache_backfill",
                    scope_id=None,
                    agent_id=None,
                    agent_name="vibey",
                    agent_backend="vibey",
                    agent_variant="vibey",
                    session_anchor="anchor-ses_cache_backfill",
                    native_session_id="native-ses_cache_backfill",
                    title="Cache session",
                    status="active",
                    visibility="foreground",
                    pinned=0,
                    agent_status="idle",
                    metadata_json="{}",
                    created_at=stamp,
                    updated_at=stamp,
                    last_active_at=stamp,
                )
            )
            payload = json.dumps(
                {
                    "model": {
                        "version": 1,
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "cached reply"}],
                            "origin": {"provider": "anthropic", "api": "anthropic", "model": "claude-sonnet"},
                            "stop_reason": "stop",
                        },
                        "cache": {
                            "version": 1,
                            "started_at": 2000.0,
                            "provider": "anthropic",
                            "protocol": "anthropic",
                            "model": "claude-sonnet",
                            "source_id": "src_12345678",
                            "via_hub": False,
                            "route": "r" * 64,
                            "route_hashes": ["h" * 64 for _ in range(9)],
                            "prefix": [["sys", 0, 128], ["u1", 1, baseline_size]],
                            "tool_hashes": {"read": "t" * 64, "write": "u" * 64},
                            "context_seq": 1,
                            "lifetime_s": 300,
                            "input_tokens": 1200,
                            "causes": [],
                            "writes_by_ttl": {},
                            "cache_write_basis": "reported",
                        },
                    }
                }
            )
            conn.execute(
                messages.insert().values(
                    id="msg_cache_001",
                    scope_id=None,
                    session_id="ses_cache_backfill",
                    platform="avibe",
                    author="agent",
                    type="assistant",
                    content_text="cached reply",
                    content_json=payload,
                    metadata_json="{}",
                    created_at=stamp,
                    updated_at=stamp,
                    context_seq=1,
                )
            )
    finally:
        engine.dispose()


def _seed_open_turns(db_path) -> None:
    engine = db.create_sqlite_engine(db_path=db_path)
    try:
        stamp = _iso(_NOW)
        with engine.begin() as conn:
            for sid, state_val, tid in (
                ("ses_turn_active", "active", "turn_1"),
                ("ses_turn_waiting", "waiting", "turn_2"),
                ("ses_turn_done", "terminal", "turn_3"),
            ):
                conn.execute(
                    agent_sessions.insert().values(
                        id=sid,
                        scope_id=None,
                        agent_id=None,
                        agent_name="vibey",
                        agent_backend="vibey",
                        agent_variant="vibey",
                        session_anchor=f"anchor-{sid}",
                        native_session_id=f"native-{sid}",
                        title=sid,
                        status="active",
                        visibility="foreground",
                        pinned=0,
                        agent_status="running" if state_val != "terminal" else "idle",
                        metadata_json="{}",
                        created_at=stamp,
                        updated_at=stamp,
                        last_active_at=stamp,
                    )
                )
                msg_id = f"msg_{tid}"
                conn.execute(
                    messages.insert().values(
                        id=msg_id,
                        scope_id=None,
                        session_id=sid,
                        platform="avibe",
                        author="user",
                        type="user",
                        content_text="go",
                        content_json=json.dumps({"text": "go"}),
                        metadata_json="{}",
                        created_at=stamp,
                        updated_at=stamp,
                    )
                )
                conn.execute(
                    message_deliveries.insert().values(
                        id=f"deliv_{tid}",
                        session_id=sid,
                        message_id=msg_id,
                        priority="p1",
                        state="accepted",
                        snapshot_sha256="0" * 64,
                        dispatch_text=None,
                        dispatch_sha256="0" * 64,
                        turn_id=tid,
                        turn_role="initial",
                        turn_position=0,
                        submitted_at=stamp,
                        updated_at=stamp,
                        materialized_at=stamp,
                    )
                )
                row_values: dict = {
                    "id": tid,
                    "session_id": sid,
                    "initial_delivery_id": f"deliv_{tid}",
                    "state": state_val,
                    "backend": "vibey",
                    "created_at": stamp,
                    "updated_at": stamp,
                }
                if state_val == "waiting":
                    row_values.update(
                        start_attempt_id=None,
                        start_receipt_outcome=None,
                        dispatch_text=None,
                        dispatch_sha256=None,
                    )
                elif state_val == "terminal":
                    row_values.update(
                        start_attempt_id=f"att_{tid}",
                        start_receipt_outcome="accepted",
                        dispatch_text="go",
                        dispatch_sha256="0" * 64,
                        terminal_outcome="completed",
                        terminal_at=stamp,
                    )
                else:
                    row_values.update(
                        start_attempt_id=f"att_{tid}",
                        start_receipt_outcome="accepted",
                        dispatch_text="go",
                        dispatch_sha256="0" * 64,
                    )
                conn.execute(session_turns.insert().values(**row_values))
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 1. RBAC and CSRF enforcement
# ---------------------------------------------------------------------------


def test_storage_slim_rbac_and_csrf(slim_api, monkeypatch):
    connect, _db_path = slim_api
    unauth = connect("member", authenticated=False)
    viewer = connect("viewer")
    member = connect("member")
    owner = connect("owner")

    # Unauthenticated remote requests rejected on GET and all POST endpoints.
    for method, route in (
        ("GET", "/api/storage/slim"),
        ("POST", "/api/storage/slim/online"),
        ("POST", "/api/storage/slim/cancel"),
        ("POST", "/api/storage/slim/compact"),
    ):
        resp = unauth(method, route)
        assert resp.status_code == 401, f"unauthenticated should get 401 on {method} {route}"

    # Viewer rejected on GET and all POST endpoints.
    for method, route in (
        ("GET", "/api/storage/slim"),
        ("POST", "/api/storage/slim/online"),
        ("POST", "/api/storage/slim/cancel"),
        ("POST", "/api/storage/slim/compact"),
    ):
        resp = viewer(method, route)
        assert resp.status_code == 403, f"viewer should get 403 on {method} {route}"
        assert resp.get_json()["required_role"] == "member"

    # CSRF required on every POST endpoint for remote Member/Owner.
    for route in (
        "/api/storage/slim/online",
        "/api/storage/slim/cancel",
        "/api/storage/slim/compact",
    ):
        resp = member("POST", route, csrf=False)
        assert resp.status_code == 403

    # Member and Owner allowed on GET and POST (stub restart on compact).
    assert member("GET", "/api/storage/slim").status_code == 200
    assert owner("GET", "/api/storage/slim").status_code == 200
    assert member("POST", "/api/storage/slim/cancel").status_code == 200
    assert owner("POST", "/api/storage/slim/cancel").status_code == 200


# ---------------------------------------------------------------------------
# 2. GET /api/storage/slim schema, 5 derived states, breakdown, cache, persistence
# ---------------------------------------------------------------------------


def test_get_storage_slim_healthy_and_schema(slim_api):
    connect, _db_path = slim_api
    resp = connect("member")("GET", "/api/storage/slim")
    assert resp.status_code == 200
    body = resp.get_json()

    expected_keys = {
        "ok",
        "state",
        "db_bytes",
        "wal_bytes",
        "freelist_bytes",
        "auto_vacuum",
        "reclaimable_bytes",
        "estimated_after_bytes",
        "active_percent",
        "disk_free_bytes",
        "disk_required_bytes",
        "disk_sufficient",
        "disk_shortfall_bytes",
        "running_agents_count",
        "breakdown",
        "online_job",
        "compact_job",
        "auto_slim",
        "scanned_at",
    }
    assert set(body.keys()) == expected_keys
    assert body["ok"] is True
    assert body["state"] == "healthy"
    assert body["auto_vacuum"] == "INCREMENTAL"
    assert body["breakdown"] == []
    assert 0 <= body["active_percent"] <= 100
    assert body["online_job"]["status"] == "idle"
    assert body["compact_job"]["status"] == "idle"
    assert body["auto_slim"]["enabled"] is True
    assert body["auto_slim"]["last_run_at"] is None


def test_get_storage_slim_reclaimable_breakdown_running_agents_and_auto_slim(slim_api):
    connect, db_path = slim_api
    _seed_archived_thinking_rows(db_path, count=4, sig_size=6000)
    _seed_cache_baseline_row(db_path, baseline_size=2500)
    _seed_open_turns(db_path)

    # Set auto_vacuum=NONE, add an orphan legacy index, and record a last_run marker.
    raw = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        raw.execute("PRAGMA auto_vacuum = NONE")
        raw.execute("VACUUM")
        raw.execute("CREATE INDEX IF NOT EXISTS ix_background_runs_status ON agent_runs (status)")
        # Create freelist pages by inserting and dropping a scratch table while auto_vacuum=NONE.
        raw.execute("CREATE TABLE _scratch_free (x TEXT)")
        raw.execute("INSERT INTO _scratch_free VALUES (?)", ("Z" * 16384,))
        raw.execute("DROP TABLE _scratch_free")
    finally:
        raw.close()

    engine = db.create_sqlite_engine(db_path=db_path)
    try:
        with engine.begin() as conn:
            sqlite_slimming._write_meta(
                conn,
                sqlite_slimming.SLIM_MARKER_KEY,
                {
                    "status": "ok",
                    "finished_at": "2026-12-09T11:00:00Z",
                    "saved_bytes": 123456,
                },
                now=_NOW,
            )
    finally:
        engine.dispose()

    resp = connect("member")("GET", "/api/storage/slim?refresh=1")
    assert resp.status_code == 200
    body = resp.get_json()

    assert body["state"] == "reclaimable"
    assert body["auto_vacuum"] == "NONE"
    assert body["running_agents_count"] == 2
    assert body["reclaimable_bytes"] > 0
    assert body["estimated_after_bytes"] == max(0, body["db_bytes"] - body["reclaimable_bytes"])
    assert 0 <= body["active_percent"] <= 100

    ids = [entry["id"] for entry in body["breakdown"]]
    assert set(ids) == {"thinking_signatures", "compact_backfill", "legacy_indexes", "freelist_pages"}
    # Sorted strictly by bytes descending.
    bytes_list = [entry["bytes"] for entry in body["breakdown"]]
    assert bytes_list == sorted(bytes_list, reverse=True)

    assert body["auto_slim"] == {
        "enabled": True,
        "last_run_at": "2026-12-09T11:00:00Z",
        "last_freed_bytes": 123456,
        "last_status": "ok",
    }


def test_get_storage_slim_low_disk_blocked_and_compacting_and_persisted_result(slim_api, monkeypatch):
    connect, db_path = slim_api
    # Put DB into auto_vacuum=NONE so it is not healthy.
    raw = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        raw.execute("PRAGMA auto_vacuum = NONE")
        raw.execute("VACUUM")
    finally:
        raw.close()

    # 1. low-disk-blocked
    monkeypatch.setattr(
        sqlite_slimming.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(total=10**9, used=10**9 - 1024, free=1024),
    )
    resp = connect("member")("GET", "/api/storage/slim?refresh=1")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["state"] == "low-disk-blocked"
    assert body["disk_sufficient"] is False
    assert body["disk_shortfall_bytes"] > 0

    # 2. compacting (takes precedence over low-disk-blocked)
    runtime.write_json(
        runtime.get_restart_status_path(),
        {
            "ok": None,
            "job_id": "job-comp-live",
            "supervisor_pid": os.getpid(),
            "supervisor_start_token": runtime.process_start_token(os.getpid()),
            "state": "running",
            "stage": "compacting",
            "trigger": "storage_compact",
            "offline_action": "storage_compact",
        },
    )
    resp_comp = connect("member")("GET", "/api/storage/slim")
    assert resp_comp.status_code == 200
    body_comp = resp_comp.get_json()
    assert body_comp["state"] == "compacting"
    assert body_comp["compact_job"]["status"] == "running"
    assert body_comp["compact_job"]["job_id"] == "job-comp-live"
    assert body_comp["compact_job"]["stage"] == "compacting"

    # 3. Persisted compact_result survives a subsequent unrelated normal restart overwriting restart_status.json.
    runtime.write_json(
        runtime.get_storage_compact_result_path(),
        {
            "ok": True,
            "status": "succeeded",
            "job_id": "job-comp-live",
            "before_bytes": 10_000_000,
            "after_bytes": 4_000_000,
            "freed_bytes": 6_000_000,
            "auto_vacuum_after": "INCREMENTAL",
            "duration_seconds": 12.3,
            "finished_at": "2026-12-09T12:15:00Z",
            "error": None,
        },
    )
    runtime.write_json(
        runtime.get_restart_status_path(),
        {
            "ok": True,
            "job_id": "job-normal-later",
            "state": "succeeded",
            "trigger": "web-ui",
        },
    )
    resp_after = connect("member")("GET", "/api/storage/slim")
    assert resp_after.status_code == 200
    compact_job = resp_after.get_json()["compact_job"]
    assert compact_job["status"] == "succeeded"
    assert compact_job["job_id"] == "job-comp-live"
    assert compact_job["freed_bytes"] == 6_000_000
    assert compact_job["auto_vacuum_after"] == "INCREMENTAL"


def test_get_storage_slim_cache_hit_and_refresh_bypass(slim_api, monkeypatch):
    connect, _db_path = slim_api
    calls = {"count": 0}
    real_plan = sqlite_slimming.plan_slim

    def spy_plan(*args, **kwargs):
        calls["count"] += 1
        return real_plan(*args, **kwargs)

    monkeypatch.setattr(sqlite_slimming, "plan_slim", spy_plan)
    member = connect("member")

    assert member("GET", "/api/storage/slim").status_code == 200
    assert calls["count"] == 1

    # Cached within 60s TTL: does not re-scan DB.
    assert member("GET", "/api/storage/slim").status_code == 200
    assert calls["count"] == 1

    # ?refresh=1 bypasses cache and rescans.
    assert member("GET", "/api/storage/slim?refresh=1").status_code == 200
    assert calls["count"] == 2


# ---------------------------------------------------------------------------
# 3. POST /api/storage/slim/online, /cancel, on_progress, and single-flight 409
# ---------------------------------------------------------------------------


def test_run_slim_on_progress_callback_reports_snapshots(slim_api):
    _connect, db_path = slim_api
    _seed_archived_thinking_rows(db_path, count=3, sig_size=4096)

    snapshots: list[dict] = []
    engine = db.create_sqlite_engine(db_path=db_path)
    try:
        res = sqlite_slimming.run_slim(
            engine,
            compact=False,
            max_batches=10,
            batch_rows=1,
            db_path=db_path,
            on_progress=snapshots.append,
        )
    finally:
        engine.dispose()

    assert res["status"] == "ok"
    assert res["modified_rows"] == 3
    assert len(snapshots) >= 4
    for snap in snapshots:
        assert set(snap.keys()) == {"stage", "batches_done", "batches_total", "freed_bytes", "percent"}
        assert snap["batches_total"] == 10
        assert 0 <= snap["percent"] <= 100
    assert snapshots[-1]["stage"] == "completed"
    assert snapshots[-1]["percent"] == 100
    assert snapshots[-1]["freed_bytes"] > 0


def test_online_slim_lifecycle_conflict_and_cache_invalidation(slim_api):
    connect, db_path = slim_api
    _seed_archived_thinking_rows(db_path, count=3, sig_size=4096)
    member = connect("member")

    before = member("GET", "/api/storage/slim").get_json()
    assert any(item["id"] == "thinking_signatures" for item in before["breakdown"])

    start_resp = member("POST", "/api/storage/slim/online")
    assert start_resp.status_code == 200
    start_body = start_resp.get_json()
    assert start_body["ok"] is True
    assert start_body["online_job"]["job_id"]

    # Wait for background worker to finish.
    deadline = time.monotonic() + 5.0
    final_status = None
    while time.monotonic() < deadline:
        polled = member("GET", "/api/storage/slim").get_json()
        final_status = polled["online_job"]["status"]
        if final_status in ("completed", "failed", "cancelled"):
            break
        time.sleep(0.05)

    assert final_status == "completed"
    after = member("GET", "/api/storage/slim").get_json()
    assert after["online_job"]["percent"] == 100
    assert after["online_job"]["freed_bytes"] > 0
    assert not any(item["id"] == "thinking_signatures" for item in after["breakdown"])


def test_online_slim_cancel_conflict_and_no_rescan_while_running(slim_api, monkeypatch):
    connect, db_path = slim_api
    _seed_archived_thinking_rows(db_path, count=4, sig_size=4096)
    member = connect("member")

    # Populate cache first so we can verify GET does NOT rescan while online job is running.
    assert member("GET", "/api/storage/slim").status_code == 200

    entered = threading.Event()
    release = threading.Event()
    plan_calls = {"count": 0}
    real_plan = sqlite_slimming.plan_slim
    real_run = sqlite_slimming.run_slim

    def spy_plan(*args, **kwargs):
        plan_calls["count"] += 1
        return real_plan(*args, **kwargs)

    def gated_run_slim(engine, **kwargs):
        cancel_event = kwargs.get("cancel_event")
        on_progress = kwargs.get("on_progress")

        def wrapped_progress(snap):
            if on_progress:
                on_progress(snap)
            if snap.get("batches_done", 0) >= 1 and not entered.is_set():
                entered.set()
                # Wait until cancel endpoint is called or timeout.
                release.wait(timeout=5.0)
                if cancel_event is not None:
                    # Wait briefly to ensure cancel_event is observed by run_slim loop.
                    pass

        kwargs["batch_rows"] = 1
        kwargs["on_progress"] = wrapped_progress
        return real_run(engine, **kwargs)

    monkeypatch.setattr(sqlite_slimming, "plan_slim", spy_plan)
    monkeypatch.setattr(sqlite_slimming, "run_slim", gated_run_slim)

    resp = member("POST", "/api/storage/slim/online")
    assert resp.status_code == 200
    assert entered.wait(timeout=5.0), "online slim worker did not flush first batch"

    # While running: GET returns running-online without calling plan_slim!
    mid = member("GET", "/api/storage/slim").get_json()
    assert mid["state"] == "running-online"
    assert mid["online_job"]["status"] == "running"
    assert mid["online_job"]["batches_done"] >= 1
    assert plan_calls["count"] == 0

    # Second online start returns 409 slim_in_progress.
    dup = member("POST", "/api/storage/slim/online")
    assert dup.status_code == 409
    assert dup.get_json()["code"] == "slim_in_progress"

    # Compact while online slim is running returns 409 slim_in_progress.
    compact_conflict = member("POST", "/api/storage/slim/compact")
    assert compact_conflict.status_code == 409
    assert compact_conflict.get_json()["code"] == "slim_in_progress"

    # Cancel cooperatively.
    cancel_resp = member("POST", "/api/storage/slim/cancel")
    assert cancel_resp.status_code == 200
    assert cancel_resp.get_json()["online_job"]["status"] == "cancelling"
    release.set()

    deadline = time.monotonic() + 5.0
    final_job = None
    while time.monotonic() < deadline:
        polled = member("GET", "/api/storage/slim").get_json()
        final_job = polled["online_job"]
        if final_job["status"] in ("cancelled", "completed", "failed"):
            break
        time.sleep(0.05)

    assert final_job is not None
    assert final_job["status"] == "cancelled"
    assert final_job["batches_done"] >= 1
    assert final_job["freed_bytes"] > 0

    # Cancel is idempotent when already cancelled.
    again = member("POST", "/api/storage/slim/cancel")
    assert again.status_code == 200
    assert again.get_json()["online_job"]["status"] == "cancelled"


def test_online_slim_rejected_when_restart_in_flight(slim_api, monkeypatch):
    connect, _db_path = slim_api
    monkeypatch.setattr(ui_server, "_restart_in_flight", lambda: True)
    resp = connect("member")("POST", "/api/storage/slim/online")
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "restart_in_progress"


# ---------------------------------------------------------------------------
# 4. POST /api/storage/slim/compact guards and happy path
# ---------------------------------------------------------------------------


def test_compact_endpoint_guards_and_happy_path(slim_api, monkeypatch):
    connect, _db_path = slim_api
    member = connect("member")

    # 1. Restart in flight -> 409 restart_in_progress
    monkeypatch.setattr(ui_server, "_restart_in_flight", lambda: True)
    r_restart = member("POST", "/api/storage/slim/compact")
    assert r_restart.status_code == 409
    assert r_restart.get_json()["code"] == "restart_in_progress"
    monkeypatch.setattr(ui_server, "_restart_in_flight", lambda: False)

    # 2. Desktop provenance refusal -> 409 restart_refused
    refusal = runtime.DesktopRuntimeClaimRefused(
        part="service",
        reason="runtime_id_mismatch",
    )
    monkeypatch.setattr(runtime, "desktop_provenance_refusal", lambda include_ui=True: refusal)
    r_refused = member("POST", "/api/storage/slim/compact")
    assert r_refused.status_code == 409
    assert r_refused.get_json()["code"] == "restart_refused"
    monkeypatch.setattr(runtime, "desktop_provenance_refusal", lambda include_ui=True: None)

    # 3. Insufficient disk space -> 409 insufficient_disk_space
    monkeypatch.setattr(
        sqlite_slimming.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(total=10**9, used=10**9 - 100, free=100),
    )
    r_disk = member("POST", "/api/storage/slim/compact")
    assert r_disk.status_code == 409
    disk_body = r_disk.get_json()
    assert disk_body["code"] == "insufficient_disk_space"
    assert disk_body["disk_free_bytes"] == 100
    assert disk_body["disk_shortfall_bytes"] > 0

    # 4. Happy path -> writes restarting status + schedules restart_supervisor with offline_action
    monkeypatch.setattr(
        sqlite_slimming.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(total=10**12, used=0, free=10**12),
    )
    scheduled_calls: list[dict] = []

    def fake_schedule_restart(**kwargs):
        scheduled_calls.append(kwargs)
        return {
            "ok": None,
            "job_id": "job-compact-123",
            "state": "scheduled",
            "trigger": kwargs["trigger"],
            "scope": kwargs["scope"],
            "offline_action": kwargs["offline_action"],
            "delay_seconds": kwargs["delay_seconds"],
        }

    monkeypatch.setattr(restart_supervisor, "schedule_restart", fake_schedule_restart)

    r_ok = member("POST", "/api/storage/slim/compact")
    assert r_ok.status_code == 200
    ok_body = r_ok.get_json()
    assert ok_body["ok"] is True
    assert ok_body["compact_job"]["status"] == "scheduled"
    assert ok_body["compact_job"]["job_id"] == "job-compact-123"
    assert scheduled_calls == [
        {
            "delay_seconds": 0.5,
            "trigger": "storage_compact",
            "scope": "all",
            "offline_action": "storage_compact",
        }
    ]
    status = runtime.read_status()
    assert status["state"] == "restarting"
    assert status["detail"] == "compacting database"


# ---------------------------------------------------------------------------
# 5. EXPLAIN QUERY PLAN and bounded plan_slim safety
# ---------------------------------------------------------------------------


def test_running_agents_and_status_queries_explain_query_plan(slim_api):
    _connect, db_path = slim_api
    _seed_open_turns(db_path)

    engine = db.create_sqlite_engine(db_path=db_path, read_only=True)
    try:
        with engine.connect() as conn:
            assert sqlite_slimming.count_running_agents(conn) == 2

            for index_name, predicate in sqlite_slimming._OPEN_TURN_QUERIES:
                plan = [
                    str(row[3])
                    for row in conn.exec_driver_sql(
                        f"EXPLAIN QUERY PLAN SELECT session_id FROM session_turns "
                        f"INDEXED BY {index_name} WHERE {predicate}"
                    ).fetchall()
                ]
                assert any(index_name in step for step in plan), plan
                assert not any("TEMP B-TREE" in step for step in plan), plan
                assert not any("agent_sessions" in step or "agent_events" in step for step in plan), plan

            # O(1) rowid boundary seek on agent_runs for legacy index estimation.
            for fn in ("MIN", "MAX"):
                plan = [
                    str(row[3])
                    for row in conn.exec_driver_sql(
                        f"EXPLAIN QUERY PLAN SELECT COALESCE({fn}(rowid), 0) FROM agent_runs"
                    ).fetchall()
                ]
                assert any("SEARCH agent_runs" in step for step in plan), plan
                assert not any("TEMP B-TREE" in step for step in plan), plan

        # Bounded plan_slim(max_seconds=0.0) exits cleanly without stalling.
        bounded = sqlite_slimming.plan_slim(engine, max_seconds=0.0)
        assert bounded["running_agents_count"] == 2
        assert "categories" in bounded

        # fast_only snapshot completes without touching messages rows.
        fast = sqlite_slimming.build_storage_status_snapshot(engine, db_path, fast_only=True)
        assert fast["running_agents_count"] == 2
        assert fast["auto_vacuum"] == "INCREMENTAL"
    finally:
        engine.dispose()


def test_plan_slim_deadline_bounds_session_rule_preparation(slim_api, monkeypatch):
    _connect, db_path = slim_api
    _seed_archived_thinking_rows(db_path, count=2, sig_size=2048)
    _seed_cache_baseline_row(db_path, baseline_size=1024)

    compaction_lookups = {"count": 0}
    real_floor = sqlite_slimming._latest_clean_compaction_floor

    def spy_floor(*args, **kwargs):
        compaction_lookups["count"] += 1
        return real_floor(*args, **kwargs)

    monkeypatch.setattr(sqlite_slimming, "_latest_clean_compaction_floor", spy_floor)

    engine = db.create_sqlite_engine(db_path=db_path, read_only=True)
    try:
        bounded = sqlite_slimming.plan_slim(engine, max_seconds=0.0)
        assert bounded["estimated"] is True
        assert compaction_lookups["count"] == 0
    finally:
        engine.dispose()


def test_get_storage_slim_single_flight_publishes_cache_before_waking_waiters(slim_api, monkeypatch):
    _connect, _db_path = slim_api
    scan_entered = threading.Event()
    release_scan = threading.Event()
    calls = {"count": 0}
    real_scan = ui_server._scan_storage_slim_snapshot

    def gated_scan(db_path, *, fast_only):
        calls["count"] += 1
        scan_entered.set()
        release_scan.wait(timeout=5.0)
        return real_scan(db_path, fast_only=fast_only)

    monkeypatch.setattr(ui_server, "_scan_storage_slim_snapshot", gated_scan)

    results: list[dict] = []
    errors: list[BaseException] = []

    def worker():
        try:
            results.append(ui_server._get_storage_slim_status(force_refresh=False))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    threads[0].start()
    assert scan_entered.wait(timeout=5.0)
    for t in threads[1:]:
        t.start()
    # Give waiters time to block on the in-flight scan event before releasing.
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        time.sleep(0.02)
        if calls["count"] == 1:
            break
    time.sleep(0.05)
    release_scan.set()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    assert len(results) == 4
    assert calls["count"] == 1


def test_shutdown_drains_online_slimming_worker_and_releases_lease(slim_api, monkeypatch):
    connect, db_path = slim_api
    _seed_archived_thinking_rows(db_path, count=3, sig_size=4096)
    entered = threading.Event()
    real_run = sqlite_slimming.run_slim

    def gated_run(engine, **kwargs):
        cancel_event = kwargs.get("cancel_event")
        on_progress = kwargs.get("on_progress")

        def wrapped_progress(snap):
            if on_progress:
                on_progress(snap)
            if snap.get("batches_done", 0) >= 1 and not entered.is_set():
                entered.set()
                if cancel_event is not None:
                    cancel_event.wait(timeout=5.0)

        kwargs["batch_rows"] = 1
        kwargs["on_progress"] = wrapped_progress
        return real_run(engine, **kwargs)

    monkeypatch.setattr(sqlite_slimming, "run_slim", gated_run)

    resp = connect("member")("POST", "/api/storage/slim/online")
    assert resp.status_code == 200
    assert entered.wait(timeout=5.0)

    drained = ui_server.drain_storage_slimming_on_shutdown(timeout_seconds=5.0)
    assert drained is True

    # Confirm persistent lease in state_meta was released cleanly.
    engine = db.create_sqlite_engine(db_path=db_path)
    try:
        with engine.connect() as conn:
            lease = sqlite_slimming._read_meta(conn, sqlite_slimming.SLIM_LEASE_KEY)
            assert lease is None
        # Subsequent slimming run succeeds immediately instead of returning busy.
        follow_up = real_run(engine, compact=False, max_batches=10, db_path=db_path)
        assert follow_up["status"] == "ok"
    finally:
        engine.dispose()


def test_storage_error_sanitization_prevents_sql_param_leakage(slim_api, monkeypatch):
    from sqlalchemy.exc import OperationalError

    connect, _db_path = slim_api
    secret = "SUPER_SECRET_VAULT_PAYLOAD_XYZ_987"
    sqla_err = OperationalError(
        "UPDATE messages SET content_json = ?",
        (secret,),
        sqlite3.OperationalError("database is locked"),
    )

    sanitized = sqlite_slimming.sanitize_storage_error(sqla_err)
    assert sanitized == "OperationalError: database is locked"
    assert secret not in sanitized
    assert "UPDATE messages" not in sanitized
    assert len(sanitized) <= 240

    noisy = RuntimeError("line1\n\x00\x07" + ("A" * 400))
    sanitized_noisy = sqlite_slimming.sanitize_storage_error(noisy)
    assert len(sanitized_noisy) <= 240
    assert "\n" not in sanitized_noisy
    assert "\x00" not in sanitized_noisy

    # End-to-end via POST /api/storage/slim/online -> GET /api/storage/slim.
    def failing_run_slim(*args, **kwargs):
        raise sqla_err

    monkeypatch.setattr(sqlite_slimming, "run_slim", failing_run_slim)
    member = connect("member")
    assert member("POST", "/api/storage/slim/online").status_code == 200

    deadline = time.monotonic() + 5.0
    job = None
    while time.monotonic() < deadline:
        job = member("GET", "/api/storage/slim").get_json()["online_job"]
        if job["status"] == "failed":
            break
        time.sleep(0.05)

    assert job is not None and job["status"] == "failed"
    assert job["error"] == "Online storage slimming failed: OperationalError: database is locked"
    assert secret not in job["error"]
    assert "UPDATE messages" not in job["error"]


def test_storage_api_localizes_errors_for_zh_language(slim_api, monkeypatch):
    from vibe.i18n import t

    connect, _db_path = slim_api
    monkeypatch.setattr(ui_server, "_request_ui_language", lambda: "zh")
    monkeypatch.setattr(
        sqlite_slimming.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(total=10**9, used=10**9 - 100, free=100),
    )

    member = connect("member")
    resp = member("POST", "/api/storage/slim/compact")
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["code"] == "insufficient_disk_space"
    assert body["error"] == t("storageSlim.insufficientDiskSpace", "zh")

    # Persisted failed compact result localizes when read via GET /api/storage/slim.
    runtime.write_json(
        runtime.get_storage_compact_result_path(),
        {
            "ok": False,
            "status": "failed",
            "job_id": "job-comp-zh",
            "before_bytes": 1000,
            "after_bytes": 1000,
            "freed_bytes": 0,
            "auto_vacuum_after": "NONE",
            "duration_seconds": 0.5,
            "finished_at": "2026-12-09T12:20:00Z",
            "error": "offline compaction did not complete: insufficient_free_space",
            "error_code": "compact_deferred",
            "error_reason": "insufficient_free_space",
        },
    )
    status_body = member("GET", "/api/storage/slim").get_json()
    assert status_body["compact_job"]["status"] == "failed"
    assert status_body["compact_job"]["error"] == t(
        "storageSlim.compactDeferred", "zh", reason="insufficient_free_space"
    )


def test_plan_slim_progress_handler_interrupts_long_query_and_resets(slim_api, monkeypatch):
    from sqlalchemy.exc import OperationalError

    _connect, db_path = slim_api
    _seed_archived_thinking_rows(db_path, count=2, sig_size=2048)

    def interrupted_iter(*args, **kwargs):
        raise OperationalError("SELECT ...", {}, sqlite3.OperationalError("interrupted"))

    monkeypatch.setattr(sqlite_slimming, "_iter_thinking_candidates_readonly", interrupted_iter)

    engine = db.create_sqlite_engine(db_path=db_path, read_only=True)
    try:
        res = sqlite_slimming.plan_slim(engine, max_seconds=1.0)
        assert res["estimated"] is True
        # Connection remains usable after progress handler cleanup in finally.
        with engine.connect() as conn:
            assert int(conn.exec_driver_sql("SELECT 1").scalar() or 0) == 1
    finally:
        engine.dispose()


def test_status_snapshot_clamps_reclaimable_bytes_to_db_bytes(slim_api, monkeypatch):
    _connect, db_path = slim_api
    actual_size = db_path.stat().st_size

    def inflated_plan(*args, **kwargs):
        return {
            "database_bytes": actual_size,
            "reclaimable_freelist_bytes": 4096,
            "freelist_count": 1,
            "auto_vacuum_mode": "NONE",
            "orphan_legacy_indexes": ["ix_background_runs_status"],
            "legacy_indexes_bytes": actual_size * 3,
            "running_agents_count": 0,
            "last_run": None,
            "categories": {
                "thinking_signatures": {"eligible_rows": 100, "reclaimable_bytes": actual_size * 4},
                "cache_baselines": {"eligible_rows": 50, "reclaimable_bytes": actual_size * 2},
                "skill_catalogs": {"eligible_rows": 0, "reclaimable_bytes": 0},
                "vault_audit_snapshots": {"eligible_rows": 0, "reclaimable_bytes": 0},
            },
        }

    monkeypatch.setattr(sqlite_slimming, "plan_slim", inflated_plan)

    engine = db.create_sqlite_engine(db_path=db_path, read_only=True)
    try:
        snap = sqlite_slimming.build_storage_status_snapshot(engine, db_path)
        assert snap["reclaimable_bytes"] <= snap["db_bytes"]
        assert snap["estimated_after_bytes"] >= 0
        assert sum(item["bytes"] for item in snap["breakdown"]) <= snap["db_bytes"]
    finally:
        engine.dispose()


def test_compact_disk_space_preflight_uses_logical_database_size_under_wal(tmp_path):
    wal_db = tmp_path / "wal_growth.sqlite"
    conn = sqlite3.connect(str(wal_db))
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.execute("CREATE TABLE blobs (id INTEGER PRIMARY KEY, body TEXT)")
        # Write ~1 MiB into WAL without checkpointing into main file.
        conn.executemany("INSERT INTO blobs (body) VALUES (?)", [("X" * 16384,) for _ in range(80)])
        conn.commit()
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
        logical_bytes = page_size * page_count
        file_bytes = wal_db.stat().st_size
        assert logical_bytes > file_bytes * 4

        preflight = sqlite_slimming.compact_disk_space_preflight(
            wal_db,
            disk_usage=lambda _p: SimpleNamespace(total=10**12, used=0, free=10**12),
        )
        assert preflight["db_bytes"] == logical_bytes
        expected_required = 2 * logical_bytes + preflight["wal_bytes"] + sqlite_slimming.VACUUM_FREE_SPACE_MARGIN_BYTES
        assert preflight["disk_required_bytes"] == expected_required
    finally:
        conn.close()


def test_scan_cache_baseline_candidates_enforces_deadline_inside_row_loop(slim_api, monkeypatch):
    _connect, db_path = slim_api
    # Seed 4 cache-bearing rows in a single rowid window.
    engine = db.create_sqlite_engine(db_path=db_path)
    try:
        stamp = _iso(_NOW)
        with engine.begin() as conn:
            conn.execute(
                agent_sessions.insert().values(
                    id="ses_cache_deadline",
                    scope_id=None,
                    agent_id=None,
                    agent_name="vibey",
                    agent_backend="vibey",
                    agent_variant="vibey",
                    session_anchor="anchor-ses_cache_deadline",
                    native_session_id="native-ses_cache_deadline",
                    title="Cache deadline",
                    status="active",
                    visibility="foreground",
                    pinned=0,
                    agent_status="idle",
                    metadata_json="{}",
                    created_at=stamp,
                    updated_at=stamp,
                    last_active_at=stamp,
                )
            )
            for idx in range(4):
                payload = json.dumps(
                    {
                        "model": {
                            "version": 1,
                            "message": {
                                "role": "assistant",
                                "content": [{"type": "text", "text": f"reply {idx}"}],
                                "origin": {"provider": "anthropic", "api": "anthropic", "model": "claude-sonnet"},
                                "stop_reason": "stop",
                            },
                            "cache": {
                                "version": 1,
                                "started_at": 2000.0 + idx,
                                "provider": "anthropic",
                                "protocol": "anthropic",
                                "model": "claude-sonnet",
                                "source_id": "src_12345678",
                                "via_hub": False,
                                "route": "r" * 64,
                                "route_hashes": ["h" * 64 for _ in range(9)],
                                "prefix": [["sys", 0, 128], ["u1", 1, 2048]],
                                "tool_hashes": {"read": "t" * 64, "write": "u" * 64},
                                "context_seq": idx + 1,
                                "lifetime_s": 300,
                                "input_tokens": 1200,
                                "causes": [],
                                "writes_by_ttl": {},
                                "cache_write_basis": "reported",
                            },
                        }
                    }
                )
                conn.execute(
                    messages.insert().values(
                        id=f"msg_cache_dl_{idx:02d}",
                        scope_id=None,
                        session_id="ses_cache_deadline",
                        platform="avibe",
                        author="agent",
                        type="assistant",
                        content_text=f"reply {idx}",
                        content_json=payload,
                        metadata_json="{}",
                        created_at=stamp,
                        updated_at=stamp,
                        context_seq=idx + 1,
                    )
                )

        # Advance clock past deadline after transforming the first 2 rows inside the window.
        transforms = {"count": 0}
        real_strip = sqlite_slimming._strip_cache_baselines_from_json
        clock = {"now": 100.0}

        def counting_strip(raw_json):
            transforms["count"] += 1
            if transforms["count"] >= 2:
                clock["now"] = 200.0
            return real_strip(raw_json)

        monkeypatch.setattr(sqlite_slimming, "_strip_cache_baselines_from_json", counting_strip)
        monkeypatch.setattr(sqlite_slimming.time, "monotonic", lambda: clock["now"])

        with engine.connect() as conn:
            est_rows, est_bytes, estimated = sqlite_slimming._scan_cache_baseline_candidates(
                conn, deadline=150.0
            )
        assert estimated is True
        assert transforms["count"] == 2
        assert est_rows == 4
        assert est_bytes > 0
    finally:
        engine.dispose()
