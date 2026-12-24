"""Harness HTTP routes (tasks, watches, runs, bootstrap) extracted from ``vibe.ui_server``."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from pathlib import Path
import threading
from typing import Any

from core.read_attribution import track_read_op
from vibe.ui_compat import jsonify, request


def _ui_server():
    from vibe import ui_server

    return ui_server


_HARNESS_READ_READY_LOCK = threading.Lock()
_HARNESS_READ_READY_INODES: set[tuple[str, int, int]] = set()


def _harness_read_only_memo_allowed(resolved_db: Path) -> bool:
    from core import device_channel_release

    if not device_channel_release.SHIPS_V1:
        return True
    from storage.device_migration_target import device_boundary
    from storage.migrations import _script_directory, alembic_config

    return device_boundary(_script_directory(alembic_config(resolved_db))) is None


@contextmanager
def _harness_store(*, read_only: bool = False):
    # Each request reads current rows; unlike the scheduler it doesn't keep a
    # mirror or need a dedicated data_version connection from the shared pool.
    # For read-only GET handlers, once a DB inode has passed schema and index
    # readiness once in this process (and remains admitted in
    # ``storage.db._checked_sqlite_paths`` with no active device-cut boundary),
    # open it with ``read_only=True`` so requests skip redundant preflight and
    # index-inspection connections.
    from storage import db as storage_db
    from storage.background import SQLiteBackgroundTaskStore

    ui_server = _ui_server()
    use_read_only = False
    memo_allowed = False
    resolved_db: Path | None = None
    if read_only:
        try:
            resolved_db = storage_db.resolve_sqlite_path(ui_server.paths.get_sqlite_state_path())
            memo_allowed = _harness_read_only_memo_allowed(resolved_db)
            if memo_allowed:
                st = resolved_db.stat()
                if st.st_size > 0:
                    identity = (st.st_dev, st.st_ino)
                    with storage_db._cached_engine_lock:
                        admitted = storage_db._checked_sqlite_paths.get(resolved_db) == identity
                    if admitted:
                        with ui_server._HARNESS_READ_READY_LOCK:
                            use_read_only = (
                                str(resolved_db),
                                st.st_dev,
                                st.st_ino,
                            ) in ui_server._HARNESS_READ_READY_INODES
        except Exception:
            use_read_only = False

    store = SQLiteBackgroundTaskStore(
        include_private_metadata=False,
        read_only=use_read_only,
        track_changes=False,
        present_harness_agents=True,
    )
    if not use_read_only:
        try:
            target = resolved_db or storage_db.resolve_sqlite_path(store.db_path)
            if memo_allowed if read_only else _harness_read_only_memo_allowed(target):
                st = target.stat()
                if st.st_size > 0:
                    identity = (st.st_dev, st.st_ino)
                    with storage_db._cached_engine_lock:
                        admitted = storage_db._checked_sqlite_paths.get(target) == identity
                    if admitted:
                        with ui_server._HARNESS_READ_READY_LOCK:
                            if len(ui_server._HARNESS_READ_READY_INODES) >= 64:
                                ui_server._HARNESS_READ_READY_INODES.clear()
                            ui_server._HARNESS_READ_READY_INODES.add((str(target), st.st_dev, st.st_ino))
        except Exception:
            pass
    try:
        yield store
    finally:
        store.close()


def _harness_page_request(default_limit: int = 30):
    from storage.pagination import make_page_request

    try:
        limit = int(request.args.get("limit") or default_limit)
        page = int(request.args.get("page") or 1)
        return make_page_request(page=page, limit=limit)
    except (TypeError, ValueError) as exc:
        raise ValueError(str(exc)) from exc


def _harness_status_filter() -> str:
    """``?status=`` for tasks/watches, validated against the store's own filter
    table so the route cannot accept a value the query would reject (or reject
    one it would accept)."""
    from storage.background import DEFINITION_STATUS_FILTERS

    status = request.args.get("status") or "all"
    if status not in DEFINITION_STATUS_FILTERS:
        raise ValueError("status must be one of: " + ", ".join(DEFINITION_STATUS_FILTERS))
    return status


def _harness_query_filter() -> str | None:
    query = (request.args.get("query") or "").strip()
    return query or None


def _harness_exclude_run_type() -> list[str]:
    """``?exclude_run_type=a,b`` — the one parsing site for the Runs tab's
    "hide watcher heartbeats" default. An exclusion (rather than a hardcoded
    include-list) keeps a future run type visible by default."""
    raw = request.args.get("exclude_run_type") or ""
    return [value for value in (part.strip() for part in raw.split(",")) if value]


def _harness_session_filter() -> str | None:
    # ``?session=<id>`` — the background-work banner navigates here to scope a
    # tab to its originating session (the removable "只看本会话" chip).
    session_id = (request.args.get("session_id") or "").strip()
    return session_id or None


def _harness_has_list_params() -> bool:
    return any(key in request.args for key in ("page", "limit", "status", "query", "session_id"))


def _harness_page_payload(page_result, *, items_key: str, counts: dict[str, int]) -> dict[str, Any]:
    return _harness_page_payload_for_status(
        page_result,
        items_key=items_key,
        counts=counts,
        status=request.args.get("status") or "all",
    )


def _harness_page_payload_for_status(
    page_result, *, items_key: str, counts: dict[str, int], status: str
) -> dict[str, Any]:
    # Tasks/watches only — runs build their payload from their own count call.
    from storage.background import definition_status_total

    total = definition_status_total(counts, status)
    return {
        items_key: page_result.items,
        "counts": counts,
        "total": total,
        "page": page_result.page,
        "limit": page_result.limit,
        "has_more": page_result.has_more,
    }


def harness_counts():
    with _ui_server()._harness_store(read_only=True) as store:
        return jsonify(
            {
                "tasks": store.count_scheduled_tasks(),
                "watches": store.count_watches(),
                "runs": store.count_runs_by_status(),
            }
        )


def harness_tasks_list():
    ui_server = _ui_server()
    if not _harness_has_list_params():
        from storage.background import definition_counts_from_rows

        with ui_server._harness_store(read_only=True) as store:
            tasks = store.list_scheduled_tasks()
        counts = definition_counts_from_rows(tasks)
        return jsonify(
            {
                "tasks": tasks,
                "counts": counts,
                "total": counts["total"],
                "page": 1,
                "limit": len(tasks),
                "has_more": False,
            }
        )
    try:
        page_request = _harness_page_request()
        status = _harness_status_filter()
        query = _harness_query_filter()
        session_id = _harness_session_filter()
    except ValueError as exc:
        return jsonify({"ok": False, "code": "invalid_pagination", "message": str(exc)}), 400
    with ui_server._harness_store(read_only=True) as store:
        page_result = store.list_scheduled_tasks_page(
            status=status,
            query=query,
            session_id=session_id,
            page_request=page_request,
            newest_first=True,
        )
        counts = store.count_scheduled_tasks(query=query, session_id=session_id)
    return jsonify(_harness_page_payload(page_result, items_key="tasks", counts=counts))


def harness_waits():
    from storage.waits import GROUPS, read_waits

    group = request.args.get("group", "waiting")
    if group not in GROUPS:
        return jsonify({"ok": False, "code": "invalid_group"}), 400
    try:
        page = _harness_page_request()
    except ValueError:
        return jsonify({"ok": False, "code": "invalid_pagination"}), 400
    with _ui_server()._harness_store(read_only=True) as store:
        return jsonify(read_waits(store, group=group, page=page, owner=request.args.get("owner", "").strip(),
                                  query=request.args.get("q", "").strip()))


def harness_wait_counts():
    from storage.waits import read_waits

    with _ui_server()._harness_store(read_only=True) as store:
        return jsonify(read_waits(store))


def harness_task_run(task_id: str):
    from sqlalchemy import select

    from core.inbox_events import publish_definitions_updated
    from core.scheduled_tasks_models import ScheduledTask
    from core.task_execution_store import TaskExecutionStore
    from storage.models import agent_sessions

    requests = TaskExecutionStore()
    store = requests.sqlite_backend
    try:
        row = store.get_definition_record("scheduled", task_id)
        if not row:
            if store.get_definition_record("watch", task_id):
                return jsonify({"ok": False, "code": "not_a_task"}), 400
            return jsonify({"ok": False, "code": "task_not_found"}), 404
        task = ScheduledTask.from_dict(row)
        busy = False
        # get_definition_record already masks stale create_per_run bindings.
        if task.session_id and not task.has_command:
            with store.engine.connect() as conn:
                busy = conn.scalar(select(agent_sessions.c.agent_status).where(
                    agent_sessions.c.id == task.session_id)) == "running"
        # The CLI's manual fire, not the scheduler's schedule-consuming path.
        try:
            run = requests.enqueue_task_run(task.id, task=task)
        except ValueError as exc:
            # The guard lives in the enqueue transaction. A paused Task is
            # refused; a retired one-shot can still be run by hand.
            if str(exc) == f"definition '{task.id.strip()}' is disabled":
                return jsonify({"ok": False, "code": "task_paused"}), 409
            if not store.get_definition_record("scheduled", task_id):
                return jsonify({"ok": False, "code": "task_not_found"}), 404
            return jsonify({"ok": False, "code": "task_run_refused"}), 409
    finally:
        store.close()
    publish_definitions_updated(definition_type="scheduled")
    return jsonify({"ok": True, "queued": busy, "run": {"id": run.id, "status": "queued",
                    "run_type": run.request_type, "definition_id": task.id}})


def harness_task_detail(task_id: str):
    from storage.waits import add_wait_detail

    ui_server = _ui_server()
    with ui_server._harness_store(read_only=True) as store:
        task = store.get_scheduled_task(task_id)
        add_wait_detail(store, task)
    if not task:
        return ui_server._coded_error_response("not_found", "Task not found", 404)
    return jsonify({"ok": True, "task": task})


def harness_task_patch(task_id: str):
    ui_server = _ui_server()
    payload = request.json or {}
    if "enabled" not in payload:
        return jsonify({"ok": False, "code": "invalid_payload", "message": "missing 'enabled'"}), 400
    enabled = bool(payload["enabled"])
    from storage.background import TaskResumeBlocked, TaskScheduleRetired

    with ui_server._harness_store() as store:
        if not store.get_scheduled_task(task_id):
            return jsonify({"ok": False, "code": "task_not_found"}), 404
        try:
            store.set_definition_enabled(task_id, enabled, definition_type="scheduled")
        except TaskResumeBlocked as exc:
            return ui_server._task_resume_blocked_response(exc)
        except TaskScheduleRetired as exc:
            return ui_server._task_schedule_retired_response(exc)
        task = store.get_scheduled_task(task_id)
    from core.inbox_events import publish_definitions_updated

    publish_definitions_updated(definition_type="scheduled")
    return jsonify({"ok": True, "task": task})


def harness_task_delete(task_id: str):
    with _ui_server()._harness_store() as store:
        if not store.get_scheduled_task(task_id):
            return jsonify({"ok": False, "code": "task_not_found"}), 404
        store.remove_task(task_id)
    from core.inbox_events import publish_definitions_updated

    publish_definitions_updated(definition_type="scheduled")
    return jsonify({"ok": True, "id": task_id})


def harness_watches_list():
    ui_server = _ui_server()
    if not _harness_has_list_params():
        from storage.background import definition_counts_from_rows

        with ui_server._harness_store(read_only=True) as store:
            watches = store.list_watches()
        counts = definition_counts_from_rows(watches)
        return jsonify(
            {
                "watches": watches,
                "counts": counts,
                "total": counts["total"],
                "page": 1,
                "limit": len(watches),
                "has_more": False,
            }
        )
    try:
        page_request = _harness_page_request()
        status = _harness_status_filter()
        query = _harness_query_filter()
        session_id = _harness_session_filter()
    except ValueError as exc:
        return jsonify({"ok": False, "code": "invalid_pagination", "message": str(exc)}), 400
    with ui_server._harness_store(read_only=True) as store:
        page_result = store.list_watches_page(
            status=status,
            query=query,
            session_id=session_id,
            page_request=page_request,
            newest_first=True,
        )
        counts = store.count_watches(query=query, session_id=session_id)
    return jsonify(_harness_page_payload(page_result, items_key="watches", counts=counts))


def harness_watch_detail(watch_id: str):
    from storage.waits import add_wait_detail

    ui_server = _ui_server()
    with ui_server._harness_store(read_only=True) as store:
        watch = store.get_watch(watch_id)
        add_wait_detail(store, watch)
    if not watch:
        return ui_server._coded_error_response("not_found", "Watch not found", 404)
    return jsonify({"ok": True, "watch": watch})


def harness_watch_patch(watch_id: str):
    ui_server = _ui_server()
    payload = request.json or {}
    if "enabled" not in payload:
        return jsonify({"ok": False, "code": "invalid_payload", "message": "missing 'enabled'"}), 400
    enabled = bool(payload["enabled"])
    from storage.background import JobWatchResumeRefused

    with ui_server._harness_store() as store:
        if not store.get_watch(watch_id):
            return jsonify({"ok": False, "code": "watch_not_found"}), 404
        try:
            store.set_definition_enabled(watch_id, enabled, definition_type="watch")
        except JobWatchResumeRefused as exc:
            return ui_server._job_watch_resume_refused_response(exc, watch_id)
        watch = store.get_watch(watch_id)
    from core.inbox_events import publish_definitions_updated

    publish_definitions_updated(definition_type="watch")
    return jsonify({"ok": True, "watch": watch})


def harness_watch_delete(watch_id: str):
    with _ui_server()._harness_store() as store:
        if not store.get_watch(watch_id):
            return jsonify({"ok": False, "code": "watch_not_found"}), 404
        store.remove_task(watch_id)
    from core.inbox_events import publish_definitions_updated

    publish_definitions_updated(definition_type="watch")
    return jsonify({"ok": True, "id": watch_id})


@track_read_op("ui_runs_list")
def harness_runs_list():
    try:
        page_request = _harness_page_request()
    except ValueError as exc:
        return jsonify({"ok": False, "code": "invalid_pagination", "message": str(exc)}), 400
    status = request.args.get("status") or None
    run_type = request.args.get("run_type") or None
    exclude_run_type = _harness_exclude_run_type()
    agent_name = request.args.get("agent_name") or None
    definition_id = request.args.get("definition_id") or None
    query = _harness_query_filter()
    from storage.background import normalize_run_status
    from storage.pagination import PageResult

    with _ui_server()._harness_store(read_only=True) as store:
        counts = store.count_runs_by_status(
            run_type=run_type,
            exclude_run_type=exclude_run_type,
            agent_name=agent_name,
            definition_id=definition_id,
            query=query,
        )
        if not status:
            total = counts["all"]
        elif normalize_run_status(status) == "all":
            total = store.count_runs(
                status=status,
                run_type=run_type,
                exclude_run_type=exclude_run_type,
                agent_name=agent_name,
                definition_id=definition_id,
                query=query,
            )
        else:
            total = int(counts.get(normalize_run_status(status), 0))
        if total == 0 or page_request.offset >= total:
            page_result = PageResult(
                items=[],
                page=page_request.page,
                limit=page_request.limit,
                has_more=False,
            )
        else:
            page_result = store.list_runs_page(
                status=status,
                run_type=run_type,
                exclude_run_type=exclude_run_type,
                agent_name=agent_name,
                definition_id=definition_id,
                query=query,
                page_request=page_request,
                newest_first=True,
            )
        # The types present in the ledger, so the selector can offer one the UI
        # has no built-in name for instead of stranding those rows under All.
        run_types = store.list_run_types()
    return jsonify(
        {
            "runs": page_result.items,
            "counts": counts,
            "run_types": run_types,
            "total": total,
            "page": page_result.page,
            "limit": page_result.limit,
            "has_more": page_result.has_more,
        }
    )


def harness_bootstrap():
    """Initial Harness page payload.

    Counts are global for tab badges; ``page`` mirrors the selected tab's
    existing endpoint shape so follow-up pagination and refreshes can keep using
    the dedicated routes.
    """
    tab = request.args.get("tab") or "tasks"
    if tab not in {"tasks", "watches", "runs"}:
        return jsonify({"ok": False, "code": "invalid_tab", "message": "tab must be one of: tasks, watches, runs"}), 400
    try:
        page_request = _harness_page_request()
        definition_status = _harness_status_filter() if tab in {"tasks", "watches"} else "all"
        query = _harness_query_filter()
        # Session scope from the background-work banner (tasks/watches only; a
        # delegated run is anchored by ``?run=`` on the client, not filtered by
        # its execution session here).
        session_id = _harness_session_filter() if tab in {"tasks", "watches"} else None
    except ValueError as exc:
        return jsonify({"ok": False, "code": "invalid_pagination", "message": str(exc)}), 400

    measure = track_read_op("ui_runs_list") if tab == "runs" else nullcontext()
    with measure, _ui_server()._harness_store() as store:
        counts_payload = {
            "tasks": store.count_scheduled_tasks(),
            "watches": store.count_watches(),
            "runs": store.count_runs_by_status(),
        }
        if tab == "tasks":
            page_result = store.list_scheduled_tasks_page(
                status=definition_status,
                query=query,
                session_id=session_id,
                page_request=page_request,
                newest_first=True,
            )
            page_payload = _harness_page_payload_for_status(
                page_result,
                items_key="tasks",
                counts=store.count_scheduled_tasks(query=query, session_id=session_id),
                status=definition_status,
            )
        elif tab == "watches":
            page_result = store.list_watches_page(
                status=definition_status,
                query=query,
                session_id=session_id,
                page_request=page_request,
                newest_first=True,
            )
            page_payload = _harness_page_payload_for_status(
                page_result,
                items_key="watches",
                counts=store.count_watches(query=query, session_id=session_id),
                status=definition_status,
            )
        else:
            run_status = request.args.get("status") or None
            run_type = request.args.get("run_type") or None
            exclude_run_type = _harness_exclude_run_type()
            agent_name = request.args.get("agent_name") or None
            definition_id = request.args.get("definition_id") or None
            page_result = store.list_runs_page(
                status=run_status,
                run_type=run_type,
                exclude_run_type=exclude_run_type,
                agent_name=agent_name,
                definition_id=definition_id,
                query=query,
                page_request=page_request,
                newest_first=True,
            )
            page_payload = {
                "runs": page_result.items,
                "counts": store.count_runs_by_status(
                    run_type=run_type,
                    exclude_run_type=exclude_run_type,
                    agent_name=agent_name,
                    definition_id=definition_id,
                    query=query,
                ),
                # Same facet as /api/harness/runs — the tab loads through
                # whichever of the two the caller reached, so both must carry it.
                "run_types": store.list_run_types(),
                "total": store.count_runs(
                    status=run_status,
                    run_type=run_type,
                    exclude_run_type=exclude_run_type,
                    agent_name=agent_name,
                    definition_id=definition_id,
                    query=query,
                ),
                "page": page_result.page,
                "limit": page_result.limit,
                "has_more": page_result.has_more,
            }
    return jsonify({"counts": counts_payload, "tab": tab, "page": page_payload})


def harness_run_detail(run_id: str):
    with _ui_server()._harness_store() as store:
        run = store.get_run(run_id)
    if not run:
        return jsonify({"ok": False, "code": "run_not_found"}), 404
    return jsonify({"ok": True, "run": run})


def register_harness_routes(app) -> None:
    app.route("/api/harness/waits", methods=["GET"])(harness_waits)
    app.route("/api/harness/waits/counts", methods=["GET"])(harness_wait_counts)
    app.route("/api/harness/tasks/<task_id>/run", methods=["POST"])(harness_task_run)
    app.route("/api/harness/counts", methods=["GET"])(harness_counts)
    app.route("/api/harness/tasks", methods=["GET"])(harness_tasks_list)
    app.route("/api/harness/tasks/<task_id>", methods=["GET"])(harness_task_detail)
    app.route("/api/harness/tasks/<task_id>", methods=["PATCH"])(harness_task_patch)
    app.route("/api/harness/tasks/<task_id>", methods=["DELETE"])(harness_task_delete)
    app.route("/api/harness/watches", methods=["GET"])(harness_watches_list)
    app.route("/api/harness/watches/<watch_id>", methods=["GET"])(harness_watch_detail)
    app.route("/api/harness/watches/<watch_id>", methods=["PATCH"])(harness_watch_patch)
    app.route("/api/harness/watches/<watch_id>", methods=["DELETE"])(harness_watch_delete)
    app.route("/api/harness/runs", methods=["GET"])(harness_runs_list)
    app.route("/api/harness/bootstrap", methods=["GET"])(harness_bootstrap)
    app.route("/api/harness/runs/<run_id>", methods=["GET"])(harness_run_detail)
