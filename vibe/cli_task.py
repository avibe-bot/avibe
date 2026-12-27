"""``vibe task`` subcommand handlers and task-CLI validation helpers.

Shared CLI helpers and test-patchable seams are resolved dynamically through
``vibe.cli`` so monkeypatches on ``vibe.cli`` stay effective and ``vibe.cli``
imports lazily without startup-latency regression.
"""

from __future__ import annotations

import argparse
import math
import sys
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional
from zoneinfo import ZoneInfo

from storage.pagination import PageRequest

if TYPE_CHECKING:
    from storage.background import SQLiteBackgroundTaskStore
    from vibe.cli import SessionListScope, _ServiceInvocation


#: Flags that only mean something for a definition that talks to an Agent Session.
#: Attribute name -> the flag as the user typed it, for the refusal message.
_TASK_SESSION_FLAG_ARGS: tuple[tuple[str, str], ...] = (
    ("session_id", "--session-id"),
    ("create_session", "--create-session"),
    ("create_session_per_run", "--create-session-per-run"),
    ("same_scope", "--same-scope"),
    ("scope_id", "--scope-id"),
    ("agent", "--agent"),
)


_TASK_MESSAGE_FLAG_ARGS: tuple[tuple[str, str], ...] = (
    ("message", "--message"),
    ("message_file", "--message-file"),
)


def _explicit_flag_names(args, candidates: tuple[tuple[str, str], ...]) -> list[str]:
    """Which of ``candidates`` the user actually passed, in declaration order."""

    present: list[str] = []
    for attribute, flag in candidates:
        value = getattr(args, attribute, None)
        if isinstance(value, bool):
            if value:
                present.append(flag)
        elif value is not None and str(value).strip():
            present.append(flag)
    return present


def _reject_session_flags_for_command_task(args, *, help_command: str) -> None:
    """A pure command task has no Session, so Session-shaped flags are inert config."""
    from vibe import cli

    offenders = _explicit_flag_names(args, _TASK_SESSION_FLAG_ARGS)
    if not offenders:
        return
    raise cli.TaskCliError(
        "a pure command task has no Agent session; use --on-failure agent to attach one",
        code="session_flags_with_command_task",
        hint=(
            "Drop "
            + ", ".join(offenders)
            + ", or add --on-failure agent so a failed run has an Agent Session to report into."
        ),
        example="vibe task add --cron '0 3 * * *' --shell './scripts/sync.sh'",
        help_command=help_command,
        details={"flags": offenders},
    )


def _reject_command_session_creation(args, *, help_command: str) -> None:
    from vibe import cli
    if getattr(args, "create_session", False) or getattr(args, "create_session_per_run", False):
        raise cli.TaskCliError(
            "command failure reports use an existing Session",
            code="command_requires_existing_owner",
            hint="Use --session-id, or omit it to use the creating Session when present.",
            help_command=help_command,
        )


def _validate_task_timeout(timeout: Optional[float], *, help_command: str) -> None:
    # ``isfinite`` and not just ``>= 0``: ``float("inf") >= 0`` is True, so ``--timeout
    # inf`` used to be stored and then waited on forever, while every reader of the
    # definition -- JSON output, the Workbench -- rejects a non-finite number and shows
    # the default instead. The documented spelling for "no timeout" is 0.
    from vibe import cli
    if timeout is None or (math.isfinite(timeout) and timeout >= 0):
        return
    raise cli.TaskCliError(
        "--timeout must be a finite number of seconds >= 0",
        code="invalid_timeout",
        hint="Use 0 for no timeout, or a positive number of seconds.",
        help_command=help_command,
        details={"timeout": timeout},
    )


def _validate_task_action_matrix(
    args,
    *,
    has_command: bool,
    requested_on_failure: Optional[str],
    effective_on_failure: str,
    help_command: str,
) -> None:
    """Which combinations of message, command and failure policy are creatable.

    One place rather than scattered guards, because the interesting failures are all
    CROSS-flag: a policy or a timeout that nothing would consume, a message no Agent
    would ever read, and Session flags on a definition that has no Session at all.
    """
    from vibe import cli

    timeout = getattr(args, "timeout", None)
    if not has_command:
        if requested_on_failure is not None:
            raise cli.TaskCliError(
                "--on-failure only applies to command tasks",
                code="on_failure_requires_command",
                hint="Add --shell or a command after '--', or drop --on-failure.",
                example="vibe task add --cron '0 3 * * *' --shell './scripts/sync.sh' --on-failure agent --message 'Diagnose the failure.'",
                help_command=help_command,
            )
        if timeout is not None:
            raise cli.TaskCliError(
                "--timeout only applies to command tasks",
                code="timeout_requires_command",
                hint="Add --shell or a command after '--', or drop --timeout.",
                help_command=help_command,
            )
    _validate_task_timeout(timeout, help_command=help_command)
    message_flags = _explicit_flag_names(args, _TASK_MESSAGE_FLAG_ARGS)
    if has_command and message_flags and effective_on_failure == "none":
        raise cli.TaskCliError(
            "a stored message needs an Agent to read it",
            code="message_without_consumer",
            hint="Add --on-failure agent so the message is sent when a run fails, or drop the message.",
            example="vibe task add --cron '0 3 * * *' --shell './scripts/sync.sh' --on-failure agent --message 'The nightly sync failed. Diagnose it.'",
            help_command=help_command,
            details={"flags": message_flags},
        )
    if not has_command and not message_flags:
        raise cli.TaskCliError(
            "one of --message, --message-file, --shell, or a command after '--' is required",
            code="missing_task_action",
            hint=(
                "Use --message for a scheduled Agent turn, or --shell for a scheduled command "
                "that runs with no Agent involved."
            ),
            example="vibe task add --cron '0 3 * * *' --shell './scripts/sync.sh'",
            help_command=help_command,
        )


def cmd_task_add(args):
    from vibe import cli
    return cli._control_command("task.add", args)


def _task_add(args, invocation: _ServiceInvocation) -> dict:
    from vibe import cli
    stores = invocation.stores
    reserved_session_id: Optional[str] = None
    try:
        caller_context = cli.caller_context_from_env(invocation.caller_env)
        caller_user_context = cli.caller_resource_user_context(caller_context)
        command, shell_command, has_command = cli._resolve_task_command(
            args,
            help_command="vibe task add --help",
        )
        requested_on_failure = getattr(args, "on_failure", None)
        schedule_type = "cron" if args.cron else "at"
        automatic = has_command and requested_on_failure is None
        effective_on_failure = "auto" if automatic else requested_on_failure or "none"
        # Without an owner the report takes the notice path; creating a Session
        # just to receive the report would hide it from the actual owner.
        reports_failure = has_command and effective_on_failure != "none"
        if reports_failure:
            _reject_command_session_creation(args, help_command="vibe task add --help")
        has_owner = bool(_explicit_flag_names(args, _TASK_SESSION_FLAG_ARGS))
        if reports_failure and not has_owner:
            implicit_id = cli._default_session_id_from_caller(caller_context)
            if implicit_id:
                from core.scheduled_tasks import UnresolvableSessionTarget, resolve_session_id_target

                # Provenance survives its Session. Only bind a usable maintainer;
                # an explicit target, a denied admission, or a store fault must
                # still follow the existing error path rather than reroute work.
                try:
                    resolve_session_id_target(implicit_id, read_only=True)
                except UnresolvableSessionTarget as exc:
                    if exc.reason not in {"missing", "archived"}:
                        raise
                else:
                    has_owner = True
        is_pure_command = has_command and (not reports_failure or not has_owner)
        _validate_task_action_matrix(
            args,
            has_command=has_command,
            requested_on_failure=requested_on_failure,
            effective_on_failure="none" if is_pure_command else effective_on_failure,
            help_command="vibe task add --help",
        )
        if is_pure_command:
            _reject_session_flags_for_command_task(args, help_command="vibe task add --help")
            # Deliberately BEFORE any caller default is applied: inside an Avibe Agent
            # shell ``AVIBE_SESSION_ID`` would otherwise bind this task to the calling
            # conversation, and a pure cron command could not be created from chat at all.
            session_policy = None
            session_id = None
            session_key = ""
            agent_name = None
            expected_enabled_agent_id = None
            expected_reference_agent_id = None
            scope_key = None
            message = ""
            session_target = None
            delivery_target = None
            raw_cwd = (getattr(args, "cwd", None) or "").strip()
            cwd = (
                cli._resolve_existing_cwd(
                    raw_cwd,
                    help_command="vibe task add --help",
                    code="cwd_not_found",
                    label="task",
                    invocation_cwd=invocation.cwd,
                    invocation_home=invocation.home,
                )
                if raw_cwd
                else cli._invocation_directory(invocation.cwd, help_command="vibe task add --help")
            )
            session_workdir = None
        else:
            # The defaulted target is the definition's ``session_id``; no notice repeats it.
            cli._apply_caller_session_default(args, caller_context)
            session_policy = cli._validate_definition_session_policy(
                args,
                schedule_type=schedule_type,
                help_command="vibe task add --help",
                allow_caller_session_default=caller_context is not None,
            )
            scope_key = cli._resolve_definition_scope_key(args, caller_context=caller_context, help_command="vibe task add --help")
            # Optional only for an escalating command task, where the Agent turn is a
            # failure notice and the stored message is extra triage guidance.
            message = (
                cli._resolve_message_input(
                    args,
                    help_command="vibe task add --help",
                    example_command="vibe task add --session-id sesk8m4q2p7x --cron '0 * * * *'",
                )
                if not has_command or _explicit_flag_names(args, _TASK_MESSAGE_FLAG_ARGS)
                else ""
            )
            session_id = cli._resolve_session_target_args(
                args,
                required=session_policy == "existing",
                help_command="vibe task add --help",
            )
            session_key = ""
            # Before the reservation and before the definition row: a stored
            # schedule fires under the authority written with it, so the Session
            # it will speak in is admitted while the caller is still here to be
            # told no.
            command_target = cli._require_cli_turn_authority(
                session_id,
                session_key=session_key,
                help_command="vibe task add --help",
            )
            cwd = cli._resolve_definition_session_cwd(
                explicit_cwd=getattr(args, "cwd", None),
                existing_cwd=None,
                session_policy=session_policy,
                scoped_session=cli._has_modern_scope_target(args),
                has_command=has_command,
                help_command="vibe task add --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
            session_workdir = cwd
            cwd = cli._command_definition_spawn_cwd(
                cwd,
                has_command=has_command,
                session_policy=session_policy,
                explicit_cwd=getattr(args, "cwd", None),
                help_command="vibe task add --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
            if automatic and not getattr(args, "cwd", None) and session_policy == "existing":
                # Naming (or inheriting) the maintainer must not move a relative command.
                cwd = cli._invocation_directory(invocation.cwd, help_command="vibe task add --help")
            agent_resolution = cli._resolve_agent_target(
                agent_name=getattr(args, "agent", None),
                session_id=session_id,
                session_key=session_key or scope_key or "",
                help_command="vibe task add --help",
                agent_store=stores.agent_store,
            )
            agent = agent_resolution.agent
            agent_name = agent.name if agent else None
            expected_enabled_agent_id, expected_reference_agent_id = cli._agent_write_guard_ids(
                agent_resolution
            )
            # Where every future fire lands, admitted before the definition row.
            # A named target whose Session is still future, a per-run definition
            # that reserves one on each fire, and a reserved reusable Session all
            # ask the reservation writer's question; the first two ask it here.
            cli._require_cli_target_placement(command_target, agent=agent, agent_name=agent_name)
            if session_policy == "create_per_run":
                cli._require_cli_placement_authority(
                    scope_key or "",
                    agent=agent,
                    agent_name=agent_name,
                )
            elif session_policy == "create_once":
                session_id = cli._reserve_definition_session(
                    agent_name=agent_name,
                    agent_id=agent.id if agent else None,
                    deliver_key=scope_key or "",
                    # The SESSION half, captured before the command's overwrote it. The
                    # two agree here today, but reading the command's answer is what
                    # made the update path place a Session in a subprocess directory,
                    # and the same line is the one that would do it here.
                    workdir=session_workdir,
                    help_command="vibe task add --help",
                    require_enabled_agent=expected_enabled_agent_id is not None,
                    expected_reference_agent_id=expected_reference_agent_id,
                    agent_store=stores.agent_store,
                )
                reserved_session_id = session_id
            session_target, delivery_target = cli._validate_definition_delivery_target(
                session_policy=session_policy,
                session_id=session_id,
                session_key=session_key,
                post_to=None,
                deliver_key=None,
                scope_key=scope_key,
                help_command="vibe task add --help",
            )
        metadata = cli._definition_metadata_with_scope(
            caller_context,
            scope_id=scope_key,
            # ``session_workdir`` describes a Session this definition will create, which
            # is a different question from ``cwd`` -- where its command runs. A pure
            # command task creates no Session at all, and a per-run one lets its Session
            # keep whatever workdir creation resolves (see
            # ``_command_definition_spawn_cwd``, which answers only the command's half).
            session_workdir=session_workdir,
        )
        if has_command:
            metadata["on_failure"] = effective_on_failure
        if plan := getattr(args, "plan", None):
            from core.session_plans import PLAN

            metadata[PLAN] = plan  # Set by a Session's own closing slip, never by a flag.
        # The invoking client's own local zone, as when it resolved this itself.
        timezone_name = args.timezone or getattr(args, "invocation_timezone", None) or cli._default_timezone_name()
        try:
            timezone = ZoneInfo(timezone_name)
        except Exception as exc:
            raise cli.TaskCliError(
                f"invalid timezone: {timezone_name}",
                code="invalid_timezone",
                hint="Use a valid IANA timezone such as UTC, Asia/Shanghai, or America/Los_Angeles.",
                example="Asia/Shanghai",
                help_command="vibe task add --help",
                details={"timezone": timezone_name},
            ) from exc
        store = stores.task_store

        if args.cron:
            _validate_task_cron(args.cron, timezone, help_command="vibe task add --help")
            task = store.add_task(
                name=cli._normalize_task_name(getattr(args, "name", None)),
                session_key=session_key,
                session_id=session_id,
                prompt=message,
                schedule_type="cron",
                agent_name=agent_name,
                session_policy=session_policy,
                cwd=cwd,
                cron=args.cron,
                timezone_name=timezone_name,
                shell_command=shell_command or None,
                command=command or None,
                timeout_seconds=getattr(args, "timeout", None),
                metadata=metadata,
                expected_enabled_agent_id=expected_enabled_agent_id,
                expected_reference_agent_id=expected_reference_agent_id,
                user_context=caller_user_context,
            )
        else:
            try:
                run_at = cli._normalize_run_at(args.at, timezone_name)
            except ValueError as exc:
                raise cli.TaskCliError(
                    f"invalid --at timestamp: {args.at}",
                    code="invalid_run_at",
                    hint="Use ISO 8601, for example 2026-03-31T09:00:00+08:00 or 2026-03-31T09:00:00.",
                    example="2026-03-31T09:00:00+08:00",
                    help_command="vibe task add --help",
                    details={"at": args.at, "timezone": timezone_name},
                ) from exc
            task = store.add_task(
                name=cli._normalize_task_name(getattr(args, "name", None)),
                session_key=session_key,
                session_id=session_id,
                prompt=message,
                schedule_type="at",
                agent_name=agent_name,
                session_policy=session_policy,
                cwd=cwd,
                run_at=run_at,
                timezone_name=timezone_name,
                shell_command=shell_command or None,
                command=command or None,
                timeout_seconds=getattr(args, "timeout", None),
                metadata=metadata,
                expected_enabled_agent_id=expected_enabled_agent_id,
                expected_reference_agent_id=expected_reference_agent_id,
                user_context=caller_user_context,
            )
        reserved_session_id = None
        warnings = cli._collect_target_warnings(session_target, delivery_target)
        task_payload = cli._task_mutation_payload(task, stores.definition_reader)
        return cli._definition_payload(task_payload, warnings=warnings)
    except Exception:
        if reserved_session_id:
            cli._release_cli_session_reservation(
                reserved_session_id,
                reason="task creation failed before its Session reservation was adopted",
            )
        raise


def _task_list_payload(
    *,
    scope: SessionListScope,
    include_finished: bool = False,
    query: Optional[str] = None,
    page_request: PageRequest = PageRequest(),
    reader: SQLiteBackgroundTaskStore | None = None,
) -> dict:
    from vibe import cli
    with cli._definition_read_store(reader) as store:
        page_result = store.list_scheduled_tasks_page(
            query=query,
            session_id=scope.session_id,
            page_request=page_request,
            include_successful_finished=include_finished,
            enabled_first=True,
        )
    command = ["vibe", "task", "list", *scope.command_args()]
    if include_finished:
        command.append("--include-finished")
    cli._add_optional_arg(command, "--q", query)
    return cli._definition_list_payload(
        page_result,
        payload_for_item=lambda task: cli._task_projection_payload(task, brief=True),
        command=command,
        scope=scope,
    )


def cmd_task_list(
    *,
    scope: SessionListScope,
    include_finished: bool = False,
    query: Optional[str] = None,
    page_request: PageRequest = PageRequest(),
):
    from vibe import cli
    print(
        cli._json_text(
            cli._task_list_payload(
                scope=scope,
                include_finished=include_finished,
                query=query,
                page_request=page_request,
            ),
            stream=sys.stdout,
        )
    )
    return 0


def cmd_task_show(task_id: str, *, brief: bool = False):
    from vibe import cli
    with cli._definition_read_store() as store:
        task = store.get_scheduled_task(task_id, include_removed=True)
    if task is None:
        cli._print_task_error(cli._missing_definition_error("scheduled", task_id, action="show"))
        return 1
    task_payload = cli._task_projection_payload(task, brief=brief)
    cli._print_definition_payload(task_payload)
    return 0


def cmd_task_set_enabled(task_id: str, enabled: bool):
    from vibe import cli
    return cli._control_command("task.resume" if enabled else "task.pause", argparse.Namespace(task_id=task_id))


def _task_set_enabled(task_id: str, enabled: bool, invocation: _ServiceInvocation) -> dict:
    from vibe import cli
    from storage.background import DefinitionWriteConflict, TaskResumeBlocked, TaskScheduleRetired

    stores = invocation.stores
    store = stores.task_store
    task = store.get_task(task_id)
    if task is None:
        action = "resume" if enabled else "pause"
        raise cli._missing_definition_error("scheduled", task_id, action=action, reader=stores.definition_reader)
    try:
        updated = store.set_enabled(task_id, enabled)
    except TaskResumeBlocked as exc:
        raise cli.TaskCliError(
            cli.i18n_t("error.taskOwnerUnavailable.message"),
            code=exc.code,
            hint=cli.i18n_t("error.taskOwnerUnavailable.hint", id=task_id),
            help_command=f"vibe task remove {task_id}",
            details={
                "task_id": task_id,
                "owner_session_id": exc.owner_session_id,
            },
        ) from exc
    except TaskScheduleRetired as exc:
        raise cli.TaskCliError(
            cli.i18n_t("error.taskScheduleRetired.message"),
            code=exc.code,
            hint=cli.i18n_t("error.taskScheduleRetired.hint", id=task_id),
            help_command=f"vibe task update {task_id} --help",
            details={"task_id": task_id},
        ) from exc
    except DefinitionWriteConflict as exc:
        # Pause/resume is also a full-row write, so it is refused when a teardown
        # changed the definition first. Reporting the switch as flipped would be a lie
        # about a row this command did not write.
        raise cli._definition_conflict_cli_error(
            exc,
            help_command="vibe task list",
            details={"task_id": task_id},
        ) from exc
    return cli._definition_payload(cli._task_mutation_payload(updated, stores.definition_reader))


def cmd_task_remove(task_id: str):
    from vibe import cli
    return cli._control_command("task.remove", argparse.Namespace(task_id=task_id))


def _task_remove(task_id: str, invocation: _ServiceInvocation) -> dict:
    from vibe import cli
    stores = invocation.stores
    if not stores.task_store.remove_task(task_id):
        raise cli._missing_definition_error("scheduled", task_id, action="remove", reader=stores.definition_reader)
    return cli._cli_payload("run_definition", removed_id=task_id)


def _explicit_task_command_update_flags(args) -> list[str]:
    """Command-shaped update flags the user passed, in declaration order."""

    present: list[str] = []
    if getattr(args, "shell", None) is not None:
        present.append("--shell")
    if getattr(args, "command_argv", None) is not None:
        present.append("--")
    if getattr(args, "on_failure", None) is not None:
        present.append("--on-failure")
    if getattr(args, "timeout", None) is not None:
        present.append("--timeout")
    return present


def _resolve_definition_name_update(args, task, *, help_command: str) -> Optional[str]:
    from vibe import cli
    if getattr(args, "name", None) is not None and getattr(args, "clear_name", False):
        raise cli.TaskCliError(
            "use either --name or --clear-name, not both",
            code="conflicting_name_update",
            hint="Pass a new name with --name, or remove the stored name with --clear-name.",
            help_command=help_command,
        )
    if getattr(args, "clear_name", False):
        return None
    if getattr(args, "name", None) is not None:
        return cli._normalize_task_name(args.name)
    return task.name


def _validate_task_cron(cron: str, timezone: ZoneInfo, *, help_command: str) -> None:
    """Refuse a cron the scheduler cannot parse or whose weekday digits are ambiguous."""
    from vibe import cli
    from apscheduler.triggers.cron import CronTrigger
    from core.cron_weekday import ambiguous_weekday_field, weekday_readings

    try:
        CronTrigger.from_crontab(cron, timezone=timezone)
    except ValueError as exc:
        raise cli.TaskCliError(
            f"invalid cron expression: {cron}",
            code="invalid_cron",
            hint="Use standard 5-field crontab format: minute hour day-of-month month day-of-week.",
            example="0 * * * *",
            help_command=help_command,
            details={"cron": cron},
        ) from exc
    weekday = ambiguous_weekday_field(cron)
    if weekday is None:
        return
    hint = "Write weekday names (mon, tue, wed, thu, fri, sat, sun); they mean the same day everywhere."
    avibe_reading, crontab_reading = weekday_readings(weekday)
    if avibe_reading is not None and crontab_reading is not None:
        readings = f"Avibe (APScheduler) reads it as {avibe_reading}; crontab(5) reads it as {crontab_reading}."
        hint = f"{readings} {hint}"
    raise cli.TaskCliError(
        f"Cron weekday field uses numbers: {weekday}",
        code="ambiguous_cron_weekday",
        hint=hint,
        example="0 9 * * mon-fri",
        help_command=help_command,
        details={"cron": cron, "day_of_week": weekday},
    )


def _resolve_definition_schedule_update(
    args,
    task,
    *,
    help_command: str,
) -> tuple[str, Optional[str], Optional[str], str]:
    """``(schedule_type, cron, run_at, timezone_name)`` for one stored definition."""
    from vibe import cli

    timezone_name = args.timezone or task.timezone
    try:
        timezone = ZoneInfo(timezone_name)
    except Exception as exc:
        raise cli.TaskCliError(
            f"invalid timezone: {timezone_name}",
            code="invalid_timezone",
            hint="Use a valid IANA timezone such as UTC, Asia/Shanghai, or America/Los_Angeles.",
            example="Asia/Shanghai",
            help_command=help_command,
            details={"timezone": timezone_name},
        ) from exc

    if args.cron and args.at:
        raise cli.TaskCliError(
            "use either --cron or --at when updating the schedule",
            code="conflicting_schedule_inputs",
            hint="Pass only one schedule update flag at a time.",
            help_command=help_command,
        )
    if args.cron:
        _validate_task_cron(args.cron, timezone, help_command=help_command)
        return "cron", args.cron, None, timezone_name
    if args.at:
        try:
            run_at = cli._normalize_run_at(args.at, timezone_name)
        except ValueError as exc:
            raise cli.TaskCliError(
                f"invalid --at timestamp: {args.at}",
                code="invalid_run_at",
                hint="Use ISO 8601, for example 2026-03-31T09:00:00+08:00 or 2026-03-31T09:00:00.",
                example="2026-03-31T09:00:00+08:00",
                help_command=help_command,
                details={"at": args.at, "timezone": timezone_name},
            ) from exc
        if cli.datetime.fromisoformat(run_at) <= cli.datetime.now(timezone):
            raise cli.TaskCliError("--at must be in the future", code="invalid_run_at", help_command=help_command)
        return "at", None, run_at, timezone_name
    return task.schedule_type, task.cron, task.run_at, timezone_name


def _merge_task_command_update(
    args,
    task,
    *,
    help_command: str,
) -> tuple[Optional[str], Optional[list[str]], Optional[float]]:
    """Stored command fields with the provided flags applied.

    ``update_command_fields`` is all-or-nothing across the three columns, so an edit
    that names only one of them still has to send the other two back unchanged.
    """
    from vibe import cli

    shell_command = task.shell_command
    command = task.command
    if getattr(args, "shell", None) is not None or getattr(args, "command_argv", None) is not None:
        resolved_command, resolved_shell, _has_command = cli._resolve_task_command(args, help_command=help_command)
        shell_command = resolved_shell
        command = resolved_command or None
    requested_timeout = getattr(args, "timeout", None)
    _validate_task_timeout(requested_timeout, help_command=help_command)
    timeout_seconds = requested_timeout if requested_timeout is not None else task.timeout_seconds
    return shell_command, command, timeout_seconds


def _task_update_pure_command(args, store, task, invocation: _ServiceInvocation, *, expected_state) -> dict:
    """Update a command task that has no Session, Agent, or delivery target.

    Kept off the main update path on purpose: that path resolves an Agent, defaults a
    Session policy to ``existing`` and validates a delivery target, all of which would
    invent bindings for a definition that deliberately has none — and would drop the
    stored ``cwd`` on the way, because ``existing`` Sessions own their own workdir.
    """
    from vibe import cli

    help_command = "vibe task update --help"
    _reject_session_flags_for_command_task(args, help_command=help_command)
    name = _resolve_definition_name_update(args, task, help_command=help_command)
    schedule_type, cron, run_at, timezone_name = _resolve_definition_schedule_update(
        args,
        task,
        help_command=help_command,
    )
    shell_command, command, timeout_seconds = _merge_task_command_update(
        args,
        task,
        help_command=help_command,
    )
    raw_cwd = (getattr(args, "cwd", None) or "").strip()
    cwd = (
        cli._resolve_existing_cwd(
            raw_cwd,
            help_command=help_command,
            code="cwd_not_found",
            label="task",
            invocation_cwd=invocation.cwd,
            invocation_home=invocation.home,
        )
        if raw_cwd
        else task.cwd
    )
    metadata = dict(task.metadata or {})
    if getattr(args, "on_failure", None) is not None:
        metadata["on_failure"] = args.on_failure

    changes = {
        "name": name,
        "schedule_type": schedule_type,
        "cwd": cwd,
        "cron": cron,
        "run_at": run_at,
        "timezone": timezone_name,
        "metadata": metadata,
        "shell_command": shell_command,
        "command": command,
        "timeout_seconds": timeout_seconds,
    }
    current = {
        "name": task.name,
        "schedule_type": task.schedule_type,
        "cwd": task.cwd,
        "cron": task.cron,
        "run_at": task.run_at,
        "timezone": task.timezone,
        "metadata": task.metadata,
        "shell_command": task.shell_command,
        "command": task.command,
        "timeout_seconds": task.timeout_seconds,
    }
    if changes == current:
        raise cli.TaskCliError(
            "no task fields were changed",
            code="no_task_changes",
            hint="Pass at least one field to update, such as --name, --cron, --shell, or --timeout.",
            help_command=help_command,
            details={"task_id": args.task_id},
        )

    updated = store.update_task(
        args.task_id,
        expected_state=expected_state,
        name=name,
        session_key=task.session_key,
        session_id=task.session_id,
        prompt=task.prompt,
        schedule_type=schedule_type,
        agent_name=task.agent_name,
        session_policy=task.session_policy,
        post_to=task.post_to,
        deliver_key=task.deliver_key,
        cwd=cwd,
        update_cwd=True,
        cron=cron,
        run_at=run_at,
        timezone_name=timezone_name,
        shell_command=shell_command,
        command=command,
        timeout_seconds=timeout_seconds,
        update_command_fields=True,
        metadata=metadata,
    )
    return cli._definition_payload(cli._task_update_payload(updated, invocation.stores.definition_reader))


def cmd_task_update(args):
    from vibe import cli
    return cli._control_command("task.update", args)


def _task_update(args, invocation: _ServiceInvocation) -> dict:
    from vibe import cli
    from core.scheduled_tasks import BINDING_FOLLOWS_SESSION_METADATA_KEY
    from storage.background import DefinitionWriteConflict, TaskScheduleRetired

    stores = invocation.stores
    reserved_session_id: Optional[str] = None
    try:
        store = stores.task_store
        task = store.get_task(args.task_id)
        if task is None:
            raise cli._missing_definition_error("scheduled", args.task_id, action="update", reader=stores.definition_reader)
        expected_state = store._read_state(task)

        # A definition is either a scheduled Agent message or a scheduled command, and
        # the two shapes are not convertible in place: switching would leave the other
        # shape's columns (a session binding, or a command line) stored as dead config.
        command_flags = _explicit_task_command_update_flags(args)
        message_flags = _explicit_flag_names(args, _TASK_MESSAGE_FLAG_ARGS)
        #
        # Scoped to ``on_failure=none``, because only THERE is a message a mode switch.
        # An escalating command task already stores one -- it is the guidance the
        # failure turn carries, and ``cmd_task_add`` REQUIRES that mode for a message
        # to be legal beside a command (``message_without_consumer``). Rejecting it for
        # every command task forbade the exact shape the add path blesses, so the
        # guidance could only be reworded by deleting and recreating the task.
        if task.has_command and task.on_failure != "none":
            _reject_command_session_creation(args, help_command="vibe task update --help")
        unbound_command = task.has_command and (task.on_failure == "none" or not (
            task.session_policy or task.session_id or task.session_key or getattr(args, "session_id", None)
        ))
        if unbound_command and message_flags:
            raise cli.TaskCliError(
                "this task runs a command, so its message inputs cannot be changed",
                code="task_mode_immutable",
                hint="Remove this task and create it again to move between command and message tasks.",
                help_command="vibe task update --help",
                details={"task_id": args.task_id, "kind": "command", "flags": message_flags},
            )
        if not task.has_command and command_flags:
            raise cli.TaskCliError(
                "this task sends a stored message, so command inputs cannot be added",
                code="task_mode_immutable",
                hint="Remove this task and create it again with --shell to make it a command task.",
                help_command="vibe task update --help",
                details={"task_id": args.task_id, "kind": "message", "flags": command_flags},
            )
        requested_on_failure = getattr(args, "on_failure", None)
        if requested_on_failure is not None and requested_on_failure != task.on_failure:
            raise cli.TaskCliError(
                f"cannot change failure handling from '{task.on_failure}' to '{requested_on_failure}'",
                code="task_mode_immutable",
                hint=(
                    "Escalation decides whether this task owns an Agent Session at all. "
                    "Remove this task and create it again with the failure handling you want."
                ),
                help_command="vibe task update --help",
                details={
                    "task_id": args.task_id,
                    "on_failure": task.on_failure,
                    "requested_on_failure": requested_on_failure,
                },
            )
        if unbound_command:
            return _task_update_pure_command(args, store, task, invocation, expected_state=expected_state)

        if getattr(args, "reset_delivery", False) and (
            getattr(args, "scope_id", None) is not None
            or bool(getattr(args, "same_scope", False))
        ):
            raise cli.TaskCliError(
                "use either --reset-delivery or a new delivery flag, not both",
                code="conflicting_delivery_target",
                hint="Pass --reset-delivery to clear delivery overrides, or pass --scope-id/--same-scope to replace placement.",
                help_command="vibe task update --help",
            )
        caller_context = cli.caller_context_from_env(invocation.caller_env)
        caller_user_context = cli.caller_resource_user_context(caller_context)
        scope_arg_present = (getattr(args, "scope_id", None) is not None) or bool(getattr(args, "same_scope", False))
        if scope_arg_present and not (
            bool(getattr(args, "create_session", False)) or bool(getattr(args, "create_session_per_run", False))
        ):
            raise cli.TaskCliError(
                "scope placement flags only apply when creating Sessions",
                code="scope_without_session_creation",
                hint="Use --create-session or --create-session-per-run with --scope-id/--same-scope, or omit the scope placement flag.",
                help_command="vibe task update --help",
            )
        requested_scope_key = cli._resolve_definition_scope_key(
            args,
            caller_context=caller_context,
            help_command="vibe task update --help",
        )
        session_id_update = cli._resolve_session_target_args(
            args,
            required=False,
            help_command="vibe task update --help",
        )
        if session_id_update is not None:
            session_id = session_id_update
            session_key = ""
        else:
            session_id = task.session_id
            session_key = task.session_key
        if getattr(args, "reset_delivery", False):
            post_to = None
            deliver_key = None
        else:
            post_to = task.post_to
            deliver_key = task.deliver_key
        metadata = dict(task.metadata or {})
        if plan := getattr(args, "plan", None):
            from core.session_plans import PLAN

            metadata[PLAN] = plan  # Only from a Session's own closing slip, as in ``_task_add``.
        if requested_scope_key:
            metadata["session_scope_id"] = requested_scope_key
        elif scope_arg_present:
            metadata.pop("session_scope_id", None)

        name = _resolve_definition_name_update(args, task, help_command="vibe task update --help")

        # Rejected rather than silently resolved, exactly as ``--name`` /
        # ``--clear-name`` above. The two flags mean opposite things and the pair had
        # no single sensible reading: ``--clear-agent`` won for ``agent_name`` (→
        # None) while the mere PRESENCE of ``--agent`` set
        # ``explicit_agent_requested``, which POPS the follow-the-session marker. The
        # definition then looked like "no Agent pinned and not following its
        # Session", so the resolve below wrote today's scope / default Agent back as
        # a hard pin — the exact regression the marker exists to prevent (HFR-245),
        # reachable in one command.
        if getattr(args, "agent", None) is not None and getattr(args, "clear_agent", False):
            raise cli.TaskCliError(
                "use either --agent or --clear-agent, not both",
                code="conflicting_agent_update",
                hint=(
                    "Pin an Agent with --agent, or hand Agent authority back to the bound "
                    "Session with --clear-agent."
                ),
                help_command="vibe task update --help",
            )
        if getattr(args, "clear_agent", False):
            agent_name = None
        elif getattr(args, "agent", None) is not None:
            agent_name = cli._validate_agent_name_arg(args.agent, agent_store=stores.agent_store)
        else:
            agent_name = task.agent_name

        # "Follow the bound Session's Agent" is a durable state (set by a reset
        # rebind, or by ``--clear-agent``), not merely a missing ``agent_name``.
        # An explicit ``--agent`` is the user pinning again, so it ends the state.
        explicit_agent_requested = getattr(args, "agent", None) is not None
        if explicit_agent_requested:
            metadata.pop(BINDING_FOLLOWS_SESSION_METADATA_KEY, None)
        elif getattr(args, "clear_agent", False):
            metadata[BINDING_FOLLOWS_SESSION_METADATA_KEY] = True

        message_changed = any(
            getattr(args, name, None) is not None
            for name in ("message", "message_file")
        )
        message = (
            cli._resolve_message_input(
                args,
                help_command="vibe task update --help",
                example_command=f"vibe task update {args.task_id}",
            )
            if message_changed
            else task.prompt
        )
        if message_changed:
            # Whose words these are now: its line says so when it comes back (``storage.harness_delivery.whose_note``).
            caller = cli.caller_context_from_env(invocation.caller_env)
            metadata["words"] = {"by": caller.session_id if caller else None, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}

        schedule_type, cron, run_at, timezone_name = _resolve_definition_schedule_update(
            args,
            task,
            help_command="vibe task update --help",
        )

        session_policy = cli._definition_session_policy_for_update(
            args,
            current_policy=task.session_policy,
            current_schedule_type=task.schedule_type,
            next_schedule_type=schedule_type,
            help_command="vibe task update --help",
        )
        if session_policy == "create_per_run":
            session_id, session_key = None, ""
        # Which Session this definition will actually speak in, decided by the
        # policy above rather than by what is stored today.
        retains_existing_session = cli._update_retains_existing_session(
            session_policy,
            stored_session_id=task.session_id,
            create_session=bool(getattr(args, "create_session", False)),
        )
        # ...and therefore whether a Session can still own the Agent choice.
        follows_session_agent = cli._follows_session_agent_after_update(
            metadata,
            session_policy=session_policy,
        )
        command_target = cli._CommandTarget()
        if retains_existing_session:
            # An update rewrites the definition under the invoker, so the target it
            # keeps -- named here or inherited by leaving the binding alone -- is
            # reauthorized, unlike run/pause/resume, which only steer a definition
            # that already carries its own authority.
            command_target = cli._require_cli_turn_authority(
                session_id,
                session_key=session_key,
                help_command="vibe task update --help",
            )
        explicit_cwd = getattr(args, "cwd", None)
        cli._reject_inert_create_once_cwd_update(
            explicit_cwd=explicit_cwd,
            current_policy=task.session_policy,
            current_session_id=task.session_id,
            create_session=bool(getattr(args, "create_session", False)),
            has_command=task.has_command,
            help_command="vibe task update --help",
        )
        # This edit is not placing a Session: the definition is bound to one that owns
        # its own directory, or has already reserved its reusable one and passed no
        # --create-session to replace it. For a message task that leaves ``--cwd``
        # nothing to do, and the two refusals above say so. For a command task it
        # leaves exactly one question -- where the subprocess runs -- so the flag is
        # resolved as the command's alone and the Session's half is read back from
        # storage untouched. Without the branch, every path below writes SOME answer
        # into ``session_workdir``, and for a command task that answer is the command's
        # directory: an unrelated ``--name`` edit on a reserved definition wrote the
        # subprocess directory into ``metadata["session_workdir"]``.
        command_only_cwd = task.has_command and retains_existing_session
        if command_only_cwd:
            session_workdir = cli._stored_session_workdir(task, metadata)
            cwd = cli._resolve_command_only_cwd(
                explicit_cwd,
                stored_cwd=task.cwd,
                help_command="vibe task update --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
        elif session_policy == "existing":
            cwd = cli._resolve_definition_session_cwd(
                explicit_cwd=explicit_cwd,
                existing_cwd=None,
                session_policy=session_policy,
                has_command=task.has_command,
                help_command="vibe task update --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
        elif explicit_cwd is not None:
            cwd = cli._resolve_definition_session_cwd(
                explicit_cwd=explicit_cwd,
                existing_cwd=None,
                session_policy=session_policy,
                scoped_session=cli._has_modern_scope_target(args),
                help_command="vibe task update --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
        elif getattr(args, "create_session", False) or getattr(args, "create_session_per_run", False):
            cwd = cli._resolve_definition_session_cwd(
                explicit_cwd=None,
                existing_cwd=cli._stored_session_workdir(task, metadata),
                session_policy=session_policy,
                scoped_session=cli._has_modern_scope_target(args) or bool(str(metadata.get("session_scope_id") or "").strip()),
                help_command="vibe task update --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
        else:
            # Nothing in this edit asks about directories, so each half carries forward
            # from where that half is stored. For a message task ``task.cwd`` IS the
            # Session's answer; for a command task it is the command's alone, and
            # reading it here promoted it into ``metadata["session_workdir"]`` -- so a
            # plain ``--name`` on a per-run definition that deliberately left its
            # Sessions unplaced (SCT-047) pinned every future one to the directory
            # ``task add`` happened to be typed in, and a ``create_once`` definition
            # that had not reserved yet reserved there. The command half is untouched:
            # ``_command_definition_spawn_cwd`` falls back to ``stored_cwd`` below.
            cwd = cli._stored_session_workdir(task, metadata) if task.has_command else task.cwd
        if not command_only_cwd:
            session_workdir = cwd
            cwd = cli._command_definition_spawn_cwd(
                cwd,
                has_command=task.has_command,
                session_policy=session_policy,
                explicit_cwd=explicit_cwd,
                stored_cwd=task.cwd,
                help_command="vibe task update --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
        scope_key = requested_scope_key or str(metadata.get("session_scope_id") or "").strip() or cli._legacy_scope_key_from_target(deliver_key)
        if session_policy == "create_once" and not scope_key:
            raise cli.TaskCliError(
                "--scope-id or --same-scope is required when a stored definition creates one reusable Session",
                code="missing_delivery_target",
                hint="Pass --scope-id <scopes.id>, or run from an Avibe Agent Session and pass --same-scope.",
                help_command="vibe task update --help",
            )
        agent_resolution = cli._AgentTargetResolution(None, False)
        # Every branch below either rebinds this or leaves the definition's Agent to
        # someone else; the reservation writer reads it either way, and without a
        # value the follow-the-Session branch raised UnboundLocalError there.
        agent = None
        if follows_session_agent and not explicit_agent_requested:
            # Deliberately resolves NOTHING. Re-resolving here would write today's
            # scope/default Agent back onto a definition whose Agent authority now
            # belongs to its bound Session, and the pin wins over the Session row at
            # dispatch -- so an unrelated ``--name`` edit would silently move every
            # future fire onto a different Agent. The reservation below still resolves
            # and admits the Agent it gives the Session it creates.
            pass
        elif agent_name is None and session_policy != "existing":
            agent_resolution = cli._resolve_agent_target(
                agent_name=None,
                session_id=None,
                session_key=scope_key,
                help_command="vibe task update --help",
                agent_store=stores.agent_store,
            )
            agent = agent_resolution.agent
            agent_name = agent.name if agent else None
        elif agent_name is not None or session_id or session_key:
            agent_resolution = cli._resolve_agent_target(
                agent_name=agent_name,
                session_id=session_id,
                session_key=session_key,
                help_command="vibe task update --help",
                existing_agent_reference=not explicit_agent_requested,
                agent_store=stores.agent_store,
            )
            agent = agent_resolution.agent
            agent_name = agent.name if agent else None
        expected_enabled_agent_id, expected_reference_agent_id = cli._agent_write_guard_ids(
            agent_resolution
        )
        # See ``vibe task add``: the effective target's placement, once the Agent
        # this edit selects is known.
        cli._require_cli_target_placement(
            command_target,
            agent=agent_resolution.agent,
            agent_name=agent_name,
        )
        if session_policy == "create_per_run":
            cli._require_cli_placement_authority(
                scope_key,
                agent=agent_resolution.agent,
                agent_name=agent_name,
            )
        elif session_policy == "create_once" and (
            getattr(args, "create_session", False) or not session_id
        ):
            session_id = cli._reserve_definition_session(
                agent_name=agent_name,
                agent_id=agent.id if agent else None,
                deliver_key=scope_key,
                # The SESSION half, captured before ``_command_definition_spawn_cwd``
                # overwrote ``cwd`` with the command's. Reading ``cwd`` here handed the
                # replacement Session the directory the user picked for a subprocess,
                # so it stopped inheriting from its Scope -- the same defect
                # ``_stored_session_workdir`` closes one branch earlier, through the
                # one line that could reintroduce it.
                workdir=session_workdir,
                help_command="vibe task update --help",
                require_enabled_agent=expected_enabled_agent_id is not None,
                expected_reference_agent_id=expected_reference_agent_id,
                agent_store=stores.agent_store,
            )
            reserved_session_id = session_id
            session_key = ""
        if session_policy == "existing":
            metadata.pop("session_workdir", None)
        elif session_workdir:
            # The Session's half of the answer, not the command's: a per-run command
            # records the invocation directory in ``cwd`` above without pinning the
            # Session that escalation creates.
            metadata["session_workdir"] = session_workdir
        else:
            metadata.pop("session_workdir", None)
        session_target, delivery_target = cli._validate_definition_update_delivery_target(
            session_policy=session_policy,
            session_id=session_id,
            session_key=session_key,
            post_to=post_to,
            deliver_key=deliver_key,
            scope_key=scope_key,
            help_command="vibe task update --help",
        )

        # An escalating command task reaches here because it owns a Session for its
        # failure notice; only its command columns need merging, and a message task
        # sends all three back as ``None`` with the write gate closed.
        if task.has_command:
            shell_command, command, timeout_seconds = _merge_task_command_update(
                args,
                task,
                help_command="vibe task update --help",
            )
        else:
            shell_command = None
            command = None
            timeout_seconds = None

        changes = {
            "name": name,
            "session_id": session_id,
            "session_key": session_key,
            "prompt": message,
            "agent_name": agent_name,
            "session_policy": session_policy,
            "schedule_type": schedule_type,
            "post_to": post_to,
            "deliver_key": deliver_key,
            "cwd": cwd,
            "cron": cron,
            "run_at": run_at,
            "timezone": timezone_name,
            "metadata": metadata,
            "shell_command": shell_command,
            "command": command,
            "timeout_seconds": timeout_seconds,
        }
        current = {
            "name": task.name,
            "session_id": task.session_id,
            "session_key": task.session_key,
            "prompt": task.prompt,
            "agent_name": task.agent_name,
            "session_policy": task.session_policy,
            "schedule_type": task.schedule_type,
            "post_to": task.post_to,
            "deliver_key": task.deliver_key,
            "cwd": task.cwd,
            "cron": task.cron,
            "run_at": task.run_at,
            "timezone": task.timezone,
            "metadata": task.metadata,
            "shell_command": task.shell_command,
            "command": task.command,
            "timeout_seconds": task.timeout_seconds,
        }
        if changes == current:
            raise cli.TaskCliError(
                "no task fields were changed",
                code="no_task_changes",
                hint="Pass at least one field to update, such as --name, --cron, --message, --session-id, or --scope-id.",
                help_command="vibe task update --help",
                details={"task_id": args.task_id},
            )

        updated = store.update_task(
            args.task_id,
            expected_state=expected_state,
            name=name,
            session_key=session_key,
            session_id=session_id,
            prompt=message,
            schedule_type=schedule_type,
            agent_name=agent_name,
            session_policy=session_policy,
            post_to=post_to,
            deliver_key=deliver_key,
            cwd=cwd,
            update_cwd=True,
            cron=cron,
            run_at=run_at,
            timezone_name=timezone_name,
            shell_command=shell_command,
            command=command,
            timeout_seconds=timeout_seconds,
            update_command_fields=task.has_command,
            metadata=metadata,
            expected_enabled_agent_id=expected_enabled_agent_id,
            expected_reference_agent_id=expected_reference_agent_id,
            user_context=caller_user_context,
        )
        reserved_session_id = None
        warnings = cli._collect_target_warnings(session_target, delivery_target)
        task_payload = cli._task_update_payload(updated, stores.definition_reader)
        return cli._definition_payload(task_payload, warnings=warnings)
    except DefinitionWriteConflict as exc:
        if reserved_session_id:
            cli._release_cli_session_reservation(
                reserved_session_id,
                reason="task update failed before its Session reservation was adopted",
            )
        raise cli._definition_conflict_cli_error(
            exc,
            help_command="vibe task update --help",
            details={"task_id": getattr(args, "task_id", exc.definition_id)},
        ) from exc
    except Exception as exc:
        if reserved_session_id:
            cli._release_cli_session_reservation(
                reserved_session_id,
                reason="task update failed before its Session reservation was adopted",
            )
        if isinstance(exc, TaskScheduleRetired):
            raise cli.TaskCliError(
                "Cannot rewrite the recorded time of a retired one-shot.", code=exc.code,
                hint="Pass a new future --at or --cron to replace the schedule.",
                help_command="vibe task update --help",
            ) from exc
        raise


def cmd_task_run(task_id: str):
    from vibe import cli
    return cli._control_command("task.run", argparse.Namespace(task_id=task_id))


def _task_run(task_id: str, invocation: _ServiceInvocation) -> dict:
    from vibe import cli
    stores = invocation.stores
    task = stores.task_store.get_task(task_id)
    if task is None:
        raise cli._missing_definition_error("scheduled", task_id, action="run", reader=stores.definition_reader)
    request = stores.request_store.enqueue_task_run(task.id, task=task)
    # The same one ``run`` object ``vibe agent run`` answers with.
    return cli._cli_payload(
        "agent_run",
        run=cli._present_fields(
            {
                "id": request.id,
                "status": "queued",
                "run_type": request.request_type,
                "definition_id": task.id,
                "agent_name": task.agent_name,
                "session_id": task.session_id,
            }
        ),
    )
