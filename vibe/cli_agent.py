"""``vibe agent`` subcommand handlers and Agent CLI helpers.

Shared CLI helpers and test-patchable seams are resolved dynamically through
``vibe.cli`` so monkeypatches on ``vibe.cli`` stay effective and ``vibe.cli``
imports lazily without startup-latency regression.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

if TYPE_CHECKING:
    from core.scheduled_tasks import TaskExecutionStore
    from core.vibe_agents import (
        AgentAlwaysEnabledError,
        AgentArchivedEditError,
        AgentBotLockedError,
        AgentReferenceRewriteError,
    )
    from vibe.cli import TaskCliError


def cmd_agent_list(args):
    from vibe import cli

    try:
        page_request = cli._page_request_from_args(args, help_command="vibe agent list --help")
        store = cli._agent_store(read_only=True)
        backend = getattr(args, "backend", None)
        disabled_only = bool(getattr(args, "disabled", False))
        include_disabled = disabled_only or bool(getattr(args, "include_disabled", False))
        agents = store.list_agents(include_disabled=include_disabled)
        if backend:
            agents = [agent for agent in agents if agent.backend == backend]
        if disabled_only:
            agents = [agent for agent in agents if not agent.enabled]
        result = cli.page_sequence(agents, page_request)
        command = ["vibe", "agent", "list"]
        cli._add_optional_arg(command, "--backend", backend)
        if disabled_only:
            command.append("--disabled")
        elif include_disabled:
            command.append("--include-disabled")
        cli._print_cli_payload(
            "agents",
            agents=[cli._agent_payload(agent, brief=True) for agent in result.items],
            **cli._paginated_fields(result, command=command),
        )
        return 0
    except Exception as exc:
        cli._print_task_error(exc, help_command="vibe agent list --help")
        return 1


def cmd_agent_show(args):
    # Reading one Agent is selection-shaped — the row names its backend, model and
    # instructions — so it answers under use access to that exact resource, the
    # same ACL ``vibe agent list`` already filters by.
    from core.vibe_agents import VibeAgentAccessError
    from vibe import cli

    try:
        agent = cli._agent_store(read_only=True).require_accessible(args.name)
    except VibeAgentAccessError as exc:
        cli._print_task_error(
            cli.TaskCliError(str(exc), code="agent_access_forbidden", details={"agent": args.name})
        )
        return 1
    except Exception as exc:
        cli._print_task_error(cli.TaskCliError(str(exc), code="agent_not_found", details={"agent": args.name}))
        return 1
    try:
        cli._print_cli_payload("agent", agent=cli._agent_payload(agent, brief=bool(getattr(args, "brief", False))))
        return 0
    except Exception as exc:
        cli._print_task_error(cli.TaskCliError(str(exc), code="agent_not_found", details={"agent": args.name}))
        return 1


def cmd_agent_default(args):
    from core.vibe_agents import AgentBotLockedError, validate_agent_backend
    from vibe import cli

    try:
        store = cli._agent_store()
        if store.get(args.name) is None:
            try:
                backend = validate_agent_backend(args.name)
            except ValueError:
                backend = None
            if backend:
                store.sync_builtin_default_agent(backend=backend, backend_enabled=True)
        store.set_default_agent_name(args.name)
        agent = store.require(args.name)
        cli._print_cli_payload(
            "default_agent",
            default_agent_name=agent.name,
            agent=cli._agent_payload(agent, brief=True),
        )
        return 0
    except AgentBotLockedError as exc:
        cli._print_task_error(_agent_lifecycle_cli_error(exc))
        return 1
    except Exception as exc:
        cli._print_task_error(exc)
        return 1


def _agent_models_current(agent, options: dict) -> dict:
    """Echo an Agent's currently-set model/effort and whether they remain valid."""
    from vibe import cli
    from vibe.cli_session import _accepted_efforts

    by_value = {entry.get("value"): entry for entry in cli._with_removed_entries(options)}
    model = agent.model
    effort = agent.reasoning_effort
    # An OpenCode Agent may store a bare model id that routes through the configured
    # default provider; normalize it to the catalog's provider/model key before lookup
    # so a valid bare-id Agent is not reported as unknown.
    resolved = model
    if model and model not in by_value and "/" not in model:
        default_provider = options.get("default_provider")
        if default_provider and f"{default_provider}/{model}" in by_value:
            resolved = f"{default_provider}/{model}"
    model_known: bool | None = (resolved in by_value) if model else None
    effort_valid: bool | None = None
    if effort and model and model_known:
        entry = by_value[resolved]
        effort_valid = None if entry.get("efforts_unstated") else effort in _accepted_efforts(entry)
    valid = not (model_known is False or effort_valid is False)
    return {
        "model": model,
        "reasoning_effort": effort,
        "model_known": model_known,
        "reasoning_effort_valid": effort_valid,
        "valid": valid,
    }


def cmd_agent_models(args):
    from vibe import cli

    help_command = "vibe agent models --help"
    try:
        name = getattr(args, "name", None)
        backend = getattr(args, "backend", None)
        if bool(name) == bool(backend):
            raise cli.TaskCliError(
                "provide exactly one of <name> or --backend",
                code="invalid_agent_models_target",
                hint="Pass an Agent name to use its backend, or --backend to query a backend directly.",
            )
        command = ["vibe", "agent", "models", *([name] if name else ["--backend", backend])]
        return list_agent_models(args, name=name, backend=backend, command=command, help_command=help_command)
    except Exception as exc:
        cli._print_task_error(exc, help_command=help_command)
        return 1


def list_agent_models(args, *, name: str | None, backend: str | None, command: list[str], help_command: str) -> int:
    """One catalog and access check for both CLI spellings. ``command`` includes the caller's target."""
    from core.vibe_agents import VibeAgentAccessError, validate_agent_backend
    from vibe import cli

    provider = getattr(args, "provider", None)
    model = getattr(args, "model", None)
    agent = None
    if name:
        # Naming an Agent reads its current model and effort and requires use access.
        try:
            agent = cli._agent_store(read_only=True).require_accessible(name)
        except VibeAgentAccessError as exc:
            raise cli.TaskCliError(str(exc), code="agent_access_forbidden", details={"agent": name}) from exc
        except Exception as exc:
            raise cli.TaskCliError(str(exc), code="agent_not_found", details={"agent": name}) from exc
        backend = agent.backend
    else:
        backend = validate_agent_backend(backend)
    if provider and backend != "opencode":
        raise cli.TaskCliError(
            f"--provider is only supported for the opencode backend, not '{backend}'",
            code="provider_not_supported",
            hint="Providers are an OpenCode concept; drop --provider for claude/codex.",
        )
    # The Web route picker's live menu (including fast tiers), else the configured or bundled catalog.
    options = cli._route_menu(
        backend, hub_agent_reader=cli._remote_hub_agent_reader(), provider=provider, help_command=help_command,
    )
    # Check current validity against the full menu, not the filtered page.
    current = cli._agent_models_current(agent, options) if agent else None
    models = options.get("models", [])
    providers = options.get("providers")
    provider_rows = providers if isinstance(providers, list) else []
    if model:
        models = [entry for entry in models if entry.get("value") == model]
        matching_provider_ids = {entry.get("provider") for entry in models if entry.get("provider")}
        provider_rows = [entry for entry in provider_rows if entry.get("id") in matching_provider_ids]
    catalog_rows = [("provider", entry) for entry in provider_rows]
    catalog_rows.extend(("model", entry) for entry in models)
    page_request = cli._page_request_from_args(args, help_command=help_command)
    result = cli.page_sequence(catalog_rows, page_request)
    page_providers = [entry for kind, entry in result.items if kind == "provider"]
    page_models = [entry for kind, entry in result.items if kind == "model"]
    cli._add_optional_arg(command, "--provider", provider)
    cli._add_optional_arg(command, "--model", model)
    cli._print_cli_payload(
        "agent_models",
        agent=agent.name if agent else None,
        backend=backend,
        current=current,
        providers=page_providers if providers is not None else None,
        models=page_models,
        source=options.get("source"),
        live=options.get("live", False),
        notes=options.get("notes"),
        **cli._paginated_fields(result, command=command),
    )
    return 0


def _catalog_mismatches(
    backend: str, model: Optional[str], reasoning_effort: Optional[str]
) -> tuple[list[str], bool]:
    """What the backend's model catalog says against ``model`` and ``reasoning_effort``, and whether it is authoritative.

    The catalog is ``api.agent_model_options``, the one ``vibe agent models`` and the Web picker read. Vibey's is the
    Model Hub menu, authoritative: a model it does not list cannot run, and an effort outside its model's list is never
    sent, so one it cannot load vouches for nothing and is itself a mismatch. claude and codex catalogs are bundled and
    may lag behind a new release, so a mismatch is advisory. OpenCode's is live (it needs the OpenCode server), so it
    is not checked here, keeping the commands fast; ``vibe agent models`` is the place for the full OpenCode check.
    """
    from vibe import api, cli
    from vibe.cli_session import _accepted_efforts

    if backend == "opencode" or (not model and not reasoning_effort):
        return [], False
    authoritative = not cli.is_native_cli_backend(backend)
    try:
        options = api.agent_model_options(backend)
    except Exception:
        options = {}
    if not options.get("ok"):
        unavailable = (
            f"the {backend} model catalog could not be loaded, so the model and reasoning effort cannot be checked"
        )
        return ([unavailable] if authoritative else []), authoritative
    by_value = {entry.get("value"): entry for entry in cli._with_removed_entries(options)}
    model_unknown = bool(model) and model not in by_value
    mismatches: list[str] = []
    if model_unknown:
        mismatches.append(
            f"model '{model}' is not in the {backend} model catalog"
            if authoritative
            else f"model '{model}' is not in the {backend} model catalog; it may be a typo or newer than the catalog"
        )
    if reasoning_effort:
        if model and not model_unknown:
            allowed = _accepted_efforts(by_value[model])
            # An authoritative model that lists no efforts takes none, unless nobody states them.
            constrained = bool(allowed) or (authoritative and not by_value[model].get("efforts_unstated"))
            message = f"reasoning_effort '{reasoning_effort}' is not valid for model '{model}'"
        else:
            # model unset or unknown: accept any effort valid for some model of this backend
            # (Codex efforts are backend-wide; Claude's widest set still lives in some model)
            allowed = set()
            for entry in by_value.values():
                allowed.update(_accepted_efforts(entry))
            constrained = bool(allowed)
            message = f"reasoning_effort '{reasoning_effort}' is not valid for backend '{backend}'"
        if constrained and reasoning_effort not in allowed:
            mismatches.append(message)
    return mismatches, authoritative


def _agent_value_warning_fields(agent) -> dict:
    """Best-effort, non-fatal warnings when an Agent's model/effort is unknown (``_catalog_mismatches``)."""
    from vibe import cli

    if agent.backend not in ("claude", "codex", "antigravity"):
        return {}
    warnings, _ = cli._catalog_mismatches(agent.backend, agent.model, agent.reasoning_effort)
    if not warnings:
        return {}
    return {
        "warnings": warnings,
        "hint": f"Run `vibe agent models {agent.name}` to list valid models and reasoning efforts.",
    }


def _new_session_model_overrides(
    *,
    backend: str,
    agent_label: str,
    model: Optional[str],
    reasoning_effort: Optional[str],
    help_command: str,
    inherited_reasoning_effort: Optional[str] = None,
    inherited_model: Optional[str] = None,
    speed: Optional[str] = None,
    hub_agent_reader=None,
) -> tuple[dict, dict]:
    """Check the model, effort, and speed a new Session will run on against the menu its Session will have.

    Return Session writes and response fields. ``model`` and ``reasoning_effort`` are the effective pair, except
    when a model override inherits an effort: pass that default as ``inherited_reasoning_effort`` so the same
    model-change rule as ``session update`` can clear it, with the ``inherited_model`` it was chosen for. With a
    Model Hub reader the menu is the Web route picker's; without one, the Agent's catalog: where it is authoritative (Vibey's Model Hub menu), a pair it does not offer is refused
    and its reservation released; elsewhere a mismatch is a warning on the run, as ``vibe agent create/update`` gives.
    """
    from vibe import cli

    if hub_agent_reader is not None or speed is not None or inherited_reasoning_effort is not None:
        menu = cli._route_menu(backend, hub_agent_reader=hub_agent_reader, help_command=help_command)
        writes, notes = cli._check_session_route(
            menu,
            backend=backend,
            current={"model": inherited_model, "reasoning_effort": inherited_reasoning_effort, "speed": "standard"},
            model=model,
            reasoning_effort=reasoning_effort,
            speed=speed,
            menu_command=f"vibe agent models {agent_label}",
            help_command=help_command,
        )
        fields = (
            {
                "warnings": notes,
                "hint": f"Run `vibe agent models {agent_label}` to list valid models and reasoning efforts.",
            }
            if notes
            else {}
        )
        return writes, fields
    mismatches, authoritative = cli._catalog_mismatches(backend, model, reasoning_effort)
    if not mismatches:
        return {}, {}
    hint = f"Run `vibe agent models {agent_label}` to list valid models and reasoning efforts."
    if authoritative:
        raise cli.TaskCliError(
            mismatches[0],
            code="session_model_unavailable",
            hint=hint,
            help_command=help_command,
            details={"backend": backend, "model": model, "reasoning_effort": reasoning_effort},
        )
    return {}, {"warnings": mismatches, "hint": hint}


def cmd_agent_create(args):
    from core.vibe_agents import AgentNameValidationError, validate_agent_backend
    from vibe import cli

    try:
        system_prompt = args.system_prompt
        if args.system_prompt_file:
            system_prompt = cli._read_optional_text(args.system_prompt_file, field_name="system_prompt")
        agent = cli._agent_store().create(
            name=args.name,
            backend=validate_agent_backend(args.backend),
            description=args.description,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            system_prompt=system_prompt,
            metadata=cli._parse_metadata_json(args.metadata),
            enabled=not bool(getattr(args, "disabled", False)),
        )
        cli._print_cli_payload("agent", agent=cli._agent_payload(agent), **cli._agent_value_warning_fields(agent))
        return 0
    except AgentNameValidationError as exc:
        key = f"error.agentNameValidation.{exc.code}"
        cli._print_task_error(
            cli.TaskCliError(
                cli.i18n_t(f"{key}.message", agent=exc.agent_name),
                code=exc.code,
                hint=cli.i18n_t(f"{key}.hint", agent=exc.agent_name),
                details={"agent": exc.agent_name},
            )
        )
        return 1
    except Exception as exc:
        cli._print_task_error(exc)
        return 1


def cmd_agent_update(args):
    from core.vibe_agents import AgentAlwaysEnabledError, AgentArchivedEditError, AgentBotLockedError
    from vibe import cli

    try:
        kwargs: dict[str, object] = {}
        if args.description is not None:
            kwargs["description"] = args.description
        if args.clear_description:
            kwargs["description"] = None
        if args.model is not None:
            kwargs["model"] = args.model
        if args.clear_model:
            kwargs["model"] = None
        if args.reasoning_effort is not None:
            kwargs["reasoning_effort"] = args.reasoning_effort
        if args.clear_reasoning_effort:
            kwargs["reasoning_effort"] = None
        if args.system_prompt is not None:
            kwargs["system_prompt"] = args.system_prompt
        if args.system_prompt_file:
            kwargs["system_prompt"] = cli._read_optional_text(args.system_prompt_file, field_name="system_prompt")
        if args.clear_system_prompt:
            kwargs["system_prompt"] = None
        if args.metadata is not None:
            kwargs["metadata"] = cli._parse_metadata_json(args.metadata)
        if getattr(args, "enable", False):
            kwargs["enabled"] = True
        if getattr(args, "disable", False):
            kwargs["enabled"] = False
        if not kwargs:
            raise cli.TaskCliError(
                "no agent fields were changed",
                code="no_agent_changes",
                hint="Pass at least one editable field. Agent name and backend are immutable.",
            )
        store = cli._agent_store()
        if ("model" in kwargs or "reasoning_effort" in kwargs) and cli.caller_context_from_env():
            from core.bots import bot_from_agent
            from vibe.cli_session import _bot_session_refusal

            if bot := bot_from_agent(store.require_manageable(args.name)):
                with store.engine.connect() as conn:
                    if refusal := _bot_session_refusal(conn, bot.session_id):
                        raise refusal
        agent = store.update(args.name, **kwargs)
        cli._print_cli_payload("agent", agent=cli._agent_payload(agent), **cli._agent_value_warning_fields(agent))
        return 0
    except (AgentArchivedEditError, AgentAlwaysEnabledError, AgentBotLockedError) as exc:
        cli._print_task_error(_agent_lifecycle_cli_error(exc))
        return 1
    except Exception as exc:
        cli._print_task_error(exc)
        return 1


def cmd_agent_set_enabled(args, *, enabled: bool):
    from core.vibe_agents import AgentAlwaysEnabledError, AgentArchivedEditError, AgentBotLockedError
    from vibe import cli

    try:
        agent = cli._agent_store().set_enabled(args.name, enabled)
        cli._print_cli_payload("agent", agent=cli._agent_payload(agent))
        return 0
    except (AgentArchivedEditError, AgentAlwaysEnabledError, AgentBotLockedError) as exc:
        cli._print_task_error(_agent_lifecycle_cli_error(exc))
        return 1
    except Exception as exc:
        cli._print_task_error(exc)
        return 1


def _agent_lifecycle_cli_error(
    exc: AgentArchivedEditError | AgentAlwaysEnabledError | AgentBotLockedError,
) -> TaskCliError:
    from vibe import cli

    key = f"error.agentLifecycle.{exc.code}"
    return cli.TaskCliError(
        cli.i18n_t(f"{key}.message", agent=exc.agent_name),
        code=exc.code,
        hint=cli.i18n_t(f"{key}.hint", agent=exc.agent_name),
        details={"agent": exc.agent_name},
    )


def _agent_reference_rewrite_cli_error(exc: AgentReferenceRewriteError) -> TaskCliError:
    from vibe import cli

    key = f"error.agentLifecycle.{exc.code}"
    return cli.TaskCliError(
        cli.i18n_t(f"{key}.message"),
        code=exc.code,
        hint=cli.i18n_t(f"{key}.hint"),
    )


def _archive_deleted_bot_session(agent) -> dict:
    """Archive the Session a deleted Agent's removed Bot left, through the service's own archive lifecycle.

    No Bot can reconnect to it any more. The Agent is already deleted, so nothing here fails the command: the
    returned payload fields say whether the Session is archived as stored, and how to finish when it is not.
    """
    from storage.resource_access_service import resolve_resource_access_context
    from vibe import api, cli, internal_client

    session_id = api.deleted_bot_session_id(agent)
    # A Bot's Session is its owner's (``docs/plans/bots.md`` D1): only the owner's deletion archives it.
    if not session_id or not resolve_resource_access_context(None).is_instance_owner:
        return {}
    try:
        result = cli.asyncio.run(internal_client.archive_session(session_id))
    except Exception as exc:  # noqa: BLE001 - the Agent is deleted; what is stored says what became of the Session
        cli.logger.warning("Archiving the Session %s of a deleted Agent had no answer: %s", session_id, exc)
        result = None
    body = result.get("body") if isinstance(result, dict) and isinstance(result.get("body"), dict) else {}
    session = body.get("session") if isinstance(body.get("session"), dict) else {}
    confirmed = isinstance(result, dict) and result.get("status_code") == 200 and session.get("status") == "archived"
    stored = True if confirmed else api.session_is_archived(session_id)
    if not stored:
        return {
            "bot_session": {"id": session_id, "archived": stored},
            "hint": (
                f"Its Bot's Session {session_id} may have been kept; `DELETE /api/sessions/{session_id}` on the Web "
                "API archives it while the service runs."
            ),
        }
    fields: dict = {"bot_session": {"id": session_id, "archived": True}}
    if not confirmed:
        fields["warnings"] = [
            f"{session_id} is archived but its reply was lost, so Vault grants it revoked were not released from "
            "the running agent."
        ]
    scopes = session.get("revoked_vault_grant_scopes") or []
    try:
        if scopes:
            api.release_vault_agent_scopes(scopes, reason=f"archive_session:{session_id}")
    except Exception as exc:  # noqa: BLE001 - the archive committed; the release is cleanup
        cli.logger.warning("Releasing the Vault grants of the archived Session %s failed: %s", session_id, exc)
        fields.setdefault("warnings", []).append(
            f"The Vault grants of {session_id} were revoked but not released from the running agent."
        )
    try:
        # As the Web archive does: a Turn still running in it stops (best effort).
        cli.asyncio.run(internal_client.cancel_dispatch(session_id))
    except Exception:  # noqa: BLE001 - best effort, as on the Web
        cli.logger.debug("Cancelling a running Turn of %s failed", session_id, exc_info=True)
    return fields


def cmd_agent_remove(args):
    from core.vibe_agents import AgentArchiveError, AgentReferenceRewriteError
    from vibe import cli

    try:
        store = cli._agent_store()
        try:
            archived = store.archive(args.name)
        except AgentArchiveError as exc:
            raise cli.TaskCliError(
                cli.i18n_t(
                    f"error.agentArchive.{exc.code}.message",
                    agent=exc.agent_name,
                ),
                code=exc.code,
                hint=cli.i18n_t(
                    f"error.agentArchive.{exc.code}.hint",
                    agent=exc.agent_name,
                ),
                details={"agent": args.name},
            ) from exc
        except AgentReferenceRewriteError as exc:
            raise _agent_reference_rewrite_cli_error(exc) from exc
        if archived is None:
            raise cli.TaskCliError(
                f"agent '{args.name}' not found", code="agent_not_found", details={"agent": args.name}
            )
        bot_session = _archive_deleted_bot_session(archived.agent)
        cli._print_cli_payload(
            "agent",
            **bot_session,
            removed_agent=archived.original_name,
            archived_agent=cli._agent_payload(archived.agent, brief=True),
            references=archived.references,
            default_agent_name=archived.default_agent_name,
        )
        return 0
    except Exception as exc:
        cli._print_task_error(exc)
        return 1


def cmd_agent_import(args):
    from core.vibe_agents import iter_global_agent_files, parse_agent_file
    from vibe import cli

    try:
        candidates = []
        skipped = []
        if args.file:
            if args.name or args.all:
                raise cli.TaskCliError(
                    "--name and --all are only valid with --from",
                    code="invalid_agent_import_filter",
                    help_command="vibe agent import --help",
                )
            if not args.backend:
                raise cli.TaskCliError(
                    "--backend is required when importing an arbitrary file",
                    code="missing_agent_backend",
                    hint=f"Pass --backend with one of: {', '.join(cli.AGENT_BACKENDS)}.",
                )
            candidates.append(parse_agent_file(Path(args.file), backend=args.backend))
        else:
            if args.name and args.all:
                raise cli.TaskCliError(
                    "use either --name or --all, not both",
                    code="invalid_agent_import_filter",
                    help_command="vibe agent import --help",
                )
            for path, backend in iter_global_agent_files(args.from_source):
                try:
                    candidate = parse_agent_file(path, backend=backend)
                except Exception as exc:
                    skipped.append({"source_ref": str(path), "reason": "invalid", "error": str(exc)})
                    continue
                if args.name and candidate.name != args.name:
                    continue
                candidates.append(candidate)
            if args.name and not candidates:
                raise cli.TaskCliError(
                    f"agent '{args.name}' was not found in {args.from_source} global agents",
                    code="agent_import_source_not_found",
                    details={"source": args.from_source, "name": args.name},
                )
        result = cli._agent_store().import_candidates(candidates)
        cli._print_cli_payload(
            "agents",
            imported=[cli._agent_payload(agent, brief=True) for agent in result.imported],
            skipped=skipped + result.skipped,
        )
        return 0
    except Exception as exc:
        cli._print_task_error(exc)
        return 1


def _validate_run_session_policy(args, *, help_command: str) -> str:
    from vibe import cli

    session_id = (getattr(args, "session_id", None) or "").strip()
    fork_session = (getattr(args, "fork_session", None) or "").strip()
    fork_self = bool(getattr(args, "fork_self", False))
    same_scope = bool(getattr(args, "same_scope", False))
    scope_id = (getattr(args, "scope_id", None) or "").strip()
    project = (getattr(args, "project", None) or "").strip()
    visibility = (getattr(args, "visibility", None) or "").strip()
    close_after = bool(getattr(args, "close_after", False))
    no_reply = bool(getattr(args, "no_reply", False))
    if _agent_run_is_async(args) and getattr(args, "wait_timeout", None) is not None:
        raise cli.TaskCliError(
            "use --sync with --wait-timeout",
            code="conflicting_wait_policy",
            hint="Agent runs are async by default. Pass --sync when the CLI should wait, or remove --wait-timeout.",
            help_command=help_command,
        )
    if no_reply and (not session_id or fork_session or fork_self or bool(getattr(args, "sync_run", False))):
        raise cli.TaskCliError(
            "--no-reply requires an existing --session-id or --bot run and cannot be used with --sync",
            code="invalid_no_reply_policy",
            hint="Use --no-reply only when messaging an existing Session or Bot asynchronously.",
            help_command=help_command,
        )
    if sum(bool(value) for value in (same_scope, bool(scope_id), bool(project))) > 1:
        raise cli.TaskCliError(
            "use only one of --same-scope, --scope-id, or --project",
            code="conflicting_scope_placement",
            hint="Use --project to place a new Session in a named Project, or use one of the lower-level scope options.",
            help_command=help_command,
        )
    if getattr(args, "fork_after_message", None) is not None and not fork_session:
        raise cli.TaskCliError(
            "--fork-after-message requires --fork-session", code="conflicting_session_policy",
            help_command=help_command,
        )
    if fork_self and fork_session:
        raise cli.TaskCliError(
            "use either --fork-self or --fork-session, not both",
            code="conflicting_session_policy",
            hint="Use --fork-self from inside an Avibe Agent shell, or pass an explicit --fork-session.",
            help_command=help_command,
        )
    if (fork_session or fork_self) and session_id:
        raise cli.TaskCliError(
            "use fork without --session-id",
            code="conflicting_session_policy",
            hint="Fork creates a new Session from the source Session; --fork-self resolves it from AVIBE_SESSION_ID.",
            help_command=help_command,
        )
    if session_id and (
        (getattr(args, "model", None) or "").strip()
        or (getattr(args, "reasoning_effort", None) or "").strip()
        or getattr(args, "speed", None)
    ):
        raise cli.TaskCliError(
            "--model, --reasoning-effort, and --speed only apply when the run creates a new Session",
            code="model_override_with_existing_session",
            hint=(
                "Switch the existing Session first with `vibe session update --session-id <id> --model ... "
                "--reasoning-effort ... --speed ...` (`vibe session models` lists the choices), then send the "
                "message; add --queue when a Turn is running, since a message that joins it keeps its old model."
            ),
            help_command=help_command,
        )
    if session_id and (same_scope or scope_id or project):
        raise cli.TaskCliError(
            "scope placement flags only apply when creating a new Session",
            code="scope_with_existing_session",
            hint="An existing --session-id keeps its original scope.",
            help_command=help_command,
        )
    if session_id and visibility:
        raise cli.TaskCliError(
            "visibility options only apply when creating or forking a Session",
            code="visibility_with_existing_session",
            hint="Use `vibe session update --session-id <id> --visible` or `--hidden` to change an existing Session.",
            help_command=help_command,
        )
    if close_after and session_id:
        raise cli.TaskCliError(
            "--close-after requires a new or forked Agent Session",
            code="close_after_requires_owned_session",
            hint="Use --close-after with --agent or a fork. Existing Sessions keep their runtime lifecycle.",
            help_command=help_command,
        )
    if fork_session or fork_self:
        if project:
            raise cli.TaskCliError(
                "--project cannot be combined with a fork",
                code="project_with_fork",
                hint="Fork the source Session without --project, or start a new Session with --project to place it in that directory.",
                help_command=help_command,
            )
        return "fork"
    if project and (getattr(args, "cwd", None) or "").strip():
        raise cli.TaskCliError(
            "--cwd cannot be combined with --project",
            code="project_with_cwd",
            hint="The Project supplies the Session working directory; omit --cwd.",
            help_command=help_command,
        )
    if session_id:
        return "existing"
    return "none"


def _resolve_run_cwd(
    args,
    *,
    session_policy: str,
    scoped_session: bool = False,
    invocation_cwd_default: bool = False,
    invocation_cwd: str | None = None,
    invocation_home: str | None = None,
    help_command: str,
) -> Optional[str]:
    """Working directory for a session this run RESERVES.

    An explicit ``--cwd`` must exist and always wins for blank session creation.
    Without it, explicit scope placement snapshots the scope default. A new
    delegated Session follows the caller shell cwd; a caller-less standalone
    Session gets its own Show workspace from the reservation service.
    Existing and forked sessions keep their own cwd, so ``--cwd`` is an error.
    """
    from vibe import cli

    project_workdir = str(getattr(args, "_resolved_project_workdir", "") or "")
    if project_workdir:
        return project_workdir
    raw = (getattr(args, "cwd", None) or "").strip()
    if session_policy in {"existing", "fork"}:
        if raw:
            raise cli.TaskCliError(
                "--cwd only applies when this run creates a blank session",
                code="cwd_with_existing_session",
                hint="Existing and forked Sessions keep their own working directory.",
                help_command=help_command,
            )
        return None
    if raw:
        expanded = str(cli._caller_home_path(raw, invocation_home) or cli.os.path.expanduser(raw))
        if not cli.os.path.isabs(expanded) and invocation_cwd == "":
            raise cli.TaskCliError(
                "The invocation working directory is unavailable",
                code="cwd_not_found",
                help_command=help_command,
            )
        resolved = cli.os.path.abspath(cli.os.path.join(invocation_cwd or cli.os.getcwd(), expanded))
        if not cli.os.path.isdir(resolved):
            raise cli.TaskCliError(
                f"--cwd directory does not exist: {resolved}",
                code="cwd_not_found",
                hint="Point --cwd to an existing directory, or omit it to use the session target's default workdir.",
                help_command=help_command,
            )
        return resolved
    if scoped_session:
        return None
    if invocation_cwd_default and invocation_cwd == "":
        raise cli.TaskCliError(
            "The invocation working directory is unavailable",
            code="cwd_not_found",
            help_command=help_command,
        )
    return (invocation_cwd or cli.os.getcwd()) if invocation_cwd_default else None


def _agent_run_source_from_caller(caller_context) -> tuple[str, Optional[str], Optional[str], dict]:
    if caller_context is None:
        return "cli", None, None, {}
    metadata = {"caller_context": caller_context.to_metadata()}
    return "agent", caller_context.session_id, caller_context.run_id, metadata


def _agent_run_is_async(args) -> bool:
    return not bool(getattr(args, "sync_run", False))


def _resolve_failure_notice_route(
    caller_context,
    *,
    target_session_id: Optional[str] = None,
) -> Optional[str]:
    """Resolve the internal failure-notice route for a new Agent Run.

    Successful user-facing callbacks are retired. The historical callback
    flags remain parser-compatible no-ops; a delegated run still sends its caller an
    immediate notice when it fails, is canceled, or is interrupted. Legacy pending
    callback rows are drained by the scheduler using their stored route.
    """
    caller_session_id = caller_context.session_id if caller_context is not None else None
    if caller_session_id and target_session_id != caller_session_id:
        return caller_session_id
    return None


def _reserve_cli_session(
    *,
    agent,
    scope_key: Optional[str],
    workdir: Optional[str] = None,
    agent_title: Optional[str] = None,
    metadata: Optional[dict] = None,
    visibility: str = "background",
    authorization_context=None,
    model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
) -> str:
    """Reserve a new Agent Session; ``model`` and ``reasoning_effort`` override the Agent's defaults for it."""
    # Route through ``core.services.sessions`` so the CLI shares the same
    # business API as the UI server and the future N3 internal endpoint;
    # see docs/plans/workbench-dispatch-architecture.md §6 (C2).
    from core.services import sessions as sessions_service
    from vibe import cli

    if scope_key:
        target = cli._parse_validated_scope_id(scope_key, help_command="vibe agent run --help")
        session_anchor = cli._session_anchor_with_suffix(target, suffix="run")
        session_id = sessions_service.reserve_agent_session(
            scope_key=target.session_scope,
            agent_backend=agent.backend,
            session_anchor=session_anchor,
            agent_id=agent.id,
            agent_name=agent.name,
            agent_title=agent_title,
            model=model or agent.model,
            reasoning_effort=reasoning_effort or agent.reasoning_effort,
            workdir=workdir,
            visibility=visibility,
            metadata={"scope_placement": "explicit", **dict(metadata or {})},
            require_enabled_agent=True,
            authorization_context=authorization_context,
        )
    else:
        session_anchor = f"standalone_{cli.uuid4().hex[:12]}"
        session_id = sessions_service.reserve_standalone_agent_session(
            agent_backend=agent.backend,
            session_anchor=session_anchor,
            agent_id=agent.id,
            agent_name=agent.name,
            agent_title=agent_title,
            model=model or agent.model,
            reasoning_effort=reasoning_effort or agent.reasoning_effort,
            workdir=workdir,
            visibility=visibility,
            metadata=metadata,
            require_enabled_agent=True,
            authorization_context=authorization_context,
        )
    if not session_id:
        raise cli.TaskCliError(
            "failed to reserve a new Agent Session ID",
            code="session_reservation_failed",
            help_command="vibe agent run --help",
        )
    return session_id


def _reserve_forked_cli_session(
    *,
    source_session_id: str,
    agent_name: Optional[str],
    model: Optional[str],
    reasoning_effort: Optional[str],
    scope_key: Optional[str],
    visibility: str,
    authorization_context=None,
    self_fork: bool = False,
    after_message_id: Optional[str] = None,
    agent_title: Optional[str] = None,
):
    from core.services.session_fork import (
        SESSION_AGENT_UNAVAILABLE_CODE,
        SESSION_AGENT_UNAVAILABLE_I18N_KEY,
        SessionForkError,
        reserve_forked_session,
    )
    from vibe import cli

    try:
        return reserve_forked_session(
            source_session_id=source_session_id,
            agent_name=agent_name or None,
            model=model,
            reasoning_effort=reasoning_effort,
            scope_id=scope_key,
            visibility=visibility,
            db_path=cli.paths.get_sqlite_state_path(),
            authorization_context=authorization_context,
            self_fork=self_fork,
            after_message_id=after_message_id,
            agent_title=agent_title,
        )
    except SessionForkError as exc:
        if exc.code == SESSION_AGENT_UNAVAILABLE_CODE:
            key = SESSION_AGENT_UNAVAILABLE_I18N_KEY
            raise cli.TaskCliError(
                cli.i18n_t(f"{key}.message"),
                code=exc.code,
                hint=cli.i18n_t(f"{key}.hint"),
                help_command="vibe agent run --help",
                details={"source_session_id": source_session_id, **exc.details},
            ) from exc
        raise cli.TaskCliError(
            str(exc),
            code="session_fork_failed",
            hint="Fork requires a bound source Session and, when overriding --agent, the same backend.",
            help_command="vibe agent run --help",
            details={"source_session_id": source_session_id},
        ) from exc


def _resolve_bot_run_target(args) -> None:
    """Resolve ``--bot <handle>`` to its permanent Session (``docs/plans/bots.md`` D4).

    A Bot keeps one conversation on its own model, so flags that pick or shape a Session do not apply.
    Its Session and directory are prepared here when missing, then the run continues as an ordinary
    ``--session-id`` run, including delivery, failure notices, and read receipts.
    """
    from core.bots import MAIN_BOT_HANDLE, BotError, BotService
    from vibe import cli

    handle = (getattr(args, "bot", None) or "").strip()
    conflicts = [flag for attr, flag in cli._BOT_RUN_CONFLICTS if getattr(args, attr, None)]
    if conflicts:
        raise cli.TaskCliError(
            f"--bot cannot be combined with {', '.join(conflicts)}",
            code="bot_run_conflict",
            hint=(
                "A Bot has one permanent Session on its own model. Message it with --bot alone; "
                "start a fresh worker of an Agent with --agent instead."
            ),
            help_command="vibe agent run --help",
        )
    try:
        with BotService() as service:
            bot = (
                service.ensure_main_bot()
                if handle == MAIN_BOT_HANDLE
                else service.get_bot(handle)
            )
            if bot.handle != MAIN_BOT_HANDLE:
                service.ensure_home(bot)
    except BotError as exc:
        raise cli.TaskCliError(
            str(exc),
            code=exc.code,
            hint="List the Bots with `vibe bot list`.",
            help_command="vibe agent run --help",
            details={"bot": handle},
        ) from exc
    args.session_id = bot.session_id


def cmd_agent_run(args):
    """DB-free client; admission and enqueue belong to the warm controller."""
    from core.control_requests import ADMISSION_SECONDS, failure, new_request
    from vibe import cli, internal_client

    legacy_callback_flags = tuple(
        flag
        for flag, enabled in (
            ("--callback", bool(getattr(args, "callback", False))),
            ("--callback-session-id", bool((getattr(args, "callback_session_id", None) or "").strip())),
            ("--no-callback", bool(getattr(args, "no_callback", False))),
        )
        if enabled
    )
    arguments = dict(vars(args))
    # Older controllers reject unknown keys even when null. Preserve ordinary runs across upgrades.
    for key in ("fork_after_message", "title"):
        if arguments.get(key) is None:
            arguments.pop(key, None)
    if arguments.get("message_file") is not None:
        # /dev/stdin and /dev/fd/N name this process's descriptors, not the
        # service's. Materialize here, but let service admission (and Bot target
        # resolution) still precede reporting a file/input error as before.
        try:
            arguments["message"] = cli._resolve_message_input(
                args, help_command="vibe agent run --help", example_command="vibe agent run --agent default",
            )
        except Exception as exc:
            arguments["message_input_error"] = cli._task_error_payload(exc, help_command="vibe agent run --help")
        arguments["message_file"] = None
    elif arguments.get("message") is not None:
        # The service receives just the finished text, regardless of its source.
        arguments["message"] = arguments["message"].strip()
    home = cli._invocation_home(args)
    if home is not None:
        arguments["invocation_home"] = home
    speech_call = cli.os.environ.get("AVIBE_SPEECH_CALL", "")
    if speech_call:
        arguments["speech_call"] = speech_call
    request = new_request("agent.run", arguments)
    wait = getattr(args, "wait_timeout", None)
    wait = wait if isinstance(wait, (int, float)) and math.isfinite(wait) else 1800.0
    timeout = ADMISSION_SECONDS + (max(0, wait) if getattr(args, "sync_run", False) else 0) + 5.0
    try:
        response = internal_client.control_request_sync(request.to_payload(), timeout=timeout)
    except internal_client.InternalServerUnavailable:
        response = failure("service_unavailable", "Avibe service unavailable; Agent Run not executed")
    except internal_client.InternalServerTimeout:
        response = failure(
            "execution_unknown", "Agent Run may have been enqueued; its result could not be confirmed",
            execution="execution_unknown",
        )
    if response["exit_code"] == 0 and legacy_callback_flags:
        print(
            "warning: deprecated Agent Run callback flags are ignored; use explicit reports and read receipts",
            file=cli.sys.stderr,
        )
    stream = cli.sys.stdout if response["exit_code"] == 0 else cli.sys.stderr
    print(cli._json_text(response["payload"], stream=stream), file=stream)
    return response["exit_code"]


def _enqueue_agent_run(
    args,
    *,
    caller_env,
    invocation_cwd,
    agent_store,
    request_store,
    run_id: str | None = None,
    hub_agent_reader=None,
):
    """Existing enqueue semantics, with request-local inputs and service-owned stores.

    No process environment, working directory or output stream is changed. The
    control handler owns admission, result formatting and asynchronous waiting.
    """
    from core.scheduled_tasks import (
        AGENT_RUN_CALLBACK_FAILURE_ONLY,
        AGENT_RUN_CALLBACK_MODE_METADATA_KEY,
        AGENT_RUN_CLOSE_AFTER_METADATA_KEY,
        AGENT_RUN_DELIVERY_QUEUE,
        AGENT_RUN_DELIVERY_STEER,
        resolve_session_id_target,
    )
    from core.send_address import AddressError, resolve_run_address, sender_address, unknown_address
    from core.scheduled_tasks import UnresolvableSessionTarget
    from storage.agent_mailbox import keep_message, older_waiting
    from storage.agent_messages import WrongAnswer
    from storage.db import get_cached_sqlite_engine
    from vibe import cli
    from vibe.cli_send import refusal_text

    reserved_session_id: Optional[str] = None
    request = None
    address = None
    sending = hasattr(args, "send_address")
    kept = None

    def waiting(number):
        if number and source_actor:
            try:
                with get_cached_sqlite_engine(read_only=True).connect() as conn:
                    return older_waiting(conn, source_actor, session_id, number)
            except Exception:
                cli.logger.warning('Could not check older waiting messages after admission')
        return None

    try:
        address = resolve_run_address(args)
        bot_target = bool((getattr(args, "bot", None) or "").strip())
        agent_title = getattr(args, "title", None)
        # Resolving a Bot can prepare its permanent Session. Reject before that, even for an explicit clear.
        if agent_title is not None and (args.bot is not None or args.session_id is not None):
            raise cli.TaskCliError(
                "--title cannot be used with --session-id or --bot: that Session or Bot already has a title",
                code="title_requires_new_session",
            )
        if bot_target:
            _resolve_bot_run_target(args)
        caller_context = cli.caller_context_from_env(caller_env)
        visibility = (getattr(args, "visibility", None) or "background").strip()
        run_async = _agent_run_is_async(args)
        input_error = getattr(args, "message_input_error", None)
        if input_error is not None:
            raise cli.TaskCliError(
                input_error["error"],
                code=input_error["code"],
                hint=input_error.get("hint"),
                example=input_error.get("example"),
                help_command=input_error.get("help_command"),
                details=input_error.get("details"),
            )
        message = cli._resolve_message_input(
            args,
            help_command="vibe agent run --help",
            example_command="vibe agent run --agent default",
            materialized=True,
        )
        session_policy = cli._validate_run_session_policy(args, help_command="vibe agent run --help")
        delivery_intent = (
            AGENT_RUN_DELIVERY_QUEUE
            if bool(getattr(args, "queue", False))
            else AGENT_RUN_DELIVERY_STEER
        )
        agent_name = (args.agent or "").strip()
        if session_policy == "none" and not agent_name:
            raise cli.TaskCliError(
                "--agent is required when running without an existing --session-id",
                code="missing_agent",
                hint="Pass --agent with the Avibe Agent name to run.",
                help_command="vibe agent run --help",
            )
        source_session_id = (args.fork_session or "").strip() or None
        if bool(getattr(args, "fork_self", False)):
            source_session_id = cli._require_caller_session_id(
                caller_context,
                purpose="--fork-self",
                help_command="vibe agent run --help",
            )
            setattr(args, "fork_session", source_session_id)
        session_id = (args.session_id or "").strip() or None
        session_key = ""
        scope_key = (
            cli._resolve_agent_run_scope_key(
                args,
                caller_context=caller_context,
                source_session_id=source_session_id,
            )
            if session_policy != "existing"
            else None
        )
        has_resolved_caller_placement = False
        if caller_context is not None and session_policy != "existing":
            try:
                resolve_session_id_target(caller_context.session_id)
                has_resolved_caller_placement = True
            except ValueError:
                pass
        run_cwd = cli._resolve_run_cwd(
            args,
            session_policy=session_policy,
            scoped_session=cli._has_modern_scope_target(args),
            invocation_cwd_default=has_resolved_caller_placement and not cli._has_modern_scope_target(args),
            invocation_cwd=invocation_cwd,
            invocation_home=getattr(args, "invocation_home", None),
            help_command="vibe agent run --help",
        )
        agent = agent_store.require_enabled(agent_name) if agent_name else None
        fork_result = None
        session_metadata = cli._session_creation_metadata_from_caller(caller_context)
        if session_policy in {"existing", "fork"} and session_id:
            target = resolve_session_id_target(session_id)
            session_key = target.session_key.to_key()
            agent = cli._resolve_agent_for_target(
                agent_name=agent_name or None,
                session_id=session_id,
                session_key=session_key,
                help_command="vibe agent run --help",
                agent_store=agent_store,
            )
            # The Agent resolved above is the SESSION's -- an explicit --agent
            # may only restate it -- so admitting the caller to the Session
            # answers both halves of the turn it is about to queue.
            cli._require_cli_turn_authority(session_id, help_command="vibe agent run --help")
        callback_session_id = _resolve_failure_notice_route(caller_context, target_session_id=session_id)
        if callback_session_id:
            try:
                cli._validate_callback_session_id(callback_session_id, help_command="vibe agent run --help")
            except cli.TaskCliError:
                # The failure notice is a guarantee Avibe adds, not a route the caller asked for: a caller
                # Session it cannot post to leaves the run without that notice instead of refusing the run.
                callback_session_id = None
        close_after = bool(getattr(args, "close_after", False))
        # The caller's own authority, resolved once. A remote caller reserves
        # under it; a local caller stays ``None`` and keeps Owner semantics.
        caller_authorization = cli.caller_resource_user_context(caller_context)
        # A new Session (blank or a fork) may run on its own model, kept on the Session, which
        # every later turn reads; it is checked against the Agent's catalog once the Session is reserved (below).
        model_override = (getattr(args, "model", None) or "").strip() or None
        effort_override = (getattr(args, "reasoning_effort", None) or "").strip() or None
        speed_override = getattr(args, "speed", None) or None
        if speed_override not in (None, *cli.SESSION_SPEED_CHOICES):
            raise cli.TaskCliError(
                f"invalid --speed '{speed_override}'",
                code="invalid_arguments",
                hint="Pass --speed fast or --speed standard.",
                help_command="vibe agent run --help",
            )
        if session_policy == "none":
            session_id = _reserve_cli_session(
                agent=agent,
                scope_key=scope_key,
                workdir=run_cwd,
                agent_title=agent_title,
                metadata=session_metadata,
                visibility=visibility,
                authorization_context=caller_authorization,
                model=model_override,
                reasoning_effort=effort_override,
            )
            reserved_session_id = session_id
        elif session_policy == "fork":
            fork_result = cli._reserve_forked_cli_session(
                source_session_id=source_session_id or "",
                agent_name=agent_name or None,
                model=args.model,
                reasoning_effort=args.reasoning_effort,
                scope_key=scope_key,
                visibility=visibility,
                authorization_context=caller_authorization,
                # Only --fork-self, which resolves the source from AVIBE_SESSION_ID, is the Agent's own fork
                # from inside its live Turn; --fork-session is a user's fork even when it names that Session.
                self_fork=bool(getattr(args, "fork_self", False)),
                after_message_id=getattr(args, "fork_after_message", None),
                agent_title=agent_title,
            )
            session_id = fork_result.session_id
            reserved_session_id = session_id
            if agent_name:
                agent = agent_store.require_enabled(agent_name)
        if session_id and not session_key:
            target = resolve_session_id_target(session_id)
            session_key = target.session_key.to_key()
            agent = cli._resolve_agent_for_target(
                agent_name=agent_name or None,
                session_id=session_id,
                session_key=session_key,
                help_command="vibe agent run --help",
                agent_store=agent_store,
            )
        override_fields: dict = {}
        route_writes: dict = {}
        effective_model = fork_result.model if fork_result else model_override or (agent.model if agent else None)
        effective_effort = (
            fork_result.reasoning_effort
            if fork_result
            else effort_override or (agent.reasoning_effort if agent else None)
        )
        if model_override or effort_override or speed_override:
            # Checked only after the reservation, which admitted the caller to the source Session or the Agent, so a
            # refusal tells nothing about a Session or Agent the caller cannot reach; a refused pair releases the
            # reservation (the ``except`` below). The pair is the one the Session will run on: each override over the
            # default it would otherwise keep, the source Session's for a fork, else the Agent's.
            inherited_effort = effective_effort if model_override and not effort_override else None
            route_writes, override_fields = cli._new_session_model_overrides(
                backend=agent.backend,
                agent_label=agent.name,
                model=effective_model,
                reasoning_effort=None if inherited_effort else effective_effort,
                inherited_reasoning_effort=inherited_effort,
                inherited_model=agent.model if inherited_effort and not fork_result else None,
                speed=speed_override,
                hub_agent_reader=hub_agent_reader,
                help_command="vibe agent run --help",
            )
            effective_effort = route_writes.get("reasoning_effort", effective_effort)
        if route_writes and session_id:
            from core.services import sessions as sessions_service

            # Persist the same route decision as session update, including clearing an incompatible inherited effort.
            with get_cached_sqlite_engine().begin() as conn:
                sessions_service.update_session(
                    conn,
                    session_id,
                    **route_writes,
                    authorization_context=caller_authorization,
                )
        source_kind, source_actor, parent_run_id, provenance_metadata = _agent_run_source_from_caller(caller_context)
        if sending and args.later:
            from core.services.sessions import require_session_turn_authority
            from storage.agent_session_rows import reserve_write_lock

            if not source_actor:
                return dict(ok=False, code='needs_session'), None
            with get_cached_sqlite_engine().begin() as conn:
                reserve_write_lock(conn)
                require_session_turn_authority(conn, source_actor)
                require_session_turn_authority(conn, session_id)
                response = keep_message(conn, source_actor, session_id, message, answers=address.answers, no_reply=args.no_reply)
            kept = response.get('number') if response['ok'] else None
            if older := waiting(kept):
                response.update(older)
            return response, None
        if address and address.answers is not None:
            provenance_metadata["answers"] = address.answers
        if source_actor:
            with get_cached_sqlite_engine(read_only=True).connect() as conn:
                provenance_metadata["message_sender"] = sender_address(conn, source_actor)
        if fork_result:
            provenance_metadata = {
                **provenance_metadata,
                "session_fork": fork_result.fork.to_metadata(),
            }
        from storage.resource_access_service import metadata_with_resource_user_context

        # `caller_context` above is descriptive provenance. Deferred execution
        # rechecks authority from the stored snapshot instead, so a remote
        # caller's own identity has to travel with the Run; a local caller keeps
        # no key and stays local.
        provenance_metadata = metadata_with_resource_user_context(
            provenance_metadata, caller_authorization
        )
        if close_after:
            provenance_metadata[AGENT_RUN_CLOSE_AFTER_METADATA_KEY] = True
        if bool(getattr(args, "no_reply", False)):
            from core.scheduled_tasks import AGENT_RUN_NO_REPLY_METADATA_KEY

            provenance_metadata[AGENT_RUN_NO_REPLY_METADATA_KEY] = True
        if callback_session_id:
            provenance_metadata[AGENT_RUN_CALLBACK_MODE_METADATA_KEY] = AGENT_RUN_CALLBACK_FAILURE_ONLY
        request = request_store.enqueue_agent_run(
            agent_name=agent.name if agent else None,
            agent_id=agent.id if agent else None,
            agent_backend=agent.backend if agent else None,
            # A queued message has not picked a Turn yet. Keep only a requested or forked route.
            model=effective_model if fork_result or model_override or effort_override else None,
            reasoning_effort=effective_effort if fork_result or model_override or effort_override else None,
            session_policy=session_policy,
            session_key=session_key,
            session_id=session_id,
            message=message,
            source_kind=source_kind,
            source_actor=source_actor,
            parent_run_id=parent_run_id,
            callback_session_id=callback_session_id,
            callback_active=run_async,
            run_id=run_id,
            delivery_intent=delivery_intent,
            metadata=provenance_metadata or None,
            expected_enabled_agent_id=(agent.id if agent is not None and bool(agent_name) else None),
        )
        reserved_session_id = None
        # One run object: resolved identity and placement, plus an explicit no-reply policy.
        # The failure-only callback route stays internal.
        payload = {
            "run": cli._present_fields(
                {
                    "id": request.id,
                    "number": request.metadata.get("message_number"),
                    "status": "queued",
                    "run_type": request.request_type,
                    "agent_name": agent.name if agent else None,
                    "session_id": session_id,
                    "scope_id": cli._scope_id_payload_from_session(session_id),
                    "visibility": target.visibility if session_id else visibility,
                    **({"no_reply": True} if bool(getattr(args, "no_reply", False)) else {}),
                }
            ),
        }
        if line := getattr(request, 'message_when', None):
            (payload if sending else payload['run'])['when'] = line
        if older := waiting(request.metadata.get('message_number')):
            (payload if sending else payload['run']).update(older)
        return cli._cli_payload("agent_run", **payload, **override_fields), callback_session_id
    except Exception as exc:
        if reserved_session_id:
            cli._release_cli_session_reservation(
                reserved_session_id,
                reason="Agent Run enqueue failed before its Session reservation was adopted",
            )
        if sending and (request is not None or kept):
            # The Run is committed. A failed projection cannot turn it into a refusal.
            from core.send_address import SendConfirmationLost

            raise SendConfirmationLost from exc
        if isinstance(exc, WrongAnswer) and address:
            raise cli.TaskCliError(refusal_text(exc.code, address.name, address.answers), code=exc.code) from exc
        if sending:
            code = getattr(exc, "code", None)
            if isinstance(exc, UnresolvableSessionTarget):
                if exc.reason == "archived":
                    return {"ok": False, "code": "archived"}, None
                if exc.reason == "missing":
                    code = "session_not_found"
            if code in {"unknown_address", "bot_not_found", "session_not_found"}:
                with get_cached_sqlite_engine(read_only=True).connect() as conn:
                    return unknown_address(conn), None
        if isinstance(exc, AddressError):
            raise cli.TaskCliError(refusal_text(exc.code, exc.name, exc.suffix), code=exc.code) from exc
        raise


async def _wait_for_run_result(
    store: TaskExecutionStore,
    run_id: str,
    *,
    wait_timeout: Optional[float],
    on_terminal_read: Callable[[], None] | None = None,
) -> dict:
    from core.scheduled_tasks import TurnInputsPending
    from storage.background import normalize_run_status
    from vibe import cli

    started = cli.time.monotonic()
    max_wait = wait_timeout if wait_timeout is not None else 1800.0
    while True:
        run = await cli.asyncio.to_thread(store.get_run, run_id)
        elapsed = cli.time.monotonic() - started
        if run and normalize_run_status(run.get("status")) in {"succeeded", "failed", "canceled"}:
            from storage.quota_callers import stopped_for

            # The waiting caller is the reader; a quota stop by that Session reads "you".
            own = stopped_for(run, run.get("callback_session_id"))
            if own is not None:
                run = {**run, "result_text": own}
            try:
                # A terminal Run can precede its Turn and an outstanding native
                # steer receipt. If the CLI's budget expires first, return only
                # the safe outcome, never a detached copy of terminal output.
                payload = await cli.asyncio.to_thread(
                    cli._cli_run_result_payload,
                    store,
                    run,
                    require_settled=True,
                    wait_for_inputs=elapsed < max_wait,
                )
            except TurnInputsPending:
                await cli.asyncio.sleep(min(0.25, max(0, max_wait - (cli.time.monotonic() - started))))
                continue
            if on_terminal_read is not None:
                on_terminal_read()
            try:
                await cli.asyncio.to_thread(store.record_sync_return, run_id)
            except Exception:
                # An optional safety-net receipt must never replace the result
                # the caller waited for. An unacknowledged pair can notify later.
                cli.logger.warning("Failed to acknowledge sync return for Run %s", run_id, exc_info=True)
            return payload
        if elapsed >= max_wait:
            run = dict(run or {"id": run_id})
            run["wait_state"] = "detached"
            run["handoff_reason"] = "wait_limit_reached"
            run["wait_elapsed_seconds"] = round(elapsed, 3)
            return cli._cli_run_result_payload(store, run)
        await cli.asyncio.sleep(min(0.25, max(0, max_wait - elapsed)))
