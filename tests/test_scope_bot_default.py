"""Only a new room's explicit Owner enable can request the main Bot default."""

import pytest
from sqlalchemy import select, update

from config.v2_settings import SettingsStore, parse_settings_payload
from core.bots import BotService
from core.vibe_agents import VibeAgentStore
from modules.settings_manager import SettingsManager
from storage import settings_service
from storage.models import agents
from vibe import api
from vibe.authorization import AuthorizationContext, instance_owner_context, invocation_authority

OWNER = instance_owner_context()
MEMBER = AuthorizationContext(instance_role="member")
ROOM = {"platform": "telegram", "scope": "channel", "id": "chat"}
TOPIC = {**ROOM, "scope": "thread", "thread_id": "7"}
INTENT = {"default_bot_on_enable": True}
SEEDS = {"enabled": True, "require_bind": False, "require_mention": True}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_service, "MAIN_BOT_DEFAULT_PLATFORMS", {"telegram", "slack"})
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    SettingsStore.reset_instance()
    catalog = VibeAgentStore()
    catalog.create(name="pm", backend="claude")
    catalog.create(name="main", backend="vibey")  # The main Bot's Agent gets a different name.
    catalog.ensure_main_bot_agent()
    catalog.close()
    yield SettingsStore.get_instance()
    SettingsStore.reset_instance()


def patch(scope, changes, *, context=OWNER, **extra):
    return api.patch_scope_settings({**scope, "changes": changes, **extra}, user_context=context)["settings"]


def test_platform_gate_only_controls_the_automatic_room_choice(store, monkeypatch):
    monkeypatch.setattr(settings_service, "MAIN_BOT_DEFAULT_PLATFORMS", {"telegram"})
    assert patch(TOPIC, SEEDS, **INTENT)["routing"]["bot_handle"] == "main"
    channel = {**ROOM, "platform": "slack"}
    saved = patch(channel, SEEDS, **INTENT)
    assert saved["enabled"] and saved["require_bind"] is False and saved["routing"]["bot_handle"] is None
    explicit = patch(channel, {"routing": {"bot_handle": "main"}}, expected_agent_name=None)
    assert explicit["routing"]["bot_handle"] == "main" and explicit["require_bind"]


def test_new_channel_default_is_atomic_and_replay_does_not_reseed_or_rebind(store):
    channel = {**ROOM, "platform": "slack"}
    saved = patch(channel, SEEDS, **INTENT)
    assert saved["enabled"] and saved["require_mention"] and saved["require_bind"]
    assert saved["routing"]["bot_handle"] == saved["expected_bot_handle"] == "main"
    assert saved["bot_available"] and saved == api.get_settings("slack")["channels"]["chat"]
    assert patch(channel, SEEDS, **INTENT) == saved
    # A plain edit may still turn the gate off. Re-enabling never overrides that choice.
    edited = patch(channel, {"enabled": False, "require_bind": False, "require_mention": False})
    assert patch(channel, SEEDS, **INTENT) == {**edited, "enabled": True}
    unbound = patch(
        channel,
        {"routing": {"bot_handle": None}, "enabled": False},
        expected_agent_name=None,
        expected_bot_handle="main",
    )
    assert patch(channel, SEEDS, **INTENT) == {**unbound, "enabled": True}


def test_first_configured_row_wins_even_if_disabled_or_an_agent(store):
    for name, changes in (("off", {"enabled": False}), ("agent", {"routing": {"agent_name": "pm"}})):
        channel = {**ROOM, "id": name}
        original = patch(channel, changes, expected_agent_name=None)
        assert patch(channel, SEEDS, **INTENT) == {**original, "enabled": True}
    chosen = patch(ROOM, {**SEEDS, "routing": {"agent_name": "pm"}}, expected_agent_name=None, **INTENT)
    assert chosen["routing"]["agent_name"] == "pm" and chosen["routing"]["bot_handle"] is None


@pytest.mark.parametrize(
    "context,extra", [(None, INTENT), (OWNER, {}), (OWNER, {"default_bot_on_enable": 1})]
)
def test_explicit_web_owner_and_boolean_intent_required(store, context, extra):
    """PERMISSIONS-013: neither an omitted context nor a body-supplied role grants the default."""
    with invocation_authority(OWNER):
        saved = patch(ROOM, SEEDS, context=context, instance_role="owner", **extra)
    assert saved["enabled"] and saved["require_bind"] is False and saved["routing"]["bot_handle"] is None
    assert patch(ROOM, SEEDS, **INTENT) == saved


def test_explicit_web_member_receives_default_main_bot_with_require_bind(store):
    saved = patch(ROOM, {"enabled": True, "require_mention": False}, context=MEMBER, **INTENT)
    assert saved["enabled"] and saved["require_bind"] is True and saved["routing"]["bot_handle"] == "main"


@pytest.mark.parametrize(
    "enabled,changes,defaulted",
    [(False, {"enabled": True}, True), (False, {}, False), (True, {}, False), (True, SEEDS, False)],
)
def test_topic_needs_a_real_enable_not_customize_or_an_inherited_edit(store, enabled, changes, defaulted):
    """TELEGRAM-TOPIC-001/002: an off parent supplies settings, not a prior topic enable."""
    parent = patch(
        ROOM,
        {
            "enabled": enabled,
            "routing": {"agent_name": "pm", "model": "m"},
            "custom_cwd": "/old",
            "require_mention": False,
            "require_bind": False,
        },
        expected_agent_name=None,
    )
    saved = patch(TOPIC, changes, **INTENT)
    current = api.get_settings("telegram")
    assert current["channels"]["chat"] == parent and current["threads"]["chat"]["7"] == saved
    if defaulted:
        assert saved["enabled"] and saved["require_bind"] and saved["require_mention"] is False
        assert saved["custom_cwd"] is None
        assert {k: v for k, v in saved["routing"].items() if v is not None} == {"bot_handle": "main"}
    else:
        assert saved == parent


@pytest.mark.parametrize("change", [{"enabled": 0}, {"backend": "claude"}, {"metadata_json": "{}"}])
def test_unusable_main_never_selects_another_bot_or_backfills(store, change):
    with BotService() as bots:
        bots.create_bot(display_name="Other", handle="other")
        main = bots.get_bot("main")
    with store._service.engine.begin() as conn:
        metadata = conn.scalar(select(agents.c.metadata_json).where(agents.c.id == main.agent.id))
        conn.execute(update(agents).where(agents.c.id == main.agent.id).values(**change))
    saved = patch(ROOM, SEEDS, **INTENT)
    assert saved["enabled"] and saved["require_bind"] is False and saved["routing"]["bot_handle"] is None
    with store._service.engine.begin() as conn:
        conn.execute(
            update(agents)
            .where(agents.c.id == main.agent.id)
            .values(enabled=1, backend="vibey", metadata_json=metadata)
        )
    assert patch(ROOM, SEEDS, **INTENT) == saved


def test_archive_wins_before_settings_lock(store, monkeypatch):
    with BotService() as bots:
        main = bots.get_bot("main")
    reserve = settings_service.reserve_write_lock

    def archive_then_lock(conn):
        with store._service.engine.begin() as other:
            other.execute(update(agents).where(agents.c.id == main.agent.id).values(archived_at="2026-01-01"))
        reserve(conn)

    monkeypatch.setattr(settings_service, "reserve_write_lock", archive_then_lock)
    saved = patch(ROOM, SEEDS, **INTENT)
    assert saved["enabled"] and saved["routing"]["bot_handle"] is None and saved["require_bind"] is False


def test_lookup_failure_keeps_ordinary_inherited_route(store, monkeypatch):
    lookups = []

    def unavailable(conn):
        lookups.append(conn.in_transaction())
        raise RuntimeError("catalog unavailable")

    parent = patch(ROOM, {"routing": {"agent_name": "pm"}, "require_mention": True}, expected_agent_name=None)
    monkeypatch.setattr("core.bots.list_bots_in", unavailable)
    assert patch(TOPIC, {"enabled": True}, **INTENT) == {**parent, "enabled": True}
    assert lookups == [True]


def test_snapshot_import_and_im_writes_never_request_the_default(store):
    bulk = api.save_settings({"platform": "telegram", "channels": {"chat": SEEDS}, **INTENT}, user_context=OWNER)
    legacy = api.save_thread_settings(
        {"platform": "telegram", "channel_id": "chat", "thread_id": "7", "settings": SEEDS, **INTENT},
        user_context=OWNER,
    )
    for row in (bulk["channels"]["chat"], legacy["settings"]):
        assert row["enabled"] and row["routing"]["bot_handle"] is None
    imported, _ = parse_settings_payload({"channels": {"C1": SEEDS}, **INTENT})
    im = SettingsManager(platform="telegram").change_scope_settings("new", SEEDS)
    for item in (imported.channels["slack::C1"], im):
        assert item.enabled and item.routing.bot_handle is None
