from __future__ import annotations

from storage.agent_session_rows import create_agent_session_row
from storage.background import SQLiteBackgroundTaskStore
from storage.importer import ensure_sqlite_state
from tests.ui_server_test_helpers import _remote_peer, _save_config, csrf_headers
from vibe import remote_access, ui_server


def _seed_harness_definitions(tmp_path) -> tuple[str, str, str]:
    """Seed one rich task, one rich watch (with runtime + in-flight run), and one removed watch."""
    ensure_sqlite_state()
    store = SQLiteBackgroundTaskStore()
    try:
        with store.engine.begin() as conn:
            sid = create_agent_session_row(
                conn,
                scope_id=None,
                session_anchor=None,
                agent_id=None,
                agent_name="vibey",
                agent_backend="vibey",
                workdir=str(tmp_path),
                title="Deploy session",
            )
        ts = "2026-12-12T10:00:00+00:00"
        store.upsert_scheduled_task(
            {
                "id": "task-live",
                "name": "Nightly check",
                "agent_name": "vibey",
                "session_id": sid,
                "prompt": "Check release health",
                "schedule_type": "cron",
                "cron": "0 9 * * *",
                "enabled": True,
                "created_at": ts,
                "updated_at": ts,
                "metadata": {"public_tag": "ok", "resource_user_context": {"subject": "secret"}},
            }
        )
        store.upsert_watch(
            {
                "id": "watch-live",
                "name": "PR CI watch",
                "agent_name": "vibey",
                "session_id": sid,
                "shell_command": "echo waiting",
                "mode": "forever",
                "enabled": True,
                "created_at": ts,
                "updated_at": ts,
                "metadata": {"public_tag": "watch-ok", "resource_user_context": {"subject": "secret"}},
            }
        )
        store.upsert_watch(
            {
                "id": "watch-removed",
                "name": "Removed watch",
                "shell_command": "echo gone",
                "enabled": False,
                "created_at": ts,
                "updated_at": ts,
            }
        )
        store.remove_task("watch-removed")
        store.enqueue_run(
            {
                "id": "run-watch-live",
                "request_type": "watch",
                "definition_id": "watch-live",
                "status": "processing",
                "agent_name": "vibey",
                "session_id": sid,
                "message": "watch event",
                "created_at": ts,
                "updated_at": ts,
            }
        )
        return sid, "task-live", "watch-live"
    finally:
        store.close()


def test_harness_single_definition_get_parity_404_and_cache_control(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _sid, task_id, watch_id = _seed_harness_definitions(tmp_path)

    client = ui_server.app.test_client()

    # Exact row parity with unpaginated list endpoints (including enriched fields & metadata redaction).
    listed_task = next(row for row in client.get("/api/harness/tasks").get_json()["tasks"] if row["id"] == task_id)
    listed_watch = next(row for row in client.get("/api/harness/watches").get_json()["watches"] if row["id"] == watch_id)

    task_res = client.get(f"/api/harness/tasks/{task_id}")
    watch_res = client.get(f"/api/harness/watches/{watch_id}")

    assert task_res.status_code == 200
    assert watch_res.status_code == 200
    assert "no-store" in task_res.headers.get("Cache-Control", "").lower()
    assert "no-store" in watch_res.headers.get("Cache-Control", "").lower()

    task_body = task_res.get_json()
    watch_body = watch_res.get_json()
    assert task_body["ok"] is True
    assert watch_body["ok"] is True
    # Existing fields stay identical; only detail adds the cross-kind classification and owner.
    for key, body, listed, group in (("task", task_body, listed_task, "waiting"),
                                     ("watch", watch_body, listed_watch, "waiting")):
        detail = dict(body[key])
        assert detail.pop("owner") == dict(session_id=_sid, title="Deploy session", handle=None, deleted=False)
        assert detail.pop("wait_group") == group
        assert detail == listed
    assert task_body["task"]["session_title"] == "Deploy session"
    assert task_body["task"]["next_run_at"]
    assert "resource_user_context" not in task_body["task"].get("metadata", {})
    assert watch_body["watch"]["session_title"] == "Deploy session"
    assert watch_body["watch"]["lifecycle_state"] == "running"
    assert "runtime" in watch_body["watch"]
    assert "process_alive" in watch_body["watch"]
    assert "waiting_since" in watch_body["watch"]
    assert "resource_user_context" not in watch_body["watch"].get("metadata", {})

    # 404 coded response for missing IDs, removed definitions, and cross-type lookups.
    for path, expected_message in (
        ("/api/harness/tasks/does-not-exist", "Task not found"),
        ("/api/harness/watches/does-not-exist", "Watch not found"),
        ("/api/harness/watches/watch-removed", "Watch not found"),
        (f"/api/harness/tasks/{watch_id}", "Task not found"),
        (f"/api/harness/watches/{task_id}", "Watch not found"),
    ):
        missing = client.get(path)
        assert missing.status_code == 404, path
        assert "no-store" in missing.headers.get("Cache-Control", "").lower()
        assert missing.get_json() == {
            "ok": False,
            "code": "not_found",
            "message": expected_message,
            "error": {"code": "not_found", "message": expected_message},
        }


def test_harness_single_definition_get_uses_read_only_store_without_list_scan(monkeypatch, tmp_path):
    from storage import device_migration_target

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _sid, task_id, watch_id = _seed_harness_definitions(tmp_path)
    monkeypatch.setattr(device_migration_target, "device_boundary", lambda _script: None)

    def _forbid_list(self, *args, **kwargs):
        raise AssertionError("single-definition GET must not scan list_scheduled_tasks / list_watches")

    monkeypatch.setattr(SQLiteBackgroundTaskStore, "list_scheduled_tasks", _forbid_list)
    monkeypatch.setattr(SQLiteBackgroundTaskStore, "list_watches", _forbid_list)

    read_only_flags: list[bool] = []
    orig_init = SQLiteBackgroundTaskStore.__init__

    def _spy_init(self, *args, **kwargs):
        read_only_flags.append(bool(kwargs.get("read_only", False)))
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(SQLiteBackgroundTaskStore, "__init__", _spy_init)
    with ui_server._HARNESS_READ_READY_LOCK:
        ui_server._HARNESS_READ_READY_INODES.clear()

    client = ui_server.app.test_client()
    # First read warms the inode readiness memo; subsequent single-definition reads open read_only=True.
    assert client.get(f"/api/harness/tasks/{task_id}").status_code == 200
    assert client.get(f"/api/harness/watches/{watch_id}").status_code == 200
    assert client.get(f"/api/harness/tasks/{task_id}").status_code == 200
    assert read_only_flags == [False, True, True]


def test_harness_single_definition_get_enforces_remote_rbac(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path)
    _sid, task_id, watch_id = _seed_harness_definitions(tmp_path)

    client = ui_server.app.test_client()
    remote = {"base_url": "https://alex.avibe.bot", "environ_base": _remote_peer()}

    # Unauthenticated remote requests are rejected with 401.
    assert client.get(f"/api/harness/tasks/{task_id}", **remote).status_code == 401
    assert client.get(f"/api/harness/watches/{watch_id}", **remote).status_code == 401

    def _set_role(role: str) -> None:
        cookie = remote_access.make_session_cookie(
            config,
            f"{role}@example.com",
            f"sub-{role}",
            session_claims={
                "vibe_instance_id": "inst_123",
                "vibe_instance_role": role,
                "vibe_instance_access_source": "organization_group",
                "vibe_instance_authorization_revision": (
                    remote_access.current_authorization_revision(config) or 0
                ),
            },
        )
        client.set_cookie(remote_access.SESSION_COOKIE_NAME, cookie, domain="alex.avibe.bot")

    # Viewer lacks Harness capability -> 403.
    _set_role("viewer")
    assert client.get(f"/api/harness/tasks/{task_id}", **remote).status_code == 403
    assert client.get(f"/api/harness/watches/{watch_id}", **remote).status_code == 403

    run = f"/api/harness/tasks/{task_id}/run"
    assert client.get("/api/harness/waits", **remote).status_code == 403
    assert client.get("/api/harness/waits/counts", **remote).status_code == 403
    assert client.post(run, headers=csrf_headers(client, remote["base_url"]), **remote).status_code == 403

    # Member and owner are authorized -> 200 for present, 404 for absent.
    for role in ("member", "owner"):
        _set_role(role)
        assert client.get(f"/api/harness/tasks/{task_id}", **remote).status_code == 200
        assert client.get(f"/api/harness/watches/{watch_id}", **remote).status_code == 200
        assert client.get("/api/harness/watches/missing", **remote).status_code == 404
        assert client.post(run, headers=csrf_headers(client, remote["base_url"]), **remote).status_code == 200
