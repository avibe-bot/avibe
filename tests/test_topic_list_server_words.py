"""Switch-gated Web-only server error copy for the ONE LIST (`topic_list`) trial.

Protects three contracts:
1. ``vibe/i18n/{en,zh}.json`` declares ``topicList.<key>`` for the exact seven
   Web-only error keys, with matching ``{...}`` placeholders and no leftover
   ``会话`` / ``Session`` wording.
2. With the topic-list switch off (or DB unavailable), every Web response is
   byte-for-byte identical to the shipped catalog; with it on, the Web server
   reads ``topic_list_setting.enabled(conn)`` directly (never ``events_enabled``)
   and returns the ``topicList.<key>`` text in both ``en`` and ``zh``.
3. CLI / IM / core service callers (``session_archived_message``, ``vibe.i18n.t``)
   remain untouched even while the switch is on.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from config import paths
from config.v2_config import V2Config
from core.services import sessions as core_sessions
from core.services.session_fork import (
    SESSION_AGENT_UNAVAILABLE_CODE,
    SESSION_AGENT_UNAVAILABLE_I18N_KEY,
    SessionForkError,
)
from storage import projects_service, topic_list_setting, workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine
from storage.models import agent_sessions
from tests.test_member_management_parity import management_http  # noqa: F401
from vibe import ui_server
from vibe.i18n import t as i18n_t

I18N_DIR = Path(__file__).resolve().parents[1] / "vibe" / "i18n"

EXPECTED_SERVER_TOPIC_LIST_KEYS = frozenset(
    {
        "error.projectAccessDenied",
        "error.projectArchived",
        "error.sessionArchived",
        "error.sessionArchiveUnavailable",
        "error.sessionFork.agentUnavailable.message",
        "errors.sessionBackendBusy",
        "errors.sessionContinueAgentUnavailable",
    }
)


def _flatten(node: dict, prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in node.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            flat.update(_flatten(value, path))
        else:
            flat[path] = value
    return flat


def _placeholders(text: str) -> list[str]:
    return sorted(re.findall(r"\{[a-zA-Z0-9_]+\}", text))


def _set_switch(enabled: bool) -> None:
    with get_cached_sqlite_engine().begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": enabled})


def _set_configured_language(lang: str) -> None:
    cfg = V2Config.load()
    cfg.language = lang
    cfg.save(paths.get_config_path())


@pytest.mark.parametrize("lang", ("en", "zh"))
def test_topic_list_server_catalog_contract(lang: str) -> None:
    data = json.loads((I18N_DIR / f"{lang}.json").read_text(encoding="utf-8"))
    shipped = _flatten({k: v for k, v in data.items() if k != "topicList"})
    overlay = _flatten(data["topicList"])

    assert set(overlay) == EXPECTED_SERVER_TOPIC_LIST_KEYS
    for key, text in overlay.items():
        assert key in shipped, f"{lang}: {key} missing from shipped catalog"
        assert text.strip(), f"{lang}: topicList.{key} is blank"
        assert text != shipped[key], f"{lang}: topicList.{key} duplicates shipped copy"
        assert _placeholders(text) == _placeholders(shipped[key]), f"{lang}: placeholder mismatch for {key}"
        assert "会话" not in text, f"{lang}: leftover 会话 in topicList.{key}"
        assert not re.search(r"\b[Ss]essions?\b", text), f"{lang}: leftover Session in topicList.{key}"


@pytest.mark.parametrize("lang", ("en", "zh"))
def test_root_chat_start_refusals_are_localized_before_session_creation(management_http, monkeypatch, tmp_path, lang):
    from config import workdirs
    from core.vibe_agents import VibeAgentStore
    from storage import sessions_service
    from storage.models import agents
    from sqlalchemy import select

    _set_switch(True)
    owner = management_http("owner")
    monkeypatch.setattr(ui_server, "_request_ui_language", lambda: lang)
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents(["codex"])
        store.set_default_agent_name("codex")
    finally:
        store.close()
    engine = get_cached_sqlite_engine()
    with engine.connect() as conn:
        before = set(conn.scalars(select(agent_sessions.c.id)).all())

    def refused(status, code, key):
        response = owner("POST", "/api/sessions", payload={"project_id": None})
        body = response.get_json()
        assert response.status_code == status
        expected = i18n_t(key, lang)
        assert expected != key and expected != i18n_t(key, "zh" if lang == "en" else "en")
        assert (body["code"], body["message"]) == (code, expected)
        assert body["error"] == {"code": code, "message": expected}
        with engine.connect() as conn:
            assert set(conn.scalars(select(agent_sessions.c.id)).all()) == before

    blocked = tmp_path / "private-folder"
    blocked.write_bytes(b"not a directory")
    monkeypatch.setattr(sessions_service, "root_chat_workdir", lambda: str(blocked))
    refused(500, "root_chat_workdir_unavailable", "error.rootChatWorkdirUnavailable")

    def deny(path):
        raise PermissionError(path)

    monkeypatch.setattr(workdirs, "ensure_workdir", deny)
    refused(403, "root_chat_workdir_unavailable", "error.rootChatWorkdirUnavailable")
    with engine.begin() as conn:
        conn.execute(agents.update().values(enabled=0))
    refused(404, "root_chat_default_agent_missing", "error.rootChatDefaultAgentMissing")


def test_switch_read_uses_db_not_events_cache_and_fails_back_safely(management_http) -> None:
    engine = get_cached_sqlite_engine()
    _set_switch(True)
    # _event_flags has never been subscribed/primed for this engine, so events_enabled is False,
    # yet the Web copy helpers must still see the authoritative state_meta value.
    assert topic_list_setting.events_enabled(engine) is False
    assert ui_server._topic_list_copy_enabled_sync(engine=engine) is True
    assert asyncio.run(ui_server._topic_list_copy_enabled(engine=engine)) is True

    class _BrokenEngine:
        def connect(self):
            raise RuntimeError("db unavailable")

    assert ui_server._topic_list_copy_enabled_sync(engine=_BrokenEngine()) is False
    assert asyncio.run(ui_server._topic_list_copy_enabled(engine=_BrokenEngine())) is False


def test_cli_and_core_services_stay_untouched_when_switch_is_on(management_http) -> None:
    _set_switch(True)
    for lang in ("en", "zh"):
        assert core_sessions.session_archived_message(lang) == i18n_t("error.sessionArchived", lang)
        assert i18n_t(f"{SESSION_AGENT_UNAVAILABLE_I18N_KEY}.message", lang) != i18n_t(
            f"topicList.{SESSION_AGENT_UNAVAILABLE_I18N_KEY}.message", lang
        )


@pytest.mark.parametrize("lang", ("en", "zh"))
def test_web_routes_switch_all_seven_server_errors(management_http, monkeypatch, tmp_path, lang: str) -> None:
    from vibe import internal_client

    _set_configured_language(lang)
    monkeypatch.setattr(ui_server, "_request_ui_language", lambda: lang)
    owner = management_http("owner")

    active_dir = tmp_path / "active"
    archived_dir = tmp_path / "archived"
    active_dir.mkdir()
    archived_dir.mkdir()

    with get_cached_sqlite_engine().begin() as conn:
        active_project = projects_service.create_project(conn, str(active_dir))
        archived_project = projects_service.create_project(conn, str(archived_dir))
        projects_service.archive_project(conn, archived_project["id"])
        archived_chat = sessions.create_session(
            conn, scope_id=active_project["scope_id"], agent_backend="claude"
        )
        sessions.archive_session(conn, archived_chat["id"])
        live_chat = sessions.create_session(
            conn,
            scope_id=active_project["scope_id"],
            agent_backend="claude",
        )
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == live_chat["id"])
            .values(native_session_id="native-1")
        )

    def _expect(key: str, *, enabled: bool, **kwargs: str) -> str:
        return i18n_t(f"topicList.{key}" if enabled else key, lang, **kwargs)

    def _coded_body(code: str, message: str, **extra) -> dict:
        return {
            "ok": False,
            "error": {"code": code, "message": message},
            "code": code,
            "message": message,
            **extra,
        }

    # Stub only the external boundaries needed to trigger fork / busy / archive-unavailable / continue-unavailable.
    def _fail_fork(*_args, **_kwargs):
        raise SessionForkError(
            "source agent unavailable",
            code=SESSION_AGENT_UNAVAILABLE_CODE,
            details={"source_session_id": live_chat["id"]},
        )

    async def _idle_fork_turn(_sid: str):
        return {"trim_latest_running_turn": False, "native_turn_started": False}

    async def _busy_turn_state(_sid: str):
        return {
            "status_code": 200,
            "body": {"in_flight": False, "background_activities": [{"item_kind": "backend_activity"}]},
        }

    async def _controller_down(_sid: str):
        raise internal_client.InternalServerUnavailable("controller down")

    monkeypatch.setattr(ui_server, "_reserve_forked_session_for_ui", _fail_fork)
    monkeypatch.setattr(ui_server, "_session_turn_state_for_fork", _idle_fork_turn)
    monkeypatch.setattr(internal_client, "turn_state", _busy_turn_state)
    monkeypatch.setattr(internal_client, "archive_session", _controller_down)
    monkeypatch.setattr(ui_server, "_builtin_agent_for_backend", lambda _backend: None)

    for enabled in (False, True):
        _set_switch(enabled)

        # 1. error.projectAccessDenied (when create_session denies project access)
        real_create = core_sessions.create_session

        def _deny_create(*_args, **_kwargs):
            raise core_sessions.ProjectAccessDeniedError()

        monkeypatch.setattr(core_sessions, "create_session", _deny_create)
        res = owner(
            "POST",
            "/api/sessions",
            payload={"project_id": active_project["id"], "agent_backend": "claude"},
        )
        monkeypatch.setattr(core_sessions, "create_session", real_create)
        assert res.status_code == 403
        assert res.get_json() == _coded_body(
            "project_access_denied",
            _expect("error.projectAccessDenied", enabled=enabled),
        )

        # 2. error.projectArchived
        res = owner(
            "POST",
            "/api/sessions",
            payload={"project_id": archived_project["id"], "agent_backend": "claude"},
        )
        assert res.status_code == 409
        assert res.get_json() == _coded_body(
            "project_archived",
            _expect("error.projectArchived", enabled=enabled),
        )

        # 3. error.sessionArchived
        res = owner("PATCH", f"/api/sessions/{archived_chat['id']}", payload={"title": "Renamed"})
        assert res.status_code == 409
        assert res.get_json() == _coded_body(
            "session_archived",
            _expect("error.sessionArchived", enabled=enabled),
        )

        # 4. error.sessionFork.agentUnavailable.message (preserves hint & details)
        res = owner("POST", f"/api/sessions/{live_chat['id']}/fork", payload={})
        assert res.status_code == 409
        assert res.get_json() == _coded_body(
            SESSION_AGENT_UNAVAILABLE_CODE,
            _expect("error.sessionFork.agentUnavailable.message", enabled=enabled),
            hint=i18n_t(f"{SESSION_AGENT_UNAVAILABLE_I18N_KEY}.hint", lang),
            source_session_id=live_chat["id"],
        )

        # 5. errors.sessionBackendBusy (preserves current_backend & requested_backend)
        res = owner(
            "PATCH",
            f"/api/sessions/{live_chat['id']}",
            payload={"agent_backend": "codex"},
        )
        assert res.status_code == 409
        assert res.get_json() == _coded_body(
            "backend_busy",
            _expect("errors.sessionBackendBusy", enabled=enabled),
            current_backend="claude",
            requested_backend="codex",
        )

        # 6. error.sessionArchiveUnavailable
        res = owner("DELETE", f"/api/sessions/{live_chat['id']}")
        assert res.status_code == 503
        assert res.get_json() == _coded_body(
            "session_archive_unavailable",
            _expect("error.sessionArchiveUnavailable", enabled=enabled),
        )

        # 7. errors.sessionContinueAgentUnavailable
        res = owner(
            "POST",
            f"/api/sessions/{live_chat['id']}/messages",
            payload={"retry_for": "msg_1", "continue_on_backend": "vibey"},
        )
        assert res.status_code == 409
        assert res.get_json() == _coded_body(
            "continue_agent_unavailable",
            _expect("errors.sessionContinueAgentUnavailable", enabled=enabled, backend="Vibey"),
        )


def test_route_falls_back_to_shipped_copy_when_switch_read_raises(management_http, monkeypatch, tmp_path) -> None:
    _set_configured_language("zh")
    monkeypatch.setattr(ui_server, "_request_ui_language", lambda: "zh")
    owner = management_http("owner")

    active_dir = tmp_path / "active"
    archived_dir = tmp_path / "archived"
    active_dir.mkdir()
    archived_dir.mkdir()

    with get_cached_sqlite_engine().begin() as conn:
        active_project = projects_service.create_project(conn, str(active_dir))
        archived_project = projects_service.create_project(conn, str(archived_dir))
        projects_service.archive_project(conn, archived_project["id"])
        archived_chat = sessions.create_session(conn, scope_id=active_project["scope_id"], agent_backend="claude")
        sessions.archive_session(conn, archived_chat["id"])

    def _boom(_conn) -> bool:
        raise RuntimeError("state_meta unreadable")

    monkeypatch.setattr(topic_list_setting, "enabled", _boom)

    # Async route refusal (PATCH archived session)
    res_patch = owner("PATCH", f"/api/sessions/{archived_chat['id']}", payload={"title": "Renamed"})
    assert res_patch.status_code == 409
    assert res_patch.get_json()["message"] == i18n_t("error.sessionArchived", "zh")

    # Sync route refusal (POST session in archived project)
    res_post = owner(
        "POST",
        "/api/sessions",
        payload={"project_id": archived_project["id"], "agent_backend": "claude"},
    )
    assert res_post.status_code == 409
    assert res_post.get_json()["message"] == i18n_t("error.projectArchived", "zh")


def test_bot_sessions_and_main_bot_keep_shipped_copy_when_switch_is_on(management_http, monkeypatch, tmp_path) -> None:
    from core.bots import BotService
    from storage.models import agents
    from vibe import internal_client

    _set_configured_language("zh")
    monkeypatch.setattr(ui_server, "_request_ui_language", lambda: "zh")
    _set_switch(True)
    owner = management_http("owner")

    active_dir = tmp_path / "active"
    active_dir.mkdir()
    with get_cached_sqlite_engine().begin() as conn:
        active_project = projects_service.create_project(conn, str(active_dir))
        # A partner whose Agent was deleted: is_bot_session is True, is_reserved_bot_session is False.
        conn.execute(
            agents.insert().values(
                id="agt_deleted_bot",
                name="bot-helper",
                normalized_name="bot-helper",
                backend="vibey",
                enabled=0,
                source="user",
                archived_at="2026-12-23T00:00:00Z",
                metadata_json=json.dumps({"bot": {"handle": "helper"}}),
                created_at="2026-12-23T00:00:00Z",
                updated_at="2026-12-23T00:00:00Z",
            )
        )
        bot_chat = sessions.create_session(
            conn,
            scope_id=active_project["scope_id"],
            agent_backend="vibey",
            session_id="ses_helper",
        )

    async def _controller_down(_sid: str):
        raise internal_client.InternalServerUnavailable("controller down")

    monkeypatch.setattr(internal_client, "archive_session", _controller_down)

    # DELETE on a partner's chat when controller is unavailable keeps shipped copy (never 话题).
    res_delete = owner("DELETE", f"/api/sessions/{bot_chat['id']}")
    assert res_delete.status_code == 503
    assert res_delete.get_json()["message"] == i18n_t("error.sessionArchiveUnavailable", "zh")

    # PATCH on an archived partner's chat keeps shipped copy (never 话题).
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == bot_chat["id"])
            .values(status="archived")
        )
    res_patch = owner("PATCH", f"/api/sessions/{bot_chat['id']}", payload={"model": "claude-opus-5-6"})
    assert res_patch.status_code == 409
    assert res_patch.get_json()["message"] == i18n_t("error.sessionArchived", "zh")

    # GET /api/sessions/main denial keeps shipped copy (plain t("error.projectAccessDenied", lang)).
    def _deny_main(*_args, **_kwargs):
        raise core_sessions.ProjectAccessDeniedError()

    monkeypatch.setattr(BotService, "ensure_main_bot", _deny_main)
    res_main = owner("GET", "/api/sessions/main")
    assert res_main.status_code == 403
    assert res_main.get_json()["message"] == i18n_t("error.projectAccessDenied", "zh")
