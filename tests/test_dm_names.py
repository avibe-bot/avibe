"""Bound DM names are optional labels, never routing or sender identity."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from config.v2_settings import SettingsStore, UserSettings
from core.dm_names import DMNames
from storage.models import scopes
from storage.settings_service import fill_dm_display_name
from vibe import api
from vibe.authorization import instance_owner_context


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    SettingsStore.reset_instance()
    yield SettingsStore.get_instance()
    SettingsStore.reset_instance()


def _edit(platform, uid, **fields):
    payload = {"platform": platform, "users": {uid: fields}}
    return api.save_users(payload, user_context=instance_owner_context())["users"][uid]


def test_read_legacy_junk_and_preserve_omitted_name_across_stale_saves(store):
    store.set_users_for_platform("wechat", {"X": UserSettings(), "Y": UserSettings()})
    store.save()
    with store._service.engine.begin() as conn:
        for uid, junk in (("X", "WeChat User"), ("Y", " y ")):
            conn.execute(scopes.update().where(scopes.c.native_id == uid).values(display_name=junk))
    SettingsStore.reset_instance()
    for user in api.get_users("wechat")["users"].values():
        assert user["display_name"] == "" and user["display_name_custom"] is False
    stale = SettingsStore()
    try:
        _edit("wechat", "X", display_name="A\n[B]\u202e<id>\x00")
        stale.get_user("X", "wechat").custom_cwd = "/keep"
        stale.save()
        saved = _edit("wechat", "X", enabled=False)
        assert saved["display_name"] == "A (B)(id)" and saved["display_name_custom"] is True
        assert saved["custom_cwd"] == "/keep"
    finally:
        stale.close()


@pytest.mark.parametrize("edit_id", ["changed", "other"])
def test_member_preferences_survive_concurrent_dm_name_learning(store, monkeypatch, edit_id):
    """PERMISSIONS-013: a name learned after the Web read is not a Member edit."""
    from vibe.authorization import AuthorizationContext, InstanceAuthorizationError

    store.set_users_for_platform("slack", {"changed": UserSettings(), "other": UserSettings()})
    store.save()
    save = SettingsStore.save

    def learn_before_lock(candidate, **kwargs):
        with store._service.engine.begin() as conn:
            fill_dm_display_name(conn, "slack", "changed", "Alice")
        save(candidate, **kwargs)

    monkeypatch.setattr(SettingsStore, "save", learn_before_lock)
    member = AuthorizationContext(instance_role="member")
    payload = {"platform": "slack", "users": {edit_id: {"custom_cwd": "/keep"}}}
    users = api.save_users(payload, user_context=member)["users"]
    assert users[edit_id]["custom_cwd"] == "/keep"
    assert users["changed"]["display_name"] == "Alice" and not users["changed"]["display_name_custom"]
    with pytest.raises(InstanceAuthorizationError):
        api.save_users({"platform": "slack", "users": {"changed": {"display_name": ""}}}, user_context=member)


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["slack", "discord", "lark"])
async def test_owner_wins_inflight_backfill_then_clear_allows_refill(store, platform):
    store.set_users_for_platform(platform, {"U": UserSettings(show_message_types=["assistant", "toolcall"])})
    store.save()
    started, release = asyncio.Event(), asyncio.Event()

    async def fetch(uid):
        started.set()
        await release.wait()
        return {"display_name": "nick" * 25}

    client = SimpleNamespace(get_user_info=AsyncMock(side_effect=fetch))
    names = DMNames()
    names.start(platform, client)
    await asyncio.wait_for(started.wait(), 3)
    assert not api.get_users(platform)["users"]["U"]["display_name"]
    _edit(platform, "U", display_name="Owner remark")
    release.set()
    await names._tasks[platform]
    user = api.get_users(platform)["users"]["U"]
    assert user["display_name"] == "Owner remark" and user["display_name_custom"]
    assert user["show_message_types"] == ["assistant", "toolcall"]
    cleared = _edit(platform, "U", display_name="")
    assert not cleared["display_name"] and not cleared["display_name_custom"]
    names.start(platform, client)
    await names._tasks[platform]
    client.get_user_info.assert_awaited_once_with("U")
    with store._service.engine.begin() as conn:
        fill_dm_display_name(conn, platform, "U", "another nickname")
        assert conn.scalar(select(scopes.c.display_name).where(scopes.c.native_id == "U")) == "nick" * 20
    echoed = _edit(platform, "U", display_name="nick" * 20, display_name_custom=True)
    assert not echoed["display_name_custom"]


@pytest.mark.asyncio
async def test_bounded_backfill_backoff_timeout_and_shutdown(store, monkeypatch):
    store.set_users_for_platform("slack", {f"U{i}": UserSettings() for i in range(25)})
    store.save()
    names = DMNames()
    client = SimpleNamespace(get_user_info=AsyncMock(side_effect=RuntimeError("missing_scope")))
    names.start("slack", client)
    await names._tasks["slack"]
    assert client.get_user_info.await_count == 20
    assert not await names.lookup(client, "slack", client.get_user_info.await_args.args[0])
    assert client.get_user_info.await_count == 20
    started = asyncio.Event()

    async def hang(uid):
        started.set()
        await asyncio.Event().wait()

    client.get_user_info = AsyncMock(side_effect=hang)
    monkeypatch.setattr("core.dm_names._LOOKUP_SECONDS", 0.02)
    assert not await names.lookup(client, "discord", "7")
    assert not await names.lookup(client, "discord", "7")
    client.get_user_info.assert_awaited_once_with("7")
    started.clear()
    monkeypatch.setattr("core.dm_names._LOOKUP_SECONDS", 3)
    await names.stop("slack")
    names.start("slack", client)
    await asyncio.wait_for(started.wait(), 3)
    await asyncio.wait_for(names.stop(), 1)
    assert all(not u["display_name"] for u in api.get_users("slack")["users"].values())


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [True, False])
async def test_clear_returns_empty_and_retries_only_that_binding_without_waiting(store, monkeypatch, bulk):
    from vibe import internal_client

    store.set_users_for_platform("slack", {"U": UserSettings(), "other": UserSettings()})
    store.save()
    names = DMNames()
    client = SimpleNamespace(get_user_info=AsyncMock(side_effect=TimeoutError()))
    assert not await names.lookup(client, "slack", "U")
    started, release = asyncio.Event(), asyncio.Event()

    async def fetch(uid):
        started.set()
        await release.wait()
        return {"name": "Alice"}

    client.get_user_info = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(internal_client, "notify_dm_names_cleared", lambda p, ids: names.refresh(p, client, ids))
    _edit("slack", "U", display_name="Remark")
    if bulk:
        cleared = _edit("slack", "U", display_name="")
    else:
        cleared = api.patch_scope_settings({
            "scope": "user", "id": "U", "platform": "slack", "changes": {"display_name": ""},
        }, user_context=instance_owner_context())["settings"]
    assert not cleared["display_name"] and not cleared["display_name_custom"]
    await asyncio.wait_for(started.wait(), 2)
    assert not api.get_users("slack")["users"]["U"]["display_name"]
    release.set()
    await names._refreshes["slack"]
    client.get_user_info.assert_awaited_once_with("U")
    users = api.get_users("slack")["users"]
    assert users["U"]["display_name"] == "Alice" and not users["U"]["display_name_custom"]
    assert not users["other"]["display_name"]


@pytest.mark.asyncio
async def test_telegram_learns_only_from_the_sending_user():
    names = DMNames()
    client = SimpleNamespace(get_user_info=AsyncMock())
    names.start("telegram", client)
    data = {"raw_message": {"from": {"id": 8, "first_name": "Ada"}}}
    assert not await names.lookup(client, "telegram", "8")
    assert not await names.lookup(client, "telegram", "7", data)
    assert await names.lookup(client, "telegram", "8", data) == "Ada"
    client.get_user_info.assert_not_called()
