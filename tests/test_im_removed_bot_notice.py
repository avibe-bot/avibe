"""End-to-end IM ingress interaction tests for the removed-Bot one-time room notice."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select, update

from config.paths import get_attachments_dir
from config.v2_config import SlackConfig, TelegramConfig
from core.bots import BotService
from core.handlers.message_handler import MessageHandler
from core.internal_server import _build_session_context
from core.processing_indicator import ProcessingIndicatorService
from core.services.agent_steering import SteerOutcome, result as steer_result
from core.session_turns import SessionTurnManager
from modules.im import MessageContext
from modules.im.base import FileAttachment
from modules.im.slack import SlackBot
from modules.im.telegram import TelegramBot
from modules.settings_manager import SettingsManager
from storage.models import agents, media_objects, message_deliveries
from tests.test_inbound_attachments import _StubClient
from tests.test_scope_bot_routing import CHANNEL, DM, patch, store  # noqa: F401
from tests.test_session_delivery_fsm import _Controller


def _make_telegram_client(settings_manager: SettingsManager) -> TelegramBot:
    client = TelegramBot(TelegramConfig(forum_auto_topic=True))
    client.set_settings_manager(settings_manager)
    client._bot_user = {"id": 44, "username": "helper"}
    client.start_new_topic_session = AsyncMock()
    client.get_user_info = AsyncMock(return_value={"name": "Pat"})
    client.get_channel_info = AsyncMock(return_value={"name": "Launch"})
    client.add_reaction = AsyncMock(return_value=True)
    client.remove_reaction = AsyncMock(return_value=True)
    client.send_typing_indicator = AsyncMock(return_value=True)
    client.send_message = AsyncMock(return_value="sent-tg")
    return client


def _make_slack_client(settings_manager: SettingsManager) -> SlackBot:
    client = SlackBot(SlackConfig(bot_token="xoxb-test", app_token="xapp-test"))
    client.set_settings_manager(settings_manager)
    client.get_user_info = AsyncMock(return_value={"name": "Pat"})
    client._get_channel_info_cached = AsyncMock(return_value={"name": "launch"})
    client.add_reaction = AsyncMock(return_value=True)
    client.remove_reaction = AsyncMock(return_value=True)
    client.send_message = AsyncMock(return_value="1700000000.000999")
    return client


@pytest.fixture
def env(store):
    with BotService() as bots:
        bots.ensure_main_bot()
        bots.create_bot(display_name="Research", handle="research")
    tg_settings = SettingsManager(platform="telegram")
    slack_settings = SettingsManager(platform="slack")
    tg_client = _make_telegram_client(tg_settings)
    slack_client = _make_slack_client(slack_settings)

    controller = _Controller()
    controller.config.ack_mode = "reaction"
    controller.config.language = "en"
    controller.session_manager = controller.sessions = SimpleNamespace()
    controller.receiver_tasks = {}
    controller.im_clients = {"telegram": tg_client, "slack": slack_client}
    controller.im_client = tg_client
    controller.settings_manager = tg_settings
    controller.get_im_client_for_context = lambda ctx: controller.im_clients.get(ctx.platform or "telegram", tg_client)
    controller.get_settings_manager_for_context = (
        lambda ctx: slack_settings if (ctx.platform or "") == "slack" else tg_settings
    )
    controller.processing_indicator = ProcessingIndicatorService(controller)
    controller.message_handler = MessageHandler(controller)
    controller.message_handler.set_session_handler(Mock())
    controller.session_turns = SessionTurnManager(controller, build_context=_build_session_context)
    controller.session_turns._run = AsyncMock()
    controller.session_turns._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    controller.session_turns._active_identity = lambda backend, session, turn: (turn, "native")

    patch(CHANNEL, enabled=True, require_bind=True, routing={"bot_handle": "research"})
    return SimpleNamespace(
        controller=controller,
        store=store,
        tg=tg_client,
        slack=slack_client,
        handler=controller.message_handler,
    )


def _tg_ctx(
    *,
    user: str = "pat",
    channel: str = "chat",
    thread: str | None = None,
    dm: bool = False,
    forum: bool = False,
    mid: str = "m1",
    files: list[FileAttachment] | None = None,
) -> MessageContext:
    return MessageContext(
        user_id=user,
        channel_id=channel,
        platform="telegram",
        thread_id=thread,
        message_id=mid,
        files=files,
        platform_specific={"is_dm": dm, "is_forum": forum, "chat_title": "Launch"},
    )


def _slack_ctx(
    *,
    user: str = "pat",
    channel: str = "C1",
    thread: str | None = "1700000000.000100",
    dm: bool = False,
    mid: str = "1700000000.000100",
) -> MessageContext:
    return MessageContext(
        user_id=user,
        channel_id=channel,
        platform="slack",
        thread_id=thread,
        message_id=mid,
        platform_specific={"platform": "slack", "is_dm": dm},
    )


def _delivery_count(store) -> int:
    with store._service.engine.connect() as conn:
        return len(conn.scalars(select(message_deliveries.c.id)).all())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "display_name", "expected"),
    [
        ("en", "Research", "Research no longer answers here."),
        ("zh", "Research", "Research已经不在这里回答了。"),
        ("zh", "奶酪包", "奶酪包已经不在这里回答了。"),
        ("en", "奶酪包", "奶酪包 no longer answers here."),
    ],
)
async def test_removed_bot_sends_exact_notice_once_in_both_languages(env, language, display_name, expected):
    env.controller.config.language = language
    with BotService() as bots:
        bots.update_bot("research", display_name=display_name)
        bots.remove_bot("research")

    first = _tg_ctx(mid="m1")
    second = _tg_ctx(mid="m2")
    await env.handler.handle_user_message(first, "hello")
    await env.handler.handle_user_message(second, "still there?")

    env.tg.send_message.assert_awaited_once_with(first, expected, parse_mode="markdown")
    env.tg.add_reaction.assert_not_awaited()
    env.controller.session_turns._run.assert_not_awaited()
    assert _delivery_count(env.store) == 0


@pytest.mark.asyncio
async def test_stop_of_removed_partner_never_reaches_agent(env):
    from core.handlers.command_handlers import CommandHandlers

    env.store.update_user_fields('pat', is_admin=True, platform='telegram')
    with BotService() as bots:
        bots.remove_bot('research')
    env.handler.sessions = env.tg.settings_manager.sessions
    cmd = CommandHandlers(env.controller)
    context = _tg_ctx()
    context.platform_specific['raw_message'] = {'from': {'id': 'pat'}}
    context.is_original_human_text = True
    assert await cmd.handle_im_stop(context) is False
    env.tg.send_message.assert_awaited_once_with(context, 'Research no longer answers here.', parse_mode='markdown')
    assert _delivery_count(env.store) == 0


@pytest.mark.asyncio
async def test_removed_bot_notice_is_per_room_and_per_bound_topic(env):
    patch(DM, enabled=True, routing={"bot_handle": "research"})
    patch(
        {"platform": "telegram", "scope": "thread", "id": "chat", "thread_id": "42"},
        bot="research",
        enabled=True,
        require_bind=True,
        routing={"bot_handle": "research"},
    )
    with BotService() as bots:
        bots.remove_bot("research")

    # Group room gets its own one-time notice; an unbound topic in the same group shares it.
    unbound_topic = _tg_ctx(thread="77", forum=True, mid="m-t77")
    group_msg = _tg_ctx(forum=True, mid="m-group")
    await env.handler.handle_user_message(unbound_topic, "in unbound topic")
    await env.handler.handle_user_message(group_msg, "in parent group")

    # Bound topic gets its own independent notice addressed to thread_id="42".
    bound_topic_1 = _tg_ctx(thread="42", forum=True, mid="m-t42-1")
    bound_topic_2 = _tg_ctx(thread="42", forum=True, mid="m-t42-2")
    await env.handler.handle_user_message(bound_topic_1, "in bound topic")
    await env.handler.handle_user_message(bound_topic_2, "second in bound topic")

    # Direct chat gets its own independent notice.
    dm_1 = _tg_ctx(channel="pat", dm=True, mid="m-dm-1")
    dm_2 = _tg_ctx(channel="pat", dm=True, mid="m-dm-2")
    await env.handler.handle_user_message(dm_1, "in dm")
    await env.handler.handle_user_message(dm_2, "second in dm")

    calls = env.tg.send_message.await_args_list
    assert len(calls) == 3
    assert [(c.args[0].channel_id, c.args[0].thread_id, c.args[1]) for c in calls] == [
        ("chat", "77", "Research no longer answers here."),
        ("chat", "42", "Research no longer answers here."),
        ("pat", None, "Research no longer answers here."),
    ]
    assert _delivery_count(env.store) == 0


@pytest.mark.asyncio
async def test_telegram_general_topic_normalizes_thread_id_one_on_send(env):
    with BotService() as bots:
        bots.remove_bot("research")

    general = _tg_ctx(thread="1", forum=True, mid="m-gen")
    await env.handler.handle_user_message(general, "in general")

    env.tg.send_message.assert_awaited_once()
    sent_ctx, sent_text = env.tg.send_message.await_args.args[:2]
    assert (sent_ctx.channel_id, sent_ctx.thread_id) == ("chat", None)
    assert sent_text == "Research no longer answers here."


@pytest.mark.asyncio
async def test_removed_bot_back_again_and_removed_again_notifies_once_more(env):
    with BotService() as bots:
        bots.remove_bot("research")

    await env.handler.handle_user_message(_tg_ctx(mid="m1"), "first removal")
    await env.handler.handle_user_message(_tg_ctx(mid="m2"), "second after first removal")
    assert env.tg.send_message.await_count == 1

    with BotService() as bots:
        bots.set_bot("research", display_name="Research")

    await env.handler.handle_user_message(_tg_ctx(mid="m3"), "while active again")
    assert _delivery_count(env.store) == 1
    assert env.tg.send_message.await_count == 1

    with BotService() as bots:
        bots.remove_bot("research")

    await env.handler.handle_user_message(_tg_ctx(mid="m4"), "second removal")
    await env.handler.handle_user_message(_tg_ctx(mid="m5"), "repeat after second removal")
    assert env.tg.send_message.await_count == 2


@pytest.mark.asyncio
async def test_stranger_and_disabled_bot_stay_silent(env):
    # Disabled (not removed) Bot stays silent.
    with env.store._service.engine.begin() as conn:
        conn.execute(update(agents).where(agents.c.name == "research").values(enabled=False))
    await env.handler.handle_user_message(_tg_ctx(mid="m-disabled"), "while disabled")
    env.tg.send_message.assert_not_awaited()
    assert _delivery_count(env.store) == 0

    # Re-enable and remove: stranger must get no notice and must not spend the room's claim.
    with env.store._service.engine.begin() as conn:
        conn.execute(update(agents).where(agents.c.name == "research").values(enabled=True))
    with BotService() as bots:
        bots.remove_bot("research")

    await env.handler.handle_user_message(_tg_ctx(user="stranger", mid="m-stranger"), "who is here?")
    env.tg.send_message.assert_not_awaited()

    await env.handler.handle_user_message(_tg_ctx(user="pat", mid="m-member"), "member speaks")
    env.tg.send_message.assert_awaited_once()
    assert _delivery_count(env.store) == 0


@pytest.mark.asyncio
async def test_removed_bot_notice_across_slack_and_telegram_escapes_name_and_never_falls_back(env, caplog):
    env.store.add_user("pat", "Pat", platform="slack")
    for channel_id in ("C1", "C2"):
        patch(
            {"platform": "slack", "scope": "channel", "id": channel_id},
            enabled=True,
            require_bind=True,
            routing={"bot_handle": "research"},
        )
    with BotService() as bots:
        bots.update_bot("research", display_name="Bot_1*<!channel>")
        bots.remove_bot("research")

    slack_ctx = _slack_ctx(channel="C1", thread="1700000000.000100", mid="1700000000.000100")
    await env.handler.handle_user_message(slack_ctx, "hi on slack")

    env.slack.send_message.assert_awaited_once()
    sent_ctx, sent_text = env.slack.send_message.await_args.args[:2]
    assert (sent_ctx.channel_id, sent_ctx.thread_id) == ("C1", "1700000000.000100")
    assert env.slack.send_message.await_args.kwargs == {"parse_mode": "markdown"}
    # Escaped name neutralizes Markdown emphasis and Slack broadcast syntax when rendered.
    rendered = env.slack._convert_markdown_to_slack_mrkdwn(sent_text)
    assert "<!channel>" not in rendered
    assert rendered.replace("\u034f", "") == "Bot_1*&lt;!channel&gt; no longer answers here."
    env.tg.send_message.assert_not_awaited()

    # Telegram room still gets its own notice on the Telegram client.
    await env.handler.handle_user_message(_tg_ctx(mid="m-tg"), "hi on tg")
    env.tg.send_message.assert_awaited_once()

    # Missing platform client in im_clients logs a warning and never falls back to primary_platform.
    env.controller.im_clients.pop("slack")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="core.handlers.message_handler"):
        await env.handler.handle_user_message(_slack_ctx(channel="C2", mid="1700000000.000200"), "no client")
    assert env.tg.send_message.await_count == 1
    assert any("no IM client for slack" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_removed_bot_send_failure_stays_log_line_and_leaves_room_healthy(env, caplog):
    with BotService() as bots:
        bots.remove_bot("research")

    receipts: list[bool] = []
    ctx = _tg_ctx(mid="m-fail")
    ctx.on_inbound_result = receipts.append
    env.tg.send_message.side_effect = RuntimeError("transport down")

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="core.handlers.message_handler"):
        await env.handler.handle_user_message(ctx, "hello")

    # Failure stays a single warning line; inbound is NOT marked received=False (no Agent error / retry loop).
    assert receipts == []
    assert any("Failed to send removed-Bot notice to telegram" in r.getMessage() for r in caplog.records)
    assert _delivery_count(env.store) == 0

    # Rebinding the room to an active Bot continues to work cleanly.
    env.tg.send_message.side_effect = None
    patch(CHANNEL, bot="research", enabled=True, require_bind=True, routing={"bot_handle": "main"})
    await env.handler.handle_user_message(_tg_ctx(mid="m-after"), "hello main")
    assert _delivery_count(env.store) == 1


@pytest.mark.asyncio
async def test_removed_bot_notice_releases_and_never_adopts_attachment_lease(env):
    with BotService() as bots:
        bots.remove_bot("research")

    env.tg.download_file_to_path = _StubClient({"inbound.txt": b"secret"}).download_file_to_path
    ctx = _tg_ctx(
        mid="m-file",
        files=[FileAttachment(name="inbound.txt", mimetype="text/plain", url="inbound")],
    )
    await env.handler.handle_user_message(ctx, "")

    env.tg.send_message.assert_awaited_once_with(ctx, "Research no longer answers here.", parse_mode="markdown")
    assert _delivery_count(env.store) == 0
    with env.store._service.engine.connect() as conn:
        assert conn.execute(select(media_objects).limit(1)).first() is None
    # Real InboundAttachmentLease was released without adoption, so no downloaded files remain.
    attachments_root = get_attachments_dir()
    remaining = [p for p in attachments_root.rglob("*") if p.is_file()] if attachments_root.exists() else []
    assert remaining == []
