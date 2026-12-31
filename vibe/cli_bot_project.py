"""``vibe bot``, ``vibe project``, and ``vibe model-requests`` subcommand handlers.

Shared CLI helpers and test-patchable seams are resolved dynamically through
``vibe.cli`` so monkeypatches on ``vibe.cli`` stay effective and ``vibe.cli``
imports lazily without startup-latency regression.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping


def _bot_cli_payload(bot) -> dict:
    return {**bot.to_payload(), "directory": str(bot.directory)}


def _bot_cli_error(exc: Exception, *, help_command: str) -> int:
    from core.bots import BotError
    from vibe import cli

    if isinstance(exc, BotError):
        exc = cli.TaskCliError(str(exc), code=exc.code, help_command=help_command, details=exc.details or None)
    cli._print_task_error(exc, help_command=help_command)
    return 1


def _bot_avatar_arg(args, *, help_command: str):
    """``--emoji`` with ``--hue``, ``--clear-avatar``, or nothing (``...``)."""
    from vibe import cli

    emoji = (getattr(args, "emoji", None) or "").strip()
    hue = getattr(args, "hue", None)
    if getattr(args, "clear_avatar", False):
        return None
    if not emoji and hue is None:
        return ...
    if not emoji or hue is None:
        raise cli.TaskCliError(
            "--emoji and --hue go together",
            code="bot_avatar_invalid",
            hint="Pass one emoji and a hue from 0 to 359, for example --emoji '🛡️' --hue 210.",
            help_command=help_command,
        )
    return {"emoji": emoji, "hue": hue}


def cmd_bot_list(args):
    from core.bots import BotService
    from vibe import cli

    try:
        page_request = cli._page_request_from_args(args, help_command="vibe bot list --help")
        with BotService() as service:
            service.ensure_main_bot()
            bots = service.list_bots()
        result = cli.page_sequence(bots, page_request)
        cli._print_cli_payload(
            "bots",
            bots=[_bot_cli_payload(bot) for bot in result.items],
            **cli._paginated_fields(result, command=["vibe", "bot", "list"]),
        )
        return 0
    except Exception as exc:
        return _bot_cli_error(exc, help_command="vibe bot list --help")


def cmd_bot_show(args):
    from core.bots import MAIN_BOT_HANDLE, BotService
    from vibe import cli

    try:
        with BotService() as service:
            bot = service.ensure_main_bot() if args.handle == MAIN_BOT_HANDLE else service.get_bot(args.handle)
        cli._print_cli_payload("bot", bot=_bot_cli_payload(bot))
        return 0
    except Exception as exc:
        return _bot_cli_error(exc, help_command="vibe bot show --help")


def cmd_bot_create(args):
    from core.bots import BotService
    from vibe import cli

    help_command = "vibe bot create --help"
    try:
        avatar = _bot_avatar_arg(args, help_command=help_command)
        with BotService() as service:
            bot = service.create_bot(
                display_name=args.name,
                handle=args.handle,
                role=args.role,
                avatar=None if avatar is ... else avatar,
                model=args.model,
                reasoning_effort=args.reasoning_effort,
            )
        cli._print_cli_payload("bot", bot=_bot_cli_payload(bot))
        return 0
    except Exception as exc:
        return _bot_cli_error(exc, help_command=help_command)


def cmd_bot_set(args):
    from core.bots import BotService
    from vibe import cli

    help_command = "vibe bot set --help"
    try:
        avatar = _bot_avatar_arg(args, help_command=help_command)
        with BotService() as service:
            bot = service.set_bot(args.agent, display_name=args.name, avatar=None if avatar is ... else avatar)
        cli._print_cli_payload("bot", bot=_bot_cli_payload(bot))
        return 0
    except Exception as exc:
        return _bot_cli_error(exc, help_command=help_command)


def cmd_bot_update(args):
    from core.bots import BotService
    from vibe import cli

    help_command = "vibe bot update --help"
    try:
        fields: dict = {}
        if args.name is not None:
            fields["display_name"] = args.name
        avatar = _bot_avatar_arg(args, help_command=help_command)
        if avatar is not ...:
            fields["avatar"] = avatar
        if args.voice is not None:
            fields["voice"] = None if args.voice == "default" else args.voice
        if not fields:
            raise cli.TaskCliError(
                "no Bot fields were changed",
                code="no_bot_changes",
                hint="Pass --name, --emoji with --hue, --clear-avatar, or --voice. The handle never changes.",
                help_command=help_command,
            )
        with BotService() as service:
            caller = cli.caller_context_from_env()
            if caller and "voice" in fields:
                from vibe.cli_session import _bot_session_refusal

                with service.engine.connect() as conn:
                    if refusal := _bot_session_refusal(conn, service.get_bot(args.handle).session_id):
                        raise refusal
            bot = service.update_bot(args.handle, caller_session_id=caller.session_id if caller else None, **fields)
        cli._print_cli_payload("bot", bot=_bot_cli_payload(bot))
        return 0
    except Exception as exc:
        return _bot_cli_error(exc, help_command=help_command)


def _removal_message(counts: Mapping[str, int]) -> dict[str, str]:
    """What the removal stopped, in words; a part with nothing in it is left out."""

    def parts(*pairs: tuple[int, str]) -> str:
        return " and ".join(f"{number} {noun}{'' if number == 1 else noun_plural(noun)}" for number, noun in pairs if number)

    def noun_plural(noun: str) -> str:
        return "es" if noun == "Watch" else "s"

    stopped = counts["stopped_commands"]
    sentences = []
    if paused := parts((counts["tasks"], "Task"), (counts["watches"] - stopped, "Watch")):
        sentences.append(f"Paused with it: {paused}.")
    if stopped == 1:
        sentences.append("1 running command is being stopped and will not start again.")
    elif stopped:
        sentences.append(f"{stopped} running commands are being stopped and will not start again.")
    if rooms := parts((counts["groups"], "group"), (counts["direct"], "direct chat")):
        sentences.append(f"No one answers any more in {rooms}.")
    return {"message": " ".join(sentences)} if sentences else {}


def cmd_bot_remove(args):
    from core.bots import BotService
    from vibe import cli

    try:
        with BotService() as service:
            bot = service.remove_bot(args.handle)
        cli._print_cli_payload(
            "bot_removed",
            handle=bot.handle,
            agent_name=bot.agent.name,
            session_id=bot.session_id,
            directory=str(bot.directory),
            counts=bot.removal_counts,
            **_removal_message(bot.removal_counts),
        )
        return 0
    except Exception as exc:
        return _bot_cli_error(exc, help_command="vibe bot remove --help")


def _project_cli_payload(project: Mapping[str, Any], *, recent_sessions: Any = None) -> dict[str, Any]:
    payload = {
        "id": project.get("id"),
        "name": project.get("display_name") or project.get("id"),
        "path": project.get("folder_path") or "",
        "description": project.get("description") or "",
        "enabled": not bool(project.get("archived")),
    }
    if recent_sessions is not None:
        payload["recent_sessions"] = recent_sessions
    return payload


def cmd_project_list(args):
    from core.managed_skills import CATALOG_PAGE_SIZE
    from core.system_prompt_injection import project_catalog_page
    from storage import projects_service
    from vibe import cli

    try:
        page_request = cli._page_request_from_args(args, help_command="vibe project list --help")
        with cli._projects_cli_engine(read_only=True).connect() as conn:
            projects = projects_service.list_projects(
                conn, creation_order=True, authorization_context=None
            )
        page_size = page_request.limit or CATALOG_PAGE_SIZE
        items, next_page = project_catalog_page(
            projects,
            page_request.page,
            page_size=page_size,
        )
        payload = {
            "projects": [_project_cli_payload(project) for project in items],
            "pagination": {
                "page": page_request.page,
                "returned": len(items),
                "has_more": next_page is not None,
                "next_page": next_page,
            },
        }
        if next_page is not None:
            payload["next_page"] = next_page
        cli._print_cli_payload("projects", **payload)
        return 0
    except Exception as exc:
        cli._print_task_error(exc)
        return 1


def cmd_project_show(args):
    from storage import projects_service, workbench_sessions_service
    from vibe import cli

    try:
        with cli._projects_cli_engine(read_only=True).connect() as conn:
            target = projects_service.resolve_project_target(
                conn, args.name, active_only=False, require_workdir=False
            )
            project = projects_service.get_project(conn, target["id"], authorization_context=None)
            sessions = workbench_sessions_service.list_project_sessions_for_cli(
                conn,
                scope_id=project["scope_id"],
                status="active",
                limit=10,
                authorization_context=None,
            )
        cli._print_cli_payload("project", project=_project_cli_payload(project, recent_sessions=sessions))
        return 0
    except Exception as exc:
        cli._print_task_error(exc)
        return 1


def cmd_project_create(args):
    from storage import projects_service
    from vibe import cli

    try:
        name = " ".join(str(args.name or "").split())
        if not name:
            raise cli.TaskCliError("project name is required", code="project_name_required")
        raw_path = getattr(args, "path", None)
        if raw_path:
            folder = Path(raw_path).expanduser().resolve()
            if not folder.is_dir():
                raise cli.TaskCliError(
                    f"project path is not an existing directory: {folder}", code="project_path_not_found"
                )
        else:
            root = (
                Path(cli.os.environ.get("AVIBE_PROJECTS_DIR") or (Path.home() / "Projects")).expanduser().resolve()
            )
            folder = root / name
            folder.mkdir(parents=True, exist_ok=False)
        description = getattr(args, "description", None)
        with cli._projects_cli_engine().begin() as conn:
            project = projects_service.create_project(
                conn,
                str(folder),
                display_name=name,
                description=description if description is not None else projects_service._UNSET,
                authorization_context=None,
            )
        cli._print_cli_payload("project", project=_project_cli_payload(project))
        return 0
    except FileExistsError as exc:
        cli._print_task_error(
            cli.TaskCliError(f"project path already exists: {exc.filename}", code="project_path_exists")
        )
        return 1
    except Exception as exc:
        cli._print_task_error(exc)
        return 1


def cmd_project_update(args):
    from storage import projects_service
    from vibe import cli

    try:
        kwargs: dict[str, Any] = {}
        if getattr(args, "new_name", None) is not None:
            kwargs["display_name"] = args.new_name
        if getattr(args, "path", None) is not None:
            kwargs["folder_path"] = args.path
        if hasattr(args, "description"):
            kwargs["description"] = args.description
        if not kwargs:
            raise cli.TaskCliError("at least one project field is required", code="project_update_empty")
        with cli._projects_cli_engine().begin() as conn:
            target = projects_service.resolve_project_target(
                conn, args.name, active_only=False, require_workdir=False
            )
            project = projects_service.update_project(conn, target["id"], authorization_context=None, **kwargs)
        cli._print_cli_payload("project", project=_project_cli_payload(project))
        return 0
    except Exception as exc:
        cli._print_task_error(exc)
        return 1


def _model_request_store():
    from core.agent_core.ai.request_artifacts import RequestArtifactStore
    from vibe import cli

    return RequestArtifactStore(cli.paths.get_model_request_artifacts_dir())


def _model_request_summary(meta: dict) -> dict:
    """One kept model request, by its typed facts: never a body, header value it did not allow, or error message."""

    request = meta.get("request") if isinstance(meta.get("request"), dict) else {}
    outcome = meta.get("outcome") if isinstance(meta.get("outcome"), dict) else {}
    return {
        "id": meta.get("id"),
        "state": meta.get("state"),
        "created_at": meta.get("created_at"),
        "finished_at": meta.get("finished_at"),
        "session_id": meta.get("session_id"),
        "turn_id": meta.get("turn_id"),
        "protocol": request.get("protocol"),
        "provider": request.get("provider"),
        "model": request.get("model"),
        "source_id": request.get("source_id"),
        "outcome": outcome.get("kind"),
        "error_kind": outcome.get("error_kind"),
        "http_status": outcome.get("http_status"),
        "request_bytes": request.get("body_bytes"),
        "size_bytes": meta.get("size_bytes"),
    }


def _model_request_error(exc: Exception, *, help_command: str) -> int:
    from core.agent_core.ai.request_artifacts import ArtifactStoreError
    from vibe import cli

    if isinstance(exc, ArtifactStoreError):
        exc = cli.TaskCliError(str(exc), code="model_request_unavailable", help_command=help_command)
    cli._print_task_error(exc, help_command=help_command)
    return 1


def cmd_model_requests_list(args):
    from vibe import cli

    help_command = "vibe model-requests list --help"
    try:
        page_request = cli._page_request_from_args(args, help_command=help_command)
        store = _model_request_store()
        entries = store.entries()
        if getattr(args, "session_id", None):
            entries = [meta for meta in entries if meta.get("session_id") == args.session_id]
        if getattr(args, "state", None):
            entries = [meta for meta in entries if meta.get("state") == args.state]
        result = cli.page_sequence(entries, page_request)
        command = ["vibe", "model-requests", "list"]
        cli._add_optional_arg(command, "--session-id", getattr(args, "session_id", None))
        cli._add_optional_arg(command, "--state", getattr(args, "state", None))
        cli._print_cli_payload(
            "model_requests",
            directory=str(store.root),
            model_requests=[_model_request_summary(meta) for meta in result.items],
            **cli._paginated_fields(result, command=command),
        )
        return 0
    except Exception as exc:
        return _model_request_error(exc, help_command=help_command)


def cmd_model_requests_show(args):
    from vibe import cli

    help_command = "vibe model-requests show --help"
    try:
        from core.agent_core.ai.request_artifacts import META_FILE, REQUEST_FILE, RESPONSE_FILE

        store = _model_request_store()
        meta = store.meta(args.request_id)
        meta["state"] = store.state(meta)
        directory = store.path(args.request_id)
        files = {
            name: (directory / name).stat().st_size
            for name in (REQUEST_FILE, RESPONSE_FILE, META_FILE)
            if (directory / name).is_file()
        }
        cli._print_cli_payload("model_request", model_request=meta, directory=str(directory), files=files)
        return 0
    except Exception as exc:
        return _model_request_error(exc, help_command=help_command)


def cmd_model_requests_export(args):
    from vibe import cli

    help_command = "vibe model-requests export --help"
    try:
        store = _model_request_store()
        target = store.export(args.request_id, Path(args.to))
        cli._print_cli_payload(
            "model_request_export",
            id=args.request_id,
            path=str(target),
            files=sorted(path.name for path in target.iterdir()),
        )
        return 0
    except FileExistsError:
        error = cli.TaskCliError(
            f"{Path(args.to).expanduser() / args.request_id} already exists",
            code="model_request_export_exists",
            hint="Export into another directory, or remove the earlier export first.",
            help_command=help_command,
        )
        return _model_request_error(error, help_command=help_command)
    except Exception as exc:
        return _model_request_error(exc, help_command=help_command)
