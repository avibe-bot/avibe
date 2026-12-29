"""Bot destinations: PATCH is authoritative, not IM or a bulk settings snapshot."""

from types import SimpleNamespace

from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select, update

from config.v2_settings import RoutingSettings, SettingsStore, parse_settings_payload
from core.bots import BotService
from core.services.agent_run_target import resolve_agent_run_target
from core.vibe_agents import VibeAgentStore
from modules.im import MessageContext
from modules.settings_manager import SettingsManager
from storage.models import agent_sessions, agents
from storage.settings_service import ScopeAgentIsBotError, ScopeBotUnavailableError, StaleScopeAgentBindingError
from vibe import api
from vibe.authorization import AuthorizationContext, InstanceAuthorizationError, instance_owner_context, invocation_authority

OWNER = instance_owner_context()
MEMBER = AuthorizationContext(instance_role="member")
CHANNEL = {"platform": "telegram", "scope": "channel", "id": "chat"}
TOPIC = {**CHANNEL, "scope": "thread", "thread_id": "7"}
DM = {"platform": "telegram", "scope": "user", "id": "pat"}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    SettingsStore.reset_instance()
    agents = VibeAgentStore()
    agents.ensure_main_bot_agent()
    agents.create(name="pm", backend="claude")
    agents.close()
    store = SettingsStore.get_instance()
    store.add_user("pat", "Pat", platform="telegram")
    yield store
    SettingsStore.reset_instance()


def patch(scope, *, context=OWNER, agent=None, bot=None, **changes):
    return api.patch_scope_settings({
        **scope, "changes": changes, "expected_agent_name": agent, "expected_bot_handle": bot,
    }, user_context=context)["settings"]


@pytest.mark.parametrize("scope", [CHANNEL, TOPIC, DM])
def test_bot_replaces_agent_and_its_overrides(store, scope):
    """TELEGRAM-TOPIC-001: the default belongs to the row that was actually bound."""
    patch(scope, custom_cwd="/old", routing={"agent_name": "pm", "model": "m", "claude_agent": "native"})
    saved = patch(scope, agent="pm", routing={"bot_handle": "main"})
    assert saved["expected_bot_handle"] == "main" and saved["expected_agent_name"] is None
    assert saved["custom_cwd"] is None
    assert {k: v for k, v in saved["routing"].items() if v is not None} == {"bot_handle": "main"}
    if scope == DM:
        assert "require_bind" not in saved
        assert saved == api.get_users("telegram")["users"]["pat"]
    else:
        rows = api.get_settings("telegram")
        assert saved == (rows["channels"]["chat"] if scope == CHANNEL else rows["threads"]["chat"]["7"])
        assert saved["require_bind"] is True
        patch(scope, require_bind=False)
        assert patch(scope, bot="main", routing={"bot_handle": "main"})["require_bind"] is False
    switched = patch(scope, bot="main", routing={"agent_name": "pm"})
    assert switched["routing"]["bot_handle"] is None and switched["routing"]["agent_name"] == "pm"
    if scope != DM:
        assert switched["require_bind"] is False


@pytest.fixture
def room_updates(store, monkeypatch):
    """An open card must see the committed count on its first refetch, not just on reload."""
    from core.im_reply import bound_room_counts

    events = []

    def refetch(handle):
        with store._service.engine.connect() as conn:
            counts = bound_room_counts(conn, [handle])[handle]
        events.append((handle, counts['groups'], counts['direct']))

    monkeypatch.setattr('core.inbox_events.publish_bots_changed', refetch)
    return events


@pytest.mark.parametrize('scope', [CHANNEL, DM])
def test_room_changes_refresh_each_affected_bot_after_commit(store, scope, room_updates):
    with BotService() as bots:
        bots.create_bot(display_name='Other', handle='other')
    groups, direct = (0, 1) if scope == DM else (1, 0)
    patch(scope, enabled=True, routing={'bot_handle': 'main'})
    assert room_updates == [('main', groups, direct)]
    room_updates.clear()
    patch(scope, bot='main', routing={'bot_handle': 'main'})
    with pytest.raises(ScopeBotUnavailableError):
        patch(scope, bot='main', routing={'bot_handle': 'missing'})
    assert not room_updates
    patch(scope, bot='main', routing={'bot_handle': 'other'})
    assert room_updates == [('main', 0, 0), ('other', groups, direct)]
    room_updates.clear()
    patch(scope, enabled=False)
    patch(scope, enabled=True)
    patch(scope, bot='other', routing={'bot_handle': None})
    assert room_updates == [('other', 0, 0), ('other', groups, direct), ('other', 0, 0)]


def test_room_updates_cover_code_binding_and_parent_deletion(store, room_updates):
    code = store.create_bind_code().code
    assert store.bind_user_with_code('new', 'New', code, platform='telegram')[0]
    assert room_updates == [('main', 0, 1)]
    patch(CHANNEL, enabled=True, routing={'bot_handle': 'main'})
    patch(TOPIC, enabled=True)
    assert room_updates[-1] == ('main', 2, 1)
    room_updates.clear()
    assert api.delete_channel_scope('telegram', 'chat', user_context=OWNER)['ok']
    assert room_updates == [('main', 0, 1)]


def test_invalid_and_lapsed_bot_bindings_never_resolve_as_agents(store):
    with BotService() as bots:
        bot = bots.create_bot(display_name="Receiver", handle="receiver")
    patch(CHANNEL, routing={"bot_handle": "receiver"})
    for change in ({"enabled": 0}, {"enabled": 1, "backend": "claude"}, {"backend": "vibey", "archived_at": "2026-01-01"}):
        with store._service.engine.begin() as conn:
            conn.execute(update(agents).where(agents.c.id == bot.agent.id).values(**change))
        assert api.get_settings("telegram")["channels"]["chat"]["bot_available"] is False
        with pytest.raises(ScopeBotUnavailableError):
            patch(DM, routing={"bot_handle": "receiver"})
    revision = store._service.current_revision()
    with pytest.raises(ScopeBotUnavailableError):
        patch(DM, routing={"bot_handle": "missing"})
    with pytest.raises(ScopeAgentIsBotError):
        patch(DM, routing={"agent_name": "main"})
    for field in ("agent_name", "model", "reasoning_effort", "codex_agent"):
        with pytest.raises(api.ScopeSettingsRequestError):
            patch(DM, routing={"bot_handle": "main", field: "pm"})
    assert store._service.current_revision() == revision
    assert patch(CHANNEL, enabled=True)["routing"]["bot_handle"] == "receiver"
    context = MessageContext(platform="telegram", channel_id="chat", user_id="pat")
    with pytest.raises(LookupError, match="room is bound to a Bot; name an Agent"):
        resolve_agent_run_target(context, controller=SimpleNamespace(sqlite_engine=store._service.engine), base_session_id="anchor")
    assert patch(CHANNEL, bot="receiver", routing={"bot_handle": None})["require_bind"] is True


def test_only_explicit_owner_can_set_replace_or_clear_even_when_bind_gate_is_off(store):
    from vibe.authorization import AuthorizationContext

    viewer = AuthorizationContext(instance_role="viewer", is_remote=True, subject="sub-v")
    with BotService() as bots:
        bots.create_bot(display_name="Other", handle="other")
    for previous, next_handle in ((None, "main"), ("main", "other"), ("other", None)):
        changes = {"routing": {"bot_handle": next_handle}, "require_bind": False}
        revision = store._service.current_revision()
        with invocation_authority(OWNER):  # ambient CLI authority is not a Web identity
            for caller in (viewer, None):
                with pytest.raises(InstanceAuthorizationError, match="member"):
                    patch(CHANNEL, context=caller, bot=previous, **changes)
        assert store._service.current_revision() == revision
        row = patch(CHANNEL, context=MEMBER, bot=previous, routing={"bot_handle": next_handle})
        assert row["routing"]["bot_handle"] == next_handle
        if next_handle is not None:
            # Member binding or replacing a Bot tightens require_bind to True, and cannot loosen it back to False.
            assert row["require_bind"] is True
            with pytest.raises(InstanceAuthorizationError, match="owner"):
                patch(CHANNEL, context=MEMBER, bot=next_handle, require_bind=False)
        row = patch(CHANNEL, bot=next_handle, **changes)
        assert row["require_bind"] is False and row["routing"]["bot_handle"] == next_handle


@pytest.mark.asyncio
async def test_bot_bound_message_neither_dispatches_nor_allocates_a_session(store, caplog):
    from core.handlers.message_handler import MessageHandler
    from modules.im.telegram import TelegramBot
    from config.v2_config import TelegramConfig

    im = SettingsManager(platform="telegram")
    patch(CHANNEL, enabled=True, routing={"agent_name": "pm"})
    patch({**TOPIC, "thread_id": "1"}, agent="pm", routing={"bot_handle": "main"})
    context = MessageContext(platform="telegram", channel_id="chat", user_id="pat",
                             platform_specific={"is_forum": True, "chat_type": "supergroup"})
    client = TelegramBot(TelegramConfig(forum_auto_topic=True))
    client.set_settings_manager(im)
    client.start_new_topic_session = AsyncMock()
    client.send_message = AsyncMock()
    assert await client._maybe_route_to_forum_topic(context, {}, "hi") is context
    client.start_new_topic_session.assert_not_called()
    controller = SimpleNamespace(config=client.config, settings_manager=im, im_client=client,
                                 session_manager=Mock(), receiver_tasks={}, agent_service=AsyncMock())
    handler = MessageHandler(controller)
    handler.set_session_handler(Mock())
    with store._service.engine.connect() as conn:
        before = conn.execute(select(agent_sessions.c.id)).all()
    with caplog.at_level("INFO"):
        await handler.handle_user_message(context, "hi")
    assert "Skipping Agent dispatch" in caplog.text
    assert await handler.handle_scheduled_message(context, "fire") == "room is bound to a Bot; name an Agent"
    handler.session_handler.get_session_info.assert_not_called()
    controller.agent_service.handle_message.assert_not_called()
    client.send_message.assert_not_called()
    with store._service.engine.connect() as conn:
        assert conn.execute(select(agent_sessions.c.id)).all() == before


def test_inherited_topic_copies_gate_and_conflicting_overrides_are_invalid(store):
    patch(CHANNEL, routing={"bot_handle": "main"})
    patch(CHANNEL, require_bind=False)
    override = patch(TOPIC, require_mention=False)
    assert override["routing"]["bot_handle"] == "main" and override["require_bind"] is False
    for changes in ({"custom_cwd": "/old"}, {"routing": {"model": "m"}}):
        with pytest.raises(api.ScopeSettingsRequestError) as error:
            patch(TOPIC, bot="main", **changes)
        assert error.value.status == 400 and error.value.code == "invalid_changes"


def test_member_enabling_topic_under_disabled_open_bot_parent_tightens_require_bind(store):
    patch(CHANNEL, enabled=False, routing={"bot_handle": "main"}, require_bind=False)
    # Non-routing first enable by a Member tightens require_bind on the new active topic row.
    topic_a = {**TOPIC, "thread_id": "10"}
    with pytest.raises(InstanceAuthorizationError, match="owner"):
        patch(topic_a, context=MEMBER, bot="main", enabled=True, require_bind=False)
    saved_a = patch(topic_a, context=MEMBER, enabled=True)
    assert saved_a["enabled"] is True and saved_a["routing"]["bot_handle"] == "main" and saved_a["require_bind"] is True

    # Same-handle routing first enable by a Member also tightens require_bind and refuses require_bind=False.
    topic_b = {**TOPIC, "thread_id": "11"}
    with pytest.raises(InstanceAuthorizationError, match="owner"):
        patch(topic_b, context=MEMBER, bot="main", enabled=True, routing={"bot_handle": "main"}, require_bind=False)
    saved_b = patch(topic_b, context=MEMBER, bot="main", enabled=True, routing={"bot_handle": "main"})
    assert saved_b["enabled"] is True and saved_b["routing"]["bot_handle"] == "main" and saved_b["require_bind"] is True

    # Two-save split: preference-only save first materializes the disabled parent's Bot with require_bind=True,
    # so a subsequent enable cannot leave the new topic open.
    topic_c = {**TOPIC, "thread_id": "12"}
    with pytest.raises(InstanceAuthorizationError, match="owner"):
        patch(topic_c, context=MEMBER, require_mention=False, require_bind=False)
    materialized = patch(topic_c, context=MEMBER, require_mention=False)
    assert materialized["enabled"] is False and materialized["routing"]["bot_handle"] == "main" and materialized["require_bind"] is True
    with pytest.raises(InstanceAuthorizationError, match="owner"):
        patch(topic_c, context=MEMBER, enabled=True, require_bind=False)
    activated = patch(topic_c, context=MEMBER, enabled=True)
    assert activated["enabled"] is True and activated["routing"]["bot_handle"] == "main" and activated["require_bind"] is True

    # An already-active open Bot parent still lets a Member tweak require_mention on an inherited topic.
    patch(CHANNEL, enabled=True)
    topic_d = {**TOPIC, "thread_id": "13"}
    active_inherited = patch(topic_d, context=MEMBER, require_mention=False)
    assert active_inherited["routing"]["bot_handle"] == "main" and active_inherited["require_bind"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["start", "routing", "cwd", "set_cwd", "resume", "new", "settings", "setup"])
async def test_agent_commands_in_bot_room_stop_before_side_effects(store, caplog, tmp_path, command):
    from core.handlers.command_handlers import CommandHandlers
    from core.handlers.settings_handler import SettingsHandler

    patch(CHANNEL, enabled=True, routing={"bot_handle": "main"})
    client = AsyncMock()
    controller = SimpleNamespace(config=SimpleNamespace(platform="telegram"), settings_manager=SettingsManager(platform="telegram"),
                                 im_client=client, session_manager=Mock())
    handler = SettingsHandler(controller) if command in {"settings", "routing"} else CommandHandlers(controller)
    target = tmp_path / "not-created"
    with caplog.at_level("INFO"):
        await getattr(handler, f"handle_{command}")(MessageContext("pat", "chat", platform="telegram"), str(target))
    assert caplog.text.count("Skipping Agent command") == 1
    assert not target.exists() and not client.method_calls


@pytest.mark.asyncio
async def test_explicit_stop_still_interrupts_the_agent_after_room_rebind(store, tmp_path):
    from core.controller import Controller
    from core.handlers.command_handlers import CommandHandlers
    from core.handlers.session_handler import SessionHandler
    from core.services.running_agents import _stop_active_agent

    patch(CHANNEL, enabled=True, routing={"agent_name": "pm"}, custom_cwd=str(tmp_path))
    controller = Controller.__new__(Controller)
    controller.config = SimpleNamespace(platform="telegram")
    controller.primary_platform = "telegram"
    controller.settings_manager = SettingsManager(platform="telegram")
    controller.platform_settings_managers = {"telegram": controller.settings_manager}
    controller.session_manager = Mock()
    controller.bind_context_to_turn_sink = None
    controller.settle_bound_turn_sink = None
    controller.claude_sessions = {}
    controller.receiver_tasks = {}
    controller.stored_session_mappings = {}
    controller.im_client = AsyncMock()
    controller.get_im_client_for_context = lambda context: controller.im_client
    controller.agent_service = SimpleNamespace(handle_stop=AsyncMock(return_value=True))
    controller.session_handler = SessionHandler(controller)
    controller.command_handler = CommandHandlers(controller)
    controller.vibe_agent_store = VibeAgentStore()
    try:
        context = MessageContext("pat", "chat", platform="telegram", platform_specific={})
        anchor, _, key = controller.session_handler.get_session_info(context)
        session_id = context.platform_specific["agent_run_target"]["agent_session_id"]
        assert session_id
        patch(CHANNEL, agent="pm", routing={"bot_handle": "main"})
        await controller.command_handler.handle_im_stop(context)
        controller.agent_service.handle_stop.assert_not_awaited()
        controller.im_client.send_message.assert_awaited_once()
        controller.im_client.send_message.reset_mock()
        # Durable cancellation keeps the turn's captured IM context. The
        # running-agent fallback rebuilds that same target from the Session id.
        assert await controller.command_handler.handle_stop(context)
        result = await _stop_active_agent(
            controller, backend="claude", session_id=session_id, composite_key=key, base_session_id=anchor
        )
        assert result["ok"]
        stops = controller.agent_service.handle_stop.await_args_list
        assert [(call.args[0], call.args[1].composite_session_id) for call in stops] == [("claude", key)] * 2
        assert stops[1].args[1].context.platform_specific["agent_session_target"]["id"] == session_id
        controller.im_client.send_message.assert_not_called()
    finally:
        controller.vibe_agent_store.close()


def test_task_watch_creation_and_runtime_require_agent_for_bot_room(store, tmp_path, monkeypatch):
    from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore, resolve_session_id_target
    from vibe import cli, cli_task, cli_watch

    patch(CHANNEL, enabled=True, routing={"bot_handle": "main"})
    monkeypatch.setattr(cli, "_supported_task_platforms", lambda: {"telegram"})
    scope_id = "telegram::channel::chat"
    required = "room is bound to a Bot; name an Agent"
    agents = VibeAgentStore()
    agents.set_default_agent_name("pm")
    invocation = SimpleNamespace(stores=SimpleNamespace(agent_store=agents), caller_env={}, cwd=str(tmp_path), home=str(tmp_path))
    try:
        for kind, add, extra in (("task", cli_task._task_add, ["--cron", "0 * * * *", "--message", "hi"]),
                                 ("watch", cli_watch._watch_add, ["--shell", "echo done"])):
            args = cli.build_parser().parse_args([kind, "add", "--create-session-per-run", "--scope-id", scope_id, *extra])
            with pytest.raises(cli.TaskCliError, match=required):
                add(args, invocation)
    finally:
        agents.close()
    service = ScheduledTaskService(controller=SimpleNamespace(), store=ScheduledTaskStore(tmp_path / "tasks.json"),
                                   request_store=TaskExecutionStore(tmp_path / "requests"))
    for key in (scope_id, scope_id + "::thread::7"):
        with pytest.raises(LookupError, match=required):
            service._reserve_runtime_session(deliver_key=key)
    pinned = service._reserve_runtime_session(deliver_key=scope_id, agent_name="pm")
    assert resolve_session_id_target(pinned).agent_name == "pm"
    patch(TOPIC, bot="main", routing={"agent_name": "pm"})
    topic = service._reserve_runtime_session(deliver_key=scope_id + "::thread::7")
    assert resolve_session_id_target(topic).agent_name == "pm"


def test_reservation_preserves_matching_topic_but_not_an_unrelated_delivery_room(store, tmp_path):
    from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore, resolve_session_id_target

    patch(CHANNEL, enabled=True, routing={"agent_name": "pm"})
    patch(TOPIC, agent="pm", routing={"bot_handle": "main"})
    service = ScheduledTaskService(controller=SimpleNamespace(), store=ScheduledTaskStore(tmp_path / "tasks.json"),
                                   request_store=TaskExecutionStore(tmp_path / "requests"))
    placement = {"session_scope_id": "telegram::channel::chat"}
    with pytest.raises(LookupError, match="room is bound to a Bot; name an Agent"):
        service._reserve_runtime_session(deliver_key="telegram::channel::chat::thread::7", metadata=placement)
    patch({**CHANNEL, "id": "other"}, routing={"bot_handle": "main"})
    pinned = service._reserve_runtime_session(deliver_key="telegram::channel::other::thread::7", metadata=placement)
    assert resolve_session_id_target(pinned).agent_name == "pm"


def test_create_once_bot_route_keeps_lost_session_on_unresolved_retry_path(store, tmp_path):
    """HFR-055: neither legacy nor current placement may reset to the default Agent."""
    from core.scheduled_tasks import ScheduledTask, ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
    from core.scheduled_tasks_models import UnresolvableSessionTarget

    patch(CHANNEL, enabled=True, routing={"bot_handle": "main"})
    agents = VibeAgentStore()
    agents.set_default_agent_name("pm")
    agents.close()
    service = ScheduledTaskService(controller=SimpleNamespace(), store=ScheduledTaskStore(tmp_path / "tasks.json"),
                                   request_store=TaskExecutionStore(tmp_path / "requests"))
    task = ScheduledTask(id="old", name=None, prompt="hi", schedule_type="cron", session_policy="create_once",
                         session_key="telegram::channel::chat", session_id="seslost")
    with store._service.engine.connect() as conn:
        before = set(conn.scalars(select(agent_sessions.c.id)))
    assert service._rebind_create_once_session(task, None) is None
    task.deliver_key = task.session_key
    error = UnresolvableSessionTarget("deleted", session_id="seslost", reason="missing")
    result = service._recover_pinned_session_binding(task, error)
    assert result.action == "failing" and not result.new_session_id
    with store._service.engine.connect() as conn:
        assert set(conn.scalars(select(agent_sessions.c.id))) == before


def test_stale_and_im_routing_saves_are_atomic(store):
    im = SettingsManager(platform="telegram")
    with pytest.raises(InstanceAuthorizationError):
        im.set_channel_routing("chat", RoutingSettings(bot_handle="main"))
    original = patch(CHANNEL, routing={"bot_handle": "main"}, enabled=True, require_bind=False)
    with pytest.raises(InstanceAuthorizationError):
        im.set_channel_routing("chat", RoutingSettings(agent_name="pm"))
    with pytest.raises(StaleScopeAgentBindingError):
        api.patch_scope_settings({**CHANNEL, "changes": {"enabled": False, "routing": {"agent_name": "pm"}},
                                  "expected_agent_name": None}, user_context=OWNER)
    with pytest.raises(StaleScopeAgentBindingError):
        patch(CHANNEL, bot="older", routing={"bot_handle": None})
    assert im.get_channel_routing("chat").bot_handle == "main"
    assert api.get_settings("telegram")["channels"]["chat"] == original


def test_bulk_import_cannot_install_or_displace_a_bot(store, monkeypatch):
    monkeypatch.setattr("storage.settings_service.MAIN_BOT_DEFAULT_PLATFORMS", {"telegram"})
    route = {"routing": {"bot_handle": "main"}, "require_bind": False}
    imported, _ = parse_settings_payload({"channels": {"C1": route}})
    assert imported.channels["slack::C1"].routing.bot_handle is None
    code = store.create_bind_code()
    assert store.bind_user_with_code("new", "New", code.code, platform="telegram")[0]
    assert store.get_user("new", platform="telegram").routing.bot_handle == "main"
    for data in (route, {"routing": {}}, {"routing": {"agent_name": "pm"}}):
        for fn, payload in (
            (api.save_settings, {"channels": {"chat": data}}),
            (api.save_thread_settings, {"channel_id": "chat", "thread_id": "7", "settings": data}),
            (api.save_users, {"users": {"pat": {"routing": data.get("routing")}}}),
        ):
            viewer = AuthorizationContext(instance_role="viewer", is_remote=True, subject="sub-v")
            for caller, error in (
                (viewer, InstanceAuthorizationError),
                (MEMBER, StaleScopeAgentBindingError),
                (OWNER, StaleScopeAgentBindingError),
            ):
                with pytest.raises(error):
                    fn({"platform": "telegram", **payload}, user_context=caller)
        if data is route:
            for scope in (TOPIC, CHANNEL, DM):
                patch(scope, routing=route["routing"], **({} if scope == DM else {"require_bind": False}))
    with pytest.raises(StaleScopeAgentBindingError):
        api.save_settings({"platform": "telegram", "channels": {}}, user_context=OWNER)
    for caller in (None, MEMBER):
        with pytest.raises(InstanceAuthorizationError):
            api.remove_user("pat", "telegram", user_context=caller)
    assert api.remove_user("pat", "telegram", user_context=OWNER)["ok"]


def test_topic_overrides_cannot_mask_or_expose_a_bot_or_be_removed_by_parent_delete(store):
    """TELEGRAM-TOPIC-002: a topic without settings inherits the channel's destination."""
    from vibe.authorization import AuthorizationContext

    viewer = AuthorizationContext(instance_role="viewer", is_remote=True, subject="sub-v")
    patch(CHANNEL, routing={"bot_handle": "main"}, require_bind=False)
    for caller in (None, viewer):
        with pytest.raises(InstanceAuthorizationError):
            patch(TOPIC, context=caller, enabled=True)
    patch(TOPIC, context=MEMBER, bot="main", routing={"agent_name": "pm"})
    with pytest.raises(InstanceAuthorizationError):
        api.delete_thread_settings("telegram", "chat", "7", user_context=viewer)
    assert api.delete_thread_settings("telegram", "chat", "7", user_context=MEMBER)["removed"]
    patch(CHANNEL, context=MEMBER, bot="main", routing={"bot_handle": None})
    patch(TOPIC, routing={"bot_handle": "main"}, require_bind=False)
    for caller in (None, viewer):
        with pytest.raises(InstanceAuthorizationError):
            api.delete_channel_scope("telegram", "chat", user_context=caller)
    assert api.delete_channel_scope("telegram", "chat", user_context=MEMBER)["ok"]
    assert not store._service.load_state().threads
