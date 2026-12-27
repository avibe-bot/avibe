"""``vibe show`` subcommand handlers and Show Page CLI helpers.

Shared CLI helpers and test-patchable seams are resolved dynamically through
``vibe.cli`` so monkeypatches on ``vibe.cli`` stay effective and ``vibe.cli``
imports lazily without startup-latency regression.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
from typing import TYPE_CHECKING, Mapping
from uuid import uuid4

from storage.pagination import page_sequence

if TYPE_CHECKING:
    from vibe.cli import _LocalShowEventsTarget


def _whose_page(session_id: str) -> dict:
    """A partner has many pages: that of a topic says which topic, by its name. The caller was asked for its right before."""
    from storage import rooms
    from storage.models import agent_sessions

    store = _load_show_page_store(read_only=True)
    try:
        with store.engine.connect() as conn:
            topic = rooms.place(conn, session_id).topic
            title = agent_sessions.select().with_only_columns(agent_sessions.c.title).where(agent_sessions.c.id == topic)
            return {"topic": conn.scalar(title)} if topic else {}
    finally:
        store.close()


def _show_page_result(
    page,
    *,
    kind: str = "show_page",
    message: str,
    previous_payload: dict | None = None,
    extra: dict | None = None,
    include_annotation_guidance: bool = False,
) -> dict:
    from vibe import cli
    from core.show_pages import show_page_payload

    payload = cli._cli_payload(kind, **show_page_payload(page), **_whose_page(page.session_id), message=message)
    if previous_payload:
        payload.update(previous_payload)
    if extra:
        payload.update(extra)
    payload["next_actions"] = _show_page_next_actions(
        payload,
        include_annotation_guidance=include_annotation_guidance,
    )
    return payload


def _show_page_next_actions(payload: dict, *, include_annotation_guidance: bool = False) -> list[str]:
    session_id = payload.get("session_id") or "<session-id>"
    visibility = payload.get("visibility")
    actions = [
        f"Use this local workspace internally: {payload.get('path')}",
        "Do not send implementation details such as local paths to the user unless they ask for them.",
    ]
    active_url = payload.get("active_url")
    if active_url:
        actions.append(f"Send this URL to the user: {active_url}")
    elif visibility == "offline":
        actions.append(f"Bring the page online again with: vibe show update --session-id {session_id} --visibility private")
    elif not payload.get("url_guidance"):
        actions.append("No active URL is available right now.")
    actions.append("Treat the Show Page as the primary collaboration surface; put meaningful updates there first.")
    actions.append("Use visual thinking: diagrams, timelines, maps, comparisons, dashboards, or small prototypes when they help.")
    actions.append("To update the page later, edit src/App.tsx or api/*.ts; the private page hot-reloads when open.")
    if include_annotation_guidance:
        actions.append("Annotations: users can mark up this page; see vibe show marks / reply / annotate.")
    actions.append("For more options, run: vibe show --help")
    return actions


def _print_show_page_error(exc: Exception) -> None:
    from vibe import cli
    code = getattr(exc, "code", "show_page_failed")
    payload = {
        "schema_version": 1,
        "ok": False,
        "kind": "error",
        "code": code,
        "error": str(exc),
        "help_command": getattr(exc, "help_command", None) or "vibe show --help",
    }
    hint = getattr(exc, "hint", None)
    if hint:
        payload["hint"] = hint
    details = getattr(exc, "details", None)
    if details:
        payload["details"] = details
    print(cli._json_text(payload, stream=sys.stderr), file=sys.stderr)


def _load_show_page_store(*, read_only: bool = False):
    from vibe import cli
    from core.show_pages import ShowPageStore

    if read_only:
        cli._ensure_cli_sqlite_state()
        return ShowPageStore(read_only=True)
    return ShowPageStore()


def _show_page_row(page_payload: Mapping[str, object]) -> dict:
    """One Show Page as ``vibe show list`` prints it.

    The row names the page, its visibility, the URL to share, and the workspace to
    edit. ``vibe show status`` prints the rest: the private and public URLs behind
    ``active_url``, access revision, share id, icon token, and history.
    """
    from vibe import cli

    return cli._present_fields(
        {key: page_payload.get(key) for key in ("session_id", "visibility", "active_url", "path", "updated_at")}
    )


def cmd_show_list(args):
    from vibe import cli
    from core.show_pages import avibe_cloud_connect_guidance, show_page_payload

    store = _load_show_page_store(read_only=True)
    try:
        scope = cli._resolve_session_list_scope(args, help_command="vibe show list --help")
        page_request = cli._page_request_from_args(args, help_command="vibe show list --help")
        updated_after = cli._parse_cli_time_filter(
            getattr(args, "updated_after", None),
            field_name="--updated-after",
            help_command="vibe show list --help",
        )
        updated_before = cli._parse_cli_time_filter(
            getattr(args, "updated_before", None),
            field_name="--updated-before",
            help_command="vibe show list --help",
        )
        result = store.list_page(
            visibility=getattr(args, "visibility", None),
            session_id=scope.session_id,
            updated_after=updated_after,
            updated_before=updated_before,
            query=getattr(args, "query", None),
            page_request=page_request,
        )
        command = ["vibe", "show", "list", *scope.command_args()]
        cli._add_optional_arg(command, "--visibility", getattr(args, "visibility", None))
        cli._add_optional_arg(command, "--updated-after", updated_after)
        cli._add_optional_arg(command, "--updated-before", updated_before)
        cli._add_optional_arg(command, "--q", getattr(args, "query", None))
        # Without a reachable URL every row lacks ``active_url`` for the same reason, so
        # the guidance is said once, and only then.
        url_guidance = avibe_cloud_connect_guidance()
        cli._print_cli_payload(
            "show_pages",
            **scope.payload(),
            count=len(result.items),
            **({"visibility": args.visibility} if getattr(args, "visibility", None) else {}),
            pages=[_show_page_row(show_page_payload(page)) for page in result.items],
            **cli._paginated_fields(result, command=command),
            **({"url_guidance": url_guidance} if url_guidance else {}),
        )
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        store.close()


def _show_workspace_result(page, page_dir: Path, *, title: str | None = None) -> dict:
    from vibe import cli
    from core.show_runtime import ShowRuntimeContext

    cli._prewarm_show_page_session_best_effort(page.session_id, context=ShowRuntimeContext.PRIVATE.value)
    payload = _show_page_result(
        page,
        message=f"Show Page workspace is ready at {page_dir}.",
        extra={"title": title} if title is not None else None,
        include_annotation_guidance=True,
    )
    if title is not None:
        payload["next_actions"].insert(
            0, f"Use --session-id {page.session_id} in later vibe show commands for this page.",
        )
    return payload


def cmd_show_new(args):
    from core.scheduled_tasks import resolve_session_id_target
    from core.services import sessions as sessions_service
    from core.show_pages import ensure_show_page_dir, show_page_dir
    from storage.db import sqlite_engine_scope
    from vibe import cli
    from vibe.cli_agent import _reserve_cli_session

    help_command = "vibe show new --help"
    reserved_session_id = None
    try:
        title = _read_cli_text_argument(
            value=args.title, file_path=None, field_name="--title", help_command=help_command,
        )
        caller = cli.caller_context_from_env()
        if caller is None:
            raise cli.TaskCliError(
                "Run vibe show new from an Avibe Agent shell.",
                code="missing_caller_session",
                help_command=help_command,
            )
        cli._ensure_cli_sqlite_state()
        target = cli._require_cli_turn_authority(caller.session_id, help_command=help_command)
        if not target.session_id:
            raise cli.TaskCliError(
                "The caller session could not be found.",
                code="session_not_found",
                help_command=help_command,
            )
        source = resolve_session_id_target(target.session_id, read_only=True)
        agent = cli._resolve_agent_for_target(
            agent_name=None, session_id=source.session_id, session_key="", help_command=help_command,
        )
        if agent is None:
            raise cli.TaskCliError(
                "The caller session has no assigned Agent.",
                code="missing_agent",
                help_command=help_command,
            )
        authorization = cli.caller_resource_user_context(caller)
        session_id = _reserve_cli_session(
            agent=agent,
            scope_key=source.scope_id if source.session_key.scope_type == "project" else None,
            workdir=source.workdir,
            visibility="background",
            metadata={"show_host": {"created_by": source.session_id}},
            authorization_context=authorization,
        )
        reserved_session_id = session_id
        with sqlite_engine_scope(cli.paths.get_sqlite_state_path()) as engine:
            with engine.begin() as conn:
                sessions_service.update_session(
                    conn, session_id, title=title, title_source="agent", authorization_context=authorization,
                )

        # Write the scaffold before publishing a page row, so a filesystem
        # failure leaves only a reservation to release.
        page_dir = ensure_show_page_dir(session_id)
        store = _load_show_page_store()
        try:
            page, _ = store.ensure_active(session_id, user_context=authorization)
            reserved_session_id = None
        finally:
            store.close()
        cli._print_json(_show_workspace_result(page, page_dir, title=title))
        return 0
    except Exception as exc:
        if reserved_session_id and cli._release_cli_session_reservation(
            reserved_session_id, reason="Show Page creation failed",
        ):
            workspace = show_page_dir(reserved_session_id)
            try:
                shutil.rmtree(workspace)
            except FileNotFoundError:
                pass
            except OSError:
                cli.logger.exception("Could not remove the incomplete Show Page workspace %s", workspace)
        _print_show_page_error(exc)
        return 1


def _show_session_id(args, *, help_command: str) -> str:
    """Whose page a command works on: a Session, or a topic of the partner."""
    from vibe import cli
    from core.show_pages import require_show_page_room

    topic = (getattr(args, "topic", None) or "").strip()
    session_id = topic or cli._resolve_caller_session_id(args, help_command=help_command)
    store = _load_show_page_store(read_only=True)
    try:
        with store.engine.connect() as conn:
            caller = cli._default_session_id_from_caller(cli.caller_context_from_env())
            require_show_page_room(conn, session_id, caller=caller, topic=bool(topic))
    finally:
        store.close()
    return session_id


def cmd_show_path(args):
    from vibe import cli
    from core.show_pages import ensure_show_page_dir

    store = _load_show_page_store()
    try:
        session_id = _show_session_id(args, help_command="vibe show path --help")
        page = store.ensure(session_id, require_session=True)
        page_dir = ensure_show_page_dir(session_id)
        cli._print_json(_show_workspace_result(page, page_dir))
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        store.close()


def _prewarm_show_page_session_best_effort(
    session_id: str,
    *,
    context: str,
) -> None:
    from vibe import cli
    if _request_show_page_prewarm_best_effort(session_id, context=context) is None:
        cli.logger.debug("Show Page session prewarm skipped for %s", session_id)


def cmd_show_status(args):
    from vibe import cli
    from core.show_git import show_history_status

    store = _load_show_page_store(read_only=True)
    try:
        session_id = _show_session_id(args, help_command="vibe show status --help")
        page = store.get(session_id)
        if page is None:
            raise cli.TaskCliError(
                "No Show Page exists for this session.",
                code="show_page_not_found",
                hint=f"Run `vibe show path --session-id {session_id}` to create the workspace.",
                help_command="vibe show path --help",
                details={"session_id": session_id},
            )
        if getattr(args, "brief", False):
            from core.show_pages import show_page_payload

            cli._print_json(cli._cli_payload("show_page", **_show_page_row(show_page_payload(page))))
            return 0
        payload = _show_page_result(
            page,
            message=f"Show Page is {page.visibility}.",
            extra={
                "history": show_history_status(session_id),
                    },
        )
        cli._print_json(payload)
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        store.close()


def cmd_show_update(args):
    from vibe import cli
    from core.show_pages import public_url, show_page_payload
    from core.show_runtime import ShowRuntimeContext

    store = _load_show_page_store()
    try:
        extra: dict = {}
        session_id = _show_session_id(args, help_command="vibe show update --help")

        if getattr(args, "rotate_share", False):
            updated, previous_share_id = store.rotate_share(session_id)
            extra = {
                **extra,
                "previous_public_url": public_url(previous_share_id),
                "previous_share_id": previous_share_id,
                "message_detail": "Previous public share URL was revoked.",
            }
            message = "Public share link rotated."
        elif getattr(args, "share_id", None) is not None:
            # ``is not None`` so an explicit empty --share-id reaches
            # validate_share_id (a clear missing_share_id) instead of falling
            # through to a confusing visibility error.
            updated, previous_share_id = store.set_share_id(session_id, args.share_id)
            extra = {
                **extra,
                "previous_share_id": previous_share_id,
            }
            if previous_share_id and previous_share_id != updated.share_id:
                extra["previous_public_url"] = public_url(previous_share_id)
                extra["message_detail"] = "Previous public share URL was revoked."
            message = "Custom public link set."
        else:
            # Read the prior state for the transition message WITHOUT creating a
            # page first: update_visibility owns the archived guard + ensure, so
            # an archived/terminal session is rejected before any row (and its
            # /show/ route) is materialized. rotate_share / set_share_id guard
            # themselves the same way, so neither needs a pre-ensure either.
            existing = store.get(session_id)
            previous = show_page_payload(existing) if existing else None
            previous_visibility = existing.visibility if existing else "private"
            updated = store.update_visibility(session_id, args.visibility)
            message = f"Show Page is now {updated.visibility}."
            if previous_visibility == "private" and updated.visibility == "public":
                extra["previous_private_url"] = previous["private_url"] if previous else None
            elif previous_visibility == "public" and updated.visibility == "private":
                extra["previous_public_url"] = previous["public_url"] if previous else None
            elif updated.visibility == "offline":
                extra["previous_active_url"] = previous["active_url"] if previous else None
                message = "Show Page has been taken offline. Local files were not deleted."

        if updated.visibility != "offline":
            context = ShowRuntimeContext.SHARED if updated.visibility == "public" else ShowRuntimeContext.PRIVATE
            cli._prewarm_show_page_session_best_effort(
                updated.session_id,
                context=context.value,
            )
        payload = _show_page_result(updated, message=message, extra=extra)
        cli._print_json(payload)
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        store.close()


def _read_cli_text_argument(
    *,
    value: str | None,
    file_path: str | None,
    field_name: str,
    help_command: str = "vibe show mark --help",
) -> str:
    from vibe import cli
    if file_path:
        source = cli._read_utf8_input(file_path, flag="--message-file" if field_name == "--message" else field_name)
        text = source if file_path == "-" else source.strip()
    else:
        text = (value or "").strip()
    if not text.strip():
        raise cli.TaskCliError(
            f"{field_name} is required",
            code="invalid_arguments",
            help_command=help_command,
        )
    return text


def _local_show_events_targets(session_id: str) -> list[_LocalShowEventsTarget]:
    from vibe import cli
    from config.v2_config import V2Config
    from vibe import runtime
    from urllib.parse import quote

    try:
        config = V2Config.load()
    except Exception:
        return []
    status = runtime.read_status()
    port = getattr(config.ui, "setup_port", None)
    if not status.get("ui_pid") or not port:
        return []
    path = f"/api/show/sessions/{quote(session_id, safe='')}/events"
    configured_host = cli._ui_show_events_host(config)
    configured_url = f"http://{configured_host}:{int(port)}{path}"
    if configured_host in {"127.0.0.1", "localhost", "[::1]"}:
        return [cli._LocalShowEventsTarget(configured_url)]

    loopback_url = f"http://127.0.0.1:{int(port)}{path}"
    try:
        ui_pid = int(status["ui_pid"])
    except (TypeError, ValueError):
        ui_pid = None
    return [
        cli._LocalShowEventsTarget(loopback_url, verify_ui_pid=ui_pid),
        cli._LocalShowEventsTarget(configured_url),
    ]


def _local_show_events_url(session_id: str) -> str | None:
    from vibe import cli
    from config.v2_config import V2Config
    from vibe import runtime
    from urllib.parse import quote

    try:
        config = V2Config.load()
    except Exception:
        return None
    status = runtime.read_status()
    port = getattr(config.ui, "setup_port", None)
    if not status.get("ui_pid") or not port:
        return None
    return f"http://{cli._ui_show_events_host(config)}:{int(port)}/api/show/sessions/{quote(session_id, safe='')}/events"


def _local_show_prewarm_targets(session_id: str) -> list[_LocalShowEventsTarget]:
    from vibe import cli
    return [
        cli._LocalShowEventsTarget(
            f"{target.url.rsplit('/', 1)[0]}/prewarm",
            verify_ui_pid=target.verify_ui_pid,
        )
        for target in cli._local_show_events_targets(session_id)
    ]


def _show_prewarm_target_matches_ui_pid(url: str, expected_ui_pid: int | None) -> bool:
    from vibe import cli
    from urllib.parse import urlsplit, urlunsplit

    if expected_ui_pid is None:
        return False
    parts = urlsplit(url)
    status_url = urlunsplit((parts.scheme, parts.netloc, "/status", "", ""))
    request = cli.urllib.request.Request(status_url, method="GET", headers={"X-Vibe-Show-Client": "cli"})
    try:
        with cli.urllib.request.urlopen(request, timeout=1) as response:
            payload = json.loads(response.read().decode("utf-8") or "{}")
    except Exception:
        cli.logger.debug("Failed to verify Show Page prewarm loopback target at %s", status_url, exc_info=True)
        return False
    try:
        actual_ui_pid = int(payload.get("ui_pid"))
    except (TypeError, ValueError):
        return False
    return actual_ui_pid == expected_ui_pid


def _request_show_page_prewarm_best_effort(
    session_id: str,
    *,
    context: str,
) -> dict | None:
    from vibe import cli
    from core.show_pages import SHOW_CLI_EVENT_TOKEN_HEADER, show_cli_event_token

    targets = _local_show_prewarm_targets(session_id)
    if not targets:
        return None
    payload = {"context": context}
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Vibe-Show-Client": "cli",
        SHOW_CLI_EVENT_TOKEN_HEADER: show_cli_event_token(),
    }
    for target in targets:
        if target.verify_ui_pid is not None and not _show_prewarm_target_matches_ui_pid(target.url, target.verify_ui_pid):
            cli.logger.debug("Skipping unverified Show Page prewarm loopback target at %s", target.url)
            continue
        url = target.url
        request = cli.urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with cli.urllib.request.urlopen(request, timeout=3) as response:
                data = json.loads(response.read().decode("utf-8") or "{}")
                return data if isinstance(data, dict) else None
        except Exception:
            cli.logger.debug("Failed to request Show Page prewarm from live UI at %s", url, exc_info=True)
    return None


def _reserve_dispatching_show_event(session_id: str, payload: dict) -> None:
    """Write a dispatching Show event here, under this invocation's authority.

    A dispatching event is deferred Agent work, and the controller rebuilds that
    turn from the reservation rather than from whatever woke it. The live UI is a
    separate process reached over a local token, so it would resolve a remote
    caller as this machine's Owner and record the wrong authority. Reserving
    first keeps the answer this invocation was admitted under; the POST that
    follows replays the same event id, so the live path still owns publishing and
    dispatch, and an unreachable UI still falls back exactly as before.

    Non-dispatching events start no turn and have no deferred consumer, so they
    stay on the single-write path.

    This reservation is the only point where the caller's authority is still
    known, so its failure is the command's failure. Falling through would hand
    the same turn to the live UI or to the local fallback, and both would write
    it again as this machine's Owner -- turning a refusal into an escalation and
    a storage fault into an unstamped row. Either path may replay this
    reservation once it exists; neither may create a second one after it did not.
    """

    from core.show_session_events import (
        ShowSessionEventStore,
        show_event_request_requests_dispatch,
    )

    if not show_event_request_requests_dispatch(payload):
        return
    store = ShowSessionEventStore()
    try:
        store.append(session_id, payload)
    finally:
        store.close()


def _post_show_event_to_live_ui(session_id: str, payload: dict) -> dict | None:
    from vibe import cli
    from core.show_pages import SHOW_CLI_EVENT_TOKEN_HEADER, show_cli_event_token

    url = cli._local_show_events_url(session_id)
    if not url:
        return None
    body = json.dumps(payload).encode("utf-8")
    request = cli.urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Vibe-Show-Client": "cli",
            SHOW_CLI_EVENT_TOKEN_HEADER: show_cli_event_token(),
        },
    )
    try:
        with cli.urllib.request.urlopen(request, timeout=3) as response:
            parsed = json.loads(response.read().decode("utf-8"))
    except TimeoutError:
        return cli._resolve_show_event_after_ambiguous_live_timeout(session_id, payload)
    except cli.urllib.error.HTTPError:
        return None
    except cli.urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            return cli._resolve_show_event_after_ambiguous_live_timeout(session_id, payload)
        return None
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("dispatch_pending") is True:
        return cli._resolve_show_event_after_ambiguous_live_timeout(session_id, payload)
    return parsed.get("event") if parsed.get("ok") is True else None


def _resolve_show_event_after_ambiguous_live_timeout(
    session_id: str,
    payload: dict,
    *,
    wait_seconds: float = 15.0,
) -> dict | None:
    """Wait for acceptance, then let the caller replay the same reservation."""
    from vibe import cli
    from core.show_session_events import ShowSessionEventStore
    from storage.delivery_states import ADMITTED_DELIVERY_STATES
    event_id = payload.get("id")
    if not isinstance(event_id, str) or not event_id:
        return None
    deadline = cli.time.monotonic() + wait_seconds
    store = ShowSessionEventStore()
    try:
        while True:
            event = store.get_event(session_id, event_id)
            if event is None:
                return None
            delivery = event.get("delivery")
            if isinstance(delivery, dict):
                state = delivery.get("state")
                if state in ADMITTED_DELIVERY_STATES:
                    return event
                if state == "retired":
                    return None
            if cli.time.monotonic() >= deadline:
                return None
            cli.time.sleep(0.05)
    finally:
        store.close()


def _post_show_mark_to_live_ui(session_id: str, payload: dict) -> dict | None:
    from vibe import cli
    return cli._post_show_event_to_live_ui(session_id, payload)


def _with_show_event_dispatch(payload: dict) -> dict:
    if isinstance(payload.get("annotation"), dict):
        return {**payload, "annotation": {**payload["annotation"], "dispatch": True}}
    if isinstance(payload.get("payload"), dict):
        return {**payload, "payload": {**payload["payload"], "dispatch": True}}
    event_fields = {"type", "id", "session_id", "sessionId", "created_at", "createdAt", "anchor", "message"}
    event_payload = {key: value for key, value in payload.items() if key not in event_fields}
    return {**payload, "payload": {**event_payload, "dispatch": True}}


def _read_event_json_argument(value: str | None, file_path: str | None) -> dict:
    from vibe import cli
    if value is None and file_path is None:
        return {}
    if value is not None and file_path is not None:
        raise cli.TaskCliError(
            "use either --event-json or --event-json-file, not both",
            code="conflicting_event_json_inputs",
            help_command="vibe show event --help",
        )
    if file_path is not None:
        raw = _read_cli_text_argument(
            value=None,
            file_path=file_path,
            field_name="--event-json-file",
            help_command="vibe show event --help",
        )
    else:
        raw = value or ""
        if raw.startswith("@"):
            raw = _read_cli_text_argument(
                value=None,
                file_path=raw[1:],
                field_name="--event-json",
                help_command="vibe show event --help",
            )
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise cli.TaskCliError(
            f"invalid event JSON: {exc}",
            code="invalid_event_json",
            help_command="vibe show event --help",
        ) from exc
    if not isinstance(payload, dict):
        raise cli.TaskCliError(
            "event JSON must be an object",
            code="invalid_event_json",
            help_command="vibe show event --help",
        )
    return payload


def _show_mark_target(args) -> str:
    return _read_cli_text_argument(
        value=args.target,
        file_path=None,
        field_name="target",
        help_command="vibe show mark --help",
    )


def _record_show_mark_event(session_id: str, payload: dict, event_store) -> dict:
    from vibe import cli
    event = cli._post_show_mark_to_live_ui(session_id, payload)
    return event if event is not None else event_store.append(session_id, payload)


def _reply_target_from_annotation(annotation: dict) -> str:
    anchor = annotation.get("anchor") if isinstance(annotation.get("anchor"), dict) else {}
    payload = annotation.get("payload") if isinstance(annotation.get("payload"), dict) else {}
    scope = str(payload.get("scope") or "default").strip() or "default"
    for key in ("target", "selector"):
        value = str(anchor.get(key) or "").strip()
        if value:
            return value
    mark = str(anchor.get("mark") or "").strip()
    if mark:
        return f"mark-{scope}-{mark}"
    anchor_id = str(anchor.get("id") or "").strip()
    if anchor_id and anchor.get("kind") == "mark":
        return f"mark-{scope}-{anchor_id}"
    return f"annotation:{annotation['id']}"


def _show_mark_body_head(body: object, *, limit: int = 80) -> str:
    text = " ".join(str(body or "").split())
    return text if len(text) <= limit else f"{text[: limit - 3]}..."


def _show_mark_listing(mark: dict) -> dict:
    return {
        "id": mark.get("id"),
        "kind": mark.get("kind"),
        "target": mark.get("target"),
        "body_head": _show_mark_body_head(mark.get("body")),
        "read_state": mark.get("read_state") or "unread",
    }


def cmd_show_mark(args):
    from vibe import cli
    from core.show_pages import ShowPageStore
    from core.show_session_events import ShowSessionEventStore, stable_assistant_mark_id

    page_store = ShowPageStore()
    event_store = ShowSessionEventStore()
    try:
        session_id = _show_session_id(args, help_command="vibe show mark --help")
        page = page_store.ensure(session_id, require_session=True)
        target = _show_mark_target(args)
        body = _read_cli_text_argument(
            value=args.message,
            file_path=args.message_file,
            field_name="--message",
            help_command="vibe show mark --help",
        )
        scope = args.scope or "default"
        mark_id = stable_assistant_mark_id(scope=scope, target=target)
        replaced = any(
            mark.get("kind") == "note" and mark.get("scope") == scope and mark.get("target") == target
            for mark in event_store.active_marks(session_id)
        )
        payload = {
            "type": "assistant.mark.created",
            "mark": {
                "id": mark_id,
                "scope": scope,
                "target": target,
                "body": body,
            },
        }
        # Either flag alone is a valid invocation -- the parser advertises them
        # independently -- and `--anchor-text` is the one the chat transcript reads
        # to tell the user where a mark landed, so nesting it under the selector
        # dropped exactly the copy that locates the mark for a human.
        anchor = {
            key: value
            for key, value in (("selector", args.anchor_selector), ("text", args.anchor_text))
            if value
        }
        if anchor:
            payload["anchor"] = anchor
        event = _record_show_mark_event(session_id, payload, event_store)
        result = _show_page_result(
            page,
            kind="show_mark",
            message="Assistant mark replaced." if replaced else "Assistant mark recorded.",
            extra={
                        "event": event,
                "event_id": event["id"],
                "mark_id": mark_id,
                "message_id": event.get("message_id"),
                "replaced": replaced,
            },
        )
        cli._print_json(result)
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        page_store.close()
        event_store.close()


def cmd_show_reply(args):
    from vibe import cli
    from core.show_pages import ShowPageStore
    from core.show_session_events import ShowSessionEventStore, stable_assistant_mark_id

    page_store = ShowPageStore()
    event_store = ShowSessionEventStore()
    try:
        session_id = _show_session_id(args, help_command="vibe show reply --help")
        annotation = event_store.get_annotation_event(session_id, args.show_event_id)
        if annotation is None:
            recent_ids = event_store.recent_annotation_event_ids(session_id)
            recent_text = ", ".join(recent_ids) if recent_ids else "none"
            raise cli.TaskCliError(
                f"Annotation event {args.show_event_id!r} was not found in this session. "
                f"Recent annotation event ids: {recent_text}.",
                code="show_annotation_not_found",
                hint="Use an event id dispatched for this Agent Session.",
                help_command="vibe show reply --help",
                details={"recent_annotation_event_ids": recent_ids},
            )

        page = page_store.ensure(session_id, require_session=True)
        body = _read_cli_text_argument(
            value=args.message,
            file_path=args.message_file,
            field_name="--message",
            help_command="vibe show reply --help",
        )
        annotation_payload = annotation.get("payload") or {}
        scope = str(annotation_payload.get("scope") or "default").strip() or "default"
        target = _reply_target_from_annotation(annotation)
        mark_id = stable_assistant_mark_id(scope=scope, reply_to=annotation["id"])
        replaced = any(mark.get("replyTo") == annotation["id"] for mark in event_store.active_marks(session_id))
        payload = {
            "type": "assistant.mark.created",
            "mark": {
                "id": mark_id,
                "scope": scope,
                "target": target,
                "body": body,
                "replyTo": annotation["id"],
            },
            "anchor": dict(annotation.get("anchor") or {}),
        }
        event = _record_show_mark_event(session_id, payload, event_store)
        replacement_notice = None
        if replaced:
            replacement_notice = "This annotation already had a reply; the active reply was replaced. Run: vibe show marks"
        result = _show_page_result(
            page,
            kind="show_reply",
            message="Show Page reply replaced." if replaced else "Show Page reply recorded.",
            extra={
                        "event": event,
                "event_id": event["id"],
                "mark_id": mark_id,
                "reply_to": annotation["id"],
                "replaced": replaced,
                **({"replacement_notice": replacement_notice} if replacement_notice else {}),
            },
        )
        cli._print_json(result)
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        page_store.close()
        event_store.close()


def cmd_show_marks(args):
    from vibe import cli
    from core.show_session_events import ShowSessionEventStore

    cli._ensure_cli_sqlite_state()
    event_store = ShowSessionEventStore(read_only=True)
    try:
        session_id = _show_session_id(args, help_command="vibe show marks --help")
        page_request = cli._page_request_from_args(args, help_command="vibe show marks --help")
        marks = [_show_mark_listing(mark) for mark in event_store.active_marks(session_id)]
        page = page_sequence(marks, page_request)
        command = ["vibe", "show", "marks", "--session-id", session_id]
        cli._print_cli_payload(
            "show_marks",
            session_id=session_id,
            count=len(page.items),
            marks=page.items,
            **cli._paginated_fields(page, command=command),
            )
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        event_store.close()


def cmd_show_unmark(args):
    from vibe import cli
    from core.show_session_events import ShowSessionEventStore

    event_store = ShowSessionEventStore()
    try:
        session_id = _show_session_id(args, help_command="vibe show unmark --help")
        active_marks = event_store.active_marks(session_id)
        results = []
        succeeded = 0
        for identifier in args.identifiers:
            matches = [
                mark for mark in active_marks if mark.get("id") == identifier or mark.get("target") == identifier
            ]
            if not matches:
                results.append({"input": identifier, "ok": False, "error": "active mark not found"})
                continue

            resolved_ids = []
            event_ids = []
            errors = []
            for mark in matches:
                mark_payload = {
                    key: mark[key]
                    for key in ("id", "scope", "target", "body", "createdAt", "updatedAt", "replyTo")
                    if mark.get(key) is not None
                }
                try:
                    event = _record_show_mark_event(
                        session_id,
                        {"type": "assistant.mark.resolved", "mark": mark_payload, "anchor": mark.get("anchor") or {}},
                        event_store,
                    )
                except Exception as exc:
                    errors.append(str(exc))
                    continue
                resolved_ids.append(mark["id"])
                event_ids.append(event["id"])
                active_marks = [candidate for candidate in active_marks if candidate.get("id") != mark["id"]]

            item_ok = bool(resolved_ids)
            if item_ok:
                succeeded += 1
            results.append(
                {
                    "input": identifier,
                    "ok": item_ok,
                    "mark_ids": resolved_ids,
                    "event_ids": event_ids,
                    **({"errors": errors} if errors else {}),
                }
            )

        cli._print_json(
            {
                **cli._cli_payload(
                    "show_unmark",
                    session_id=session_id,
                    succeeded=succeeded,
                    failed=len(results) - succeeded,
                    results=results,
                            ),
                # A partial result is still a result; ``ok`` is false only when nothing resolved.
                "ok": succeeded > 0,
            }
        )
        return 0 if succeeded > 0 else 1
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        event_store.close()


def cmd_show_event(args):
    from vibe import cli
    from core.show_pages import ShowPageStore

    page_store = ShowPageStore()
    event_id_for_retry = None
    try:
        session_id = _show_session_id(args, help_command="vibe show event --help")
        page = page_store.ensure(session_id, require_session=True)
        payload = _read_event_json_argument(args.event_json, args.event_json_file)
        if args.type:
            payload = {**payload, "type": args.type}
        if args.dispatch:
            payload = _with_show_event_dispatch(payload)
        event_id = payload.get("id")
        payload["id"] = (
            event_id.strip()
            if isinstance(event_id, str) and event_id.strip()
            else f"show_evt_{uuid4().hex[:16]}"
        )
        event_id_for_retry = payload["id"]
        cli._reserve_dispatching_show_event(session_id, payload)
        event = cli._post_show_event_to_live_ui(session_id, payload)
        if event is None:
            # The local bridge handles both shapes: non-dispatch events are
            # immediately visible, while any normalized dispatch:true event
            # reserves and synchronously settles through the unified entry.
            from vibe.ui_server import record_local_show_event

            event = record_local_show_event(session_id, payload)
        result = _show_page_result(
            page,
            kind="show_event",
            message="Show event recorded.",
            extra={
                        "event": event,
                "event_id": event["id"],
                "message_id": event.get("message_id"),
            },
        )
        cli._print_json(result)
        return 0
    except Exception as exc:
        if event_id_for_retry:
            details = getattr(exc, "details", None)
            retry_details = dict(details) if isinstance(details, dict) else {}
            retry_details["event_id"] = event_id_for_retry
            exc.details = retry_details
        _print_show_page_error(exc)
        return 1
    finally:
        page_store.close()


def cmd_show_annotate(args):
    from vibe import cli
    from core.show_pages import ShowPageStore
    from core.show_session_events import ShowSessionEventStore

    page_store = ShowPageStore()
    event_store = None
    try:
        session_id = _show_session_id(
            args,
            help_command="vibe show annotate --help",
        )
        if not (args.annotation_on or args.annotation_off or args.mode):
            raise cli.TaskCliError(
                "pass --on, --off, or --mode",
                code="invalid_arguments",
                help_command="vibe show annotate --help",
            )
        if args.annotation_off and args.mode:
            raise cli.TaskCliError(
                "--off cannot be combined with --mode",
                code="invalid_arguments",
                help_command="vibe show annotate --help",
            )

        page, _created = page_store.ensure_active(session_id)
        if args.annotation_on:
            control = {"action": "enable", **({"mode": args.mode} if args.mode else {})}
        elif args.annotation_off:
            control = {"action": "disable"}
        else:
            control = {"action": "set-mode", "mode": args.mode}
        payload = {"type": "system.annotation.control", "payload": control}
        event = cli._post_show_event_to_live_ui(session_id, payload)
        if event is None:
            event_store = ShowSessionEventStore()
            event = event_store.append(session_id, payload)

        result = _show_page_result(
            page,
            kind="show_annotation",
            message="Annotation control recorded.",
            extra={
                        "event": event,
                "event_id": event["id"],
                "message_id": event.get("message_id"),
            },
        )
        cli._print_json(result)
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        page_store.close()
        if event_store is not None:
            event_store.close()


def cmd_show(args):
    from vibe import cli
    if args.show_command is None:
        args.show_help_parser.print_help()
        return 0
    if args.show_command == "list":
        return cli.cmd_show_list(args)
    if args.show_command == "new":
        return cli.cmd_show_new(args)
    if args.show_command == "path":
        return cli.cmd_show_path(args)
    if args.show_command == "status":
        return cli.cmd_show_status(args)
    if args.show_command == "update":
        return cli.cmd_show_update(args)
    if args.show_command == "mark":
        return cli.cmd_show_mark(args)
    if args.show_command == "reply":
        return cli.cmd_show_reply(args)
    if args.show_command == "marks":
        return cli.cmd_show_marks(args)
    if args.show_command == "unmark":
        return cli.cmd_show_unmark(args)
    if args.show_command == "event":
        return cli.cmd_show_event(args)
    if args.show_command == "annotate":
        return cli.cmd_show_annotate(args)
    raise cli.TaskCliError(
        "show command is required",
        code="invalid_arguments",
        help_command="vibe show --help",
    )
