"""Native IM Stop is a control, not another Delivery to the partner."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from slack_sdk.socket_mode.request import SocketModeRequest

from config.v2_config import DiscordConfig, LarkConfig, SlackConfig, WeChatConfig
from core.handlers.command_handlers import CommandHandlers
from core.handlers.message_handler import MessageHandler
from core.services.agent_steering import SteerOutcome, result as steer_result
from core.session_turns import DeliveryRequest
from modules.im.discord import DiscordBot
from modules.im.feishu import FeishuBot
from modules.im.slack import SlackBot
from modules.im.wechat import WeChatBot
from modules.settings_manager import SettingsManager
from tests.test_im_bot_delivery import accept_start, app  # noqa: F401
from tests.test_scope_bot_routing import patch, store  # noqa: F401
from vibe.i18n import get_translator
from vibe.logging_config import APPLICATION_LOG_FORMAT, RedactingFormatter

pytestmark = pytest.mark.asyncio
DENIED = "Only people marked as Admin in this Avibe can stop me. The owner can change that in Settings, under Direct Messages."
STOPPED = "I've stopped."
GROUPS = ('slack', 'telegram', 'discord', 'lark')
DIRECT = (*GROUPS, 'wechat')


@pytest.fixture
def room(app, store, platform):
    manager = SettingsManager(platform=platform)
    if platform == 'slack':
        client = SlackBot(SlackConfig())
        client.socket_client = SimpleNamespace(closed=False, stale=False, current_session=SimpleNamespace(closed=False))
        client.web_client = SimpleNamespace(
            auth_test=AsyncMock(return_value=dict(ok=True, user='helper', user_id='UBOT', bot_id='B1', team_id='T1')),
            chat_postMessage=AsyncMock(return_value={'ok': True, 'ts': '9.01'}),
            reactions_add=AsyncMock(return_value={'ok': True}),
            conversations_open=AsyncMock(return_value={'ok': True, 'channel': {'id': 'D1'}}),
        )
    elif platform == 'lark':
        client = FeishuBot(LarkConfig())
        client._bot_open_id = 'ou_bot'
    elif platform == 'discord':
        client = DiscordBot(DiscordConfig())
        client.client = SimpleNamespace(user=SimpleNamespace(id=7))
        client._is_allowed_guild = lambda _: True
    elif platform == 'wechat':
        client = WeChatBot(WeChatConfig())
    else:
        client = app.im_client
    client.set_settings_manager(manager)
    if platform != 'slack':
        client.send_message = AsyncMock()
    if platform not in {'slack', 'wechat'}:  # Slack marks through its Web API; WeChat really has no reactions.
        client.add_reaction = AsyncMock(return_value=True)
    client.get_user_info = AsyncMock(return_value={'name': 'Pat'})
    client.get_channel_info = AsyncMock(return_value={'name': 'Room'})
    app.settings_manager = manager
    app.sessions = manager.sessions
    app.im_client = client
    app.command_handler = CommandHandlers(app)
    app.command_handler.handle_stop = AsyncMock(return_value=True)  # native backend boundary
    app.message_handler = MessageHandler(app)
    app.message_handler.set_session_handler(Mock())
    client.register_callbacks(on_message=app.message_handler.handle_user_message,
                              on_command={'stop': app.command_handler.handle_im_stop})
    users = {'slack': 'U', 'lark': 'ou_', 'discord': '11', 'telegram': '22', 'wechat': 'wx_'}
    admin, member, unknown = (users[platform] + n for n in '123')
    for uid in (admin, member):
        store.add_user(uid, 'Test', is_admin=uid == admin, platform=platform)
        patch(dict(platform=platform, scope='user', id=uid), routing={'bot_handle': 'main'})
    channel = dict(platform=platform, scope='channel', id='C1' if platform == 'slack' else '123')
    if platform in GROUPS:
        patch(channel, enabled=True, require_mention=True, routing={'bot_handle': 'main'})

    async def send(text='/stop', *, user=admin, dm=False, mid=42, native=False, thread=None, team='T1', **extra):
        cid = ('D1' if platform == 'slack' else '456') if dm else channel['id']
        if platform == 'slack':
            if not client._socket_connected:
                client._connection_changed(True)
            payload = dict(team_id=team, api_app_id='A1')
            if native:
                payload.update(command='/stop', user_id=user, channel_id=cid, trigger_id=f'1.{mid}.xyz', text='')
            else:
                event = dict(type='message' if dm else 'app_mention', user=user, channel=cid,
                             text=text if dm else f'<@UBOT> {text}', ts=f'{mid}.01', **extra)
                if thread:
                    event['thread_ts'] = thread
                payload.update(type='event_callback', event=event, event_id=f'Ev{mid}', authorizations=[{'user_id': 'UBOT'}])
            socket = SimpleNamespace(send_socket_mode_response=AsyncMock())
            req = SocketModeRequest(type='slash_commands' if native else 'events_api', payload=payload, envelope_id='e')
            await client._handle_socket_mode_request(socket, req)
            await client._drain_event_tasks()
            socket.send_socket_mode_response.assert_awaited_once()
            return [call.kwargs['text'] for call in client.web_client.chat_postMessage.await_args_list]
        if platform == 'telegram':
            await client._handle_update({'message': {
                'chat': {'id': cid, 'type': 'private' if dm else 'supergroup', 'is_forum': extra.pop('forum', False)},
                'message_id': mid,
                'from': {'id': user}, 'text': f'@helper {text}', 'message_thread_id': thread,
                'entities': [{'offset': 0, 'length': 7, 'type': 'mention'}], **extra,
            }})
            await asyncio.gather(*client._message_callback_tasks)
        if platform == 'discord':
            channel_obj = Mock(spec=discord.DMChannel if dm else discord.TextChannel, id=cid)
            await client._on_message_event(SimpleNamespace(
                id=mid, author=SimpleNamespace(id=user, bot=False), channel=channel_obj,
                guild=None if dm else SimpleNamespace(id=2), mentions=[client.client.user],
                content=f'<@7> {text}', attachments=[], reference=None, type=0,
            ))
        if platform == 'lark':
            await client._async_handle_message({
                'sender': {'sender_type': 'user', 'sender_id': {'open_id': user}},
                'message': {'chat_id': cid, 'chat_type': 'p2p' if dm else 'group', 'message_id': f'om_{mid}',
                            'message_type': 'text', 'content': json.dumps({'text': f'@_user_1 {text}'}),
                            'mentions': [{'key': '@_user_1', 'id': {'open_id': 'ou_bot'}}]},
            })
        if platform == 'wechat':
            await client._process_inbound_message({'from_user_id': user, 'message_id': mid,
                                                   'item_list': [{'type': 1, 'text_item': {'text': text}}]})
        await asyncio.gather(*client._stop_tasks)
        return [call.args[1] for call in client.send_message.await_args_list]

    return SimpleNamespace(send=send, admin=admin, member=member, unknown=unknown, channel=channel, client=client,
                           gate=app.session_turns, interrupt=app.command_handler.handle_stop)


async def start(gate):
    await gate.deliver(DeliveryRequest('ses_main', 'p1', 'From the page', message_kind='original'))
    return accept_start(gate)[0]


@pytest.mark.parametrize('platform,options', [(p, {'dm': True}) for p in DIRECT] + [(p, {}) for p in GROUPS] + [
    ('slack', {'native': True}), ('slack', {'text': 'stop', 'thread': '2.01'}), ('telegram', {'text': 'stop', 'thread': 3}),
])
async def test_stop_crosses_rooms_once(room, options):
    gate = room.gate
    turn = await start(gate)
    gate._steer.return_value = steer_result(SteerOutcome.REFUSED)
    await gate.deliver(DeliveryRequest('ses_main', 'p1', 'Next', message_kind='original'))
    assert gate._run.await_count == 1
    said = [STOPPED] if options.get('native') or room.client.config.__class__ is WeChatConfig else []
    assert await room.send(**options) == said
    room.interrupt.assert_awaited_once()
    assert room.interrupt.await_args.args[0].channel_id == 'ses_main'
    await gate.terminalize_turn(turn)
    assert gate._run.await_count == 2
    assert accept_start(gate)[2].endswith('Next')
    assert await room.send(**options) == said
    room.interrupt.assert_awaited_once()
    gate._steer.assert_awaited_once()


@pytest.mark.parametrize('platform', GROUPS)
@pytest.mark.parametrize('role', ['member', 'disabled', 'unknown', 'open', 'no_admin', 'unreadable'])
async def test_only_enabled_platform_admin_can_stop(room, store, monkeypatch, role, platform):
    user = room.admin
    if role == 'member':
        user = room.member
    if role == 'disabled':
        patch(dict(platform=platform, scope='user', id=user), enabled=False)
    if role in ('unknown', 'open'):
        user = room.unknown
        if role == 'open':
            patch(room.channel, require_bind=False)
    if role == 'no_admin':
        store.update_user_fields(user, is_admin=False, platform=platform)
        assert not store.has_any_admin(platform=platform)
        store.add_user(user, 'Test', is_admin=True, platform='wechat')
    if role == 'unreadable':
        monkeypatch.setattr(store, 'is_admin', Mock(side_effect=OSError))
    await start(room.gate)
    assert await room.send(user=user) == [DENIED]
    room.interrupt.assert_not_awaited()
    room.gate._steer.assert_not_called()


@pytest.mark.parametrize('platform', ['slack'])
@pytest.mark.parametrize('options', [dict(native=True, team='T2'), dict(team='T2'), dict(user_team='T2'),
                                     dict(source_team='T2'), dict(bot_id='B2'), dict(edited={'ts': '99.01'})])
async def test_foreign_or_nonhuman_slack_identity(room, options):
    await start(room.gate)
    assert await room.send(**options) == [DENIED]
    room.interrupt.assert_not_awaited()


@pytest.mark.parametrize('platform', ['slack'])
async def test_slack_recovers_identity_without_reconnect(room, monkeypatch):
    monkeypatch.setattr('modules.im.connected_account._IDENTITY_RETRY_SECONDS', 0.01)
    client = room.client
    auth = client.web_client.auth_test
    recovered = asyncio.Event()

    async def lookup():
        if auth.await_count == 1:
            raise OSError
        recovered.set()
        return auth.return_value

    auth.side_effect = lookup
    await start(room.gate)
    client._connection_changed(True)
    await asyncio.wait_for(recovered.wait(), 2)
    assert await room.send(native=True) == [STOPPED]
    room.interrupt.assert_awaited_once()


@pytest.mark.parametrize('platform', ['telegram'])
async def test_general_topic_denial_uses_native_address_and_claim(room, store):
    assert await room.send(user=room.unknown, forum=True) == [DENIED]
    assert room.client.send_message.await_args.args[0].thread_id is None
    store.add_user(room.unknown, 'New', is_admin=True, platform='telegram')
    await start(room.gate)
    assert await room.send(user=room.unknown, forum=True) == [DENIED]
    room.interrupt.assert_not_called()


@pytest.mark.parametrize('platform', ['wechat'])
async def test_ordinary_chat_retains_retry_on_settings_failure(room, monkeypatch):
    patch(dict(platform='wechat', scope='user', id=room.admin), bot='main', routing={'agent_name': 'pm'})
    room.client.settings_manager.store.maybe_reload()
    with monkeypatch.context() as m:
        m.setattr(room.client, 'check_authorization', Mock(side_effect=OSError))
        with pytest.raises(OSError):
            await room.send(dm=True)
    assert not room.client.sessions.has_processed_message(*room.client._disposition_key(room.admin, '42'))


@pytest.mark.parametrize('platform', DIRECT)
@pytest.mark.parametrize('case', ['idle', 'failure', 'disabled', 'member', 'missing_store'])
async def test_direct_stops_never_fall_back(room, platform, case, monkeypatch, caplog):
    user, expected = room.admin, DENIED
    outcome = 'denied'
    if case == 'idle':
        expected, outcome = "I'm not working on anything right now.", 'idle'
    elif case == 'failure':
        room.gate.cancel = AsyncMock(return_value={'ok': False, 'code': 'stop_failed', 'backend': 'vibey'})
        expected, outcome = get_translator('en')('error.stopFailedShort'), 'not_confirmed'
    elif case == 'member':
        user = room.member
    elif case == 'disabled':
        patch(dict(platform=platform, scope='user', id=user), enabled=False)
    else:
        monkeypatch.setattr(room.client.settings_manager, 'get_store', lambda: None)
    with caplog.at_level('INFO'):
        assert await room.send(user=user, dm=True) == [expected]
    said = f"IM partner Stop platform={platform} room=direct allowed={outcome != 'denied'} outcome={outcome}"
    records = [r for r in caplog.records if r.message.startswith('IM partner Stop')]
    assert [r.message for r in records] == [said]
    # As the log file has it: its redaction must not take the line for a secret.
    assert RedactingFormatter(APPLICATION_LOG_FORMAT).format(records[0]).endswith(f" - log_partner_stop() - {said}")
    room.interrupt.assert_not_awaited()
    room.gate._run.assert_not_called()


@pytest.mark.parametrize('platform', ['slack'])
@pytest.mark.parametrize('role', ['disabled', 'member', 'unknown'])
@pytest.mark.parametrize('options', [{'native': True}, {'text': 'stop', 'thread': '2.01'}])
async def test_denied_slack_stop_does_not_interrupt_or_replay(room, role, options):
    user = room.admin if role == 'disabled' else getattr(room, role)
    if role == 'disabled':
        patch(dict(platform='slack', scope='user', id=user), enabled=False)
    await start(room.gate)
    for _ in range(2):
        assert await room.send(user=user, **options) == [DENIED]
    room.interrupt.assert_not_awaited()
    assert await room.gate._has_active_durable_turn_async('ses_main')


@pytest.mark.parametrize('platform', ['telegram'])
@pytest.mark.parametrize('text', ['stop', 'please stop here'])
async def test_noncommand_reaches_partner_and_unbound_chat_stays_silent(room, text):
    assert await room.send(text, user=room.unknown) == []
    room.gate._run.assert_not_called()
    assert await room.send(text, mid=43) == []
    assert accept_start(room.gate)[2].endswith(text)
    room.interrupt.assert_not_called()


@pytest.mark.parametrize('platform', ['telegram'])
async def test_bound_topic_stop_is_a_partner_control_even_when_idle(room):
    idle = ["I'm not working on anything right now."]
    assert await room.send('stop', thread=3) == idle
    room.gate._run.assert_not_called()
    room.interrupt.assert_not_awaited()
    room.client.add_reaction.assert_not_awaited()

    await start(room.gate)
    assert await room.send('stop', thread=3) == idle  # Replay adds nothing and cannot stop the new Turn.
    room.interrupt.assert_not_awaited()
    assert await room.send('stop', thread=3, mid=43) == idle
    room.interrupt.assert_awaited_once()
    room.client.add_reaction.assert_awaited_once()
    assert room.client.add_reaction.await_args.args[1:] == ('43', '⏹️')


@pytest.mark.parametrize('platform', ['telegram'])
async def test_bound_topic_stays_pinned_across_rebind(room, app, monkeypatch):
    topic = {**room.channel, 'scope': 'thread', 'thread_id': '3'}
    patch(topic, bot='main', enabled=True, routing={'bot_handle': 'main'})
    claim = app.message_handler._claim_native_human_event

    def rebind(context):
        patch(topic, bot='main', routing={'agent_name': 'pm'})
        return claim(context)

    monkeypatch.setattr(app.message_handler, '_claim_native_human_event', rebind)
    await start(room.gate)
    assert await room.send('stop', thread=3) == []
    room.interrupt.assert_awaited_once()


@pytest.mark.parametrize('platform', ['telegram'])
@pytest.mark.parametrize('receipt,key', [
    ({'ok': True, 'status': 'canceled'}, 'command.stop.waitCanceled'),
    ({'ok': True, 'joined_existing_interrupt': True, 'backend': 'vibey'}, 'error.stopFailedShort'),
    ({'ok': True, 'successor_running': True}, 'error.stopFailedShort'),
    ({'ok': True, 'successor_running': False}, 'command.stop.partnerIdle'),
])
async def test_partner_stop_receipts(room, receipt, key):
    room.gate.cancel = AsyncMock(return_value=receipt)
    answers = await room.send()
    room.gate.cancel.assert_awaited_once_with('ses_main', person_stop=True, wait_for_interrupt=True)
    assert len(answers) == 1 and answers[0].endswith(get_translator('en')(key))
    room.interrupt.assert_not_called()


STOP_WORKED = {'ok': True, 'status': 'canceled', 'interrupt_accepted': True}


@pytest.mark.parametrize('platform', GROUPS)
async def test_a_stop_that_worked_marks_the_command_itself(room, platform):
    """The work may have begun on the page or in another room: the person sees it where he stopped it."""
    room.gate.cancel = AsyncMock(return_value=STOP_WORKED)
    assert await room.send() == []
    if platform == 'slack':
        room.client.web_client.reactions_add.assert_awaited_once_with(
            channel='C1', timestamp='42.01', name='black_square_for_stop')
    else:
        (context, mid, emoji), _ = room.client.add_reaction.await_args
        assert (context.channel_id, mid, emoji) == ('123', 'om_42' if platform == 'lark' else '42', '⏹️')
        room.client.add_reaction.assert_awaited_once()


@pytest.mark.parametrize('platform', ['telegram'])
@pytest.mark.parametrize('case', ['refused', 'error', 'hangs'])
async def test_a_stop_that_cannot_be_marked_says_one_line(room, case, monkeypatch):
    room.gate.cancel = AsyncMock(return_value=STOP_WORKED)

    async def react(*_):
        if case == 'error':
            raise RuntimeError('app')
        if case == 'hangs':
            await asyncio.Event().wait()
        return False

    room.client.add_reaction = react
    monkeypatch.setattr('core.handlers.command_handlers._STOP_REACTION_SECONDS', 0.05)
    assert await room.send() == [STOPPED]


@pytest.mark.parametrize('platform', ['slack'])
async def test_a_native_slash_has_no_message_to_mark(room):
    room.gate.cancel = AsyncMock(return_value=STOP_WORKED)
    assert await room.send(native=True) == [STOPPED]
    room.client.web_client.reactions_add.assert_not_awaited()


@pytest.mark.parametrize('platform', ['telegram'])
async def test_a_slow_mark_never_reads_as_not_confirmed(room, monkeypatch):
    """The answer's own time limit passes while the app is slow to mark: it did stop, so nothing else is said."""
    room.gate.cancel = AsyncMock(return_value=STOP_WORKED)
    marked = asyncio.Event()

    async def react(*_):
        await marked.wait()
        return True

    room.client.add_reaction = react
    monkeypatch.setattr('core.handlers.command_handlers.CommandHandlers._room_stop_timeout', lambda _: 0.05)
    assert await room.send() == []
    marked.set()
    await asyncio.sleep(0.05)
    room.client.send_message.assert_not_awaited()


@pytest.mark.parametrize('platform', ['telegram'])
@pytest.mark.parametrize('receipt', [
    {'ok': False, 'code': 'not_in_flight'}, {'ok': True, 'status': 'canceled'},
    {'ok': True, 'successor_running': True}, {'ok': False, 'code': 'stop_failed'},
])
async def test_only_a_confirmed_stop_is_marked(room, receipt):
    room.gate.cancel = AsyncMock(return_value=receipt)
    assert len(await room.send()) == 1
    room.client.add_reaction.assert_not_awaited()
