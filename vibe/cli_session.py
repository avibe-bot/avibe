"""``vibe session`` subcommand handlers and Session route-selection helpers.

Shared CLI helpers and test-patchable seams are resolved dynamically through
``vibe.cli`` so monkeypatches on ``vibe.cli`` stay effective and ``vibe.cli``
imports lazily without startup-latency regression.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping, Optional

if TYPE_CHECKING:
    from vibe.cli import TaskCliError, _ServiceInvocation


# Session commands: list/get are read-only; update changes title, visibility or scope placement.
# All three use the shared
# ``core.services.sessions`` business API (same entry the UI server uses) and
# never surface archived (soft-deleted) sessions.
# Lean list row: enough to locate a session and tell whether it is busy.
_SESSION_LIST_FIELDS = (
    "id",
    "title",
    "platform",
    "project_id",
    "agent_name",
    "agent_status",
    "last_active_at",
    "status",
)
# Detail (``get``) drops the lifecycle ``status`` (archived is never returned, so
# it is always "active"), the internal resume ``session_anchor`` (Agents resume by
# id), and ``agent_id`` (``agent_name`` is the Agent's unique key).
_SESSION_GET_OMIT = ("status", "session_anchor", "agent_id")


def _session_row(payload: dict, *, brief: bool) -> dict:
    from vibe import cli

    if brief:
        # Storage's lifecycle status stays "active". The lean CLI row instead
        # exposes the digest/reply projection, when there is one.
        row = {key: payload.get(key) for key in _SESSION_LIST_FIELDS}
        row["status"] = payload.get("status_line")
        if payload.get("archive_unavailable"):
            row["archive_unavailable"] = True
        return cli._present_fields(row)
    return {key: value for key, value in payload.items() if key not in _SESSION_GET_OMIT}


def _validate_session_type(platform: str) -> None:
    from config.platform_registry import PLATFORM_REGISTRY
    from vibe import cli

    if platform not in PLATFORM_REGISTRY:
        valid = ", ".join(sorted(PLATFORM_REGISTRY))
        raise cli.TaskCliError(
            f"unknown --type '{platform}'",
            code="invalid_session_type",
            hint=f"Valid platforms: {valid} (avibe = Web/Workbench).",
            help_command="vibe session list --help",
        )


def _session_list_payload(
    args,
    *,
    caller_env: Optional[Mapping[str, str]] = None,
    engine: Any = None,
) -> dict:
    from vibe import cli

    platform = getattr(args, "type", None)
    if platform:
        _validate_session_type(platform)
    mine_session_id = None
    if getattr(args, "mine", False):
        mine_session_id = cli._default_session_id_from_caller(cli.caller_context_from_env(caller_env))
        if not mine_session_id:
            raise cli.TaskCliError(
                "--mine needs the caller Session from an Avibe Agent shell.",
                code="missing_caller_session",
                hint="Run it from an Avibe Agent shell, or omit --mine to list all visible Sessions.",
                help_command="vibe session list --help",
            )
    project_name = getattr(args, "project", None)
    title_query = getattr(args, "q", None)
    page_request = cli._page_request_from_args(args, help_command="vibe session list --help")
    from core.services import sessions as sessions_service

    owned_engine = engine is None
    if owned_engine:
        engine = cli._open_session_engine(read_only=True)
    try:
        with engine.connect() as conn:
            project_id = None
            if project_name is not None:
                from storage import projects_service

                target = projects_service.resolve_project_target(
                    conn,
                    project_name,
                    active_only=True,
                    require_workdir=False,
                )
                project_id = target["id"]
            result = sessions_service.list_sessions_page(
                conn,
                platform=platform,
                project_id=project_id,
                mine_session_id=mine_session_id,
                title_query=title_query,
                page=page_request.page,
                limit=page_request.limit,
            )
    finally:
        if owned_engine:
            engine.dispose()
    command = ["vibe", "session", "list"]
    cli._add_optional_arg(command, "--type", platform)
    if getattr(args, "mine", False):
        command.append("--mine")
    cli._add_optional_arg(command, "--project", project_name)
    cli._add_optional_arg(command, "--q", title_query)
    extra: dict[str, Any] = {}
    if getattr(result, "archive_unavailable", None):
        from vibe.archive_copy import archive_unavailable_cli_message

        summary = dict(result.archive_unavailable)
        summary["message"] = archive_unavailable_cli_message(
            affected_session_ids=summary.get("affected_session_ids"),
        )
        extra["archive_unavailable"] = summary
    return cli._cli_payload(
        "agent_sessions",
        sessions=[cli._session_row(row, brief=True) for row in result.items],
        **extra,
        **cli._paginated_fields(result, command=command),
    )


def _archive_unavailable_task_error(exc: Exception, *, help_command: str):
    from vibe import cli
    from vibe.archive_copy import archive_unavailable_cli_details, archive_unavailable_cli_message

    return cli.TaskCliError(
        archive_unavailable_cli_message(
            affected_session_ids=getattr(exc, "affected_session_ids", ()),
            session_id=getattr(exc, "session_id", None),
        ),
        code="archive_unavailable",
        details=archive_unavailable_cli_details(
            affected_session_ids=getattr(exc, "affected_session_ids", ()),
            session_id=getattr(exc, "session_id", None),
            recovery_action=getattr(exc, "recovery_action", None),
        ),
        help_command=help_command,
    )


def cmd_session_list(args):
    from storage.session_archive import ArchiveUnavailable
    from vibe import cli

    try:
        print(cli._json_text(cli._session_list_payload(args), stream=cli.sys.stdout))
        return 0
    except ArchiveUnavailable as exc:
        cli._print_task_error(_archive_unavailable_task_error(exc, help_command="vibe session list --help"))
        return 1
    except Exception as exc:
        cli._print_task_error(exc, help_command="vibe session list --help")
        return 1


def cmd_session_get(args):
    from core.services import sessions as sessions_service
    from storage.session_archive import ArchiveUnavailable
    from vibe import cli

    try:
        session_id = cli._resolve_caller_session_id(
            args,
            help_command="vibe session get --help",
        )
        engine = cli._open_session_engine(read_only=True)
        with engine.connect() as conn:
            payload = sessions_service.get_active_session(conn, session_id)
    except ArchiveUnavailable as exc:
        cli._print_task_error(_archive_unavailable_task_error(exc, help_command="vibe session get --help"))
        return 1
    except LookupError:
        cli._print_task_error(
            cli.TaskCliError(
                f"session '{session_id}' not found",
                code="session_not_found",
                details={"session_id": session_id},
            ),
            help_command="vibe session get --help",
        )
        return 1
    except Exception as exc:
        cli._print_task_error(exc, help_command="vibe session get --help")
        return 1
    if getattr(args, "brief", False):
        cli._print_cli_payload("agent_session", session=cli._session_row(payload, brief=True))
        return 0
    cli._print_cli_payload(
        "agent_session",
        session=cli._session_row(payload, brief=False),
    )
    return 0


def cmd_session_send_now(args):
    """Promote a Session's exact FIFO head without adding work."""
    from vibe import cli

    return cli._control_command("session.send-now", args)


def _session_send_now(args, invocation: _ServiceInvocation):
    from core.services import sessions as sessions_service
    from vibe import cli

    session_id = None
    try:
        session_id = cli._resolve_caller_session_id(
            args,
            help_command="vibe session send-now --help",
            caller_env=invocation.caller_env,
        )
        with invocation.stores.session_engine.connect() as conn:
            # Promotion is chat work, so it is authorized before the owner is
            # asked to act under this request's authority.
            sessions_service.require_session_chat_access(conn, session_id)
    except LookupError as exc:
        raise _session_not_found(session_id) from exc
    turns = invocation.stores.session_turns

    async def promote() -> dict:
        from core.internal_server import send_now_status_code
        from vibe import internal_client

        try:
            controller_result = await cli._call_session_owner(
                turns, lambda owner: owner.send_now(session_id), send_now_status_code
            )
        except LookupError as exc:
            raise _session_not_found(session_id) from exc
        except internal_client.InternalServerUnavailable as exc:
            raise cli.TaskCliError(
                "the live Session controller is unavailable",
                code="internal_unavailable",
                hint="Keep the queued messages intact and retry after the Avibe service is reachable.",
                details={"session_id": session_id, "detail": str(exc)},
            ) from exc
        return _session_send_now_payload(session_id, controller_result)

    return promote


def cmd_session_reset(args):
    from vibe import cli

    return cli._control_command("session.reset", args)


def _session_reset(args, invocation: _ServiceInvocation):
    from core.services import sessions as sessions_service
    from vibe import cli
    from vibe.i18n import t

    session_id = args.session_id.strip()
    if not session_id:
        raise cli.TaskCliError("A Bot Session ID is required.", code="missing_session_id")
    if not args.yes:
        raise cli.TaskCliError(
            "Reset requires explicit confirmation with --yes.", code="confirmation_required",
        )
    try:
        with invocation.stores.session_engine.connect() as conn:
            sessions_service.require_session_turn_authority(conn, session_id)
    except LookupError as exc:
        raise _session_not_found(session_id) from exc

    turns = invocation.stores.session_turns
    if turns is None:
        raise cli.TaskCliError("The live Session controller is unavailable.", code="session_reset_unavailable")

    caller_session_id = cli._default_session_id_from_caller(cli.caller_context_from_env(invocation.caller_env))

    async def reset() -> dict:
        from core.internal_server import reset_conversation_status_code
        from vibe import internal_client

        language = getattr(getattr(turns.controller, "config", None), "language", "en") or "en"
        try:
            receipt = await cli._call_session_owner(
                turns,
                lambda owner: owner.reset_bot_conversation(
                    session_id, notice=t("error.conversationReset.divider", language), caller_session_id=caller_session_id,
                ),
                reset_conversation_status_code,
            )
        except internal_client.InternalServerUnavailable as exc:
            raise cli.TaskCliError(
                "The reset result could not be confirmed.", code="execution_unknown",
                hint="Inspect the Session history before retrying the reset.",
                details={"session_id": session_id},
            ) from exc
        result = receipt["body"]
        if not result["ok"]:
            code = result["code"]
            details = {"session_id": session_id, "controller_status_code": receipt["status_code"]}
            if code == "session_reset_own_turn":
                raise cli.TaskCliError(
                    "Cannot reset this Session from its own active Turn.", code=code,
                    hint=(
                        "Ask the user to reset it from the Web. Or, with the user's explicit confirmation "
                        "in this conversation, run the reset from another Session."
                    ),
                    details=details,
                )
            raise cli.TaskCliError(t(f"error.conversationReset.{code}", "en"), code=code, details=details)
        return cli._cli_payload(
            "session_reset", session_id=session_id, message_id=result["message_id"], reset_at=result["reset_at"],
        )

    return reset


def cmd_session_condense(args):
    from vibe import cli

    return cli._control_command("session.condense", args)


def _session_condense(args, invocation: _ServiceInvocation):
    """Only the caller's own conversation, and only from inside its running Turn."""
    from sqlalchemy import select

    from core.services import sessions as sessions_service
    from modules.agents.catalog import display_name_for_backend
    from storage.models import agent_sessions
    from vibe import cli

    help_command = "vibe session condense --help"
    session_id = cli._require_caller_session_id(
        cli.caller_context_from_env(invocation.caller_env), purpose="Condensing", help_command=help_command,
    )
    try:
        with invocation.stores.session_engine.connect() as conn:
            sessions_service.require_session_chat_access(conn, session_id)
            backend = conn.execute(select(agent_sessions.c.agent_backend).where(agent_sessions.c.id == session_id)).scalar_one()
    except LookupError as exc:
        raise _session_not_found(session_id) from exc
    if backend != "vibey":
        raise cli.TaskCliError(
            f"This works in Vibey conversations only. {display_name_for_backend(backend)} looks after its own context.",
            code="not_available", help_command=help_command,
        )
    turns = invocation.stores.session_turns

    async def condense() -> dict:
        agents = getattr(getattr(getattr(turns, "controller", None), "agent_service", None), "agents", {})
        agent = agents.get("vibey")
        if agent is None or (done := agent.condense(session_id)) is None:
            raise cli.TaskCliError("This works only inside a running Turn of this conversation.", code="not_running", help_command=help_command)
        return cli._cli_payload("session_condense", session_id=session_id, message=(
            "Asked for. It happens before your next step; if it fails, you go on as before." if done else "Nothing to do: this conversation is still short."))

    return condense


def _session_not_found(session_id: Optional[str]) -> TaskCliError:
    from vibe import cli

    return cli.TaskCliError(
        f"session '{session_id}' not found",
        code="session_not_found",
        details={"session_id": session_id},
    )


def _session_send_now_payload(session_id: str, controller_result: dict) -> dict:
    from vibe import cli

    raw_status_code = controller_result.get("status_code")
    try:
        status_code = int(raw_status_code)
    except (TypeError, ValueError):
        status_code = 500
    body = controller_result.get("body")
    result = dict(body) if isinstance(body, dict) else {}
    if not 200 <= status_code < 300 or result.get("ok") is False:
        code = str(result.get("code") or result.get("status") or "send_now_failed")
        detail = str(result.get("detail") or result.get("message") or code)
        raise cli.TaskCliError(
            detail,
            code=code,
            hint="The active turn and durable queue were left intact; retry or let the turn finish normally.",
            details={
                "session_id": session_id,
                "controller_status_code": status_code,
                "controller_response": result,
            },
        )
    return cli._cli_payload(
        "session_send_now",
        session_id=session_id,
        status=str(result.get("status") or "unknown"),
        result=result,
    )


def _queued_agent_run_id(row: dict) -> str | None:
    metadata = row.get("metadata")
    if not isinstance(metadata, dict):
        return None
    provenance = metadata.get("scheduled_provenance")
    if not isinstance(provenance, dict):
        return None
    platform_specific = provenance.get("platform_specific")
    if not isinstance(platform_specific, dict):
        return None
    if str(platform_specific.get("task_trigger_kind") or "").strip() != "agent_run":
        return None
    run_id = str(platform_specific.get("task_execution_id") or "").strip()
    return run_id or None


def _session_queue_row(row: dict, *, position: int) -> dict:
    return {
        "position": position,
        "id": str(row.get("id") or ""),
        "text": str(row.get("text") or ""),
        "created_at": row.get("created_at"),
        "author": row.get("author"),
        "source": row.get("source"),
        "run_id": _queued_agent_run_id(row),
        "requires_explicit_retry": row.get("requires_explicit_retry") is True,
        "retry_reason": row.get("retry_reason"),
        **({"waits_for_model": True} if row.get("waits_for_model") is True else {}),
    }


def cmd_session_queue_list(args):
    from core.scheduled_tasks import resolve_session_id_target
    from core.services import sessions as sessions_service
    from storage import message_deliveries
    from vibe import cli

    session_id = None
    try:
        session_id = cli._resolve_caller_session_id(
            args,
            help_command="vibe session queue list --help",
        )
        page_request = cli._page_request_from_args(
            args,
            help_command="vibe session queue list --help",
        )
        engine = cli._open_session_engine(read_only=True)
        with engine.connect() as conn:
            sessions_service.require_session_chat_access(conn, session_id)
            target = resolve_session_id_target(session_id, read_only=True)
            if target.session_key.platform != "avibe":
                raise cli.TaskCliError(
                    "queue inspection requires a Web/Workbench Agent Session",
                    code="session_queue_unsupported_target",
                    details={
                        "session_id": session_id,
                        "platform": target.session_key.platform,
                    },
                )
            result = message_deliveries.list_queued_page(
                conn,
                session_id,
                page_request=page_request,
            )
    except LookupError:
        cli._print_task_error(
            cli.TaskCliError(
                f"session '{session_id}' not found",
                code="session_not_found",
                details={"session_id": session_id},
            ),
            help_command="vibe session queue list --help",
        )
        return 1
    except Exception as exc:
        cli._print_task_error(exc, help_command="vibe session queue list --help")
        return 1

    cli._print_cli_payload(
        "session_queue",
        session_id=session_id,
        queued=[
            _session_queue_row(
                row,
                position=page_request.offset + index,
            )
            for index, row in enumerate(result.items, start=1)
        ],
        **cli._paginated_fields(
            result,
            command=["vibe", "session", "queue", "list", "--session-id", session_id],
        ),
    )
    return 0


def cmd_session_queue_remove(args):
    from vibe import cli

    return cli._control_command("session.queue.remove", args)


def _session_queue_remove(args, invocation: _ServiceInvocation):
    from core.scheduled_tasks import resolve_session_id_target
    from core.services import sessions as sessions_service
    from storage import message_deliveries
    from storage.background import run_update_event_transaction
    from vibe import cli

    session_id = None
    message_id = str(getattr(args, "message_id", "") or "").strip()
    try:
        session_id = cli._resolve_caller_session_id(
            args,
            help_command="vibe session queue remove --help",
            caller_env=invocation.caller_env,
        )
        with run_update_event_transaction(invocation.stores.session_engine) as conn:
            from storage.agent_session_rows import reserve_write_lock

            reserve_write_lock(conn)
            # Inside the writer transaction, before the row is retired: the
            # refusal and the delete decide on the same committed state.
            sessions_service.require_session_chat_access(conn, session_id)
            target = resolve_session_id_target(session_id)
            if target.session_key.platform != "avibe":
                raise cli.TaskCliError(
                    "queue removal requires a Web/Workbench Agent Session",
                    code="session_queue_unsupported_target",
                    details={
                        "session_id": session_id,
                        "platform": target.session_key.platform,
                    },
                )
            removed = message_deliveries.retire_queued_with_run(
                conn,
                session_id,
                message_id,
            )
            if removed:
                from storage.rooms import room_of

                room = room_of(message_deliveries.get_delivery(conn, message_id))
    except LookupError as exc:
        raise _session_not_found(session_id) from exc

    payload = cli._cli_payload(
        "session_queue_remove",
        session_id=session_id,
        message_id=message_id,
        removed=removed,
        status="removed" if removed else "not_found",
    )
    if not removed:
        return payload

    async def notify_live_ui() -> dict:
        # Best-effort and bounded, off the runtime-work executor, before the answer.
        await cli.asyncio.to_thread(cli._post_session_queue_updated_to_live_ui, room)
        return payload

    return notify_live_ui


#: The one model family a Direct Claude Code or Codex Session runs. A Hub menu may offer it others.
_NATIVE_BACKEND_VENDORS = {"claude": "anthropic", "codex": "openai"}
_VENDOR_FAMILY_LABELS = {"anthropic": "Claude", "openai": "GPT"}


def _remote_hub_agent_reader():
    """Model Hub's Agent payload from the running service, the read the Web route picker makes."""
    from vibe.model_hub_client import ModelHubRemoteService

    return ModelHubRemoteService().get_agent_sources


def _route_menu(backend: str, *, hub_agent_reader, help_command: str, provider: Optional[str] = None) -> dict:
    from vibe import api, cli

    menu = api.route_menu_options(backend, hub_agent_reader=hub_agent_reader, provider=provider)
    if not menu.get("ok"):
        raise cli.TaskCliError(
            menu.get("error") or "failed to load model options",
            code="agent_models_unavailable",
            details={"backend": backend},
            help_command=help_command,
        )
    return menu


def _session_route(payload: dict, agent_store) -> tuple[Any, str, dict]:
    """A Session's Agent, backend, and effective model/effort/speed, with where each value comes from."""
    from core.agent_session_context import session_model_settings

    agent_name = (payload.get("agent_name") or "").strip()
    agent = agent_store.get(agent_name) if agent_name else agent_store.get_default_agent()
    backend = (payload.get("agent_backend") or "").strip() or (agent.backend if agent else "")
    # Dispatch's own resolution: an explicitly pinned null is the Session's setting, not inheritance.
    model, effort, explicit = session_model_settings(
        payload,
        fallback_model=agent.model if agent else None,
        fallback_reasoning_effort=agent.reasoning_effort if agent else None,
    )
    current = {
        "model": model,
        "reasoning_effort": effort,
        "speed": "fast" if payload.get("speed") == "fast" else "standard",
        "from": {
            name: "session" if name in explicit or payload.get(name) else "agent"
            for name in ("model", "reasoning_effort")
        },
    }
    return agent, backend, current


def _route_applies_from(backend: str) -> str:
    """When a Session's model, effort, or speed change reaches a Turn that is already running.

    Vibey resolves its route again for every model request, so its running Turn takes the change at the next
    one. A native CLI is given its model when a Turn starts, so its running Turn keeps what it started with.
    """
    from vibe import cli

    return "next_request" if cli.is_builtin_backend(backend) else "next_turn"


def _session_turn_running(conn, session_id: str, payload: dict) -> bool:
    from sqlalchemy import select

    from storage.models import session_turns

    if str(payload.get("agent_status") or "") == "running":
        return True
    open_turn = conn.execute(
        select(session_turns.c.id)
        .where(session_turns.c.session_id == (payload.get("person_id") or str(session_id)))  # In a topic, its partner's.
        .where(session_turns.c.state != "terminal")
        .limit(1)
    ).first()
    return open_turn is not None


def _bot_session_refusal(conn, session_id: str, caller_env=None) -> Optional[TaskCliError]:
    """A Bot's model and voice are its user's: only the user (no calling Agent Session) or that Bot itself changes it.

    This guards against one Agent changing another's Bot by mistake; it is not a security boundary.
    """
    from storage.agent_session_rows import is_bot_session
    from vibe import cli

    if not is_bot_session(conn, session_id):
        return None
    caller_session_id = cli._default_session_id_from_caller(cli.caller_context_from_env(caller_env))
    if not caller_session_id or caller_session_id == str(session_id):
        return None
    return cli.TaskCliError(
        f"session '{session_id}' is a Bot's Session, and its model, effort, speed, and voice are its user's choice",
        code="bot_model_is_users",
        hint=(
            "Only the user or that Bot itself changes them. Ask the user, or message the Bot with "
            "`vibe send <bot> <<'MSG_END'`."
        ),
        details={"session_id": session_id},
    )


def _with_removed_entries(menu: dict) -> list[dict]:
    """A menu's entries plus, for a Direct menu, the rows removed from it.

    Removing takes a model off menus, not off a Session or Agent already on it, so checks of a stored or
    requested choice still find it; listing commands show ``menu["models"]`` alone.
    """
    from vibe import api

    entries = list(menu.get("models") or [])
    if menu.get("mode") == "hub" or not menu.get("backend"):
        return entries
    try:
        return entries + api.removed_menu_entries(str(menu["backend"]))
    except Exception:
        return entries


def _menu_entry(menu: dict, model: Optional[str]) -> Optional[dict]:
    from vibe import cli

    if not model:
        return None
    entry = next((entry for entry in menu.get("models") or [] if entry.get("value") == model), None)
    return entry or next((entry for entry in cli._with_removed_entries(menu) if entry.get("value") == model), None)


def _accepted_efforts(entry: Mapping[str, Any]) -> set[str]:
    """Offered reasoning efforts plus valid alias spellings that map to one."""
    offered = {
        effort
        for effort in (entry.get("reasoning_efforts") or ())
        if isinstance(effort, str) and effort
    }
    aliases = entry.get("effort_aliases")
    if isinstance(aliases, Mapping):
        offered.update(
            alias
            for alias, target in aliases.items()
            if isinstance(alias, str) and alias and isinstance(target, str) and target in offered
        )
    return offered


def _check_session_route(
    menu: dict,
    *,
    backend: str,
    current: dict,
    model: Optional[str],
    reasoning_effort: Optional[str],
    speed: Optional[str],
    menu_command: str,
    help_command: str,
) -> tuple[dict, list[str]]:
    """Check a requested model/effort/speed against a Session's menu; returns the writes and any notes.

    Mirrors the Web route picker: a model whose efforts no longer include the current one clears the effort
    (the Session then uses its Agent's default), and fast stays on across a model without a fast tier, which
    then runs at the standard tier. The menu decides what the Session can run. A Hub menu and Vibey's are
    authoritative; a Direct Claude Code or Codex catalog may lag a release, so a value it does not list is a
    warning, unless it is known to be another vendor's family.
    """
    from vibe import cli
    from vibe.models_dev_catalog import model_vendor

    authoritative = bool(menu.get("authoritative"))
    notes: list[str] = []
    writes: dict = {}
    target_model = current.get("model")
    if model:
        if cli._menu_entry(menu, model) is None:
            message = f"model '{model}' is not on this Session's {backend} menu"
            if authoritative:
                raise cli.TaskCliError(
                    message,
                    code="session_model_unavailable",
                    hint=f"Run `{menu_command}` to list the models it can switch to.",
                    details={"backend": backend, "model": model},
                    help_command=help_command,
                )
            expected_vendor = _NATIVE_BACKEND_VENDORS.get(backend)
            if expected_vendor and model_vendor(model) not in (None, expected_vendor):
                raise cli.TaskCliError(
                    f"a {cli.display_name_for_backend(backend)} Session runs only "
                    f"{_VENDOR_FAMILY_LABELS[expected_vendor]} models, not '{model}'",
                    code="model_family_unsupported",
                    hint=(
                        f"To use '{model}', start a new Session on an Agent that runs it (a Vibey Agent runs every "
                        "family) with a brief of the work so far, or switch this Session's Agent in the Web UI."
                    ),
                    details={"backend": backend, "model": model},
                    help_command=help_command,
                )
            notes.append(f"{message}; it may be a typo or newer than the catalog")
        writes["model"] = model
        target_model = model
    entry = cli._menu_entry(menu, target_model)
    allowed = list(entry.get("reasoning_efforts") or []) if entry else None
    accepted = _accepted_efforts(entry) if entry else None
    if reasoning_effort:
        if entry and entry.get("efforts_unstated"):
            notes.append(
                f"nobody states which reasoning efforts '{target_model}' takes; '{reasoning_effort}' is sent, "
                "and left out if the provider rejects it"
            )
        elif allowed is not None and accepted is not None and reasoning_effort not in accepted and (allowed or authoritative):
            message = (
                f"reasoning effort '{reasoning_effort}' is not offered for model '{target_model}'"
                + (f"; it offers {', '.join(allowed)}" if allowed else "; it takes none")
            )
            if authoritative:
                raise cli.TaskCliError(
                    message,
                    code="session_effort_unavailable",
                    hint=f"Run `{menu_command}` to list each model's efforts.",
                    details={"model": target_model, "reasoning_effort": reasoning_effort, "allowed": allowed},
                    help_command=help_command,
                )
            notes.append(message)
        writes["reasoning_effort"] = reasoning_effort
    elif (
        model and current.get("reasoning_effort") and accepted is not None and current["reasoning_effort"] not in accepted
        # Naming the same model again changes nothing about a level chosen for it.
        and not (model == current.get("model") and entry.get("efforts_unstated"))
    ):
        writes["reasoning_effort"] = None
        notes.append(
            f"reasoning effort '{current['reasoning_effort']}' is not offered for '{model}', so it was cleared and the "
            "Session uses its Agent's default; pass --reasoning-effort to choose one"
        )
    if speed == "fast":
        if not entry or not entry.get("fast"):
            offered = [item["value"] for item in menu.get("models") or [] if item.get("fast")]
            raise cli.TaskCliError(
                f"model '{target_model}' has no fast tier on this Session",
                code="fast_unavailable",
                hint=(
                    f"Fast is offered on: {', '.join(offered)}."
                    if offered
                    else "Fast mode needs a Model Hub route to an OpenAI or Anthropic model that has a fast tier."
                ),
                details={"model": target_model, "fast_models": offered},
                help_command=help_command,
            )
        if entry.get("fast") == "unconfirmed":
            notes.append(f"the last fast response on '{target_model}' did not confirm it ran at the fast tier")
    elif speed is None and model and current.get("speed") == "fast" and not (entry and entry.get("fast")):
        notes.append(f"'{model}' has no fast tier, so the Session runs at the standard tier until fast is available")
    if speed:
        writes["speed"] = "fast" if speed == "fast" else None
    return writes, notes


def cmd_session_models(args):
    from core.services import sessions as sessions_service
    from vibe import cli

    help_command = "vibe session models --help"
    session_id = None
    try:
        session_id = cli._resolve_caller_session_id(args, help_command=help_command)
        engine = cli._open_session_engine(read_only=True)
        with engine.connect() as conn:
            try:
                payload = sessions_service.get_active_session(conn, session_id)
            except LookupError as exc:
                raise _session_not_found(session_id) from exc
            turn_running = _session_turn_running(conn, session_id, payload)
            refusal = _bot_session_refusal(conn, session_id)
        _agent, backend, current = _session_route(payload, cli._agent_store(read_only=True))
        current["turn_running"] = turn_running
        menu = cli._route_menu(backend, hub_agent_reader=cli._remote_hub_agent_reader(), help_command=help_command)
        notes = [
            "Changes apply from the running Turn's next model request; there is no need to wait for it or stop it."
            if _route_applies_from(backend) == "next_request"
            else "Changes apply from the next Turn; a running Turn keeps its model, effort, and speed."
        ]
        if not menu.get("authoritative"):
            notes.append("This catalog may lag a release; a same-family model it does not list is accepted with a warning.")
            if expected_vendor := _NATIVE_BACKEND_VENDORS.get(backend):
                notes.append(
                    f"A {cli.display_name_for_backend(backend)} Session runs only "
                    f"{_VENDOR_FAMILY_LABELS[expected_vendor]} models; another family needs a new Session."
                )
        result = cli.page_sequence(menu.get("models") or [], cli._page_request_from_args(args, help_command=help_command))
        command = ["vibe", "session", "models"]
        cli._add_optional_arg(command, "--session-id", getattr(args, "session_id", None))
        cli._print_cli_payload(
            "session_models",
            session_id=session_id,
            agent=payload.get("agent_name") or (_agent.name if _agent else None),
            backend=backend,
            current=current,
            changeable=refusal is None,
            **({"reason": refusal.code, "hint": refusal.hint} if refusal else {}),
            models=list(result.items),
            source=menu.get("source"),
            live=bool(menu.get("live")),
            notes=notes,
            **cli._paginated_fields(result, command=command),
        )
        return 0
    except Exception as exc:
        cli._print_task_error(exc, help_command=help_command)
        return 1


def cmd_session_update(args):
    from vibe import cli

    if getattr(args, "title", None) == "-":
        try:
            args.title = cli._read_utf8_input("-", flag="--title").strip()
            if not args.title:
                raise cli.TaskCliError("The title is empty on stdin; pass --title '' to clear it.", code="empty_title")
        except (OSError, cli.TaskCliError) as exc:
            cli._print_task_error(exc, help_command="vibe session update --help")
            return 1
    return cli._control_command("session.update", args)


def _session_update(args, invocation: _ServiceInvocation):
    from core.services import sessions as sessions_service
    from storage.agent_session_rows import is_partner_topic, reserve_write_lock
    from storage.workbench_sessions_service import update_from_agent
    from vibe import cli

    session_id = None
    try:
        if_untitled = bool(getattr(args, "if_untitled", False))
        model = (getattr(args, "model", None) or "").strip() or None
        reasoning_effort = (getattr(args, "reasoning_effort", None) or "").strip() or None
        speed = getattr(args, "speed", None) or None
        route_requested = bool(model or reasoning_effort or speed)
        if if_untitled and (
            getattr(args, "title", None) is None
            or getattr(args, "visibility", None) is not None
            or getattr(args, "scope_id", None) is not None
            or route_requested
        ):
            raise cli.TaskCliError(
                "--if-untitled applies only to --title",
                code="invalid_arguments",
                hint="Pass --title with --if-untitled, and change other fields in a separate call.",
                help_command="vibe session update --help",
            )
        updates = {}
        if getattr(args, "title", None) is not None:
            updates["title"] = args.title
        if getattr(args, "visibility", None) is not None:
            updates["visibility"] = args.visibility
        raw_scope_id = getattr(args, "scope_id", None)
        if raw_scope_id is not None:
            cleaned_scope_id = str(raw_scope_id).strip()
            updates["scope_id"] = (
                None
                if cleaned_scope_id.lower() == "none"
                else cli._validate_existing_scope_id(
                    cleaned_scope_id,
                    help_command="vibe session update --help",
                ).session_scope
            )
        if not updates and not route_requested:
            raise cli.TaskCliError(
                "no update field supplied",
                code="missing_session_update",
                hint="Pass --title, --visible, --hidden, --scope-id, --model, --reasoning-effort, or --speed.",
                help_command="vibe session update --help",
            )
        session_id = cli._resolve_caller_session_id(
            args,
            help_command="vibe session update --help",
            caller_env=invocation.caller_env,
        )
        if is_partner_topic(session_id):
            now = []
            if "title" in updates:
                guard = " --if-untitled" if if_untitled else ""
                now.append(f"title {session_id} {cli.shlex.quote(updates['title'].strip() or 'short title')}{guard}")
            if "scope_id" in updates:
                now.append(f"move {session_id} {'--project NAME' if updates['scope_id'] else '--no-project'}")
            if "visibility" in updates:
                now.append(f"{'restore' if updates['visibility'] == 'foreground' else 'end'} {session_id}")
            raise cli.TaskCliError(
                f"{session_id} is a topic, not a Session", code="use_vibe_topic", help_command="vibe topic --help",
                hint="This is now: " + "; ".join(f"vibe topic {command}" for command in now) if now
                else "It has no model, effort or speed of its own: those of the Bot who answers there count in all its topics.",
            )
        route_menu = None
        route_backend = ""
        if route_requested:
            if speed not in (None, *cli.SESSION_SPEED_CHOICES):
                raise cli.TaskCliError(
                    f"invalid --speed '{speed}'",
                    code="invalid_arguments",
                    hint="Pass --speed fast or --speed standard.",
                    help_command="vibe session update --help",
                )
            # The menu is read before the write transaction, which must stay short;
            # the write below checks the request again against the row it updates.
            with invocation.stores.session_engine.connect() as conn:
                route_session = sessions_service.get_active_session(conn, session_id)
                refusal = _bot_session_refusal(conn, session_id, invocation.caller_env)
                if refusal is not None:
                    raise refusal
                _agent, route_backend, _current = _session_route(route_session, invocation.stores.agent_store)
            route_menu = cli._route_menu(
                route_backend,
                hub_agent_reader=invocation.stores.hub_agent_reader,
                help_command="vibe session update --help",
            )
        with invocation.stores.session_engine.begin() as conn:
            # Hold the write lock from before the read, so a rename committed by the
            # Web UI cannot land between the --if-untitled check and this write.
            reserve_write_lock(conn)
            # Validate first so an archived/missing id is a clean not-found rather
            # than silently writing a title onto a soft-deleted row.
            previous_session = sessions_service.get_active_session(conn, session_id)
            route_fields: dict = {}
            if route_menu is not None:
                _agent, backend, current = _session_route(previous_session, invocation.stores.agent_store)
                if backend != route_backend:
                    raise cli.TaskCliError(
                        f"session '{session_id}' moved to another backend while this update was checked",
                        code="session_route_changed",
                        hint="Run `vibe session models` again and retry.",
                        help_command="vibe session update --help",
                    )
                writes, notes = cli._check_session_route(
                    route_menu,
                    backend=backend,
                    current=current,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    speed=speed,
                    menu_command=f"vibe session models --session-id {session_id}",
                    help_command="vibe session update --help",
                )
                updates.update(writes)
                route_fields = {
                    "applies_from": _route_applies_from(backend),
                    "turn_running": _session_turn_running(conn, session_id, previous_session),
                }
                if notes:
                    route_fields["notes"] = notes
            if "scope_id" in updates:
                caller = cli._default_session_id_from_caller(cli.caller_context_from_env(invocation.caller_env))
                updates["move_actor"] = f"agent:{caller}" if caller else "person"
            payload, updated = update_from_agent(conn, previous_session, if_untitled=if_untitled, **updates)
    except LookupError as exc:
        raise _session_not_found(session_id) from exc
    response = cli._cli_payload(
        "agent_session",
        updated=updated,
        session=cli._session_row(payload, brief=False),
        **route_fields,
    )
    if not updated:
        return response

    async def notify_live_ui() -> dict:
        # The DB write is committed above; ping a running UI so the rename shows
        # live (best-effort, bounded, off the executor; never affects the result).
        await cli.asyncio.to_thread(
            cli._post_session_activity_to_live_ui,
            session_id,
            previous_scope_id=previous_session.get("scope_id"),
            previous_visibility=previous_session.get("visibility"),
        )
        return response

    return notify_live_ui
