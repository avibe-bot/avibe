from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.v2_settings import ChannelSettings, SettingsStore, UserSettings
from config.v2_config import UpdateConfig
from core import update_checker
from core.update_checker import UpdateChecker


RELEASE_URL_101 = "https://github.com/avibe-bot/avibe/releases/tag/v1.0.1"


@pytest.fixture(autouse=True)
def _no_askill_reconcile(monkeypatch):
    """Every update check also reconciles the managed askill, which downloads it from GitHub
    when the machine has none (#2531). The tests of that reconcile patch their own stand-in."""

    monkeypatch.setattr("vibe.api.reconcile_askill_auto_update", lambda: {"ok": True, "skipped": True})


class _StubSettingsManager:
    def __init__(self, store):
        self._store = store

    def get_store(self):
        return self._store


class _StubController:
    def __init__(self, store):
        self.settings_manager = _StubSettingsManager(store)
        self.config = type("Config", (), {"platform": "slack"})()
        self.im_client = object()
        self.im_clients = {}
        self.ready_platforms = None

    def is_im_transport_ready(self, platform: str) -> bool:
        return self.ready_platforms is None or platform in self.ready_platforms


class _FakeIMClient:
    def __init__(self, message_id="msg-1", edit_result=True):
        self.message_id = message_id
        self.edit_result = edit_result
        self.dm_calls = []
        self.edit_calls = []
        self.send_calls = []

    async def send_dm(self, user_id: str, text: str, **kwargs):
        self.dm_calls.append((user_id, text, kwargs))
        return self.message_id

    async def edit_message(self, context, message_id: str, text: str, **kwargs):
        self.edit_calls.append((context, message_id, text, kwargs))
        return self.edit_result

    async def send_message(self, context, text: str, **kwargs):
        self.send_calls.append((context, text, kwargs))
        return self.message_id


def test_get_admin_user_ids_includes_all_platforms(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    store = SettingsStore.get_instance()
    store.set_users_for_platform("slack", {"U1": UserSettings(display_name="Slack", is_admin=True)})
    store.set_users_for_platform("discord", {"D1": UserSettings(display_name="Discord", is_admin=True)})
    store.save()

    checker = UpdateChecker(_StubController(store), UpdateConfig())

    admin_ids = checker._get_admin_user_ids()

    assert set(admin_ids) == {"slack::U1", "discord::D1"}


@pytest.mark.parametrize("language, action_label", [("en", "Update Now"), ("zh", "立即更新")])
def test_update_notification_admin_dms_include_buttons_except_wechat(
    monkeypatch, tmp_path, sqlite_schema_db_factory, language, action_label
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    store = SettingsStore.get_instance()
    store.set_users_for_platform("slack", {"U1": UserSettings(display_name="Slack", is_admin=True)})
    store.set_users_for_platform("discord", {"123456789012345678": UserSettings(display_name="Discord", is_admin=True)})
    store.set_users_for_platform("telegram", {"123456": UserSettings(display_name="Telegram", is_admin=True)})
    store.set_users_for_platform("lark", {"ou_admin": UserSettings(display_name="Lark", is_admin=True)})
    store.set_users_for_platform("wechat", {"wx_admin": UserSettings(display_name="WeChat", is_admin=True)})
    store.save()

    controller = _StubController(store)
    clients = {platform: _FakeIMClient() for platform in ["slack", "discord", "telegram", "lark", "wechat"]}
    controller.im_clients = clients
    controller.im_client = clients["slack"]
    controller.config.language = language
    checker = UpdateChecker(controller, UpdateConfig())

    delivered = asyncio.run(checker._send_update_notification("1.0.0", "1.0.1"))

    assert delivered is True
    for client in clients.values():
        assert "1.0.0" in client.dm_calls[0][1]
        assert "`" not in client.dm_calls[0][1]
    slack_kwargs = clients["slack"].dm_calls[0][2]
    assert "1.0.0" in slack_kwargs["blocks"][0]["text"]["text"]
    assert "`" not in slack_kwargs["blocks"][0]["text"]["text"]
    assert slack_kwargs["blocks"][1]["elements"][0]["text"]["text"] == action_label
    assert slack_kwargs["blocks"][1]["elements"][0]["action_id"] == "vibe_update_now"
    assert slack_kwargs["blocks"][1]["elements"][0]["value"] == "1.0.1"
    assert f"<{RELEASE_URL_101}|1.0.1>" in slack_kwargs["blocks"][0]["text"]["text"]
    assert RELEASE_URL_101 in clients["slack"].dm_calls[0][1]

    for platform in ["discord", "telegram", "lark"]:
        text = clients[platform].dm_calls[0][1]
        assert f"[1.0.1]({RELEASE_URL_101})" in text
        kwargs = clients[platform].dm_calls[0][2]
        keyboard = kwargs["keyboard"]
        assert keyboard.buttons[0][0].text == action_label
        assert keyboard.buttons[0][0].callback_data == "vibe_update_now:1.0.1"

    assert f"1.0.1 ({RELEASE_URL_101})" in clients["wechat"].dm_calls[0][1]
    assert "keyboard" not in clients["wechat"].dm_calls[0][2]


@pytest.mark.parametrize("language, action_label", [("en", "Update Now"), ("zh", "立即更新")])
@pytest.mark.parametrize("platform", ["slack", "discord"])
def test_update_notification_legacy_fallback_preserves_plain_versions_and_actions(
    monkeypatch, tmp_path, sqlite_schema_db_factory, language, action_label, platform
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    store = SettingsStore.get_instance()
    store.set_channels_for_platform("discord", {"123456789012345678": ChannelSettings(enabled=True)})
    controller = _StubController(store)
    controller.config.platform = platform
    controller.config.language = language
    client = _FakeIMClient()
    client.web_client = SimpleNamespace(chat_postMessage=AsyncMock(return_value={"ok": True}))
    client.send_message_with_buttons = AsyncMock(return_value="msg-1")
    controller.im_clients = {platform: client}
    controller.im_client = client
    controller.get_im_client_for_context = lambda context: client
    checker = UpdateChecker(controller, UpdateConfig())
    monkeypatch.setattr(checker, "_get_workspace_owner_id", AsyncMock(return_value="U1"))
    monkeypatch.setattr(checker, "_open_dm_channel", AsyncMock(return_value="D1"))

    assert asyncio.run(checker._send_update_notification("1.0.0", "1.0.1")) is True

    if platform == "slack":
        payload = client.web_client.chat_postMessage.call_args.kwargs
        assert "`" not in payload["text"]
        text = payload["blocks"][0]["text"]["text"]
        assert f"<{RELEASE_URL_101}|1.0.1>" in text
        button = payload["blocks"][1]["elements"][0]
        assert button["text"]["text"] == action_label
        assert button["action_id"] == "vibe_update_now"
        assert button["value"] == "1.0.1"
    else:
        _, text, keyboard = client.send_message_with_buttons.call_args.args
        assert f"[1.0.1]({RELEASE_URL_101})" in text
        assert keyboard.buttons[0][0].text == action_label
        assert keyboard.buttons[0][0].callback_data == "vibe_update_now:1.0.1"
    assert "1.0.0" in text
    assert "`" not in text


def test_update_notification_release_url_normalizes_github_tags():
    assert update_checker._github_release_url("1.0.1") == RELEASE_URL_101
    assert update_checker._github_release_url("v1.0.1") == RELEASE_URL_101
    assert (
        update_checker._github_release_url("gh-v2.2.8rc1")
        == "https://github.com/avibe-bot/avibe/releases/tag/gh-v2.2.8rc1"
    )
    # An offered release candidate is a GitHub-only gh-v tag, never a v tag.
    assert (
        update_checker._github_release_url("3.2.6rc2")
        == "https://github.com/avibe-bot/avibe/releases/tag/gh-v3.2.6rc2"
    )


def test_update_notification_policy_marker_parses_hidden_release_metadata():
    body = """
    ## Changes

    - Small internal fix.

    <!-- vibe-remote:update-notification=none -->
    """

    assert update_checker._parse_update_notification_policy(body) == "none"
    assert update_checker._parse_update_notification_policy("<!-- avibe:update-notification=none -->") == "none"
    assert update_checker._parse_update_notification_policy("## Changes") == "default"
    assert update_checker._parse_update_notification_policy(None) == "default"


def test_fetch_update_notification_policy_reads_github_release_body():
    payload = b'{"body": "<!-- vibe-remote:update-notification=none -->"}'

    with patch.object(update_checker.urllib.request, "urlopen", return_value=_FakeResponse(payload)) as urlopen:
        info = update_checker._fetch_update_notification_policy_sync("1.0.1")

    req = urlopen.call_args.args[0]
    assert req.full_url == "https://api.github.com/repos/avibe-bot/avibe/releases/tags/v1.0.1"
    assert req.headers["User-agent"] == "avibe-os"
    assert info == {"version": "1.0.1", "policy": "none", "error": None}


def test_wechat_update_refusal_has_one_recipient_free_diagnostic(caplog, monkeypatch, tmp_path):
    from modules.im.wechat import WeChatBot, WeChatConfig

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    user_id = "private-recipient"
    bot = WeChatBot(WeChatConfig(bot_token="test-token"))
    bot._remember_context_token(user_id, "private-context")
    controller = _StubController(SimpleNamespace(get_admins=lambda: {f"wechat::{user_id}": True}))
    controller.im_clients = {"wechat": bot}
    checker = UpdateChecker(controller, UpdateConfig())

    caplog.set_level(logging.INFO)
    refusal = AsyncMock(return_value={"ret": -2, "errmsg": "prepare failed"})
    with patch("modules.im.wechat.wechat_api.send_message", new=refusal) as send:
        assert asyncio.run(checker._send_update_notification("1.0.0", "1.0.1")) is False
    send.assert_awaited_once()
    assert [r.name for r in caplog.records if r.levelno >= logging.WARNING] == ["modules.im.wechat"]
    assert "code=-2 prepare failed" in caplog.text
    assert user_id not in caplog.text
    assert "private-context" not in caplog.text


def test_update_notification_returns_false_when_all_admin_dms_fail(monkeypatch, tmp_path, sqlite_schema_db_factory, caplog):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    store = SettingsStore.get_instance()
    store.set_users_for_platform("discord", {"123456789012345678": UserSettings(display_name="Discord", is_admin=True)})
    store.set_users_for_platform("telegram", {"123456": UserSettings(display_name="Telegram", is_admin=True)})
    store.save()

    controller = _StubController(store)
    controller.im_clients = {
        "discord": _FakeIMClient(message_id=None),
        "telegram": _FakeIMClient(message_id=None),
    }
    checker = UpdateChecker(controller, UpdateConfig())

    delivered = asyncio.run(checker._send_update_notification("1.0.0", "1.0.1"))

    assert delivered is False
    assert caplog.text.count("send_dm returned None") == 2


def test_failed_update_notification_does_not_defer_idle_auto_update(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    store = SettingsStore.get_instance()
    store.set_users_for_platform("discord", {"123456789012345678": UserSettings(display_name="Discord", is_admin=True)})
    store.save()

    controller = _StubController(store)
    controller.im_clients = {"discord": _FakeIMClient(message_id=None)}
    checker = UpdateChecker(controller, UpdateConfig(check_interval_minutes=1, notify_admins=True, auto_update=True))
    checker.state.last_activity_at = time.time() - 3600
    monkeypatch.setattr(
        update_checker,
        "_fetch_pypi_version_sync",
        lambda: {"current": "1.0.0", "latest": "1.0.1", "has_update": True, "error": None},
    )
    monkeypatch.setattr(
        update_checker,
        "_fetch_update_notification_policy_sync",
        lambda version: {"version": version, "policy": "default", "error": None},
    )
    monkeypatch.setattr(checker, "_is_idle", lambda: True)
    monkeypatch.setattr("vibe.runtime.get_service_main_path", lambda: Path("/pkg/service_main.py"))
    monkeypatch.setattr(update_checker, "get_running_vibe_path", lambda: "/tmp/vibe")
    performed = []

    async def fake_perform_update(target_version, **kwargs):
        performed.append((target_version, kwargs))
        return {"ok": True, "restarting": False, "message": "ok"}

    monkeypatch.setattr(checker, "_perform_update", fake_perform_update)

    asyncio.run(checker._do_check())

    assert checker.state.notified_version is None
    assert checker.state.notified_at is None
    assert performed == [("1.0.1", {})]


def test_partial_admin_transport_readiness_defers_all_notifications_and_auto_update(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    store = SettingsStore.get_instance()
    store.set_users_for_platform(
        "discord",
        {"123456789012345678": UserSettings(display_name="Discord", is_admin=True)},
    )
    store.set_users_for_platform("slack", {"U1": UserSettings(display_name="Slack", is_admin=True)})
    store.save()

    controller = _StubController(store)
    controller.ready_platforms = {"slack"}
    discord = _FakeIMClient()
    slack = _FakeIMClient()
    controller.im_clients = {"discord": discord, "slack": slack}
    controller.im_client = slack
    checker = UpdateChecker(
        controller,
        UpdateConfig(check_interval_minutes=1, notify_admins=True, auto_update=True),
    )
    checker.state.last_activity_at = time.time() - 3600
    monkeypatch.setattr(
        update_checker,
        "_fetch_pypi_version_sync",
        lambda: {"current": "1.0.0", "latest": "1.0.1", "has_update": True, "error": None},
    )
    monkeypatch.setattr(
        update_checker,
        "_fetch_update_notification_policy_sync",
        lambda version: {"version": version, "policy": "default", "error": None},
    )
    monkeypatch.setattr(checker, "_is_idle", lambda: True)
    monkeypatch.setattr("vibe.runtime.get_service_main_path", lambda: Path("/pkg/service_main.py"))
    monkeypatch.setattr(update_checker, "get_running_vibe_path", lambda: "/tmp/vibe")
    performed = []

    async def fake_perform_update(target_version, **kwargs):
        performed.append((target_version, kwargs))
        return {"ok": True, "restarting": False, "message": "ok"}

    monkeypatch.setattr(checker, "_perform_update", fake_perform_update)

    asyncio.run(checker._do_check())

    assert discord.dm_calls == []
    assert slack.dm_calls == []
    assert checker.state.notified_at is None
    assert performed == []

    controller.ready_platforms.add("discord")
    asyncio.run(checker._do_check())

    assert len(discord.dm_calls) == 1
    assert len(slack.dm_calls) == 1
    assert checker.state.notified_version == "1.0.1"
    assert checker.state.notified_at is not None
    assert performed == []


def test_stale_admin_transport_does_not_block_auto_update(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    store = SettingsStore.get_instance()
    store.set_users_for_platform(
        "discord",
        {"123456789012345678": UserSettings(display_name="Disabled Discord", is_admin=True)},
    )
    store.save()

    controller = _StubController(store)
    controller.ready_platforms = {"slack"}
    slack = _FakeIMClient()
    controller.im_clients = {"slack": slack}
    controller.im_client = slack
    checker = UpdateChecker(
        controller,
        UpdateConfig(check_interval_minutes=1, notify_admins=True, auto_update=True),
    )
    checker.state.last_activity_at = time.time() - 3600
    monkeypatch.setattr(
        update_checker,
        "_fetch_pypi_version_sync",
        lambda: {"current": "1.0.0", "latest": "1.0.1", "has_update": True, "error": None},
    )
    monkeypatch.setattr(
        update_checker,
        "_fetch_update_notification_policy_sync",
        lambda version: {"version": version, "policy": "default", "error": None},
    )
    monkeypatch.setattr(checker, "_is_idle", lambda: True)
    monkeypatch.setattr("vibe.runtime.get_service_main_path", lambda: Path("/pkg/service_main.py"))
    monkeypatch.setattr(update_checker, "get_running_vibe_path", lambda: "/tmp/vibe")
    performed = []

    async def fake_perform_update(target_version, **kwargs):
        performed.append((target_version, kwargs))
        return {"ok": True, "restarting": False, "message": "ok"}

    monkeypatch.setattr(checker, "_perform_update", fake_perform_update)

    asyncio.run(checker._do_check())

    assert slack.dm_calls == []
    assert performed == [("1.0.1", {})]


def test_no_admin_discord_without_fallback_does_not_block_auto_update(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    controller = _StubController(SettingsStore.get_instance())
    controller.config.platform = "discord"
    controller.ready_platforms = set()
    controller.im_clients = {"discord": _FakeIMClient()}
    checker = UpdateChecker(
        controller,
        UpdateConfig(check_interval_minutes=1, notify_admins=True, auto_update=True),
    )
    checker.state.last_activity_at = time.time() - 3600
    monkeypatch.setattr(
        update_checker,
        "_fetch_pypi_version_sync",
        lambda: {"current": "1.0.0", "latest": "1.0.1", "has_update": True, "error": None},
    )
    monkeypatch.setattr(
        update_checker,
        "_fetch_update_notification_policy_sync",
        lambda version: {"version": version, "policy": "default", "error": None},
    )
    monkeypatch.setattr(checker, "_is_idle", lambda: True)
    monkeypatch.setattr("vibe.runtime.get_service_main_path", lambda: Path("/pkg/service_main.py"))
    monkeypatch.setattr(update_checker, "get_running_vibe_path", lambda: "/tmp/vibe")
    performed = []

    async def fake_perform_update(target_version, **kwargs):
        performed.append((target_version, kwargs))
        return {"ok": True, "restarting": False, "message": "ok"}

    monkeypatch.setattr(checker, "_perform_update", fake_perform_update)

    asyncio.run(checker._do_check())

    assert checker.state.notified_at is None
    assert performed == [("1.0.1", {})]


def test_silent_release_metadata_skips_notifications_and_auto_update(monkeypatch, tmp_path, sqlite_schema_db_factory):
    """A silent release the release index could not mark is still never installed unattended."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    store = SettingsStore.get_instance()
    store.set_users_for_platform("slack", {"U1": UserSettings(display_name="Slack", is_admin=True)})
    store.save()

    controller = _StubController(store)
    controller.im_clients = {"slack": _FakeIMClient()}
    controller.im_client = controller.im_clients["slack"]
    checker = UpdateChecker(controller, UpdateConfig(check_interval_minutes=1, notify_admins=True, auto_update=True))
    checker.state.last_activity_at = time.time() - 3600
    monkeypatch.setattr(
        update_checker,
        "_fetch_pypi_version_sync",
        lambda: {"current": "1.0.0", "latest": "1.0.1", "has_update": True, "error": None},
    )
    monkeypatch.setattr(
        update_checker,
        "_fetch_update_notification_policy_sync",
        lambda version: {"version": version, "policy": "none", "error": None},
    )
    monkeypatch.setattr(checker, "_is_idle", lambda: True)
    monkeypatch.setattr("vibe.runtime.get_service_main_path", lambda: Path("/pkg/service_main.py"))
    monkeypatch.setattr(update_checker, "get_running_vibe_path", lambda: "/tmp/vibe")
    notified = []
    performed = []

    async def fake_send_update_notification(current, latest):
        notified.append((current, latest))
        return True

    async def fake_perform_update(target_version, **kwargs):
        performed.append((target_version, kwargs))
        return {"ok": True, "restarting": False, "message": "ok"}

    monkeypatch.setattr(checker, "_send_update_notification", fake_send_update_notification)
    monkeypatch.setattr(checker, "_perform_update", fake_perform_update)

    asyncio.run(checker._do_check())

    assert notified == []
    assert checker.state.notified_version is None
    assert checker.state.notified_at is None
    assert performed == []


def test_periodic_check_discovers_automatically_and_admin_actions_explicitly(monkeypatch):
    """The periodic check skips silent releases; an admin's update button still sees them."""
    monkeypatch.setattr(update_checker, "get_build_identity", lambda: SimpleNamespace(kind="package"))
    monkeypatch.setattr(update_checker, "is_desktop_managed_runtime", lambda: False)
    monkeypatch.setattr(update_checker, "prerelease_updates_enabled", lambda: True)
    seen = []

    def fake_latest(current, *, prereleases, announced_only):
        seen.append(announced_only)
        return {"current": current, "latest": None, "has_update": False, "error": None}

    monkeypatch.setattr(update_checker, "get_latest_version_info", fake_latest)
    checker = UpdateChecker(_StubController(SimpleNamespace()), UpdateConfig())

    update_checker._fetch_pypi_version_sync()
    asyncio.run(checker._get_version_info_async())

    assert seen == [True, False]


@pytest.mark.parametrize(
    ("listed", "policy", "installs"),
    [
        # The release index lists it without the marker: announced, notes are not read.
        (True, None, True),
        # Not indexed yet: its notes decide, and unreadable notes wait for a later check.
        (False, {"policy": "default", "error": None}, True),
        (False, {"policy": "none", "error": None}, False),
        (False, {"policy": "default", "error": "rate limited"}, False),
    ],
)
def test_auto_update_needs_a_positively_announced_release(
    monkeypatch, tmp_path, sqlite_schema_db_factory, listed, policy, installs
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    checker = UpdateChecker(
        _StubController(SettingsStore.get_instance()),
        UpdateConfig(check_interval_minutes=1, notify_admins=False, auto_update=True),
    )
    monkeypatch.setattr(
        update_checker,
        "_fetch_pypi_version_sync",
        lambda: {"current": "1.0.0", "latest": "1.0.1", "has_update": True, "error": None, "announced": listed},
    )
    monkeypatch.setattr(
        update_checker,
        "_fetch_update_notification_policy_sync",
        lambda version: {"version": version, **policy} if policy else pytest.fail("an indexed release needs no notes"),
    )
    monkeypatch.setattr(checker, "_is_idle", lambda: True)
    monkeypatch.setattr("vibe.runtime.get_service_main_path", lambda: Path("/pkg/service_main.py"))
    monkeypatch.setattr(update_checker, "get_running_vibe_path", lambda: "/tmp/vibe")
    performed = []

    async def fake_perform_update(target_version, **kwargs):
        performed.append(target_version)
        return {"ok": True, "restarting": True, "message": "ok"}

    monkeypatch.setattr(checker, "_perform_update", fake_perform_update)

    asyncio.run(checker._do_check())

    assert performed == (["1.0.1"] if installs else [])


def test_update_check_reconciles_askill_even_when_product_auto_update_disabled(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    checker = UpdateChecker(
        _StubController(SettingsStore.get_instance()),
        UpdateConfig(check_interval_minutes=1, notify_admins=False, auto_update=False),
    )
    reconciled = []
    monkeypatch.setattr(
        "vibe.api.reconcile_askill_auto_update",
        lambda: reconciled.append(True) or {"ok": True, "action": "update"},
    )
    monkeypatch.setattr(
        update_checker,
        "_fetch_pypi_version_sync",
        lambda: {"current": "1.0.0", "latest": "1.0.1", "has_update": True, "error": None},
    )
    performed = []

    async def fake_perform_update(target_version, **kwargs):
        performed.append((target_version, kwargs))
        return {"ok": True, "restarting": False, "message": "ok"}

    monkeypatch.setattr(checker, "_perform_update", fake_perform_update)

    asyncio.run(checker._do_check())

    assert reconciled == [True]
    assert performed == []


def test_update_check_reconciles_askill_even_when_product_checks_disabled(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    checker = UpdateChecker(_StubController(SettingsStore.get_instance()), UpdateConfig(check_interval_minutes=0))
    reconciled = []
    monkeypatch.setattr(
        "vibe.api.reconcile_askill_auto_update",
        lambda: reconciled.append(True) or {"ok": True, "skipped": True, "reason": "up_to_date"},
    )
    monkeypatch.setattr(update_checker, "_fetch_pypi_version_sync", lambda: pytest.fail("product check should be skipped"))

    asyncio.run(checker._do_check())

    assert reconciled == [True]


def test_update_check_loop_catches_python_310_asyncio_timeout(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    checker = UpdateChecker(
        _StubController(SettingsStore.get_instance()),
        UpdateConfig(check_interval_minutes=1),
    )
    checker._running = True
    checks = []

    class LegacyAsyncioTimeout(Exception):
        pass

    async def fake_sleep(_delay):
        return None

    async def fake_do_check():
        checks.append(True)
        if len(checks) == 2:
            checker._running = False

    async def fake_wait_for(awaitable, *, timeout):
        del timeout
        awaitable.close()
        raise LegacyAsyncioTimeout

    monkeypatch.setattr(asyncio, "TimeoutError", LegacyAsyncioTimeout)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(asyncio, "wait_for", fake_wait_for)
    monkeypatch.setattr(checker, "_do_check", fake_do_check)
    monkeypatch.setattr(checker, "_reload_config", lambda: None)

    asyncio.run(checker._check_loop())

    assert checks == [True, True]


def test_perform_update_logs_python_versions(monkeypatch, tmp_path, sqlite_schema_db_factory, caplog):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    checker = UpdateChecker(_StubController(SettingsStore.get_instance()), UpdateConfig())
    message = "This update requires Python 3.12 or later. Avibe is using Python 3.10."
    failure = {"ok": False, "message": message, "install_failure": "python_version", "output": None}
    monkeypatch.setattr("vibe.api.do_upgrade", lambda *args, **kwargs: failure)
    assert asyncio.run(checker._perform_update("3.3.1")) == failure
    assert message in caplog.text


def test_perform_update_installs_the_release_it_was_given(monkeypatch, tmp_path, sqlite_schema_db_factory):
    """An unattended install resolves its own target, not whatever is newest (a silent release)."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    checker = UpdateChecker(_StubController(SettingsStore.get_instance()), UpdateConfig())
    targets = []

    def fake_do_upgrade(restart, *, target_version=None):
        targets.append(target_version)
        return {"ok": True, "restarting": True, "message": "ok", "output": None}

    monkeypatch.setattr("vibe.api.do_upgrade", fake_do_upgrade)

    result = asyncio.run(checker._perform_update("1.0.1"))

    assert result["ok"] is True
    assert targets == ["1.0.1"]
    marker = tmp_path / "state" / "pending_update_notification.json"
    assert json.loads(marker.read_text(encoding="utf-8"))["version"] == "1.0.1"


def test_update_marker_records_platform_for_non_slack_callbacks(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    checker = UpdateChecker(_StubController(SettingsStore.get_instance()), UpdateConfig())

    checker._write_update_marker("1.0.1", channel_id="123456", message_id="42", platform="telegram")

    marker = tmp_path / "state" / "pending_update_notification.json"
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["platform"] == "telegram"
    assert data["channel_id"] == "123456"
    assert data["message_id"] == "42"


@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("platform", ["slack", "discord", "telegram", "lark", "wechat"])
@pytest.mark.parametrize("route", ["edit", "admin_dm"])
@pytest.mark.parametrize("outcome", ["success", "mismatch"])
def test_post_update_notifications_use_plain_versions(
    monkeypatch, tmp_path, sqlite_schema_db_factory, language, platform, route, outcome
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    store = SettingsStore.get_instance()
    controller = _StubController(store)
    controller.config.language = language
    client = _FakeIMClient()
    client.web_client = SimpleNamespace(chat_update=AsyncMock(return_value={"ok": True}))
    controller.im_clients = {platform: client}
    checker = UpdateChecker(controller, UpdateConfig())
    if route == "admin_dm":
        store.set_users_for_platform(platform, {"admin": UserSettings(is_admin=True)})
        checker._write_update_marker("1.0.1", platform=platform)
    else:
        checker._write_update_marker("1.0.1", channel_id="123456", message_id="42", platform=platform)
    monkeypatch.setattr("vibe.__version__", "1.0.1" if outcome == "success" else "1.0.0", raising=False)

    assert asyncio.run(checker.check_and_send_post_update_notification()) is True

    if route == "admin_dm":
        text = client.dm_calls[0][1]
    elif platform == "slack":
        payload = client.web_client.chat_update.call_args.kwargs
        text = payload["text"]
        if outcome == "success":
            block_text = payload["blocks"][0]["text"]["text"]
            assert "1.0.1" in block_text
            assert "`" not in block_text
    else:
        text = client.edit_calls[0][2]
    assert "1.0.1" in text
    assert "`" not in text
    if outcome == "success":
        assert text == {
            "en": "✅ Avibe has been updated to 1.0.1",
            "zh": "✅ Avibe 已更新到 1.0.1",
        }[language]
    else:
        assert "1.0.0" in text
        assert {"en": "did not take effect", "zh": "没有生效"}[language] in text
    assert not (tmp_path / "state" / "pending_update_notification.json").exists()


def test_post_update_marker_waits_for_its_transport(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    controller = _StubController(SettingsStore.get_instance())
    telegram_client = _FakeIMClient()
    controller.im_clients = {"telegram": telegram_client}
    checker = UpdateChecker(controller, UpdateConfig())
    checker._write_update_marker("1.0.1", channel_id="123456", message_id="42", platform="telegram")
    monkeypatch.setattr("vibe.__version__", "1.0.1", raising=False)

    delivered = asyncio.run(checker.check_and_send_post_update_notification(ready_platform="discord"))

    assert delivered is False
    assert telegram_client.edit_calls == []
    marker = tmp_path / "state" / "pending_update_notification.json"
    assert marker.exists()

    delivered = asyncio.run(checker.check_and_send_post_update_notification(ready_platform="telegram"))

    assert delivered is True
    assert telegram_client.edit_calls
    assert not marker.exists()


def test_post_update_marker_is_retained_when_delivery_returns_none(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    controller = _StubController(SettingsStore.get_instance())
    telegram_client = _FakeIMClient(edit_result=None)
    controller.im_clients = {"telegram": telegram_client}
    checker = UpdateChecker(controller, UpdateConfig())
    checker._write_update_marker("1.0.1", channel_id="123456", message_id="42", platform="telegram")
    monkeypatch.setattr("vibe.__version__", "1.0.1", raising=False)

    delivered = asyncio.run(checker.check_and_send_post_update_notification(ready_platform="telegram"))

    assert delivered is False
    assert telegram_client.edit_calls
    marker = tmp_path / "state" / "pending_update_notification.json"
    assert marker.exists()


def test_no_channel_post_update_marker_tracks_completed_admin_platforms(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    store = SettingsStore.get_instance()
    store.set_users_for_platform(
        "discord",
        {"123456789012345678": UserSettings(display_name="Discord", is_admin=True)},
    )
    store.set_users_for_platform(
        "telegram",
        {"123456": UserSettings(display_name="Telegram", is_admin=True)},
    )
    store.save()

    controller = _StubController(store)
    discord = _FakeIMClient()
    telegram = _FakeIMClient()
    controller.im_clients = {"discord": discord, "telegram": telegram}
    checker = UpdateChecker(controller, UpdateConfig())
    checker._write_update_marker("1.0.1")
    monkeypatch.setattr("vibe.__version__", "1.0.1", raising=False)

    delivered = asyncio.run(checker.check_and_send_post_update_notification(ready_platform="discord"))

    marker = tmp_path / "state" / "pending_update_notification.json"
    assert delivered is False
    assert len(discord.dm_calls) == 1
    assert telegram.dm_calls == []
    assert marker.exists()
    marker_data = json.loads(marker.read_text(encoding="utf-8"))
    assert marker_data["handled_admin_platforms"] == ["discord"]

    delivered = asyncio.run(checker.check_and_send_post_update_notification(ready_platform="discord"))

    assert delivered is False
    assert len(discord.dm_calls) == 1
    assert marker.exists()

    delivered = asyncio.run(checker.check_and_send_post_update_notification(ready_platform="telegram"))

    assert delivered is True
    assert len(discord.dm_calls) == 1
    assert len(telegram.dm_calls) == 1
    assert not marker.exists()


def test_no_channel_post_update_marker_skips_disabled_admin_platforms(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    store = SettingsStore.get_instance()
    store.set_users_for_platform(
        "discord",
        {"123456789012345678": UserSettings(display_name="Disabled Discord", is_admin=True)},
    )
    store.save()

    controller = _StubController(store)
    slack = _FakeIMClient()
    controller.im_clients = {"slack": slack}
    checker = UpdateChecker(controller, UpdateConfig())
    checker._write_update_marker("1.0.1")
    monkeypatch.setattr("vibe.__version__", "1.0.1", raising=False)

    delivered = asyncio.run(checker.check_and_send_post_update_notification(ready_platform="slack"))

    marker = tmp_path / "state" / "pending_update_notification.json"
    assert delivered is True
    assert slack.dm_calls == []
    assert not marker.exists()


def test_no_admin_discord_post_update_marker_uses_default_channel(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    store = SettingsStore.get_instance()
    store.update_channel("123456789012345678", ChannelSettings(enabled=True), platform="discord")
    store.save()

    controller = _StubController(store)
    controller.config.platform = "discord"
    discord = _FakeIMClient()
    controller.im_clients = {"discord": discord, "slack": _FakeIMClient()}
    checker = UpdateChecker(controller, UpdateConfig())
    checker._write_update_marker("1.0.1")
    monkeypatch.setattr("vibe.__version__", "1.0.1", raising=False)

    delivered = asyncio.run(checker.check_and_send_post_update_notification(ready_platform="slack"))

    marker = tmp_path / "state" / "pending_update_notification.json"
    assert delivered is False
    assert discord.send_calls == []
    assert marker.exists()

    delivered = asyncio.run(checker.check_and_send_post_update_notification(ready_platform="discord"))

    assert delivered is True
    assert len(discord.send_calls) == 1
    assert discord.send_calls[0][0].channel_id == "123456789012345678"
    assert not marker.exists()


def test_no_admin_discord_post_update_marker_clears_without_default_channel(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    controller = _StubController(SettingsStore.get_instance())
    controller.config.platform = "discord"
    discord = _FakeIMClient()
    controller.im_clients = {"discord": discord}
    checker = UpdateChecker(controller, UpdateConfig())
    checker._write_update_marker("1.0.1")
    monkeypatch.setattr("vibe.__version__", "1.0.1", raising=False)

    handled = asyncio.run(checker.check_and_send_post_update_notification(ready_platform="discord"))

    marker = tmp_path / "state" / "pending_update_notification.json"
    assert handled is True
    assert discord.send_calls == []
    assert not marker.exists()


def test_no_admin_discord_version_mismatch_uses_default_channel(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    store = SettingsStore.get_instance()
    store.update_channel("123456789012345678", ChannelSettings(enabled=True), platform="discord")
    store.save()

    controller = _StubController(store)
    controller.config.platform = "discord"
    discord = _FakeIMClient()
    controller.im_clients = {"discord": discord}
    checker = UpdateChecker(controller, UpdateConfig())
    checker._write_update_marker("1.0.1")
    monkeypatch.setattr("vibe.__version__", "1.0.0", raising=False)

    delivered = asyncio.run(checker.check_and_send_post_update_notification(ready_platform="discord"))

    marker = tmp_path / "state" / "pending_update_notification.json"
    assert delivered is True
    assert len(discord.send_calls) == 1
    assert "did not take effect" in discord.send_calls[0][1]
    assert not marker.exists()


def test_suppressed_post_update_marker_verifies_without_success_message(monkeypatch, tmp_path, sqlite_schema_db_factory):
    """Released versions wrote this marker for a silent auto-update; the restarted Runtime still honours it."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    controller = _StubController(SettingsStore.get_instance())
    telegram_client = _FakeIMClient()
    controller.im_clients = {"telegram": telegram_client}
    checker = UpdateChecker(controller, UpdateConfig())
    checker._write_update_marker_payload(
        {
            "version": "1.0.1",
            "updated_at": "2026-11-01T00:00:00Z",
            "channel_id": "123456",
            "message_id": "42",
            "platform": "telegram",
            "suppress_success_notification": True,
        }
    )
    monkeypatch.setattr("vibe.__version__", "1.0.1", raising=False)

    asyncio.run(checker.check_and_send_post_update_notification())

    assert telegram_client.edit_calls == []
    marker = tmp_path / "state" / "pending_update_notification.json"
    assert not marker.exists()


def test_auto_update_skips_unattended_source_checkout_install(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    checker = UpdateChecker(
        _StubController(SettingsStore.get_instance()),
        UpdateConfig(check_interval_minutes=1, notify_admins=False, auto_update=True),
    )
    checker.state.last_activity_at = time.time() - 3600
    monkeypatch.setattr(
        update_checker,
        "_fetch_pypi_version_sync",
        lambda: {"current": "3.0.4.dev10+g4d621ef0a", "latest": "3.0.4", "has_update": True, "error": None},
    )
    monkeypatch.setattr(
        update_checker,
        "_fetch_update_notification_policy_sync",
        lambda version: {"version": version, "policy": "default", "error": None},
    )
    monkeypatch.setattr(checker, "_is_idle", lambda: True)
    monkeypatch.setattr(update_checker, "get_running_vibe_path", lambda: "/tmp/dev-vibe")
    monkeypatch.setattr("vibe.runtime.get_service_main_path", lambda: Path("/repo/main.py"))
    performed = []

    async def fake_perform_update(target_version, **kwargs):
        performed.append((target_version, kwargs))
        return {"ok": True, "restarting": True, "message": "ok"}

    monkeypatch.setattr(checker, "_perform_update", fake_perform_update)

    asyncio.run(checker._do_check())

    assert performed == []
    assert checker.state.blocked_auto_update_version is None


def test_restartless_auto_update_blocks_same_version_retry_and_notifies(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    store = SettingsStore.get_instance()
    store.set_users_for_platform("telegram", {"123456": UserSettings(display_name="Telegram", is_admin=True)})
    store.save()
    controller = _StubController(store)
    telegram_client = _FakeIMClient()
    controller.im_clients = {"telegram": telegram_client}
    checker = UpdateChecker(
        controller,
        UpdateConfig(check_interval_minutes=1, notify_admins=False, auto_update=True),
    )
    checker.state.last_activity_at = time.time() - 3600
    monkeypatch.setattr(
        update_checker,
        "_fetch_pypi_version_sync",
        lambda: {"current": "3.0.3", "latest": "3.0.4", "has_update": True, "error": None},
    )
    monkeypatch.setattr(
        update_checker,
        "_fetch_update_notification_policy_sync",
        lambda version: {"version": version, "policy": "default", "error": None},
    )
    monkeypatch.setattr(checker, "_is_idle", lambda: True)
    monkeypatch.setattr("vibe.runtime.get_service_main_path", lambda: Path("/pkg/service_main.py"))
    monkeypatch.setattr(update_checker, "get_running_vibe_path", lambda: "/tmp/vibe")
    attempts = []

    async def fake_perform_update(target_version, **kwargs):
        attempts.append((target_version, kwargs))
        return {"ok": True, "restarting": False, "message": "restart missing"}

    monkeypatch.setattr(checker, "_perform_update", fake_perform_update)

    asyncio.run(checker._do_check())
    asyncio.run(checker._do_check())

    assert attempts == [("3.0.4", {})]
    assert telegram_client.dm_calls
    _, text, _ = telegram_client.dm_calls[0]
    assert "did not take effect" in text
    assert "3.0.4" in text
    assert "3.0.3" in text
    assert checker.state.blocked_auto_update_version == "3.0.4"
    assert checker.state.blocked_auto_update_reason == "restart_not_scheduled"


@pytest.mark.parametrize("next_offer", ["3.0.5", "3.0.3.post1"])
def test_auto_update_backs_off_across_reload_and_retries_daily_for_this_release(monkeypatch, tmp_path, sqlite_schema_db_factory, next_offer):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    checker = UpdateChecker(
        _StubController(SettingsStore.get_instance()),
        UpdateConfig(check_interval_minutes=1, notify_admins=False, auto_update=True),
    )
    checker.state.last_activity_at = time.time() - 3600
    monkeypatch.setattr(
        update_checker,
        "_fetch_pypi_version_sync",
        lambda: {"current": "3.0.3", "latest": "3.0.4", "has_update": True, "error": None},
    )
    monkeypatch.setattr(
        update_checker,
        "_fetch_update_notification_policy_sync",
        lambda version: {"version": version, "policy": "default", "error": None},
    )
    monkeypatch.setattr(checker, "_is_idle", lambda: True)
    monkeypatch.setattr("vibe.runtime.get_service_main_path", lambda: Path("/pkg/service_main.py"))
    monkeypatch.setattr(update_checker, "get_running_vibe_path", lambda: "/tmp/vibe")
    attempts = []
    now = [1700000000]
    monkeypatch.setattr(update_checker.time, "time", lambda: now[0])

    async def fake_perform_update(target_version, **kwargs):
        attempts.append(target_version)
        return {"ok": False, "install_failure": "insufficient_free_space", "required_bytes": 1024,
                "available_bytes": 12, "path": "/volume", "cache_hint_eligible": True}

    monkeypatch.setattr(checker, "_perform_update", fake_perform_update)
    for attempt, delay in enumerate((7200, 14400, 86400, 86400), 1):
        asyncio.run(checker._do_check())
        assert attempts == ["3.0.4"] * attempt
        checker.state = update_checker.UpdateState.load()
        status = checker.state.package_status("3.0.3")
        assert status == {
            "state": "blocked_by_free_space", "count": min(3, attempt), "reason": "insufficient_free_space",
            "target_version": "3.0.4", "required_bytes": 1024, "available_bytes": 12,
            "next_attempt_at": now[0] + delay, "path": "/volume", "cache_hint_eligible": True,
        }
        now[0] += delay - 1
        asyncio.run(checker._do_check())
        assert len(attempts) == attempt
        now[0] += 1
    assert checker.state.package_status("3.0.4") == {"state": "ok"}

    # An older release saved a permanent pause with no deadline. Resume once,
    # then persist a real deadline, without a burst after a long offline gap.
    checker.state.package_failure = update_checker.PackageFailure("3.0.4", 3, "install_failed", None)
    checker.state.save()
    checker.state = update_checker.UpdateState.load()
    now[0] += 365 * 86400
    checker.config.notify_admins = True
    async def unexpected_notification(*args):
        pytest.fail("daily retry must not repeat the update notice")

    monkeypatch.setattr(checker, "_send_update_notification", unexpected_notification)
    asyncio.run(checker._do_check())
    checker.state = update_checker.UpdateState.load()
    assert checker.state.package_failure.next_attempt_at == now[0] + 86400
    asyncio.run(checker._do_check())
    assert attempts == ["3.0.4"] * 5
    checker.config.notify_admins = False
    # A channel change can offer a target below the backed-off one but above current.
    monkeypatch.setattr(update_checker, "_fetch_pypi_version_sync", lambda: {"has_update": True, "latest": next_offer, "current": "3.0.3"})
    asyncio.run(checker._do_check())
    assert attempts[-1] == next_offer and checker.state.package_failure.count == 1


def test_legacy_low_space_failure_keeps_pause_without_cache_hint():
    record = {"target_version": "2.0", "count": 3, "reason": "insufficient_free_space", "next_attempt_at": None}
    for fields in ({}, {"cache_hint_eligible": "true"}):
        status = update_checker.PackageFailure.parse({**record, **fields}).status()
        assert status["state"] == "paused" and status["cache_hint_eligible"] is False


def test_toggling_auto_update_off_clears_package_failure_and_restarts_fresh(
    monkeypatch, tmp_path, sqlite_schema_db_factory
):
    from config.v2_config import V2Config
    from vibe import api

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()

    cfg = V2Config.default()
    cfg.update.auto_update = True
    cfg.update.check_interval_minutes = 1
    cfg.update.notify_admins = False
    cfg.save()

    checker = UpdateChecker(
        _StubController(SettingsStore.get_instance()),
        UpdateConfig(check_interval_minutes=1, notify_admins=False, auto_update=True),
    )
    checker.state.last_activity_at = 1699996400.0
    checker.state.notified_version = "3.0.4"
    checker.state.notified_at = "2023-11-14T21:00:00Z"
    checker.state.backend_auto_update_attempts = {"codex": {"version": "0.1.0", "count": 2}}
    checker.state.backend_releases_seen = {"codex": {"version": "0.1.0", "at": 1699990000.0}}
    checker.state.save()

    offer = {"current": "3.0.3", "latest": "3.0.4", "has_update": True, "error": None}
    monkeypatch.setattr(update_checker, "_fetch_pypi_version_sync", lambda: dict(offer))
    monkeypatch.setattr(
        update_checker,
        "_fetch_update_notification_policy_sync",
        lambda version: {"version": version, "policy": "default", "error": None},
    )
    monkeypatch.setattr(checker, "_is_idle", lambda: True)
    monkeypatch.setattr("vibe.runtime.get_service_main_path", lambda: Path("/pkg/service_main.py"))
    monkeypatch.setattr(update_checker, "get_running_vibe_path", lambda: "/tmp/vibe")

    now = [1700000000]
    monkeypatch.setattr(update_checker.time, "time", lambda: now[0])
    attempts: list[str] = []
    next_result: dict = {"ok": False, "install_failure": "install_failed"}

    async def fake_perform_update(target_version, **kwargs):
        attempts.append(target_version)
        return dict(next_result)

    monkeypatch.setattr(checker, "_perform_update", fake_perform_update)

    # Drive automatic updates to daily retries (3 failures).
    for delay in (7200, 14400):
        asyncio.run(checker._do_check())
        now[0] += delay
    asyncio.run(checker._do_check())
    assert attempts == ["3.0.4"] * 3
    daily_before = update_checker.UpdateState.load().package_status("3.0.3")
    assert daily_before["state"] == "retrying" and daily_before["count"] == 3
    assert daily_before["next_attempt_at"] == now[0] + 86400

    # An unrelated settings save while auto_update stays ON must not clear the stored failure.
    api.save_config({"language": "zh"})
    assert update_checker.UpdateState.load().package_status("3.0.3") == daily_before

    # Turning auto_update ON -> OFF clears package_failure while leaving all other update state intact.
    api.save_config({"update": {"auto_update": False}})
    loaded_after_off = update_checker.UpdateState.load()
    assert loaded_after_off.package_failure is None
    assert loaded_after_off.package_status("3.0.3") == {"state": "ok"}
    assert loaded_after_off.notified_version == "3.0.4"
    assert loaded_after_off.notified_at == "2023-11-14T21:00:00Z"
    assert loaded_after_off.backend_auto_update_attempts == {"codex": {"version": "0.1.0", "count": 2}}
    assert loaded_after_off.backend_releases_seen == {"codex": {"version": "0.1.0", "at": 1699990000.0}}

    # Activity recorded by the live UpdateChecker process must not resurrect the cleared failure.
    checker.record_activity()
    assert checker.state.package_failure is None
    assert update_checker.UpdateState.load().package_failure is None

    now[0] += 86400
    asyncio.run(checker._do_check())
    assert attempts == ["3.0.4"] * 3

    # Turning auto_update OFF -> ON keeps it cleared and lets automatic updates start fresh at count 1.
    api.save_config({"update": {"auto_update": True}})
    assert update_checker.UpdateState.load().package_failure is None
    asyncio.run(checker._do_check())
    assert attempts == ["3.0.4"] * 4
    restarted = update_checker.UpdateState.load().package_status("3.0.3")
    assert restarted["state"] == "retrying" and restarted["count"] == 1 and restarted["next_attempt_at"] == now[0] + 7200

    # Turning auto_update ON -> OFF also clears in-progress backoff (count < 3, non-null next_attempt_at).
    api.save_config({"update": {"auto_update": False}})
    assert update_checker.UpdateState.load().package_failure is None

    # Saving while auto_update remains OFF (off -> off) does not touch package_failure.
    synthetic_failure = update_checker.PackageFailure("3.0.4", 2, "install_failed", now[0] + 14400)
    checker.state.package_failure = synthetic_failure
    checker.state.save()
    api.save_config({"update": {"auto_update": False}})
    assert update_checker.UpdateState.load().package_failure == synthetic_failure

    # Explicit update and newer offer still behave as in #4911.
    api.save_config({"update": {"auto_update": True}})
    offer["latest"] = "3.0.5"
    asyncio.run(checker._do_check())
    assert attempts[-1] == "3.0.5" and update_checker.UpdateState.load().package_failure.count == 1
    monkeypatch.setattr("vibe.api.do_upgrade", lambda auto_restart=True, target_version=None: {"ok": True, "message": "ok", "restarting": True})
    monkeypatch.setattr(checker, "_perform_update", update_checker.UpdateChecker._perform_update.__get__(checker, UpdateChecker))
    explicit_result = asyncio.run(checker._perform_update("3.0.5"))
    assert explicit_result["ok"] is True
    assert update_checker.UpdateState.load().package_failure is None


def test_clear_package_failure_serializes_with_concurrent_state_saves(
    monkeypatch, tmp_path, sqlite_schema_db_factory
):
    import threading

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()

    paused = update_checker.PackageFailure("3.0.4", 3, "install_failed", None)
    update_checker.UpdateState(package_failure=paused, notified_version="3.0.4").save()

    # Case 1: clear_package_failure holds the lock while record_activity() overlaps.
    checker = UpdateChecker(_StubController(SettingsStore.get_instance()), UpdateConfig(auto_update=True))
    assert checker.state.package_failure == paused

    entered_clear_write = threading.Event()
    allow_clear_write = threading.Event()
    real_write_atomic = update_checker.write_atomic

    def pausing_clear_write(path, data, **kwargs):
        if '"package_failure": null' in data and not entered_clear_write.is_set():
            entered_clear_write.set()
            assert allow_clear_write.wait(timeout=5.0)
        return real_write_atomic(path, data, **kwargs)

    monkeypatch.setattr(update_checker, "write_atomic", pausing_clear_write)
    clear_results: list[bool] = []
    clear_thread = threading.Thread(target=lambda: clear_results.append(update_checker.clear_package_failure()))
    clear_thread.start()
    assert entered_clear_write.wait(timeout=5.0)

    # Non-blocking record_activity returns without waiting or clobbering the clear in flight.
    checker.record_activity()
    allow_clear_write.set()
    clear_thread.join(timeout=5.0)
    assert clear_results == [True]
    assert update_checker.UpdateState.load().package_failure is None

    # A subsequent save observes the cleared disk state and drops the stale in-memory failure.
    checker.record_activity()
    assert checker.state.package_failure is None
    assert update_checker.UpdateState.load().package_failure is None

    # Case 2: blocking UpdateState.save() holds the lock while clear_package_failure() overlaps.
    update_checker.UpdateState(package_failure=paused, notified_version="3.0.4").save()
    checker2 = UpdateChecker(_StubController(SettingsStore.get_instance()), UpdateConfig(auto_update=True))
    entered_save_write = threading.Event()
    allow_save_write = threading.Event()

    def pausing_save_write(path, data, **kwargs):
        if '"count": 3' in data and not entered_save_write.is_set():
            entered_save_write.set()
            assert allow_save_write.wait(timeout=5.0)
        return real_write_atomic(path, data, **kwargs)

    monkeypatch.setattr(update_checker, "write_atomic", pausing_save_write)
    save_thread = threading.Thread(target=checker2.state.save)
    save_thread.start()
    assert entered_save_write.wait(timeout=5.0)

    clear_done = threading.Event()
    clear2_results: list[bool] = []

    def run_clear():
        clear2_results.append(update_checker.clear_package_failure())
        clear_done.set()

    clear2_thread = threading.Thread(target=run_clear)
    clear2_thread.start()
    # clear_package_failure must wait behind the lock held by save(), never run before save publishes.
    assert not clear_done.wait(timeout=0.15)
    allow_save_write.set()
    save_thread.join(timeout=5.0)
    clear2_thread.join(timeout=5.0)
    assert clear2_results == [True]
    assert update_checker.UpdateState.load().package_failure is None

    # Subsequent controller save sees the cleared disk state instead of resurrecting the pause.
    monkeypatch.setattr(update_checker, "write_atomic", real_write_atomic)
    checker2.state.save()
    assert checker2.state.package_failure is None
    assert update_checker.UpdateState.load().package_failure is None


def test_update_check_error_preserves_blocked_auto_update(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    checker = UpdateChecker(
        _StubController(SettingsStore.get_instance()),
        UpdateConfig(check_interval_minutes=1, notify_admins=False, auto_update=True),
    )
    checker._block_auto_update("3.0.4", "post_update_version_mismatch", current_version="3.0.3")
    monkeypatch.setattr(
        update_checker,
        "_fetch_pypi_version_sync",
        lambda: {"current": "3.0.3", "latest": None, "has_update": False, "error": "network down"},
    )

    asyncio.run(checker._do_check())

    assert checker.state.blocked_auto_update_version == "3.0.4"
    assert checker.state.blocked_auto_update_reason == "post_update_version_mismatch"
    assert checker.state.blocked_auto_update_current_version == "3.0.3"


def test_post_update_notification_accepts_newer_running_version(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    controller = _StubController(SettingsStore.get_instance())
    telegram_client = _FakeIMClient()
    controller.im_clients = {"telegram": telegram_client}
    checker = UpdateChecker(controller, UpdateConfig())
    checker._write_update_marker("3.0.4", channel_id="123456", message_id="42", platform="telegram")
    monkeypatch.setattr("vibe.__version__", "3.0.5", raising=False)

    asyncio.run(checker.check_and_send_post_update_notification())

    assert telegram_client.edit_calls
    _, _, text, _ = telegram_client.edit_calls[0]
    assert text == "✅ Avibe has been updated to 3.0.4"
    assert checker.state.blocked_auto_update_version is None
    marker = tmp_path / "state" / "pending_update_notification.json"
    assert not marker.exists()


def test_post_update_notification_skips_success_when_running_version_mismatches(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    controller = _StubController(SettingsStore.get_instance())
    telegram_client = _FakeIMClient()
    controller.im_clients = {"telegram": telegram_client}
    checker = UpdateChecker(controller, UpdateConfig())
    checker._write_update_marker("3.0.4", channel_id="123456", message_id="42", platform="telegram")
    monkeypatch.setattr("vibe.__version__", "3.0.3", raising=False)

    asyncio.run(checker.check_and_send_post_update_notification())

    assert telegram_client.edit_calls
    _, _, text, _ = telegram_client.edit_calls[0]
    assert "did not take effect" in text
    assert "3.0.4" in text
    assert "3.0.3" in text
    assert checker.state.blocked_auto_update_version == "3.0.4"
    assert checker.state.blocked_auto_update_reason == "post_update_version_mismatch"
    assert checker.state.blocked_auto_update_current_version == "3.0.3"
    marker = tmp_path / "state" / "pending_update_notification.json"
    assert not marker.exists()


def test_a_version_that_did_not_take_effect_is_blocked_even_with_no_one_to_tell(monkeypatch, tmp_path, sqlite_schema_db_factory):
    """Blocking is decided by the version, not by whether anyone can be told.

    An instance whose upgrade failed and was rolled back is running the old
    version again, which is precisely the mismatch this check reads -- and it is
    also, by construction, an instance nobody is watching. If the block were a
    step on the notification path, the machine with no reachable admin would
    retry the release that just took it down, roll back, and retry, while the one
    with a Slack channel is protected. So the record is written from the version
    fact alone, before any question of delivery, and the marker being discarded
    here for want of a target must not take the block with it.
    """

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    controller = _StubController(SettingsStore.get_instance())
    controller.im_clients = {}
    checker = UpdateChecker(controller, UpdateConfig())
    checker._write_update_marker("3.0.11", platform="telegram")
    monkeypatch.setattr("vibe.__version__", "3.0.10", raising=False)

    asyncio.run(checker.check_and_send_post_update_notification())

    assert checker.state.blocked_auto_update_version == "3.0.11"
    assert checker.state.blocked_auto_update_reason == "post_update_version_mismatch"
    assert checker.state.blocked_auto_update_current_version == "3.0.10"
    assert not (tmp_path / "state" / "pending_update_notification.json").exists()


def test_stop_returns_cancellable_task(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()

    async def run_test():
        checker = UpdateChecker(_StubController(SettingsStore.get_instance()), UpdateConfig(check_interval_minutes=1))
        checker.start()
        await asyncio.sleep(0)
        task = checker.stop()
        assert task is not None
        await checker.wait_stopped(task)
        assert task.done()

    asyncio.run(run_test())


def test_start_keeps_running_for_managed_dependencies_when_product_checks_disabled(monkeypatch, tmp_path, sqlite_schema_db_factory):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()

    async def run_test():
        checker = UpdateChecker(_StubController(SettingsStore.get_instance()), UpdateConfig(check_interval_minutes=0))
        checker.start()
        await asyncio.sleep(0)
        task = checker.stop()
        assert task is not None
        await checker.wait_stopped(task)

    asyncio.run(run_test())


class _FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def test_fetch_pypi_version_sync_ignores_prerelease_for_stable_current(monkeypatch):
    payload = b"""
    {
      "info": {"version": "2.2.8rc1"},
      "releases": {
        "2.2.7": [{}],
        "2.2.8rc1": [{}]
      }
    }
    """

    with patch.object(update_checker.urllib.request, "urlopen", return_value=_FakeResponse(payload)) as urlopen:
        monkeypatch.setattr("vibe.__version__", "2.2.7", raising=False)
        info = update_checker._fetch_pypi_version_sync()

    req = urlopen.call_args.args[0]
    assert req.full_url == "https://pypi.org/pypi/avibe-os/json"
    assert req.headers["User-agent"] == "avibe-os"
    assert info == {"current": "2.2.7", "latest": "2.2.7", "has_update": False, "error": None, "announced": False}


def _backend_auto_update_checker(monkeypatch, tmp_path, sqlite_schema_db_factory, coordinator, runtimes, install):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    controller = _StubController(SettingsStore.get_instance())
    controller.backend_restart_coordinator = coordinator
    monkeypatch.setattr(
        "vibe.api.get_backend_runtime",
        lambda name: {"ok": True, "enabled": True, "installed": True, **runtimes[name]},
    )
    monkeypatch.setattr("vibe.api.install_agent", install)
    monkeypatch.setattr(
        update_checker,
        "_fetch_pypi_version_sync",
        lambda: {"current": "1.0.0", "latest": "1.0.0", "has_update": False, "error": None},
    )
    checker = UpdateChecker(controller, UpdateConfig(check_interval_minutes=60, idle_minutes=30))
    checker.state.last_activity_at = time.time() - 3600
    return checker


def _settled(checker, **releases):
    """Releases first seen long enough ago to install unattended."""
    seen_at = time.time() - update_checker.BACKEND_RELEASE_SETTLE_SECONDS - 1
    checker.state.backend_releases_seen = {name: {"version": v, "at": seen_at} for name, v in releases.items()}


def test_backend_auto_update_retries_a_release_until_it_lands_or_its_attempts_run_out(
    monkeypatch, tmp_path, sqlite_schema_db_factory
):
    admissions = []
    coordinator_state = {"busy": True, "refresh_fails": False}

    class _Coordinator:
        async def run_when_idle(self, backend, operation):
            admissions.append(backend)
            if coordinator_state["busy"]:
                return None
            result = await operation()
            if coordinator_state["refresh_fails"]:
                raise RuntimeError("refresh failed")
            return result

    runtimes = {
        "codex": {"auto_update": True, "has_update": True, "latest_version": "1.1.0", "status": "ok"},
        "claude": {"auto_update": False, "has_update": True, "latest_version": "2.0.0", "status": "ok"},
        "opencode": {"auto_update": True, "has_update": False, "latest_version": "1.0.0", "status": "ok"},
    }
    install_results = [
        {"ok": False, "code": "install_locked", "message": "Another Codex installation is already running."},
        {"ok": True},
        {"ok": False, "code": "install_failed", "message": "Could not upgrade Codex."},
        {"ok": False, "code": "install_failed", "message": "Could not upgrade Codex."},
        {"ok": False, "code": "install_failed", "message": "Could not upgrade Codex."},
        {"ok": True},
    ]
    installs = []

    def install(name, **kwargs):
        installs.append((name, kwargs))
        return install_results.pop(0)

    checker = _backend_auto_update_checker(
        monkeypatch, tmp_path, sqlite_schema_db_factory, _Coordinator(), runtimes, install
    )

    # A release just published waits until it has settled.
    asyncio.run(checker._do_check())
    assert admissions == []
    assert checker.state.backend_releases_seen["codex"]["version"] == "1.1.0"
    _settled(checker, codex="1.1.0")

    # A message inside the quiet window defers every backend, like Avibe's own update.
    checker.state.last_activity_at = time.time() - 60
    asyncio.run(checker._do_check())
    assert admissions == []

    checker.state.last_activity_at = time.time() - 3600
    asyncio.run(checker._do_check())  # codex has a turn running
    coordinator_state["busy"] = False
    asyncio.run(checker._do_check())  # a manual install holds the CLI
    asyncio.run(checker._do_check())  # the installer succeeds without reaching the release
    coordinator_state["refresh_fails"] = True
    asyncio.run(checker._do_check())  # the install fails, then so does the refresh
    coordinator_state["refresh_fails"] = False
    asyncio.run(checker._do_check())  # the second attempt fails
    asyncio.run(checker._do_check())  # the third attempt fails
    asyncio.run(checker._do_check())  # the release is not tried a fourth time

    assert admissions == ["codex"] * 6
    # Each install is pinned to the release that settled, never whatever is latest by then.
    assert installs == [("codex", {"version": "1.1.0"})] * 5
    assert update_checker.UpdateState.load().backend_auto_update_attempts == {
        "codex": {"version": "1.1.0", "count": 3}
    }

    runtimes["codex"]["latest_version"] = "1.2.0"
    asyncio.run(checker._do_check())  # a newer release settles first
    _settled(checker, codex="1.2.0")
    asyncio.run(checker._do_check())  # and is then tried again

    assert installs[-1] == ("codex", {"version": "1.2.0"})


# An installer can also fail or time out after removing the launcher.
@pytest.mark.parametrize("left", ["broken", "missing"])
def test_an_upgrade_that_leaves_the_cli_unable_to_start_restores_the_release_it_replaced(
    monkeypatch, tmp_path, sqlite_schema_db_factory, left
):
    """npm reports an install whose native binary failed to download as a success, so the
    upgrade's readback finds a CLI that cannot start: Codex 0.166.0 left one on a
    machine that had run 0.165.0. The working release goes back in the same idle
    window, and the upgrade is tried again on a later check."""

    class _Coordinator:
        async def run_when_idle(self, backend, operation):
            return await operation()

    codex = {"auto_update": True, "has_update": True, "latest_version": "0.166.0",
             "current_version": "0.165.0", "status": "ok"}
    runtimes = {
        "codex": codex,
        "claude": {"auto_update": False, "status": "ok"},
        "opencode": {"auto_update": False, "status": "ok"},
    }
    installs = []

    def install(name, version=None):
        installs.append(version)
        if version == "0.166.0":  # the upgrade: npm exits 0 without the binary
            codex.update(status=left, installed=left != "missing", current_version=None, has_update=False)
            return {"ok": False, "code": "cli_readback_failed", "message": "cannot start"}
        codex.update(status="ok", installed=True, current_version=version, has_update=True)
        return {"ok": True}

    checker = _backend_auto_update_checker(
        monkeypatch, tmp_path, sqlite_schema_db_factory, _Coordinator(), runtimes, install
    )
    _settled(checker, codex="0.166.0")

    asyncio.run(checker._do_check())

    # The upgrade is pinned to the release that settled, the restore to the one it replaced.
    assert installs == ["0.166.0", "0.165.0"]
    assert (codex["status"], codex["current_version"]) == ("ok", "0.165.0")
    assert checker.state.backend_auto_update_attempts == {"codex": {"version": "0.166.0", "count": 1}}

    def upgrade(name, version=None):
        installs.append(version)
        codex.update(current_version="0.166.0", has_update=False)
        return {"ok": True}

    monkeypatch.setattr("vibe.api.install_agent", upgrade)
    asyncio.run(checker._do_check())

    assert installs == ["0.166.0", "0.165.0", "0.166.0"]
    assert codex["current_version"] == "0.166.0"


def test_a_cli_that_cannot_start_is_repaired_without_waiting_for_a_release(
    monkeypatch, tmp_path, sqlite_schema_db_factory
):
    """A CLI broken before this check (by an earlier upgrade, or by hand) has no version to
    compare, so it never looked outdated and was never touched again."""

    class _Coordinator:
        async def run_when_idle(self, backend, operation):
            return await operation()

    codex = {"auto_update": True, "has_update": False, "latest_version": "0.166.0",
             "current_version": None, "status": "broken"}
    runtimes = {
        "codex": codex,
        "claude": {"auto_update": True, "has_update": False, "latest_version": "2.0.0", "status": "missing"},
        "opencode": {"auto_update": False, "status": "ok"},
    }
    installs = []

    def install(name, version=None):
        installs.append((name, version))
        return {"ok": False, "code": "cli_readback_failed", "message": "cannot start"}

    checker = _backend_auto_update_checker(
        monkeypatch, tmp_path, sqlite_schema_db_factory, _Coordinator(), runtimes, install
    )

    for _ in range(4):
        asyncio.run(checker._do_check())

    # The repair reinstalls the latest release through install_agent, which repairs a broken
    # CLI; it has no working release to restore, and stops after the release's attempts.
    assert installs == [("codex", "0.166.0")] * update_checker.BACKEND_AUTO_UPDATE_MAX_ATTEMPTS


def test_backend_auto_update_stops_admitting_backends_once_a_message_arrives(
    monkeypatch, tmp_path, sqlite_schema_db_factory
):
    admissions = []

    class _Coordinator:
        async def run_when_idle(self, backend, operation):
            admissions.append(backend)
            return await operation()

    def install(name, **_kwargs):
        # The first backend's install outlasts the quiet window.
        checker.record_activity()
        return {"ok": True}

    runtimes = {
        name: {"auto_update": True, "has_update": True, "latest_version": "9.0.0", "status": "ok"}
        for name in ("codex", "claude", "opencode")
    }
    checker = _backend_auto_update_checker(
        monkeypatch, tmp_path, sqlite_schema_db_factory, _Coordinator(), runtimes, install
    )
    _settled(checker, codex="9.0.0", claude="9.0.0", opencode="9.0.0")

    asyncio.run(checker._do_check())

    assert len(admissions) == 1


@pytest.mark.parametrize(
    "attempts,loaded",
    [
        (None, {}),
        (["codex"], {}),
        # Released versions recorded the one failed release as its version string.
        ({"codex": "0.166.0"}, {"codex": {"version": "0.166.0", "count": 1}}),
    ],
)
def test_update_state_without_backend_attempts_loads_released_fields(monkeypatch, tmp_path, attempts, loaded):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    released = {
        "notified_version": "3.0.3",
        "notified_at": "2026-09-01T00:00:00Z",
        "last_check_at": "2026-09-01T00:00:00Z",
        "last_activity_at": 1767225600.0,
        "blocked_auto_update_version": None,
        "blocked_auto_update_reason": None,
        "blocked_auto_update_at": None,
        "blocked_auto_update_current_version": None,
    }
    if attempts is not None:
        released["backend_auto_update_attempts"] = attempts
    path = tmp_path / "state" / "update_state.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(released), encoding="utf-8")

    state = update_checker.UpdateState.load()

    assert state.notified_version == "3.0.3"
    assert state.last_activity_at == 1767225600.0
    assert state.backend_auto_update_attempts == loaded
    assert state.backend_releases_seen == {}


@pytest.mark.parametrize(
    ("observed_version", "observed_status"),
    [("0.5.0", "ok"), ("0.4.0", "broken")],
)
def test_restore_backend_fails_when_readback_version_or_status_mismatches(
    monkeypatch, tmp_path, sqlite_schema_db_factory, observed_version, observed_status
):
    """_restore_backend must verify post-restore status and exact version before returning 'restored'."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sqlite_schema_db_factory(tmp_path / "state" / "vibe.sqlite")
    SettingsStore.reset_instance()
    checker = UpdateChecker(_StubController(SettingsStore.get_instance()), UpdateConfig())

    runtime_reads = iter(
        [
            {"ok": True, "status": "broken", "current_version": None},
            {"ok": True, "status": observed_status, "current_version": observed_version},
        ]
    )
    monkeypatch.setattr("vibe.api.get_backend_runtime", lambda _name: next(runtime_reads))
    install_calls = []
    monkeypatch.setattr(
        "vibe.api.install_agent",
        lambda name, version=None: install_calls.append((name, version)) or {"ok": True},
    )

    outcome = asyncio.run(checker._restore_backend("antigravity", "0.4.0"))

    assert install_calls == [("antigravity", "0.4.0")]
    assert outcome == "failed"


@pytest.mark.parametrize(
    "antigravity_runtime",
    [
        {"auto_update_supported": False, "auto_update": True},
    ],
)
def test_backend_auto_update_skips_antigravity_when_auto_update_unsupported(
    monkeypatch, tmp_path, sqlite_schema_db_factory, antigravity_runtime
):
    """UpdateChecker must not attempt installs or record retry attempts when auto_update_supported is False."""
    admissions = []
    install_calls = []

    class _Coordinator:
        async def run_when_idle(self, backend, operation):
            admissions.append(backend)
            return await operation()

    def install(name, **kwargs):
        install_calls.append((name, kwargs))
        return {"ok": False, "code": "pinned_version_unsupported"}

    runtimes = {
        "codex": {"auto_update": False, "has_update": False, "latest_version": "1.0.0", "status": "ok"},
        "claude": {"auto_update": False, "has_update": False, "latest_version": "1.0.0", "status": "ok"},
        "opencode": {"auto_update": False, "has_update": False, "latest_version": "1.0.0", "status": "ok"},
        "antigravity": {
            "has_update": True,
            "current_version": "0.4.0",
            "latest_version": "0.5.0",
            "status": "ok",
            **antigravity_runtime,
        },
    }
    checker = _backend_auto_update_checker(
        monkeypatch, tmp_path, sqlite_schema_db_factory, _Coordinator(), runtimes, install
    )
    _settled(checker, antigravity="0.5.0")

    asyncio.run(checker._reconcile_backend_auto_updates())

    assert admissions == []
    assert install_calls == []
    assert checker.state.backend_auto_update_attempts == {}


def test_opencode_auto_update_settles_same_series_despite_major_offer(monkeypatch, tmp_path, sqlite_schema_db_factory):
    class Coordinator:
        async def run_when_idle(self, backend, operation):
            return await operation()

    installs = []
    runtime = {
        "auto_update": True,
        "has_update": True,
        "latest_version": "2.5.1",
        "current_version": "1.19.5",
        "status": "ok",
    }
    checker = _backend_auto_update_checker(
        monkeypatch,
        tmp_path,
        sqlite_schema_db_factory,
        Coordinator(),
        {
            name: runtime if name == "opencode" else {"auto_update": False}
            for name in ("codex", "claude", "opencode", "antigravity")
        },
        lambda name, version: installs.append((name, version)) or {"ok": True},
    )
    monkeypatch.setattr("vibe.api._cached_latest", lambda name: "1.19.6" if name == "opencode-v1" else "2.5.1")
    asyncio.run(checker._do_check())
    assert not installs and checker.state.backend_releases_seen["opencode"]["version"] == "1.19.6"
    _settled(checker, opencode="1.19.6")
    asyncio.run(checker._do_check())
    assert installs == [("opencode", "1.19.6")]
