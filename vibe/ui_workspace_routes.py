"""Workspace HTTP routes (Projects, MCP Hub, Skills) extracted from ``vibe.ui_server``."""

from __future__ import annotations

import asyncio
import errno
from functools import wraps
import html
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import Request as FastAPIRequest

from core.file_browser_work import BrowserTimeout, file_work
from core.folder_health import FolderTimeout, read_folder
from vibe.ui_compat import Response, g, jsonify, request


def _folder_route(*, write=False):
    """Translate folder deadlines only, never a generic command timeout."""
    def decorate(fn):
        @wraps(fn)
        async def route(*args, **kwargs):
            from vibe.ui_files_routes import _file_browser_error_response
            try:
                return await fn(*args, **kwargs)
            except BrowserTimeout as exc:
                return _file_browser_error_response(exc)
            except FolderTimeout as exc:
                code = 'folder_silent'
                if write:
                    code = 'outcome_unknown' if exc.pending_write else 'folder_silent_unchanged'
                return _file_browser_error_response(BrowserTimeout(code, {}))
        return route
    return decorate


def _ui_server():
    from vibe import ui_server

    return ui_server


def projects_list():
    from storage import projects_service

    include_archived = request.args.get("include_archived") in {"1", "true", "yes"}
    engine = _ui_server()._projects_engine()
    with engine.connect() as conn:
        return jsonify(
            {
                "projects": projects_service.list_projects(
                    conn,
                    include_archived=include_archived,
                    authorization_context=getattr(g, "authorization_context", None),
                )
            }
        )


async def _check_project_folder(engine, folder_path, project_id=None):
    from storage import projects_service
    from vibe.authorization import require_instance_role

    context = require_instance_role(getattr(g, 'authorization_context', None), 'member')
    if project_id is not None:
        def visible():
            with engine.connect() as conn:
                projects_service.get_project_workdir(conn, project_id, authorization_context=context)
        await asyncio.to_thread(visible)
    # The service repeats authorization inside the committing transaction.
    # Nothing on this worker can update the database after a timeout.
    # Match the spelling used by Files for home-relative input, without
    # resolving links or other users' home directories on the loop.
    path = Path(folder_path)
    root = path.expanduser() if path.parts[:1] == ("~",) else path
    try:
        return await read_folder(root, lambda: projects_service.CheckedProjectFolder(folder_path))
    except FolderTimeout as exc:
        # Another write may hang in this folder. This change has not begun.
        exc.pending_write = False
        raise


@_folder_route(write=True)
async def projects_create():
    from storage import projects_service

    payload = request.json or {}
    folder_path = (payload.get("folder_path") or "").strip()
    if not folder_path:
        return jsonify({"error": "folder_path is required"}), 400
    display_name = payload.get("display_name")
    description = payload.get("description", projects_service._UNSET)
    engine = _ui_server()._projects_engine()
    try:
        checked = await _check_project_folder(engine, folder_path)

        def create():
            with engine.begin() as conn:
                return projects_service.create_project(
                    conn, checked, display_name=display_name, description=description,
                    authorization_context=getattr(g, 'authorization_context', None),
                )
        project = await asyncio.to_thread(create)
    except (FileNotFoundError, NotADirectoryError) as err:
        return jsonify({"error": str(err)}), 400
    except LookupError as err:
        # The folder is already held by a Project this caller cannot see, so
        # create-or-reuse answers exactly as the id-keyed routes do rather than
        # reusing, reviving, or duplicating it.
        return jsonify({"error": str(err)}), 404
    return jsonify(project), 201


def projects_order_put():
    from storage import projects_service
    from vibe.sse_broker import broker

    ui_server = _ui_server()
    payload = request.json or {}
    if not isinstance(payload, dict):
        return ui_server._coded_error_response(
            "invalid_project_order",
            ui_server.t("projects.orderInvalid", ui_server._request_ui_language()),
            400,
        )
    try:
        with ui_server._projects_engine().begin() as conn:
            projects = projects_service.reorder_projects(
                conn,
                payload.get("order"),
                expected_order=payload.get("expected_order"),
                authorization_context=getattr(g, "authorization_context", None),
            )
    except projects_service.ProjectOrderConflict:
        return ui_server._coded_error_response(
            "project_order_conflict",
            ui_server.t("projects.orderConflict", ui_server._request_ui_language()),
            409,
        )
    except ValueError:
        return ui_server._coded_error_response(
            "invalid_project_order",
            ui_server.t("projects.orderInvalid", ui_server._request_ui_language()),
            400,
        )
    broker.publish("projects.changed", {})
    return jsonify({"projects": projects})


def projects_get(project_id: str):
    from storage import projects_service

    engine = _ui_server()._projects_engine()
    try:
        with engine.connect() as conn:
            return jsonify(
                projects_service.get_project(
                    conn,
                    project_id,
                    authorization_context=getattr(g, "authorization_context", None),
                )
            )
    except LookupError as err:
        return jsonify({"error": str(err)}), 404


@_folder_route(write=True)
async def projects_update(project_id: str):
    from storage import projects_service

    ui_server = _ui_server()
    payload = request.json or {}
    display_name = payload.get("display_name")
    description = payload.get("description", projects_service._UNSET)
    folder_path = payload.get("folder_path")
    # omitted field is left untouched while a present ``null`` clears the default
    # (see ``projects_service.update_project`` and its ``_UNSET`` sentinel).
    agent_kwargs = {
        field: payload[field]
        for field in (
            "agent_id",
            "expected_agent_id",
            "agent_name",
            "agent_variant",
            "model",
            "reasoning_effort",
        )
        if field in payload
    }
    if display_name is None and folder_path is None and description is projects_service._UNSET and not agent_kwargs:
        return jsonify({"error": "no updatable fields provided"}), 400
    engine = ui_server._projects_engine()
    try:
        if folder_path is not None:
            folder_path = await _check_project_folder(engine, folder_path, project_id)

        update_kwargs = dict(agent_kwargs)
        if description is not projects_service._UNSET:
            update_kwargs["description"] = description

        def update():
            with engine.begin() as conn:
                return projects_service.update_project(
                    conn, project_id, display_name=display_name, folder_path=folder_path,
                    authorization_context=getattr(g, "authorization_context", None), **update_kwargs,
                )
        project = await asyncio.to_thread(update)
    except projects_service.StaleProjectAgentBindingError as err:
        return ui_server._project_agent_conflict_response(err)
    except projects_service.ProjectAgentUnavailableError as err:
        return ui_server._project_agent_unavailable_response(err)
    except LookupError as err:
        return jsonify({"error": str(err)}), 404
    except (FileNotFoundError, NotADirectoryError, ValueError) as err:
        return jsonify({"error": str(err)}), 400
    return jsonify(project)


def projects_archive(project_id: str):
    """Soft-delete a project by marking ``scope_settings.enabled = 0``.

    The scope row itself sticks around so any related agent_sessions /
    messages keep their foreign-key target. Pass ``include_archived=1``
    on the list endpoint to surface archived projects in the UI.
    """

    from storage import projects_service
    from vibe.sse_broker import broker

    engine = _ui_server()._projects_engine()
    try:
        with engine.begin() as conn:
            project = projects_service.archive_project(
                conn,
                project_id,
                authorization_context=getattr(g, "authorization_context", None),
            )
    except LookupError as err:
        return jsonify({"error": str(err)}), 404
    broker.publish("authorization.changed", {"project_ids": [project_id]})
    return jsonify(project)


class _ProjectNoFolder(Exception):
    """A project exists but has no folder configured. Project-scoped skills are
    impossible (askill needs a real cwd), so routes degrade to global or return
    a clear error instead of feeding an empty cwd into the CLI."""


def _resolve_project_dir(project_id):
    """Map a workbench project id to its folder path for project-scoped skills.

    Returns None when no project is given (global scope). Raises LookupError for
    an unknown id (→ 404) and _ProjectNoFolder when the project's folder is
    unset/blank, so callers can degrade gracefully rather than passing an empty
    cwd to askill (which would surface as a raw ``project folder not found:``).

    Project-scoped skill routes are remote-readable, so the project lookup must
    carry the current request's authorization context; a resource ACL on the
    skill is an additional gate, not a substitute for Project access.
    """
    if not project_id:
        return None
    authorization_context = getattr(g, "authorization_context", None)
    from storage import projects_service

    ui_server = _ui_server()
    engine = ui_server._projects_engine()
    with engine.connect() as conn:
        folder = projects_service.get_project_workdir(
            conn,
            project_id,
            authorization_context=authorization_context,
        )
    folder = str(folder or "").strip()
    if not folder:
        raise ui_server._ProjectNoFolder(project_id)
    return folder


def _project_not_found(err):
    return jsonify({"ok": False, "error": {"code": "project_not_found", "message": str(err)}}), 404


def _project_no_folder_error():
    return (
        jsonify(
            {
                "ok": False,
                "error": {
                    "code": "project_no_folder",
                    "message": "This project has no folder configured, so it has no project-scoped skills.",
                },
            }
        ),
        400,
    )


def _skills_project_id_kwargs(project_dir: str | None, project_id: str | None) -> dict[str, str]:
    """Thread stable project ids only for real project-scoped skill requests."""

    if project_dir is None or project_id is None:
        return {}
    return {"project_id": project_id}


def _skills_user_context_kwargs(context: Any) -> dict[str, Any]:
    """Pass the parsed request authorization context to Skill API calls.

    Local service callers historically invoke the Skill API with its compact
    legacy signature. HTTP requests need the real context for ACL enforcement;
    local HTTP requests already carry an ordinary Owner context.
    """

    if context is not None:
        return {"user_context": context}
    return {}


def _require_project_editor_for_skill_mutation(
    project_id: str | None,
    *,
    scope: str = "project",
):
    """Reject project Skill mutations below the effective Editor role."""

    if not project_id or scope != "project":
        return None
    from core.services import skills as skills_service

    try:
        skills_service.require_project_editor_access(
            getattr(g, "authorization_context", None),
            project_id,
        )
    except skills_service.SkillsError as exc:
        return _ui_server()._coded_error_response(exc.code, exc.message, 403)
    return None


@_folder_route()
async def project_agents_md_get(project_id: str):
    """Read the project's AGENTS.md (falling back to CLAUDE.md) for the editor."""
    from vibe.project_agents_md import read_agents_md

    ui_server = _ui_server()
    try:
        project_dir = await asyncio.to_thread(ui_server._resolve_project_dir, project_id)
    except LookupError as err:
        return _project_not_found(err)
    except ui_server._ProjectNoFolder:
        return _project_no_folder_error()
    folder = Path(project_dir)
    result = await file_work(lambda: read_agents_md(folder) if folder.is_dir() else None, root=folder, quick=True)
    if result is None:
        return jsonify({"error": f"project folder not found: {folder}"}), 400
    return jsonify(result)


@_folder_route(write=True)
async def project_agents_md_save(project_id: str):
    """Write the project's AGENTS.md and reconcile the optional CLAUDE.md symlink."""
    from vibe.project_agents_md import save_agents_md

    ui_server = _ui_server()
    payload = request.json or {}
    content = payload.get("content")
    if content is None:
        return jsonify({"error": "content is required"}), 400
    symlink = bool(payload.get("symlink", True))
    try:
        project_dir = await asyncio.to_thread(ui_server._resolve_project_dir, project_id)
    except LookupError as err:
        return _project_not_found(err)
    except ui_server._ProjectNoFolder:
        return _project_no_folder_error()
    folder = Path(project_dir)
    try:
        result = await file_work(lambda: save_agents_md(folder, str(content), symlink) if folder.is_dir() else None,
                                 root=folder, write=True)
    except OSError as exc:
        if exc.errno != errno.ENOSPC:
            raise
        from core.agent_core.tools.paths import os_reason
        return jsonify({"ok": False, "error": {"code": "fs_error", "message": os_reason(exc)}}), 507
    if result is None:
        return jsonify({"error": f"project folder not found: {folder}"}), 400
    return jsonify({"ok": True, **result})


# MCP Hub (docs/plans/mcp-hub-mvp.md §8): reads come from published artifacts,
# mutations are the Controller-owned operations the CLI uses. Read routes are
# Editor and management routes Owner in vibe/authorization.py.
def _mcp_body() -> dict:
    payload = request.json
    return payload if isinstance(payload, dict) else {}


async def _mcp_project_readable(project: str) -> bool:
    """``?project=`` selects a Project's MCP scope only for callers who can read it."""

    from storage import project_access_service

    ui_server = _ui_server()
    context = ui_server._request_authorization_context()

    def allowed() -> bool:
        with ui_server._projects_engine().connect() as conn:
            return project_access_service.can_read_project(conn, context, project)

    return await asyncio.to_thread(allowed)


async def _mcp_route(starlette_request: FastAPIRequest, handler, *args):
    async def run():
        from vibe import mcp_api

        project = starlette_request.query_params.get("project")
        if project and not await _mcp_project_readable(project):
            return jsonify({"ok": False, "error": {"type": "not_found", "message": "Project not found."}}), 404
        token = mcp_api.project_context.set(project)
        try:
            body, status = await mcp_api.run(handler, *args)
            return jsonify(body), status
        finally:
            mcp_api.project_context.reset(token)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, run)


async def mcp_list(starlette_request: FastAPIRequest):
    from vibe import mcp_api

    return await _mcp_route(
        starlette_request,
        lambda: mcp_api.list_servers(_ui_server()._current_origin(), _mcp_setup_port()),
    )


async def mcp_add(starlette_request: FastAPIRequest):
    from vibe import mcp_api

    return await _mcp_route(starlette_request, lambda: mcp_api.add(_mcp_body()))


async def mcp_discover(starlette_request: FastAPIRequest):
    from vibe import mcp_api

    return await _mcp_route(starlette_request, mcp_api.discover)


async def mcp_detail(name: str, starlette_request: FastAPIRequest):
    from vibe import mcp_api

    return await _mcp_route(starlette_request, mcp_api.detail, name)


async def mcp_refresh(name: str, starlette_request: FastAPIRequest):
    from vibe import mcp_api

    return await _mcp_route(starlette_request, mcp_api.refresh, name)


async def mcp_remove(name: str, starlette_request: FastAPIRequest):
    from vibe import mcp_api

    return await _mcp_route(starlette_request, mcp_api.remove, name)


async def mcp_approve(name: str, starlette_request: FastAPIRequest):
    from vibe import mcp_api

    return await _mcp_route(starlette_request, mcp_api.approve, name)


async def mcp_configure(name: str, starlette_request: FastAPIRequest):
    from vibe import mcp_api

    return await _mcp_route(starlette_request, lambda: mcp_api.configure(name, _mcp_body()))


def _mcp_setup_port() -> int:
    from config.v2_config import V2Config

    return int(V2Config.load().ui.setup_port)


def _mcp_oauth_page(message_key: str, status: int) -> Response:
    from vibe.i18n import t as i18n_t

    message = html.escape(i18n_t(message_key))
    return Response(
        content=f"<!doctype html><title>MCP OAuth</title><main><p>{message}</p></main>",
        status_code=status,
        media_type="text/html",
    )


# The Web login button is a plain link, so this GET starts a grant. Only a
# same-origin navigation or one with no initiator (the desktop shell handing the
# link to the system browser) may start it; cross-site requests are CSRF.
# Fetch Metadata is omitted on non-trustworthy HTTP origins (LAN paste mode);
# those navigations still send a same-origin Referer.
_MCP_OAUTH_START_FETCH_SITES = {"same-origin", "none"}


def _mcp_oauth_start_allowed(starlette_request: FastAPIRequest) -> bool:
    site = (starlette_request.headers.get("Sec-Fetch-Site") or "").lower()
    if site in _MCP_OAUTH_START_FETCH_SITES:
        return True
    if site:
        return False
    referer = starlette_request.headers.get("Referer") or ""
    try:
        parsed = urlparse(referer)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        return bool(parsed.scheme and parsed.netloc) and origin == _ui_server()._current_origin()
    except ValueError:
        return False


async def mcp_oauth_start(name: str, starlette_request: FastAPIRequest):
    async def start():
        from starlette.responses import RedirectResponse

        from vibe import mcp_api

        if not _mcp_oauth_start_allowed(starlette_request):
            return _mcp_oauth_page("mcp_oauth_start_rejected", 403)
        project = starlette_request.query_params.get("project")
        if project and not await _mcp_project_readable(project):
            return _mcp_oauth_page("mcp_oauth_start_rejected", 404)
        token = mcp_api.project_context.set(project)
        try:
            body, _status = await mcp_api.run(
                mcp_api.oauth_start,
                name,
                {"port": _mcp_setup_port()},
                _ui_server()._current_origin(),
            )
        finally:
            mcp_api.project_context.reset(token)
        if body.get("ok") and body.get("authorizeUrl"):
            return RedirectResponse(body["authorizeUrl"], status_code=302)
        return _mcp_oauth_page("mcp_oauth_start_failure", 400)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, start)


async def mcp_oauth_callback(starlette_request: FastAPIRequest):
    from vibe import mcp_api

    query = {key: value for key, value in starlette_request.query_params.items()}
    body, status = await mcp_api.run(mcp_api.oauth_callback, query)
    if body.get("redirect"):
        from starlette.responses import RedirectResponse

        return RedirectResponse(body["redirect"], status_code=302)
    return _mcp_oauth_page("mcp_oauth_callback_success" if body.get("ok") else "mcp_oauth_callback_failure", status)


async def mcp_oauth_complete(name: str, starlette_request: FastAPIRequest):
    from vibe import mcp_api

    body = await starlette_request.json()
    return await _mcp_route(
        starlette_request,
        lambda: mcp_api.oauth_complete(name, str(body.get("callbackUrl") or "")),
    )


async def mcp_oauth_logout(name: str, starlette_request: FastAPIRequest):
    from vibe import mcp_api

    return await _mcp_route(starlette_request, mcp_api.oauth_logout, name)


# Agent Skills — thin shells over api.* (which wraps the askill CLI). Pure
# data CRUD, so it stays in the UI-server process via core/services (no
# dispatch-socket round-trip). See docs/plans/workbench-skills-page.md.
@_folder_route()
async def skills_list():
    from vibe import api

    ui_server = _ui_server()
    user_context = getattr(g, "authorization_context", None)
    scope = request.args.get("scope") or "all"
    backends = [b for b in (request.args.get("backends") or "").split(",") if b]
    project_id = request.args.get("project_id")
    try:
        project_dir = await asyncio.to_thread(ui_server._resolve_project_dir, project_id)
    except LookupError as err:
        return _project_not_found(err)
    except ui_server._ProjectNoFolder:
        # Folderless project: no project-scoped skills are possible — show
        # global skills (with a flag) instead of erroring the whole page.
        result = await api.list_skills(
            scope="global",
            backends=backends or None,
            **_skills_user_context_kwargs(user_context),
            **_skills_project_id_kwargs(None, project_id),
        )
        if isinstance(result, dict) and result.get("ok"):
            result = {**result, "project_no_folder": True}
        return jsonify(result)
    return jsonify(
        await api.list_skills(
            scope=scope,
            project_dir=project_dir,
            backends=backends or None,
            **_skills_user_context_kwargs(user_context),
            **_skills_project_id_kwargs(project_dir, project_id),
        )
    )


@_folder_route()
async def skills_preview():
    from vibe import api

    ui_server = _ui_server()
    user_context = getattr(g, "authorization_context", None)
    payload = request.json or {}
    project_id = payload.get("project_id")
    try:
        project_dir = await asyncio.to_thread(ui_server._resolve_project_dir, project_id)
    except LookupError as err:
        return _project_not_found(err)
    except ui_server._ProjectNoFolder:
        project_dir = None  # preview doesn't need the project folder (gh/zip sources)
    return jsonify(
        await api.preview_skill_source(
            str(payload.get("source") or ""),
            project_dir=project_dir,
            **_skills_user_context_kwargs(user_context),
            **_skills_project_id_kwargs(project_dir, project_id),
        )
    )


@_folder_route(write=True)
async def skills_add():
    from vibe import api

    ui_server = _ui_server()
    user_context = getattr(g, "authorization_context", None)
    payload = request.json or {}
    project_id = payload.get("project_id")
    try:
        project_dir = await asyncio.to_thread(ui_server._resolve_project_dir, project_id)
    except LookupError as err:
        return _project_not_found(err)
    except ui_server._ProjectNoFolder:
        return _project_no_folder_error()
    denied = ui_server._require_project_editor_for_skill_mutation(
        project_id,
        scope=str(payload.get("scope") or "project"),
    )
    if denied is not None:
        return denied
    return jsonify(
        await api.add_skill(
            str(payload.get("source") or ""),
            scope=payload.get("scope") or "project",
            project_dir=project_dir,
            project_id=project_id,
            backends=payload.get("backends") or None,
            all_skills=bool(payload.get("all")),
            skill=payload.get("skill") or None,
            copy=bool(payload.get("copy")),
            **_skills_user_context_kwargs(user_context),
        )
    )


@_folder_route(write=True)
async def skills_remove(name):
    from vibe import api

    ui_server = _ui_server()
    user_context = getattr(g, "authorization_context", None)
    backends = [b for b in (request.args.get("backends") or "").split(",") if b]
    project_id = request.args.get("project_id")
    try:
        project_dir = await asyncio.to_thread(ui_server._resolve_project_dir, project_id)
    except LookupError as err:
        return _project_not_found(err)
    except ui_server._ProjectNoFolder:
        return _project_no_folder_error()
    denied = ui_server._require_project_editor_for_skill_mutation(
        project_id,
        scope=request.args.get("scope") or "project",
    )
    if denied is not None:
        return denied
    return jsonify(
        await api.remove_skill(
            name,
            scope=request.args.get("scope") or "project",
            project_dir=project_dir,
            project_id=project_id,
            backends=backends or None,
            **_skills_user_context_kwargs(user_context),
        )
    )


@_folder_route()
async def skills_find():
    from vibe import api

    return jsonify(
        await api.find_skills(
            request.args.get("q") or "",
            **_skills_user_context_kwargs(getattr(g, "authorization_context", None)),
        )
    )


@_folder_route()
async def skills_check():
    from vibe import api

    ui_server = _ui_server()
    user_context = getattr(g, "authorization_context", None)
    scope = request.args.get("scope") or "project"
    project_id = request.args.get("project_id")
    try:
        project_dir = await asyncio.to_thread(ui_server._resolve_project_dir, project_id)
    except LookupError as err:
        return _project_not_found(err)
    except ui_server._ProjectNoFolder:
        # Folderless project has no project-local skills, so nothing to check.
        return jsonify({"ok": True, "skills": []})
    return jsonify(
        await api.check_skills(
            scope=scope,
            project_dir=project_dir,
            project_id=project_id,
            **_skills_user_context_kwargs(user_context),
        )
    )


@_folder_route(write=True)
async def skills_update():
    from vibe import api

    ui_server = _ui_server()
    user_context = getattr(g, "authorization_context", None)
    payload = request.json or {}
    project_id = payload.get("project_id")
    try:
        project_dir = await asyncio.to_thread(ui_server._resolve_project_dir, project_id)
    except LookupError as err:
        return _project_not_found(err)
    except ui_server._ProjectNoFolder:
        return _project_no_folder_error()
    denied = ui_server._require_project_editor_for_skill_mutation(
        project_id,
        scope=str(payload.get("scope") or "project"),
    )
    if denied is not None:
        return denied
    return jsonify(
        await api.update_skill(
            str(payload.get("name") or ""),
            scope=payload.get("scope") or "project",
            project_dir=project_dir,
            project_id=project_id,
            **_skills_user_context_kwargs(user_context),
        )
    )


@_folder_route()
async def skills_upload():
    from vibe import api

    ui_server = _ui_server()
    user_context = getattr(g, "authorization_context", None)
    payload = request.json or {}
    project_id = payload.get("project_id")
    try:
        project_dir = await asyncio.to_thread(ui_server._resolve_project_dir, project_id)
    except LookupError as err:
        return _project_not_found(err)
    except ui_server._ProjectNoFolder:
        # The zip is unpacked to a temp dir (project-independent); the install
        # step picks the scope. Drop the cwd like preview rather than erroring.
        project_dir = None
    denied = ui_server._require_project_editor_for_skill_mutation(project_id)
    if denied is not None:
        return denied
    return jsonify(
        await api.upload_skill_zip(
            payload,
            project_dir=project_dir,
            **_skills_user_context_kwargs(user_context),
            **_skills_project_id_kwargs(project_dir, project_id),
        )
    )


def register_workspace_routes(app) -> None:
    app.route("/api/projects", methods=["GET"])(projects_list)
    app.route("/api/projects", methods=["POST"])(projects_create)
    app.route("/api/projects/order", methods=["PUT"])(projects_order_put)
    app.route("/api/projects/<project_id>", methods=["GET"])(projects_get)
    app.route("/api/projects/<project_id>", methods=["PATCH"])(projects_update)
    app.route("/api/projects/<project_id>", methods=["DELETE"])(projects_archive)
    app.route("/api/projects/<project_id>/agents-md", methods=["GET"])(project_agents_md_get)
    app.route("/api/projects/<project_id>/agents-md", methods=["PUT"])(project_agents_md_save)

    app.get("/api/mcp", include_in_schema=False)(mcp_list)
    app.post("/api/mcp", include_in_schema=False)(mcp_add)
    app.post("/api/mcp/discover", include_in_schema=False)(mcp_discover)
    app.get("/api/mcp/{name}", include_in_schema=False)(mcp_detail)
    app.post("/api/mcp/{name}/refresh", include_in_schema=False)(mcp_refresh)
    app.delete("/api/mcp/{name}", include_in_schema=False)(mcp_remove)
    app.post("/api/mcp/{name}/approve", include_in_schema=False)(mcp_approve)
    app.post("/api/mcp/{name}/configure", include_in_schema=False)(mcp_configure)
    app.get("/api/mcp/{name}/oauth/start", include_in_schema=False)(mcp_oauth_start)
    app.get("/api/mcp/oauth/callback", include_in_schema=False)(mcp_oauth_callback)
    app.post("/api/mcp/{name}/oauth/complete", include_in_schema=False)(mcp_oauth_complete)
    app.post("/api/mcp/{name}/oauth/logout", include_in_schema=False)(mcp_oauth_logout)

    app.route("/api/skills", methods=["GET"])(skills_list)
    app.route("/api/skills/preview", methods=["POST"])(skills_preview)
    app.route("/api/skills", methods=["POST"])(skills_add)
    app.route("/api/skills/<name>", methods=["DELETE"])(skills_remove)
    app.route("/api/skills/find", methods=["GET"])(skills_find)
    app.route("/api/skills/check", methods=["GET"])(skills_check)
    app.route("/api/skills/update", methods=["POST"])(skills_update)
    app.route("/api/skills/upload", methods=["POST"])(skills_upload)
