"""``vibe watch`` subcommand handlers and watch-startup verification helpers.

Shared CLI helpers and test-patchable seams are resolved dynamically through
``vibe.cli`` so monkeypatches on ``vibe.cli`` stay effective and ``vibe.cli``
imports lazily without startup-latency regression.
"""

from __future__ import annotations

import argparse
import sys
from typing import TYPE_CHECKING, Optional

from core.watch_protocol import DONE_EXIT_CODE
from storage.pagination import PageRequest

if TYPE_CHECKING:
    from core.watches import ManagedWatchStore, WatchRuntimeStateStore
    from storage.background import SQLiteBackgroundTaskStore
    from vibe.cli import SessionListScope, _ServiceInvocation


def _watch_recovery_entry_count(runtime_store: WatchRuntimeStateStore) -> int:
    try:
        runtime_state = runtime_store.load_for_recovery()
    except Exception:
        return 1
    runtime_watches = runtime_state.get("watches") if isinstance(runtime_state, dict) else None
    if not isinstance(runtime_watches, dict):
        return 1
    return sum(
        1
        for entry in runtime_watches.values()
        if isinstance(entry, dict)
        and entry.get("running") is True
        and isinstance(entry.get("pid"), int)
        and not isinstance(entry.get("pid"), bool)
        and entry["pid"] > 0
    )


def _default_watch_startup_timeout_seconds(
    *,
    stable_running_seconds: float | None = None,
    recovery_entry_count: int = 0,
) -> float:
    from vibe import cli
    if stable_running_seconds is None:
        stable_running_seconds = cli.WATCH_STARTUP_STABLE_RUNNING_SECONDS
    from core.watches import WATCH_RECONCILE_INTERVAL_SECONDS, WATCH_RECOVERY_ENTRY_TIMEOUT_SECONDS

    recovery_budget = max(0, recovery_entry_count) * WATCH_RECOVERY_ENTRY_TIMEOUT_SECONDS
    return (
        WATCH_RECONCILE_INTERVAL_SECONDS
        + recovery_budget
        + stable_running_seconds
        + cli.WATCH_STARTUP_JITTER_BUFFER_SECONDS
    )


async def _wait_for_watch_startup(
    store: ManagedWatchStore,
    runtime_store: WatchRuntimeStateStore,
    watch_id: str,
    *,
    timeout_seconds: float | None = None,
    poll_interval_seconds: float = 0.1,
    stable_running_seconds: float | None = None,
    reader: SQLiteBackgroundTaskStore | None = None,
):
    """Confirm a new Watch's first cycle, sleeping asynchronously between short reads.

    The controller serves this wait, so it holds no runtime-work worker while the
    Watch service it is waiting on needs one, and every read -- an error's
    projection included, through the lent ``reader`` -- runs off the loop.
    """
    from vibe import cli
    if stable_running_seconds is None:
        stable_running_seconds = cli.WATCH_STARTUP_STABLE_RUNNING_SECONDS

    from core.watches import ManagedWatch

    async def projection(watch, runtime_entry) -> dict:
        return await cli.asyncio.to_thread(cli._watch_mutation_payload, watch, runtime_entry, reader)

    def observe(*, with_runtime: bool):
        backend = store.sqlite_backend
        if backend is not None:
            # Read this definition and its keyed runtime projection only. A busy
            # database changes data_version every poll; refreshing the shared
            # mirror here used to hydrate every historical Watch at 10 Hz.
            row = (reader or backend).get_watch(watch_id)
            if row is None:
                return None, None
            return ManagedWatch.from_dict(row), row.get("runtime")
        # The legacy file backend has no by-id query.
        store.maybe_reload()
        watch = store.get_watch(watch_id)
        if watch is None and not with_runtime:
            return None, None
        return watch, runtime_store.load().get("watches", {}).get(watch_id)

    inspect_command = f"vibe watch show {watch_id}"
    if timeout_seconds is None:
        timeout_seconds = cli._default_watch_startup_timeout_seconds(
            stable_running_seconds=stable_running_seconds,
            recovery_entry_count=await cli.asyncio.to_thread(cli._watch_recovery_entry_count, runtime_store),
        )
    deadline = cli.time.monotonic() + timeout_seconds
    while cli.time.monotonic() < deadline:
        watch, runtime_entry = await cli.asyncio.to_thread(observe, with_runtime=False)
        if watch is None:
            raise cli.TaskCliError(
                f"watch '{watch_id}' could not be verified because it disappeared during startup",
                code="watch_startup_failed",
                hint="Recreate the watch, then inspect its first-cycle state before reporting that monitoring is active.",
                example=inspect_command,
                help_command=inspect_command,
                details={"watch_id": watch_id},
            )
        if watch.last_error and not watch.enabled:
            raise cli.TaskCliError(
                f"watch '{watch.name or watch.id}' failed during startup and has already been disabled",
                code="watch_startup_failed",
                hint="Inspect the stored watch error, fix the waiter or its dependencies, then recreate the watch if monitoring should continue.",
                example=inspect_command,
                help_command=inspect_command,
                details={"watch": await projection(watch, runtime_entry)},
            )
        # NO_EVENT_EXIT_CODE is a clean finish too: a once watch whose first cycle
        # already decided there is nothing to report has completed, not hung.
        if (
            watch.last_finished_at
            and not watch.last_error
            and (
                (watch.mode == "once" and watch.last_exit_code in (0, cli.NO_EVENT_EXIT_CODE))
                or (watch.mode == "forever" and watch.retired_at and watch.last_exit_code == DONE_EXIT_CODE)
            )
        ):
            return watch, runtime_entry
        if runtime_entry and runtime_entry.get("running"):
            stable_for = cli._seconds_since_iso(runtime_entry.get("started_at")) or cli._seconds_since_iso(watch.last_started_at)
            if stable_for is not None and stable_for >= stable_running_seconds:
                return watch, runtime_entry
        await cli.asyncio.sleep(poll_interval_seconds)

    watch, runtime_entry = await cli.asyncio.to_thread(observe, with_runtime=True)
    if watch is not None and watch.last_error and not watch.enabled:
        raise cli.TaskCliError(
            f"watch '{watch.name or watch.id}' failed during startup and has already been disabled",
            code="watch_startup_failed",
            hint="Inspect the stored watch error, fix the waiter or its dependencies, then recreate the watch if monitoring should continue.",
            example=inspect_command,
            help_command=inspect_command,
            details={"watch": await projection(watch, runtime_entry)},
        )
    raise cli.TaskCliError(
        f"watch '{watch_id}' was created but startup was not confirmed within {timeout_seconds:.0f} second(s)",
        code="watch_startup_unconfirmed",
        hint="Confirm that the Avibe service is running, then inspect the watch state before reporting that monitoring is active.",
        example=inspect_command,
        help_command=inspect_command,
        details={"watch": await projection(watch, runtime_entry) if watch is not None else {"id": watch_id}},
    )


def cmd_watch_add(args):
    from vibe import cli
    return cli._control_command("watch.add", args)


def _watch_add(args, invocation: _ServiceInvocation):
    """Create the Watch, then hand back its startup confirmation to await."""
    from vibe import cli

    stores = invocation.stores
    reserved_session_id: Optional[str] = None
    try:
        caller_context = cli.caller_context_from_env(invocation.caller_env)
        caller_user_context = cli.caller_resource_user_context(caller_context)
        # The defaulted target is the definition's ``session_id``; no notice repeats it.
        cli._apply_caller_session_default(args, caller_context)
        session_policy = cli._validate_definition_session_policy(
            args,
            schedule_type="watch",
            help_command="vibe watch add --help",
            allow_caller_session_default=caller_context is not None,
        )
        scope_key = cli._resolve_definition_scope_key(args, caller_context=caller_context, help_command="vibe watch add --help")
        command, shell_command = cli._resolve_watch_command(args, help_command="vibe watch add --help")
        session_id = cli._resolve_session_target_args(
            args,
            required=session_policy == "existing",
            help_command="vibe watch add --help",
        )
        session_key = ""
        # Same gate as ``vibe task add``: the waiter's hook is a turn in this
        # Session, replayed later under the authority stored with the Watch.
        command_target = cli._require_cli_turn_authority(
            session_id,
            session_key=session_key,
            help_command="vibe watch add --help",
        )
        agent_resolution = cli._resolve_agent_target(
            agent_name=getattr(args, "agent", None),
            session_id=session_id,
            session_key=session_key or scope_key or "",
            help_command="vibe watch add --help",
            agent_store=stores.agent_store,
        )
        agent = agent_resolution.agent
        agent_name = agent.name if agent else None
        expected_enabled_agent_id, expected_reference_agent_id = cli._agent_write_guard_ids(
            agent_resolution
        )
        cwd = cli._resolve_watch_cwd(
            args.cwd,
            help_command="vibe watch add --help",
            default_to_invocation=True,
            invocation_cwd=invocation.cwd,
            invocation_home=invocation.home,
        )
        session_workdir = (
            cli._resolve_definition_session_cwd(
                explicit_cwd=getattr(args, "cwd", None),
                existing_cwd=None,
                session_policy=session_policy,
                scoped_session=cli._has_modern_scope_target(args),
                help_command="vibe watch add --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
            if session_policy != "existing"
            else None
        )
        # See ``vibe task add``: where the stored Watch's hook will land.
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
                workdir=session_workdir,
                help_command="vibe watch add --help",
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
            help_command="vibe watch add --help",
        )

        mode = "forever" if args.forever else "once"
        cli._validate_watch_timing(
            timeout_seconds=float(args.timeout),
            retry_delay_seconds=float(args.retry_delay),
            lifetime_timeout_seconds=float(args.lifetime_timeout),
            help_command="vibe watch add --help",
        )
        message = cli._resolve_optional_message_input(
            args,
            help_command="vibe watch add --help",
            example_command="vibe watch add --session-id sesk8m4q2p7x --message 'Continue when the waiter finishes.'",
        )

        retry_exit_codes = sorted(set(args.retry_exit_code or [cli.DEFAULT_RETRY_EXIT_CODE]))
        store = stores.watch_store
        watch = store.add_watch(
            name=cli._normalize_watch_name(getattr(args, "name", None)),
            session_key=session_key,
            session_id=session_id,
            command=command,
            shell_command=shell_command,
            prefix=None,
            message=message,
            cwd=cwd,
            mode=mode,
            timeout_seconds=float(args.timeout),
            lifetime_timeout_seconds=float(args.lifetime_timeout),
            retry_exit_codes=retry_exit_codes,
            retry_delay_seconds=float(args.retry_delay),
            post_to=None,
            deliver_key=None,
            agent_name=agent_name,
            session_policy=session_policy,
            metadata=cli._definition_metadata_with_scope(caller_context, scope_id=scope_key, session_workdir=session_workdir),
            expected_enabled_agent_id=expected_enabled_agent_id,
            expected_reference_agent_id=expected_reference_agent_id,
            user_context=caller_user_context,
        )
        reserved_session_id = None
    except Exception:
        if reserved_session_id:
            cli._release_cli_session_reservation(
                reserved_session_id,
                reason="watch creation failed before its Session reservation was adopted",
            )
        raise
    runtime_store = stores.watch_runtime_store
    # Lent here, in the worker: opening the reader is SQLite work the loop must not do.
    reader = stores.definition_reader

    async def confirm_startup() -> dict:
        # The Watch exists from here on: a failed or unconfirmed startup is a
        # completed command reporting an error, never an unexecuted one. The wait
        # keeps its whole computed bound, however many waiters are recovering.
        started, runtime_entry = await cli._wait_for_watch_startup(store, runtime_store, watch.id, reader=reader)

        def payload() -> dict:
            warnings = cli._collect_target_warnings(session_target, delivery_target)
            watch_payload = cli._watch_mutation_payload(started, runtime_entry, reader)
            return cli._definition_payload(watch_payload, warnings=warnings)

        return await cli.asyncio.to_thread(payload)

    return confirm_startup


def _watch_list_payload(
    *,
    scope: SessionListScope,
    include_finished: bool = False,
    query: Optional[str] = None,
    page_request: PageRequest = PageRequest(),
    reader: SQLiteBackgroundTaskStore | None = None,
) -> dict:
    from vibe import cli
    with cli._definition_read_store(reader) as store:
        page_result = store.list_watches_page(
            query=query,
            session_id=scope.session_id,
            page_request=page_request,
            include_successful_finished=include_finished,
            enabled_first=True,
        )
    command = ["vibe", "watch", "list", *scope.command_args()]
    if include_finished:
        command.append("--include-finished")
    cli._add_optional_arg(command, "--q", query)
    return cli._definition_list_payload(
        page_result,
        payload_for_item=lambda watch: cli._watch_projection_payload(watch, brief=True),
        command=command,
        scope=scope,
    )


def cmd_watch_list(
    *,
    scope: SessionListScope,
    include_finished: bool = False,
    query: Optional[str] = None,
    page_request: PageRequest = PageRequest(),
):
    from vibe import cli
    print(
        cli._json_text(
            cli._watch_list_payload(
                scope=scope,
                include_finished=include_finished,
                query=query,
                page_request=page_request,
            ),
            stream=sys.stdout,
        )
    )
    return 0


def cmd_watch_show(watch_id: str, *, brief: bool = False):
    from vibe import cli
    with cli._definition_read_store() as store:
        watch = store.get_watch(watch_id, include_removed=True)
    if watch is None:
        cli._print_task_error(cli._missing_definition_error("watch", watch_id, action="show"))
        return 1
    watch_payload = cli._watch_projection_payload(watch, brief=brief)
    cli._print_definition_payload(watch_payload)
    return 0


def cmd_watch_set_enabled(watch_id: str, enabled: bool):
    from vibe import cli
    return cli._control_command("watch.resume" if enabled else "watch.pause", argparse.Namespace(watch_id=watch_id))


def _watch_set_enabled(watch_id: str, enabled: bool, invocation: _ServiceInvocation) -> dict:
    from vibe import cli
    from storage.background import DefinitionWriteConflict, JobWatchResumeRefused

    stores = invocation.stores
    store = stores.watch_store
    watch = store.get_watch(watch_id)
    if watch is None:
        action = "resume" if enabled else "pause"
        raise cli._missing_definition_error("watch", watch_id, action=action, reader=stores.definition_reader)
    try:
        updated = store.set_enabled(watch_id, enabled)
    except JobWatchResumeRefused as exc:
        raise cli.TaskCliError(
            cli.i18n_t("error.jobWatchResumeRefused.message"),
            code=exc.code,
            hint=cli.i18n_t("error.jobWatchResumeRefused.hint", id=watch_id),
            help_command=f"vibe watch remove {watch_id}",
            details={"watch_id": watch_id},
        ) from exc
    except DefinitionWriteConflict as exc:
        raise cli._definition_conflict_cli_error(
            exc,
            help_command="vibe watch list",
            details={"watch_id": watch_id},
        ) from exc
    runtime_entry = stores.watch_runtime_store.load().get("watches", {}).get(updated.id)
    return cli._definition_payload(cli._watch_mutation_payload(updated, runtime_entry, stores.definition_reader))


def cmd_watch_update(args):
    from vibe import cli
    return cli._control_command("watch.update", args)


def _watch_update(args, invocation: _ServiceInvocation) -> dict:
    from vibe import cli
    from core.scheduled_tasks import BINDING_FOLLOWS_SESSION_METADATA_KEY
    from core.watches import JobWatchUpdateRefused
    from storage.background import DefinitionWriteConflict

    stores = invocation.stores
    reserved_session_id: Optional[str] = None
    try:
        store = stores.watch_store
        watch = store.get_watch(args.watch_id)
        if watch is None:
            raise cli._missing_definition_error("watch", args.watch_id, action="update", reader=stores.definition_reader)
        expected_state = store._read_state(watch)

        if getattr(args, "reset_delivery", False) and (
            getattr(args, "scope_id", None) is not None
            or bool(getattr(args, "same_scope", False))
        ):
            raise cli.TaskCliError(
                "use either --reset-delivery or a new delivery flag, not both",
                code="conflicting_delivery_target",
                hint="Pass --reset-delivery to clear delivery overrides, or pass --scope-id/--same-scope to replace placement.",
                help_command="vibe watch update --help",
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
                help_command="vibe watch update --help",
            )
        requested_scope_key = cli._resolve_definition_scope_key(
            args,
            caller_context=caller_context,
            help_command="vibe watch update --help",
        )
        if getattr(args, "name", None) is not None and getattr(args, "clear_name", False):
            raise cli.TaskCliError(
                "use either --name or --clear-name, not both",
                code="conflicting_name_update",
                hint="Pass a new name with --name, or remove the stored name with --clear-name.",
                help_command="vibe watch update --help",
            )
        if getattr(args, "clear_name", False):
            name = None
        elif getattr(args, "name", None) is not None:
            name = cli._normalize_watch_name(args.name, help_command="vibe watch update --help")
        else:
            name = watch.name

        session_id_update = cli._resolve_session_target_args(
            args,
            required=False,
            help_command="vibe watch update --help",
        )
        if session_id_update is not None:
            session_id = session_id_update
            session_key = ""
        else:
            session_id = watch.session_id
            session_key = watch.session_key
        if getattr(args, "reset_delivery", False):
            post_to = None
            deliver_key = None
        else:
            post_to = watch.post_to
            deliver_key = watch.deliver_key
        metadata = dict(watch.metadata or {})
        if requested_scope_key:
            metadata["session_scope_id"] = requested_scope_key
        elif scope_arg_present:
            metadata.pop("session_scope_id", None)

        command = list(watch.command)
        shell_command = watch.shell_command
        waiter_command = getattr(args, "waiter_command", None)
        if waiter_command == ["--"]:
            waiter_command = []
        if getattr(args, "shell", None) is not None or waiter_command:
            command, shell_command = cli._resolve_watch_command(args, help_command="vibe watch update --help")
        prefix = watch.prefix
        message_changed = any(
            getattr(args, name, None) is not None
            for name in ("message", "message_file")
        )
        if message_changed:
            message = cli._resolve_optional_message_input(
                args,
                help_command="vibe watch update --help",
                example_command=f"vibe watch update {args.watch_id}",
            )
            from core.session_plans import reworded

            reworded(metadata, watch.session_id, by=caller_context.session_id if caller_context else None)
        else:
            message = getattr(watch, "message", None) or watch.prefix
        # Same three durable Agent-authority states ``vibe task update`` keeps, on the
        # sibling definition command. Rejected rather than silently resolved, exactly
        # as ``--name`` / ``--clear-name`` above: the two flags mean opposite things
        # and the pair honours neither -- ``--clear-agent`` wins for ``agent_name``
        # (-> None) while the mere PRESENCE of ``--agent`` POPS the
        # follow-the-session marker, so the definition looks like "no Agent pinned and
        # not following its Session" and the resolve below writes today's scope /
        # default Agent back as a hard pin (HFR-255, HFR-256).
        if getattr(args, "agent", None) is not None and getattr(args, "clear_agent", False):
            raise cli.TaskCliError(
                "use either --agent or --clear-agent, not both",
                code="conflicting_agent_update",
                hint=(
                    "Pin an Agent with --agent, or hand Agent authority back to the bound "
                    "Session with --clear-agent."
                ),
                help_command="vibe watch update --help",
            )
        if getattr(args, "clear_agent", False):
            agent_name = None
        elif getattr(args, "agent", None) is not None:
            agent_name = cli._validate_agent_name_arg(args.agent, agent_store=stores.agent_store)
        else:
            agent_name = watch.agent_name

        # "Follow the bound Session's Agent" is a durable state (set by
        # ``--clear-agent``, or by a reset rebind on a ``create_once`` definition),
        # not merely a missing ``agent_name``. An explicit ``--agent`` is the user
        # pinning again, so it ends the state.
        explicit_agent_requested = getattr(args, "agent", None) is not None
        if explicit_agent_requested:
            metadata.pop(BINDING_FOLLOWS_SESSION_METADATA_KEY, None)
        elif getattr(args, "clear_agent", False):
            metadata[BINDING_FOLLOWS_SESSION_METADATA_KEY] = True
        cwd = (
            None
            if getattr(args, "clear_cwd", False)
            else (
                cli._resolve_watch_cwd(
                    getattr(args, "cwd", None),
                    help_command="vibe watch update --help",
                    invocation_cwd=invocation.cwd,
                    invocation_home=invocation.home,
                )
                if getattr(args, "cwd", None) is not None
                else watch.cwd
            )
        )
        mode = "forever" if getattr(args, "forever", False) else ("once" if getattr(args, "once", False) else watch.mode)
        timeout_seconds = float(args.timeout) if getattr(args, "timeout", None) is not None else watch.timeout_seconds
        lifetime_timeout_seconds = (
            float(args.lifetime_timeout)
            if getattr(args, "lifetime_timeout", None) is not None
            else watch.lifetime_timeout_seconds
        )
        retry_delay_seconds = (
            float(args.retry_delay) if getattr(args, "retry_delay", None) is not None else watch.retry_delay_seconds
        )
        retry_exit_codes = (
            sorted(set(args.retry_exit_code))
            if getattr(args, "retry_exit_code", None) is not None
            else list(watch.retry_exit_codes)
        )
        cli._validate_watch_timing(
            timeout_seconds=timeout_seconds,
            retry_delay_seconds=retry_delay_seconds,
            lifetime_timeout_seconds=lifetime_timeout_seconds,
            help_command="vibe watch update --help",
        )
        session_policy = cli._definition_session_policy_for_update(
            args,
            current_policy=watch.session_policy,
            current_schedule_type="watch",
            next_schedule_type="watch",
            help_command="vibe watch update --help",
        )
        if session_policy == "create_per_run":
            session_id, session_key = None, ""
        creates_future_session = not cli._update_retains_existing_session(
            session_policy,
            stored_session_id=session_id,
            create_session=bool(getattr(args, "create_session", False)),
        )
        # ...and therefore whether a Session can still own the Agent choice.
        follows_session_agent = cli._follows_session_agent_after_update(
            metadata,
            session_policy=session_policy,
        )
        command_target = cli._CommandTarget()
        if not creates_future_session:
            # The effective target, named or inherited -- see ``vibe task update``.
            command_target = cli._require_cli_turn_authority(
                session_id,
                session_key=session_key,
                help_command="vibe watch update --help",
            )
        session_workdir = (
            cli._resolve_definition_session_cwd(
                explicit_cwd=getattr(args, "cwd", None),
                existing_cwd=None
                if getattr(args, "clear_cwd", False)
                else (str(metadata.get("session_workdir") or "").strip() or None),
                session_policy=session_policy,
                scoped_session=cli._has_modern_scope_target(args) or bool(str(metadata.get("session_scope_id") or "").strip()),
                help_command="vibe watch update --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
            if creates_future_session
            else None
        )
        scope_key = requested_scope_key or str(metadata.get("session_scope_id") or "").strip() or cli._legacy_scope_key_from_target(deliver_key)
        if session_policy == "create_once" and not scope_key:
            raise cli.TaskCliError(
                "--scope-id or --same-scope is required when a stored definition creates one reusable Session",
                code="missing_delivery_target",
                hint="Pass --scope-id <scopes.id>, or run from an Avibe Agent Session and pass --same-scope.",
                help_command="vibe watch update --help",
            )
        agent_resolution = cli._AgentTargetResolution(None, False)
        # See ``vibe task update``: the reservation writer reads this on the
        # follow-the-Session branch too, where nothing else binds it.
        agent = None
        if follows_session_agent and not explicit_agent_requested:
            # Deliberately resolves NOTHING. Re-resolving here would write today's
            # scope/default Agent back onto a definition whose Agent authority now
            # belongs to its bound Session, and the pin wins over the Session row at
            # dispatch -- so an unrelated ``--name`` edit would silently move every
            # future watch hook onto a different Agent. The reservation below still
            # resolves and admits the Agent it gives the Session it creates.
            pass
        elif agent_name is None and session_policy != "existing":
            agent_resolution = cli._resolve_agent_target(
                agent_name=None,
                session_id=None,
                session_key=scope_key,
                help_command="vibe watch update --help",
                agent_store=stores.agent_store,
            )
            agent = agent_resolution.agent
            agent_name = agent.name if agent else None
        elif agent_name is not None or session_id or session_key:
            agent_resolution = cli._resolve_agent_target(
                agent_name=agent_name,
                session_id=session_id,
                session_key=session_key,
                help_command="vibe watch update --help",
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
                workdir=session_workdir,
                help_command="vibe watch update --help",
                require_enabled_agent=expected_enabled_agent_id is not None,
                expected_reference_agent_id=expected_reference_agent_id,
                agent_store=stores.agent_store,
            )
            reserved_session_id = session_id
            session_key = ""
        if session_workdir:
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
            help_command="vibe watch update --help",
        )

        changes = {
            "name": name,
            "session_id": session_id,
            "session_key": session_key,
            "agent_name": agent_name,
            "session_policy": session_policy,
            "command": command,
            "shell_command": shell_command,
            "prefix": prefix,
            "message": message,
            "cwd": cwd,
            "mode": mode,
            "timeout_seconds": timeout_seconds,
            "lifetime_timeout_seconds": lifetime_timeout_seconds,
            "retry_exit_codes": retry_exit_codes,
            "retry_delay_seconds": retry_delay_seconds,
            "post_to": post_to,
            "deliver_key": deliver_key,
            "metadata": metadata,
        }
        current = {
            "name": watch.name,
            "session_id": watch.session_id,
            "session_key": watch.session_key,
            "agent_name": watch.agent_name,
            "session_policy": watch.session_policy,
            "command": watch.command,
            "shell_command": watch.shell_command,
            "prefix": watch.prefix,
            "message": getattr(watch, "message", None) or watch.prefix,
            "cwd": watch.cwd,
            "mode": watch.mode,
            "timeout_seconds": watch.timeout_seconds,
            "lifetime_timeout_seconds": watch.lifetime_timeout_seconds,
            "retry_exit_codes": watch.retry_exit_codes,
            "retry_delay_seconds": watch.retry_delay_seconds,
            "post_to": watch.post_to,
            "deliver_key": watch.deliver_key,
            "metadata": watch.metadata,
        }
        if changes == current:
            raise cli.TaskCliError(
                "no watch fields were changed",
                code="no_watch_changes",
                hint="Pass at least one field to update, such as --name, --shell, --timeout, --session-id, or --scope-id.",
                help_command="vibe watch update --help",
                details={"watch_id": args.watch_id},
            )

        updated = store.update_watch(
            args.watch_id,
            **changes,
            expected_state=expected_state,
            expected_enabled_agent_id=expected_enabled_agent_id,
            expected_reference_agent_id=expected_reference_agent_id,
            user_context=caller_user_context,
        )
        reserved_session_id = None
        runtime_entry = stores.watch_runtime_store.load().get("watches", {}).get(updated.id)
        warnings = cli._collect_target_warnings(session_target, delivery_target)
        watch_payload = cli._watch_mutation_payload(updated, runtime_entry, stores.definition_reader)
        return cli._definition_payload(watch_payload, warnings=warnings)
    except JobWatchUpdateRefused as exc:
        if reserved_session_id:
            cli._release_cli_session_reservation(
                reserved_session_id,
                reason="watch update failed before its Session reservation was adopted",
            )
        raise cli.TaskCliError(
            "This Watch waits on a command that is already running, so only its name, message, and lifetime can be changed.",
            code=exc.code,
            hint=f"Its Session, Agent, delivery, and command were fixed when the command was handed over. Change the name, message, or lifetime with `vibe watch update {exc.watch_id}`.",
            help_command="vibe watch update --help",
            details={"watch_id": exc.watch_id},
        ) from exc
    except DefinitionWriteConflict as exc:
        if reserved_session_id:
            cli._release_cli_session_reservation(
                reserved_session_id,
                reason="watch update failed before its Session reservation was adopted",
            )
        raise cli._definition_conflict_cli_error(
            exc,
            help_command="vibe watch update --help",
            details={"watch_id": getattr(args, "watch_id", exc.definition_id)},
        ) from exc
    except Exception:
        if reserved_session_id:
            cli._release_cli_session_reservation(
                reserved_session_id,
                reason="watch update failed before its Session reservation was adopted",
            )
        raise


def cmd_watch_remove(watch_id: str):
    from vibe import cli
    return cli._control_command("watch.remove", argparse.Namespace(watch_id=watch_id))


def _watch_remove(watch_id: str, invocation: _ServiceInvocation) -> dict:
    from vibe import cli
    stores = invocation.stores
    if not stores.watch_store.remove_watch(watch_id):
        raise cli._missing_definition_error("watch", watch_id, action="remove", reader=stores.definition_reader)
    return cli._cli_payload("run_definition", removed_id=watch_id)
