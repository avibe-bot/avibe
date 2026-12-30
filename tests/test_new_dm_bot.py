"""Only a newly bound DM user gets the instance's main Bot by default."""

from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import update

from config.platform_registry import im_platform_ids
from config.v2_settings import RoutingSettings, SettingsStore, UserSettings, parse_settings_payload
from core.auth import check_auth
from core.bots import BotService
from core.im_reply import destination, parse_room
from core.message_context import bound_bot_handle
from core.vibe_agents import VibeAgentStore
from modules.im import MessageContext
from modules.settings_manager import SettingsManager
from storage.models import agents
from storage.settings_service import StaleScopeAgentBindingError
from vibe import api
from vibe.authorization import AuthorizationContext, InstanceAuthorizationError, instance_owner_context, invocation_authority

OWNER = instance_owner_context()
MEMBER = AuthorizationContext(instance_role="member")


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setattr("storage.settings_service.MAIN_BOT_DEFAULT_PLATFORMS", frozenset(im_platform_ids()))
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    SettingsStore.reset_instance()
    with closing(VibeAgentStore()) as catalog:
        catalog.ensure_main_bot_agent()
    yield SettingsStore.get_instance()
    SettingsStore.reset_instance()


def test_platform_gate_does_not_prevent_dm_binding(store, monkeypatch):
    monkeypatch.setattr("storage.settings_service.MAIN_BOT_DEFAULT_PLATFORMS", {"telegram"})
    for platform, handle in (("telegram", "main"), ("slack", None)):
        code = store.create_bind_code().code
        assert store.bind_user_with_code("u", "User", code, platform=platform)[0]
        assert store.get_user("u", platform).routing.bot_handle == handle


@pytest.mark.parametrize("platform", ["slack", "telegram", "discord", "lark", "wechat"])
def test_code_binds_just_the_sender_and_next_dm_resolves_main(store, platform):
    manager = SettingsManager(platform=platform)
    code = store.create_bind_code("expiring", expires_at="2099-01-01")
    for uid, admin in (("first", True), ("next", False)):
        args = dict(platform=platform, user_id=uid, channel_id="chat", is_dm=True, store=store)
        assert not check_auth(**args).allowed
        assert manager.bind_user_with_code(uid, uid, code.code, dm_chat_id="chat") == (True, admin)
        assert check_auth(**args).allowed
        assert store.get_user(uid, platform).dm_chat_id == "chat"
        context = MessageContext(uid, "chat", platform=platform, platform_specific={"is_dm": True})
        assert bound_bot_handle(context, manager) == "main"
        assert bound_bot_handle(MessageContext(uid, uid, platform=platform), manager) is None
    assert store.validate_bind_code(code.code).used_by == [f"{platform}::first", f"{platform}::next"]
    assert not store.settings.channels and not store.settings.threads


def test_owner_add_defaults_only_new_users_and_never_accepts_a_bot_in_the_payload(store):
    store.update_user("old", UserSettings(enabled=False, custom_cwd="/keep"), platform="slack")
    payload = {"platform": "slack", "users": {
        "old": {"enabled": True}, "a": {"custom_cwd": "/old", "routing": {"model": "old"}}, "b": {},
    }}
    with pytest.raises(InstanceAuthorizationError):
        api.save_users(payload, user_context=MEMBER)
    assert not store._service.load_state().users["slack::old"].enabled
    with pytest.raises(StaleScopeAgentBindingError):
        api.save_users({"platform": "slack", "users": {"x": {"routing": {"bot_handle": "main"}}}}, user_context=OWNER)
    saved = api.save_users(payload, user_context=OWNER)["users"]
    assert set(saved) == {"old", "a", "b"}
    assert saved["old"]["enabled"] and saved["old"]["routing"]["bot_handle"] is None
    assert saved["old"]["custom_cwd"] == "/keep"
    for uid in ("a", "b"):
        assert saved[uid]["bot_available"] is True and saved[uid]["custom_cwd"] is None
        assert RoutingSettings(**saved[uid]["routing"]) == RoutingSettings(bot_handle="main")
    # A later Owner switch, then re-enable and code replay, must not restore main.
    with BotService() as bots:
        bots.create_bot(display_name="Other", handle="other")
    api.patch_scope_settings({
        "platform": "slack", "scope": "user", "id": "a", "expected_agent_name": None,
        "expected_bot_handle": "main", "changes": {"enabled": False, "routing": {"bot_handle": "other"}},
    }, user_context=OWNER)
    code = store.create_bind_code().code
    for enabled in (False, True):
        if enabled:
            api.save_users({"platform": "slack", "users": {"a": {"enabled": True}}}, user_context=OWNER)
        assert not store.bind_user_with_code("a", "A", code, platform="slack")[0]
        user = store.get_user("a", "slack")
        assert user.enabled == enabled and user.routing.bot_handle == "other"
        assert store.validate_bind_code(code) is not None


def test_owner_add_cannot_overwrite_a_concurrently_bound_user(store, monkeypatch):
    save = SettingsStore.save

    def save_after_winner(candidate, **kwargs):
        if kwargs.get("new_dm_keys"):
            store.update_user("u", UserSettings(display_name="Winner", enabled=False), platform="slack")
        return save(candidate, **kwargs)

    monkeypatch.setattr(SettingsStore, "save", save_after_winner)
    with pytest.raises(StaleScopeAgentBindingError):
        api.save_users({"platform": "slack", "users": {"u": {}}}, user_context=OWNER)
    assert store._service.load_state().users["slack::u"] == UserSettings(display_name="Winner", enabled=False)


def test_wechat_qr_rearms_only_hint_for_an_existing_disabled_user(store, monkeypatch):
    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(runtime=SimpleNamespace(default_cwd="/agent")))
    store.update_user("old", UserSettings(enabled=False, is_admin=True, custom_cwd="/keep"), platform="wechat")
    assert api.auto_bind_wechat_user("old")["already_bound"]
    old = store.get_user("old", "wechat")
    assert old.pending_bind_menu_hint and not old.enabled and old.custom_cwd == "/keep" and not old.routing.bot_handle
    assert api.auto_bind_wechat_user("new") == {
        "ok": True, "is_admin": True, "already_bound": False, "pending_bind_menu_hint": True,
    }
    new = store._service.load_state().users["wechat::new"]
    assert new.routing == RoutingSettings(bot_handle="main") and new.custom_cwd is None
    assert not new.dm_chat_id
    with BotService() as bots:
        main = bots.ensure_main_bot()
    target = destination(store._service.engine, main.session_id, parse_room("wechat::user::new"), None)
    assert target.user_id == target.channel_id == "new"


@pytest.mark.parametrize("race", ["revoke", "consume", "disabled", "enabled", "admin", "archive"])
def test_competing_write_after_code_preflight(store, monkeypatch, race):
    code = store.create_bind_code().code
    validate = store.validate_bind_code

    def preflight(candidate):
        valid = validate(candidate)
        assert valid is not None
        with closing(SettingsStore()) as other:
            if race == "revoke":
                assert other.deactivate_bind_code(code)
            elif race == "consume":
                assert other.bind_user_with_code("winner", "Winner", code, platform="slack")[0]
            elif race == "archive":
                with other._service.engine.begin() as conn:
                    conn.execute(update(agents).values(archived_at="2026-01-01"))
            else:
                other.update_user("first" if race == "admin" else "u", UserSettings(
                    display_name="Prior", is_admin=True, enabled=race != "disabled",
                ), platform="slack")
        return valid

    monkeypatch.setattr(store, "validate_bind_code", preflight)
    outcome = store.bind_user_with_code("u", "User", code, platform="slack")
    state = store._service.load_state()
    user = state.users.get("slack::u")
    usage = state.bind_codes[0]
    if race in ("admin", "archive"):
        assert outcome == (True, race != "admin")
        assert user.routing.bot_handle == ("main" if race == "admin" else None)
        assert not usage.is_active and usage.used_by == ["slack::u"]
    elif race in ("disabled", "enabled"):
        assert outcome == (False, False) and usage.is_active and not usage.used_by
        assert user.display_name == "Prior" and user.enabled == (race == "enabled") and not user.routing.bot_handle
    else:
        assert outcome == (False, False) and user is None and not usage.is_active
        assert usage.used_by == (["slack::winner"] if race == "consume" else [])


@pytest.mark.parametrize("failure", ["empty", "removed", "disabled", "wrong_backend", "exception"])
def test_unavailable_main_never_picks_another_bot_or_backfills(store, monkeypatch, failure):
    if failure != "empty":
        with BotService() as bots:
            bots.create_bot(display_name="Other", handle="other")
    with closing(VibeAgentStore()) as catalog:
        main = catalog.get_main_bot_agent()
    if failure == "exception":
        monkeypatch.setattr("core.bots.list_bots_in", Mock(side_effect=RuntimeError("lookup failed")))
    else:
        changes = {"empty": {"archived_at": "2026-01-01"}, "removed": {"metadata_json": "{}"},
                   "disabled": {"enabled": 0}, "wrong_backend": {"backend": "claude"}}
        with store._service.engine.begin() as conn:
            conn.execute(update(agents).where(agents.c.id == main.id).values(**changes[failure]))
    code = store.create_bind_code().code
    assert store.bind_user_with_code("u", "User", code, platform="slack") == (True, True)
    assert store.get_user("u", "slack").routing == RoutingSettings()
    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(runtime=SimpleNamespace(default_cwd="/agent")))
    assert api.auto_bind_wechat_user("wx")["ok"]
    assert store.get_user("wx", "wechat").custom_cwd == "/agent"
    saved = api.save_users({"platform": "telegram", "users": {"u": {}}}, user_context=OWNER)
    assert saved["users"]["u"]["routing"]["bot_handle"] is None
    if failure == "disabled":
        with store._service.engine.begin() as conn:
            conn.execute(update(agents).where(agents.c.id == main.id).values(enabled=1))
        assert api.auto_bind_wechat_user("wx")["already_bound"]
        assert store.get_user("wx", "wechat").routing.bot_handle is None


def test_no_creation_grant_on_import_reload_im_edits_or_ambient_authority(store, tmp_path):
    imported, _ = parse_settings_payload({"scopes": {"user": {"slack": {
        "prior": {"routing": {"bot_handle": "main"}},
    }}}})
    store._service.save_state(imported)
    manager = SettingsManager(platform="slack")
    assert store.get_user("prior", "slack").routing.bot_handle is None
    with pytest.raises(InstanceAuthorizationError):
        manager.set_channel_routing("prior", RoutingSettings(bot_handle="main"))
    # CLI/socket/tool invocation authority (even Owner) isn't an explicit Web principal.
    from vibe.authorization import AuthorizationContext

    viewer = AuthorizationContext(instance_role="viewer", is_remote=True, subject="sub-v")
    injected = {"platform": "slack", "new_dm_key": "slack::prior", "new_dm_keys": ["slack::prior"]}
    with invocation_authority(OWNER):
        for caller in (None, viewer):
            with pytest.raises(InstanceAuthorizationError):
                api.patch_scope_settings({**injected, "scope": "user", "id": "prior", "expected_agent_name": None,
                                          "expected_bot_handle": None, "changes": {"routing": {"bot_handle": "main"}}},
                                         user_context=caller)
        api.save_users({**injected, "users": {"local": {}}})
    # Reopen a restored SQLite image, not the process cache. Neither opening
    # nor the first subsequent ordinary save should install the default.
    import sqlite3

    restored = tmp_path / "restored"
    restored.mkdir()
    with closing(sqlite3.connect(store.db_path)) as source, closing(sqlite3.connect(restored / "vibe.sqlite")) as dest:
        source.backup(dest)
    with closing(SettingsStore(restored / "settings.json")) as reopened:
        reopened.save()
        assert set(reopened.settings.users) == {"slack::prior", "slack::local"}
        assert not any(user.routing.bot_handle for user in reopened.settings.users.values())
