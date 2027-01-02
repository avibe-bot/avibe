"""``vibe data`` and ``vibe runs`` subcommand handlers and CLI helpers.

Shared CLI helpers and test-patchable seams are resolved dynamically through
``vibe.cli`` so monkeypatches on ``vibe.cli`` stay effective and ``vibe.cli``
imports lazily without startup-latency regression.
"""

from __future__ import annotations

import contextlib
from datetime import timedelta, timezone
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any, Mapping, Optional

if TYPE_CHECKING:
    from core.scheduled_tasks import TaskExecutionStore
    from vibe.cli import _ServiceInvocation


def _runs_list_payload(
    args,
    *,
    caller_env: Optional[Mapping[str, str]] = None,
    request_store: Any = None,
) -> dict:
    from vibe import cli
    scope = cli._resolve_session_list_scope(
        args,
        help_command="vibe runs list --help",
        caller_env=caller_env,
    )
    page_request = cli._page_request_from_args(args, help_command="vibe runs list --help")
    created_after = cli._parse_cli_time_filter(
        getattr(args, "created_after", None),
        field_name="--created-after",
        help_command="vibe runs list --help",
    )
    created_before = cli._parse_cli_time_filter(
        getattr(args, "created_before", None),
        field_name="--created-before",
        help_command="vibe runs list --help",
    )
    store = request_store if request_store is not None else cli._task_request_store(read_only=True)
    result = store.list_runs_page(
        status=getattr(args, "status", None),
        run_type=getattr(args, "type", None),
        agent_name=getattr(args, "agent", None),
        agent_backend=getattr(args, "backend", None),
        session_id=scope.session_id,
        definition_id=getattr(args, "definition_id", None),
        created_after=created_after,
        created_before=created_before,
        query=getattr(args, "query", None),
        page_request=page_request,
        newest_first=True,
    )
    command = ["vibe", "runs", "list", *scope.command_args()]
    cli._add_optional_arg(command, "--status", getattr(args, "status", None))
    cli._add_optional_arg(command, "--type", getattr(args, "type", None))
    cli._add_optional_arg(command, "--agent", getattr(args, "agent", None))
    cli._add_optional_arg(command, "--backend", getattr(args, "backend", None))
    cli._add_optional_arg(command, "--definition-id", getattr(args, "definition_id", None))
    cli._add_optional_arg(command, "--created-after", created_after)
    cli._add_optional_arg(command, "--created-before", created_before)
    cli._add_optional_arg(command, "--q", getattr(args, "query", None))
    return cli._cli_payload(
        "agent_runs",
        **scope.payload(),
        runs=[cli._cli_run_result_payload(store, run, brief=True) for run in result.items],
        **cli._paginated_fields(result, command=command),
    )


def cmd_runs_list(args):
    from vibe import cli
    try:
        print(cli._json_text(cli._runs_list_payload(args), stream=sys.stdout))
        return 0
    except Exception as exc:
        cli._print_task_error(exc, help_command="vibe runs list --help")
        return 1


def _run_of_address(store, printed: str) -> str:
    """The Run of a message by what ``vibe send`` printed for it, ``main/57``; as it is where none belongs to it."""
    from core.send_address import AddressError, parse_address, sender_address

    try:
        address = parse_address(printed)
    except AddressError:
        return printed
    with (getattr(store, "sqlite_backend", None) or store).engine.connect() as conn:
        row = conn.exec_driver_sql("SELECT run_id, receiver_session_id FROM agent_messages WHERE number=?", (address.answers,)).first()
        known = row and row.run_id and address.name in (row.receiver_session_id, sender_address(conn, row.receiver_session_id))
    return row.run_id if known else printed


def cmd_runs_show(args):
    from vibe import cli
    try:
        run_id, run_default_notice = cli._resolve_caller_run_id(
            args,
            purpose="Run",
            help_command="vibe runs show --help",
        )
    except Exception as exc:
        cli._print_task_error(exc, help_command="vibe runs show --help")
        return 1
    store = cli._task_request_store(read_only=True)
    run = store.get_run(_run_of_address(store, run_id) if "/" in run_id else run_id)
    if run is None:
        cli._print_task_error(cli.TaskCliError(f"run '{run_id}' not found", code="run_not_found", details={"run_id": run_id}))
        return 1
    if getattr(args, "brief", False):
        cli._print_cli_payload(
            "agent_run",
            run=cli._cli_run_result_payload(
                store,
                run,
                brief=True,
                include_withheld_reason=True,
            ),
        )
        return 0
    run_payload = cli._cli_run_result_payload(store, run, include_withheld_reason=True)
    session_runtime = cli._live_session_runtime_for_run(run_payload)
    if session_runtime is not None:
        run_payload["session_runtime"] = session_runtime
    payload_fields = {"run": run_payload}
    if run_default_notice:
        payload_fields["run_default_notice"] = run_default_notice
    cli._print_cli_payload("agent_run", **payload_fields)
    return 0


def _live_session_runtime_for_run(run: dict) -> dict | None:
    """Attach authoritative controller ownership to an active Session Run."""
    from vibe import cli
    from storage.background import normalize_run_status

    if normalize_run_status(run.get("status")) not in {"queued", "running"}:
        return None
    session_id = _run_session_id(run)
    if not session_id:
        return None
    from vibe import internal_client

    try:
        result = cli.asyncio.run(internal_client.turn_state(session_id))
    except internal_client.InternalServerTimeout:
        return {"available": False, "reason": "controller_probe_timeout"}
    except internal_client.InternalServerUnavailable:
        return {"available": False, "reason": "controller_unavailable"}
    except Exception:
        cli.logger.debug("Failed to inspect live Session owner for Run %s", run.get("id"), exc_info=True)
        return {"available": False, "reason": "controller_probe_failed"}
    body = result.get("body") if isinstance(result, dict) else None
    if result.get("status_code") != 200 or not isinstance(body, dict):
        return {"available": False, "reason": "controller_probe_rejected"}
    return {"available": True, **body}


def _run_type(run: dict | None) -> str:
    if not isinstance(run, dict):
        return ""
    return str(run.get("run_type") or run.get("request_type") or "").strip()


def _run_session_id(run: dict | None) -> str:
    if not isinstance(run, dict):
        return ""
    return str(run.get("session_id") or "").strip()


def _sender_is_canceling_own_run(run: dict | None, caller_context) -> bool:
    """A sender already knows when it explicitly cancels its own delegated Run."""

    if not isinstance(run, dict) or caller_context is None:
        return False
    caller_session_id = str(getattr(caller_context, "session_id", None) or "").strip()
    metadata = run.get("metadata")
    if caller_session_id and isinstance(metadata, Mapping) and metadata.get("quota_wait"):
        from storage.quota_callers import AUTOMATIC

        if _run_type(run) in AUTOMATIC:
            from core.scheduled_tasks import ScheduledTaskService

            return ScheduledTaskService._definition_failure_owner(run)[0] == caller_session_id
    return bool(
        caller_session_id
        and str(run.get("source_kind") or "").strip() == "agent"
        and str(run.get("source_actor") or "").strip() == caller_session_id
        and str(run.get("callback_session_id") or "").strip() == caller_session_id
    )


def _should_attempt_live_run_cancel(run: dict | None) -> bool:
    from storage.background import normalize_run_status

    if not isinstance(run, dict):
        return False
    metadata = run.get("metadata")
    return (
        (_run_type(run) == "agent_run" or (isinstance(metadata, Mapping) and bool(metadata.get("quota_wait"))))
        and normalize_run_status(run.get("status")) == "running"
        and bool(_run_session_id(run))
    )


def _recorded_only_cancel_result(*, reason_code: str, detail: object | None = None) -> dict:
    result = {
        "code": "cancel_request_recorded_only",
        "live_cancel_attempted": reason_code not in {"not_running_agent_run", "missing_session_id"},
        "live_cancel_confirmed": False,
        "reason_code": reason_code,
        "message": "Cancel request was recorded, but no live backend turn was stopped.",
    }
    if detail is not None:
        result["detail"] = detail
    return result


def _record_live_cancel_fallback(
    store: TaskExecutionStore,
    run_id: str,
    *,
    reason_code: str,
    suppress_callback: bool = False,
    restore_callback: bool = False,
    detail: object | None = None,
    stopped_by: str | None = None,
) -> dict:
    store.cancel_run(run_id, suppress_callback=suppress_callback, stopped_by=stopped_by)
    if restore_callback:
        store.mark_callback_pending(run_id)
    return _recorded_only_cancel_result(reason_code=reason_code, detail=detail)


def _initial_cancel_result(run: dict | None) -> dict:
    from storage.background import normalize_run_status

    if not isinstance(run, dict):
        return _recorded_only_cancel_result(reason_code="run_not_found")
    status = normalize_run_status(run.get("status"))
    if status == "queued":
        return {
            "code": "queued_canceled",
            "live_cancel_attempted": False,
            "live_cancel_confirmed": False,
            "message": "Queued run was canceled before it started.",
        }
    if _run_type(run) != "agent_run" or status != "running":
        return _recorded_only_cancel_result(reason_code="not_running_agent_run")
    if not _run_session_id(run):
        return _recorded_only_cancel_result(reason_code="missing_session_id")
    return {
        "code": "cancel_request_recorded",
        "live_cancel_attempted": False,
        "live_cancel_confirmed": False,
        "message": "Cancel request was recorded.",
    }


def _live_cancel_failure_code(status_code: int | None, body: object) -> str:
    body_code = ""
    body_status = ""
    if isinstance(body, dict):
        body_code = str(body.get("code") or "").strip()
        body_status = str(body.get("status") or "").strip()
    if body_code == "not_in_flight" or status_code == 404:
        return "not_in_flight"
    if body_code == "stop_failed" or status_code == 409:
        return "stop_failed"
    if body_status:
        return body_status
    if status_code is None:
        return body_code or "live_cancel_failed"
    if status_code >= 500:
        return body_code or "internal_error"
    return body_code or "live_cancel_not_confirmed"


def _live_cancel_was_confirmed(status_code: int | None, body: object) -> bool:
    if status_code is None or status_code < 200 or status_code >= 300:
        return False
    if isinstance(body, dict) and body.get("ok") is False:
        return False
    if not isinstance(body, dict):
        return False
    return str(body.get("status") or "").strip() in {"cancel_requested", "stale_released"}


async def _cancel_live_agent_run(
    store: TaskExecutionStore,
    run: dict,
    turns,
    *,
    suppress_callback: bool = False,
    stopped_by: str | None = None,
) -> dict:
    from vibe import cli
    from core.internal_server import cancel_status_code

    session_id = _run_session_id(run)
    run_id = str(run.get("id") or "").strip()
    from vibe import internal_client

    restore_callback = suppress_callback and str(run.get("callback_status") or "").strip() == "pending"

    async def _cancel_owner(owner):
        kwargs = {"agent_run_id": run_id}
        if stopped_by:
            kwargs["stopped_by"] = stopped_by
        if suppress_callback:
            kwargs["suppress_callback"] = True
        return await owner.cancel(session_id, **kwargs)

    try:
        controller_result = await cli._call_session_owner(
            turns, _cancel_owner, cancel_status_code
        )
    except internal_client.InternalServerUnavailable as exc:
        return await cli.asyncio.to_thread(
            _record_live_cancel_fallback,
            store,
            run_id,
            reason_code="internal_unavailable",
            suppress_callback=suppress_callback,
            detail=str(exc),
            stopped_by=stopped_by,
        )
    except Exception as exc:  # noqa: BLE001
        return await cli.asyncio.to_thread(
            _record_live_cancel_fallback,
            store,
            run_id,
            reason_code="live_cancel_failed",
            suppress_callback=suppress_callback,
            detail=str(exc),
            stopped_by=stopped_by,
        )
    return await cli.asyncio.to_thread(
        _settle_live_cancel,
        store,
        run_id,
        controller_result,
        suppress_callback=suppress_callback,
        restore_callback=restore_callback,
        stopped_by=stopped_by,
    )


def _settle_live_cancel(
    store: TaskExecutionStore,
    run_id: str,
    controller_result: dict,
    *,
    suppress_callback: bool = False,
    restore_callback: bool = False,
    stopped_by: str | None = None,
) -> dict:
    """Classify the owner's answer and record the durable half, as the Stop it answered."""
    from storage.background import normalize_run_status

    status_code = controller_result.get("status_code")
    try:
        normalized_status_code = int(status_code) if status_code is not None else None
    except (TypeError, ValueError):
        normalized_status_code = None
    body = controller_result.get("body") or {}
    if (
        normalized_status_code is not None
        and 200 <= normalized_status_code < 300
        and isinstance(body, dict)
        and str(body.get("status") or "").strip() == "run_detached"
    ):
        saved = store.get_run(run_id)
        return {
            "code": "run_canceled_without_live_stop",
            "live_cancel_attempted": False,
            "live_cancel_confirmed": False,
            "run_terminalized": bool(
                saved and normalize_run_status(saved.get("status")) == "canceled"
            ),
            "controller_status_code": normalized_status_code,
            "controller_response": body,
            "message": "Run was canceled before its input reached the live Session turn.",
        }
    if (
        normalized_status_code is not None
        and 200 <= normalized_status_code < 300
        and isinstance(body, dict)
        and str(body.get("status") or "").strip() == "run_settled"
    ):
        if restore_callback:
            store.mark_callback_pending(run_id)
        return {
            "code": "run_already_settled",
            "live_cancel_attempted": False,
            "live_cancel_confirmed": False,
            "run_terminalized": False,
            "controller_status_code": normalized_status_code,
            "controller_response": body,
            "message": "Run had already settled before cancellation acquired ownership.",
        }
    if not _live_cancel_was_confirmed(normalized_status_code, body):
        return _record_live_cancel_fallback(
            store,
            run_id,
            reason_code=_live_cancel_failure_code(normalized_status_code, body),
            suppress_callback=suppress_callback,
            restore_callback=restore_callback,
            stopped_by=stopped_by,
            detail={
                "controller_status_code": normalized_status_code,
                "controller_response": body,
            },
        )

    run_terminalized = store.mark_run_canceled(run_id, suppress_callback=suppress_callback)
    return {
        "code": "live_cancel_confirmed",
        "live_cancel_attempted": True,
        "live_cancel_confirmed": True,
        "run_terminalized": run_terminalized,
        "controller_status_code": normalized_status_code,
        "controller_response": body,
        "message": "Live backend turn was stopped and the run was marked canceled.",
    }


def cmd_runs_cancel(args):
    from vibe import cli
    return cli._control_command("runs.cancel", args)


def _runs_cancel(args, invocation: _ServiceInvocation):
    from vibe import cli
    store = invocation.stores.request_store
    run_id = args.run_id

    def payload(cancel_result: dict) -> dict:
        run = store.get_run(run_id)
        own = stopped_for(run or {}, getattr(caller_context, "session_id", None))
        if own is not None:
            run = {**run, "result_text": own}
        return cli._cli_payload(
            "agent_run",
            cancel_requested=True,
            cancel_code=cancel_result["code"],
            cancel_result=cancel_result,
            run=cli._cli_run_result_payload(store, run or {"id": run_id}),
        )

    existing = store.get_run(run_id)
    if existing is None:
        raise cli.TaskCliError(f"run '{run_id}' not found", code="run_not_found", details={"run_id": run_id})
    from storage.quota_callers import session_actor, stopped_for

    caller_context = cli.caller_context_from_env(invocation.caller_env)
    suppress_callback = _sender_is_canceling_own_run(existing, caller_context)
    # The Session running this command, if any; a terminal is no one in particular.
    stopped_by = session_actor(getattr(caller_context, "session_id", None))
    if _should_attempt_live_run_cancel(existing):
        turns = invocation.stores.session_turns

        async def cancel_live() -> dict:
            from core.runtime_work import answer_caught_cancellation, land_step

            async def stop_and_settle() -> dict:
                cancel_result = await _cancel_live_agent_run(
                    store,
                    existing,
                    turns,
                    suppress_callback=suppress_callback,
                    stopped_by=stopped_by,
                )
                return await cli.asyncio.to_thread(payload, cancel_result)

            # Once the owner is asked, this command still owns the durable half --
            # terminalizing, or recording the fallback -- so a dropped request waits
            # for that bounded step to land before its cancellation is answered.
            landed, cancelled = await land_step(stop_and_settle())
            if cancelled:
                answer_caught_cancellation(landed)
            return landed.result()

        return cancel_live
    if not store.cancel_run(run_id, suppress_callback=suppress_callback, stopped_by=stopped_by):
        raise cli.TaskCliError(f"run '{run_id}' not found", code="run_not_found", details={"run_id": run_id})
    return payload(_initial_cancel_result(existing))


def cmd_data_retention(args):
    from vibe import cli
    from config.v2_config import V2Config
    from storage import agent_events_retention
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state

    maintenance = contextlib.ExitStack()
    try:
        if bool(getattr(args, "compact", False)):
            from vibe import runtime

            try:
                maintenance.enter_context(runtime.offline_maintenance())
            except runtime.OfflineMaintenanceUnavailable as exc:
                print(f"{exc} To run retention online, omit --compact. No retention was performed.", file=sys.stderr)
                return 1
        ensure_sqlite_state()
        should_run = bool(getattr(args, "run", False)) or bool(getattr(args, "compact", False))
        engine = create_sqlite_engine(read_only=not should_run)
        # LIFO cleanup closes SQLite before the offline boundary admits starts.
        maintenance.callback(engine.dispose)
        days_override = getattr(args, "days", None)
        # The configured window is the default; --days overrides for this call.
        # A recovered/unreadable config must not silently run with substituted
        # defaults: deletion is irreversible, so the run refuses unless the
        # user supplies an explicit --days window.
        policy = agent_events_retention.RetentionPolicy(
            enabled=False,
            days=agent_events_retention.DEFAULT_RETENTION_DAYS,
            recovered=True,
        )
        try:
            config = V2Config.load()
            policy = agent_events_retention.resolve_policy(config)
        except Exception:
            # Unreadable/missing config: the controller disables the
            # automatic pass, so the status must not claim it is enabled.
            policy = agent_events_retention.RetentionPolicy(
                enabled=False,
                days=agent_events_retention.DEFAULT_RETENTION_DAYS,
                recovered=True,
            )
        retention_days = policy.days
        enabled = policy.enabled
        config_recovered = policy.recovered
        if days_override is not None:
            retention_days = int(days_override)
            try:
                agent_events_retention.validate_retention_days(retention_days)
            except ValueError:
                # Never silently clamp an explicit window: --days 0 would
                # delete everything older than one day after normalization.
                print(
                    f"--days must be between {agent_events_retention.MIN_RETENTION_DAYS} and {agent_events_retention.MAX_RETENTION_DAYS}; refusing to run instead of silently clamping the window.",
                    file=sys.stderr,
                )
                return 1
            config_recovered = False
        if config_recovered and should_run:
            print(
                "The Avibe config could not be read (recovery defaults active); the retention policy is unknown. Re-run with an explicit --days window to delete anything.",
                file=sys.stderr,
            )
            return 1

        exit_code = 0
        if should_run:
            payload = agent_events_retention.run_once(
                engine,
                retention_days=retention_days,
                force=True,
                compact=bool(getattr(args, "compact", False)),
            )
            run_status = str(payload.get("status"))
            if run_status in {"busy", "lease_lost", "cancelled"}:
                # busy: nothing deleted; lease_lost: partial deletion without
                # completion marker — automation must retry both, not record
                # success.
                exit_code = 1
            # ok_with_contested_compaction keeps exit 0: deletion completed
            # and its marker is written; only the compaction was contested.
        else:
            payload = {"mode": "plan", "enabled": enabled, **agent_events_retention.retention_status(engine, retention_days=retention_days)}
        if getattr(args, "json", False):
            cli._print_cli_payload("data_retention", **payload)
        else:
            cli._print_data_retention_human(payload)
        return exit_code
    except Exception as exc:  # noqa: BLE001
        from storage.migrations import ServiceUpdatePending

        if isinstance(exc, ServiceUpdatePending):
            raise
        print(f"Trace retention command failed: {str(exc)}", file=sys.stderr)
        return 1
    finally:
        maintenance.close()


_COMPACTION_REASONS = {
    "checkpoint_busy": "the database is busy with concurrent readers/writers",
    "post_checkpoint_busy": "the database is busy with concurrent readers/writers",
    "insufficient_free_space": "there is not enough free disk space to rewrite the database safely",
    "free_space_unknown": "there is not enough free disk space to rewrite the database safely",
}


def _print_data_retention_human(payload: dict) -> None:
    from vibe import cli
    from storage import agent_events_retention as _retention

    mode = str(payload.get("mode") or "run")
    if mode == "plan":
        plan = payload.get("plan") or {}
        total_rows = int(plan.get("eligible_count") or 0)
        audit_rows = int(plan.get("eligible_audit_rows") or 0)
        trace_rows = int(plan.get("eligible_trace_rows", total_rows - audit_rows) or 0)
        days = int(plan.get("retention_days") or _retention.DEFAULT_RETENTION_DAYS)
        size = cli._format_byte_size(int(plan.get("eligible_logical_bytes") or 0))
        if audit_rows:
            print(
                f"{total_rows} event row(s) older than {days} day(s) are eligible ({size} of payload text; {trace_rows} trace, {audit_rows} audit)."
            )
        else:
            print(
                f"{total_rows} trace row(s) older than {days} day(s) are eligible ({size} of payload text)."
            )
        last = payload.get("last_run") or {}
        if last:
            print("Last retention run: {at}, deleted {rows} row(s).".format(at=str(last.get("finished_at")), rows=int(last.get("deleted_rows") or 0)))
        else:
            print("No retention run has completed yet.")
        if payload.get("enabled") is False:
            print("Trace retention is disabled in runtime config; the daily task will not delete anything.")
        compaction = payload.get("compaction") or {}
        print(
            "Reclaimable inside the database right now: {size}.".format(size=cli._format_byte_size(int(compaction.get("reclaimable_bytes") or 0)))
        )
        return
    status = str(payload.get("status") or "unknown")
    deleted_total = int(payload.get("deleted_rows") or 0)
    deleted_audit = int(payload.get("deleted_audit_rows") or 0)
    deleted_trace = int(payload.get("deleted_trace_rows", deleted_total - deleted_audit) or 0)
    deleted_summary = (
        f"Retention pass deleted {deleted_total} event row(s) ({deleted_trace} trace, {deleted_audit} audit)."
        if deleted_audit
        else f"Retention pass deleted {deleted_total} trace row(s)."
    )
    if status == "ok":
        print(deleted_summary)
        compaction = payload.get("compaction") or {}
        compaction_status = str(compaction.get("status") or "not_attempted")
        if compaction_status == "vacuumed":
            print("Database compacted; {size} returned to disk.".format(size=cli._format_byte_size(int(compaction.get("reclaimed_bytes") or 0))))
        elif compaction_status == "deferred":
            print(
                "Compaction deferred ({reason}); rows are deleted, disk space returns on a later safe pass.".format(
                    reason=_COMPACTION_REASONS.get(str(compaction.get("reason")), "compaction was not safe to run")
                )
            )
        elif compaction_status == "skipped":
            print("Compaction skipped: too little would be reclaimed.")
    elif status == "not_due":
        print("Retention already ran within the last day; nothing to do.")
    elif status == "busy":
        print("Another retention run is active; try again later.")
    elif status == "lease_lost":
        print("This pass lost its lease to another retention run; deletion stopped partway and no completion was recorded. Retry once the other run finishes.")
    elif status == "cancelled":
        print("Retention stopped at a batch boundary; no completion was recorded.")
    elif status == "ok_with_contested_compaction":
        print(deleted_summary)
        print("Compaction deferred ({reason}); rows are deleted, disk space returns on a later safe pass.".format(reason="compaction was not safe to run"))
    else:
        print(f"retention status: {status}")


def cmd_data_slim(args):
    from vibe import cli
    from storage import sqlite_slimming
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state

    inactive_days_raw = getattr(args, "inactive_days", sqlite_slimming.DEFAULT_INACTIVE_BACKGROUND_DAYS)
    if inactive_days_raw is None:
        inactive_days_raw = sqlite_slimming.DEFAULT_INACTIVE_BACKGROUND_DAYS
    try:
        inactive_days = sqlite_slimming.validate_inactive_background_days(
            inactive_days_raw, field="--inactive-days"
        )
    except ValueError:
        print(
            f"--inactive-days must be between {sqlite_slimming.MIN_INACTIVE_BACKGROUND_DAYS} and "
            f"{sqlite_slimming.MAX_INACTIVE_BACKGROUND_DAYS}; refusing to run instead of silently clamping.",
            file=sys.stderr,
        )
        return 1

    max_batches = getattr(args, "max_batches", None)
    if max_batches is not None:
        try:
            max_batches = sqlite_slimming.validate_max_batches(max_batches, field="--max-batches")
        except ValueError:
            print("--max-batches must be a positive integer.", file=sys.stderr)
            return 1

    compact = bool(getattr(args, "compact", False))
    should_run = bool(getattr(args, "run", False)) or compact

    maintenance = contextlib.ExitStack()
    try:
        if compact:
            from vibe import runtime

            try:
                maintenance.enter_context(runtime.offline_maintenance())
            except runtime.OfflineMaintenanceUnavailable as exc:
                print(f"{exc} To run slimming online, omit --compact. No slimming was performed.", file=sys.stderr)
                return 1
        ensure_sqlite_state()
        engine = create_sqlite_engine(read_only=not should_run)
        # LIFO cleanup closes SQLite before the offline boundary admits starts.
        maintenance.callback(engine.dispose)

        exit_code = 0
        if should_run:
            payload = sqlite_slimming.run_slim(
                engine,
                inactive_background_days=inactive_days,
                max_batches=max_batches,
                compact=compact,
            )
            run_status = str(payload.get("status"))
            if run_status in {"busy", "lease_lost", "cancelled"}:
                exit_code = 1
        else:
            payload = {
                "mode": "plan",
                **sqlite_slimming.plan_slim(engine, inactive_background_days=inactive_days),
            }
        if getattr(args, "json", False):
            cli._print_cli_payload("data_slim", **payload)
        else:
            _print_data_slim_human(payload)
        return exit_code
    except Exception as exc:  # noqa: BLE001
        from storage.migrations import ServiceUpdatePending

        if isinstance(exc, ServiceUpdatePending):
            raise
        print(f"Database slimming command failed: {str(exc)}", file=sys.stderr)
        return 1
    finally:
        maintenance.close()


def _print_data_slim_human(payload: dict) -> None:
    from vibe import cli
    mode = str(payload.get("mode") or "run")
    if mode == "plan":
        categories = payload.get("categories") or {}
        thinking = categories.get("thinking_signatures") or {}
        cache = categories.get("cache_baselines") or {}
        skills = categories.get("skill_catalogs") or {}
        vault = categories.get("vault_audit_snapshots") or {}
        print(
            "Eligible rows: {rows} ({size} reclaimable logically).".format(
                rows=int(payload.get("total_eligible_rows") or 0),
                size=cli._format_byte_size(int(payload.get("total_reclaimable_bytes") or 0)),
            )
        )
        print(
            "  thinking signatures: {rows} row(s) across {sessions} session(s) ({size})".format(
                rows=int(thinking.get("eligible_rows") or 0),
                sessions=int(thinking.get("eligible_sessions") or 0),
                size=cli._format_byte_size(int(thinking.get("reclaimable_bytes") or 0)),
            )
        )
        print(
            "  cache baselines: {rows} row(s) ({size})".format(
                rows=int(cache.get("eligible_rows") or 0),
                size=cli._format_byte_size(int(cache.get("reclaimable_bytes") or 0)),
            )
        )
        print(
            "  skill catalogs: {rows} row(s) ({size})".format(
                rows=int(skills.get("eligible_rows") or 0),
                size=cli._format_byte_size(int(skills.get("reclaimable_bytes") or 0)),
            )
        )
        print(
            "  vault audit snapshots: {rows} row(s) ({size})".format(
                rows=int(vault.get("eligible_rows") or 0),
                size=cli._format_byte_size(int(vault.get("reclaimable_bytes") or 0)),
            )
        )
        orphans = payload.get("orphan_legacy_indexes") or []
        print(
            "auto_vacuum={mode}, freelist={freelist} page(s) ({size}), orphan legacy indexes={orphans}.".format(
                mode=str(payload.get("auto_vacuum_mode") or "UNKNOWN"),
                freelist=int(payload.get("freelist_count") or 0),
                size=cli._format_byte_size(int(payload.get("reclaimable_freelist_bytes") or 0)),
                orphans=", ".join(orphans) if orphans else "none",
            )
        )
        return

    status = str(payload.get("status") or "unknown")
    if status in {"ok", "ok_with_contested_compaction"}:
        print(
            "Slimming pass updated {rows} row(s) ({size} reclaimed logically in {batches} batch(es)).".format(
                rows=int(payload.get("modified_rows") or 0),
                size=cli._format_byte_size(int(payload.get("saved_bytes") or 0)),
                batches=int(payload.get("batches") or 0),
            )
        )
        if payload.get("truncated"):
            print("Stopped at --max-batches limit; re-run to continue.")
        inc_pages = int(payload.get("incremental_reclaimed_pages") or 0)
        if inc_pages > 0:
            print(f"Incremental vacuum reclaimed {inc_pages} page(s) online.")
        compaction = payload.get("compaction") or {}
        compaction_status = str(compaction.get("status") or "not_attempted")
        if compaction_status == "vacuumed":
            dropped = compaction.get("dropped_indexes") or []
            dropped_msg = f"; dropped orphan indexes: {', '.join(dropped)}" if dropped else ""
            print(
                "Database compacted (auto_vacuum={mode}); {size} returned to disk{dropped}.".format(
                    mode=str(compaction.get("auto_vacuum_mode") or "UNKNOWN"),
                    size=cli._format_byte_size(int(compaction.get("reclaimed_bytes") or 0)),
                    dropped=dropped_msg,
                )
            )
        elif compaction_status == "deferred":
            print(
                "Compaction deferred ({reason}); row slimming committed, disk space returns on a later safe pass.".format(
                    reason=_COMPACTION_REASONS.get(str(compaction.get("reason")), "compaction was not safe to run")
                )
            )
        elif compaction_status == "skipped":
            print("Compaction skipped: nothing to compact.")
    elif status == "busy":
        print("Another slimming run is active; try again later.")
    elif status == "lease_lost":
        print("This pass lost its lease to another slimming run; slimming stopped partway. Retry once the other run finishes.")
    elif status == "cancelled":
        print("Slimming stopped at a batch boundary; no completion was recorded.")
    else:
        print(f"slim status: {status}")


def cmd_data_skill_usage(args):
    """Instance-management diagnostics; statistics remain off the user-facing UI."""
    from vibe import cli
    try:
        from storage.resource_access_service import resolve_resource_access_context
        from storage import skill_observability
        from core.skill_observability import collection_enabled
        from storage.db import create_sqlite_engine, get_cached_sqlite_engine

        caller = cli.caller_resource_user_context(cli.caller_context_from_env())
        if not resolve_resource_access_context(caller).can_manage_instance:
            raise cli.TaskCliError("Instance Member or Owner access is required.", code="forbidden")
        if args.clear and not args.yes:
            raise cli.TaskCliError("Clearing Skill statistics requires --yes.", code="confirmation_required")
        if args.yes and not args.clear:
            raise cli.TaskCliError("--yes requires --clear.", code="invalid_arguments")
        enabled = collection_enabled()
        from storage.importer import ensure_sqlite_state

        ensure_sqlite_state()
        if args.clear:
            with get_cached_sqlite_engine().begin() as conn:
                result = skill_observability.clear(conn)
        else:
            engine = create_sqlite_engine(read_only=True)
            try:
                with engine.connect() as conn:
                    result = skill_observability.status(conn)
            finally:
                engine.dispose()
        cli._print_cli_payload("skill_usage", enabled=enabled, **result)
        return 0
    except Exception as exc:
        cli._print_task_error(exc, help_command="vibe data skill-usage --help")
        return 1


def _bounded_query_rows(rows: list[dict], max_chars: int) -> tuple[list[dict], int]:
    """Rows with each text value cut to ``max_chars`` characters, and how many were cut.

    One message body can run to hundreds of thousands of characters; a page of them
    would fill an Agent's context. A cut value ends ``…[+N chars]``, so the Agent
    knows what it did not see and can read it with ``--max-chars 0`` or ``excerpt()``.
    """

    if max_chars <= 0:
        return rows, 0
    cut = 0
    bounded: list[dict] = []
    for row in rows:
        values = {}
        for column, value in row.items():
            if isinstance(value, str) and len(value) > max_chars:
                value = f"{value[:max_chars]}…[+{len(value) - max_chars} chars]"
                cut += 1
            values[column] = value
        bounded.append(values)
    return bounded, cut


def _query_records_text(result, page_fields: dict, *, rows: list[dict], cut_note: str | None) -> str:
    """``vibe data query --format text``: each row as an expanded record, values verbatim.

    JSON escapes every newline and quote of a transcript or message body, so
    Agents re-printed rows just to read them. A multi-line value starts on the
    line after its column name, indented two spaces; SQL NULL prints ``(null)``.
    """

    lines: list[str] = []
    offset = (result.pagination.page - 1) * result.pagination.limit
    for number, row in enumerate(rows, start=offset + 1):
        lines.append(f"-[ RECORD {number} ]")
        for column, value in row.items():
            text = "(null)" if value is None else str(value)
            value_lines = text.splitlines()
            if len(value_lines) > 1:
                lines.append(f"{column}:")
                lines.extend(f"  {line}" if line else "" for line in value_lines)
            else:
                lines.append(f"{column}: {text}" if text else f"{column}:")
    if not rows:
        lines.append("(0 rows)")
    if cut_note:
        lines.append(cut_note)
    if result.note:
        lines.append(result.note)
    if page_fields.get("message"):
        lines.append(page_fields["message"])
    return "\n".join(lines)


def _query_more_rows_message(result, shown: int, page_fields: dict, *, with_command: bool) -> str | None:
    """The one line saying a page cut rows off: which rows it shows and how to read on.

    Text output ends it with the next page's command; JSON keeps that command in
    ``pagination.next_command`` alone.
    """
    from vibe import cli

    pagination = page_fields["pagination"]
    if not pagination.get("has_more"):
        return None
    limit = result.pagination.limit
    first = (result.pagination.page - 1) * limit + 1
    line = f"Rows {first}-{first + shown - 1} shown; more match."
    if limit < cli.MAX_PAGE_LIMIT:
        line += f" --limit reads up to {cli.MAX_PAGE_LIMIT} per page."
    if not pagination.get("next_command"):
        return f"{line} Add --page {pagination['next_page']} --limit {limit} to continue."
    return f"{line} Next page: {pagination['next_command']}" if with_command else line


def cmd_data_query(args):
    from vibe import cli
    from storage.read_only_query import ReadOnlyQueryError, run_read_only_query

    try:
        sql = getattr(args, "sql", None)
        sql_file = getattr(args, "sql_file", None)
        if sql_file:
            sql = sys.stdin.read() if sql_file == "-" else Path(sql_file).read_text(encoding="utf-8")
        page_request = cli._page_request_from_args(args, help_command="vibe data query --help")
        result = run_read_only_query(
            sql or "", page_request=page_request,
            user_context=cli.caller_resource_user_context(cli.caller_context_from_env()),
        )
        command = ["vibe", "data", "query"]
        if getattr(args, "sql", None):
            cli._add_optional_arg(command, "--sql", getattr(args, "sql", None))
        elif sql_file and sql_file != "-":
            cli._add_optional_arg(command, "--sql-file", sql_file)
        text_format = getattr(args, "format", "json") == "text"
        if text_format:
            command.extend(["--format", "text"])
        max_chars = getattr(args, "max_chars", cli.DATA_QUERY_MAX_CHARS)
        if max_chars != cli.DATA_QUERY_MAX_CHARS:
            command.extend(["--max-chars", str(max_chars)])
        rows, cut = _bounded_query_rows(result.rows, max_chars)
        cut_note = (
            f"{cut} value(s) cut at {max_chars} characters (marked …[+N chars]); "
            "read them whole with --max-chars 0, or around a term with excerpt(column, 'term')."
            if cut
            else None
        )
        omit_next_command = bool(sql_file == "-")
        page_fields = cli._paginated_fields(
            result.pagination,
            command=command,
            include_next_command=not omit_next_command,
        )
        more = _query_more_rows_message(result, len(rows), page_fields, with_command=text_format)
        if more:
            page_fields["message"] = more
        if text_format:
            print(_query_records_text(result, page_fields, rows=rows, cut_note=cut_note))
            return 0
        cli._print_cli_payload(
            "data_query",
            columns=result.columns,
            rows=rows,
            **({"truncated_values": cut, "truncation": cut_note} if cut else {}),
            **({"note": result.note} if result.note else {}),
            **page_fields,
        )
        return 0
    except ReadOnlyQueryError as exc:
        if exc.code == "archive_unavailable":
            from vibe.archive_copy import archive_unavailable_cli_details, archive_unavailable_cli_message

            cli._print_task_error(
                cli.TaskCliError(
                    archive_unavailable_cli_message(
                        affected_session_ids=getattr(exc, "affected_session_ids", ()),
                        session_id=getattr(exc, "session_id", None),
                    ),
                    code=exc.code,
                    details=archive_unavailable_cli_details(
                        affected_session_ids=getattr(exc, "affected_session_ids", ()),
                        session_id=getattr(exc, "session_id", None),
                        recovery_action=getattr(exc, "recovery_action", None),
                    ),
                    help_command="vibe data query --help",
                )
            )
            return 1
        cli._print_task_error(
            cli.TaskCliError(str(exc), code=exc.code, hint=exc.hint, help_command="vibe data query --help")
        )
        return 1
    except Exception as exc:
        cli._print_task_error(exc, help_command="vibe data query --help")
        return 1


def cmd_data_cache(args):
    """Summarize Vibey cache behavior from read-only diagnostic views."""
    from vibe import cli
    from storage.read_only_query import ReadOnlyQueryError

    help_command = "vibe data cache --help"
    try:
        now = cli.datetime.now(timezone.utc)
        since_text = cli._parse_cli_time_filter(
            getattr(args, "since", None) or "7d", field_name="--since", help_command=help_command
        )
        until_text = cli._parse_cli_time_filter(
            getattr(args, "until", None), field_name="--until", help_command=help_command
        )
        since = cli.datetime.fromisoformat(since_text.replace("Z", "+00:00")) if since_text else now - timedelta(days=7)
        until = cli.datetime.fromisoformat(until_text.replace("Z", "+00:00")) if until_text else now
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        since = since.astimezone(timezone.utc)
        until = until.astimezone(timezone.utc)
        if until <= since:
            raise cli.TaskCliError("--until must be later than --since", code="invalid_time_range", help_command=help_command)
        from core.handlers.cache_metrics import report
        from storage.cache_window import DEFAULT_LOOKBACK_HOURS, cache_window_sql

        bounded = getattr(args, 'creation_window', False)
        hours = getattr(args, 'lookback_hours', None)
        emit_sql = getattr(args, 'print_sql', False)
        if (hours is not None or emit_sql) and not bounded:
            raise cli.TaskCliError("--lookback-hours and --print-sql require --creation-window", code="invalid_time_range", help_command=help_command)
        hours = DEFAULT_LOOKBACK_HOURS if hours is None else hours
        if emit_sql:
            print(cache_window_sql(since, until, session_id=args.session_id, model=args.model, lookback_hours=hours))
            return 0
        payload = report(
            creation_window=bounded, lookback_hours=hours,
            since=since,
            until=until,
            session_id=getattr(args, "session_id", None),
            model=getattr(args, "model", None),
            user_context=cli.caller_resource_user_context(cli.caller_context_from_env()),
            db_path=cli.paths.get_sqlite_state_path(),
        )
        cli._print_cli_payload("data_cache", **payload)
        return 0
    except ReadOnlyQueryError as exc:
        if exc.code == "archive_unavailable":
            from vibe.archive_copy import archive_unavailable_cli_details, archive_unavailable_cli_message

            cli._print_task_error(
                cli.TaskCliError(
                    archive_unavailable_cli_message(
                        affected_session_ids=getattr(exc, "affected_session_ids", ()),
                        session_id=getattr(exc, "session_id", None),
                    ),
                    code=exc.code,
                    details=archive_unavailable_cli_details(
                        affected_session_ids=getattr(exc, "affected_session_ids", ()),
                        session_id=getattr(exc, "session_id", None),
                        recovery_action=getattr(exc, "recovery_action", None),
                    ),
                    help_command=help_command,
                )
            )
            return 1
        if exc.code in {"query_timeout", "query_interrupted"}:
            cli._print_task_error(
                cli.TaskCliError(
                    str(exc),
                    code=exc.code,
                    hint=(
                        "Use --session-id <id> for one Session, or --creation-window with a shorter --since "
                        "(for example 24h) for all of them. Without one of these the report reads the whole history, "
                        "whatever --since or --model says."
                    ),
                    help_command=help_command,
                )
            )
            return 1
        cli._print_task_error(cli.TaskCliError(str(exc), code=exc.code, hint=exc.hint, help_command=help_command))
        return 1
    except Exception as exc:
        cli._print_task_error(exc, help_command=help_command)
        return 1
