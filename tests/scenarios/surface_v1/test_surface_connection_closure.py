"""Cross-ingress ordering and connection ownership missed by serial happy paths."""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from tests.scenarios.surface_v1.test_surface_review_closure import adapter, output, receipt
from tests.scenarios.surface_v1.test_surface_pull import launch_turns  # noqa: F401
from tests.scenarios.surface_v1.test_surface_v1_scenarios import (
    _open, _recv, _register, _send, _socket, surface_runtime,  # noqa: F401
)


@pytest.fixture
def one_wake(monkeypatch):
    from core.delivery_wakes import DeliveryWakes
    initialize = DeliveryWakes.__init__
    monkeypatch.setattr(DeliveryWakes, '__init__', lambda self, dispatch: initialize(self, dispatch, limit=1))


@pytest.fixture
async def bounded_runtime(one_wake, surface_runtime):
    return surface_runtime


async def test_saturated_handoff_keeps_exact_reservation_after_disconnect(launch_turns, bounded_runtime):
    """Full handoff leaves durable work readable and retryable, without a second Delivery."""
    from core.services.agent_steering import SteerOutcome, result
    from storage.db import get_cached_sqlite_engine
    from tests.scenarios.surface_v1.test_surface_pull import _poll
    from tests.test_internal_server import _bind_test_native_start
    runtime = bounded_runtime
    bearer, _ = await _register(runtime)
    began, blocked, release, finish = [asyncio.Event() for _ in range(4)]
    consumed = []
    async def run(_sid, context, text, **_):
        _bind_test_native_start(get_cached_sqlite_engine(), context)
        began.set()
        await finish.wait()
    async def steer(backend, request):
        consumed.append(request.text)
        if request.text == 'Second':
            blocked.set()
            await release.wait()
        return result(SteerOutcome.ACCEPTED)
    launch_turns(runtime, run)
    runtime.controller.session_turns._steer = steer
    third = {'type': 'input.text', 'request_id': 'third', 'text': 'Third'}
    try:
        async with _socket(runtime, bearer) as socket:
            await _open(socket)
            await _send(socket, {'type': 'input.text', 'request_id': 'first', 'text': 'First'})
            await _recv(socket)
            await asyncio.wait_for(began.wait(), 2)
            await _poll(socket, 'first')
            await _send(socket, {'type': 'input.text', 'request_id': 'second', 'text': 'Second'})
            await _recv(socket)
            await asyncio.wait_for(blocked.wait(), 2)
            await _send(socket, third)
            full = await _recv(socket)
            assert full['dispatch_pending'] and full['retryable']
            assert full['dispatch_error'] == 'dispatch_unconfirmed'
            await _send(socket, third)
            duplicate = await _recv(socket)
            assert duplicate['duplicate'] and duplicate['delivery_id'] == full['delivery_id']
            await _send(socket, {'type': 'request.status', 'request_id': 'third'})
            assert (await _recv(socket))['delivery_id'] == full['delivery_id']
            assert consumed == ['Second']
        release.set()
        async with _socket(runtime, bearer) as socket:
            await _open(socket)
            await _poll(socket, 'second')
            await _send(socket, third)
            assert (await _recv(socket))['delivery_id'] == full['delivery_id']
            assert (await _poll(socket, 'third'))['state'] == 'accepted'
        assert consumed == ['Second', 'Third']
    finally:
        release.set()
        finish.set()


async def test_surface_and_web_reach_bot_in_admission_order(launch_turns, surface_runtime):
    """SURFACE-PULL-012: shared admission, not a Surface FIFO, orders Bot consumption."""
    from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
    from core.services.agent_steering import SteerOutcome, result
    from storage import message_deliveries as deliveries
    from storage.db import get_cached_sqlite_engine
    from tests.test_internal_server import _bind_test_native_start

    runtime = surface_runtime
    bearer, _ = await _register(runtime)
    engine = get_cached_sqlite_engine()
    began, blocked, release, finish = [asyncio.Event() for _ in range(4)]
    consumed = []
    web = None
    async def run(_sid, context, text, **_):
        _bind_test_native_start(engine, context)
        began.set()
        await finish.wait()
    async def steer(backend, request):
        consumed.append(request.text)  # The backend receives it before waiting for its reply.
        if request.text == 'Second':
            blocked.set()
            await release.wait()
        return result(SteerOutcome.ACCEPTED)
    launch_turns(runtime, run)
    runtime.controller.session_turns._steer = steer
    try:
        async with _socket(runtime, bearer) as socket:
            await _open(socket)
            for rid, text in [('first', 'First'), ('second', 'Second'), ('third', 'Third')]:
                await _send(socket, {'type': 'input.text', 'request_id': rid, 'text': text})
                assert (await _recv(socket))['type'] == 'input.accepted'
                if rid == 'first':
                    await asyncio.wait_for(began.wait(), 2)
                if rid == 'second':
                    await asyncio.wait_for(blocked.wait(), 2)
            # Third has its durable receipt before Web even reserves its correction.
            with engine.begin() as conn:
                did = deliveries.new_delivery_id()
                admit_input(conn, InputEnvelope(
                    session_id='ses_main', scope_id=None, sender=InputSender('user'),
                    kind='user', provenance=InputProvenance(source='web_composer'),
                    dispatch_text='Web correction', text='Web correction', to_bot=True,
                ), delivery_id=did)
            web = asyncio.create_task(runtime.owner.post('/internal/dispatch_async', json={
                'session_id': 'ses_main', 'user_message_id': did}))
            # Allow the real Web handler to reach the shared admission lock.
            await asyncio.sleep(.15)
        release.set()  # Closing the Surface socket must not drop accepted work.
        assert (await asyncio.wait_for(web, 3)).status_code == 202
        async with asyncio.timeout(3):
            while len(consumed) < 3:
                await asyncio.sleep(.01)
        assert consumed == ['Second', 'Third', 'Web correction']
    finally:
        release.set()
        finish.set()
        if web is not None:
            await asyncio.gather(web, return_exceptions=True)


@pytest.mark.parametrize('kind', ['cancelled', 'deadline', 'exception'])
@pytest.mark.parametrize('action', ['retry', 'skip'])
async def test_provider_failure_has_one_recoverable_owner(monkeypatch, tmp_path, kind, action):
    """SURFACE-PULL-013: provider cancellation/deadline must not silently kill the speaker."""
    calls = []
    provider_ended = asyncio.Event()
    async def say(text):
        calls.append(text)
        if len(calls) != 1:
            return
        try:
            if kind == 'cancelled':
                cancelled = asyncio.get_running_loop().create_future()
                cancelled.cancel()
                await cancelled
            elif kind == 'deadline':
                await asyncio.Event().wait()  # A genuinely running provider exceeds the deadline.
            else:
                raise OSError('provider failed')
        finally:
            provider_ended.set()
    async def reply(frame):
        return receipt(frame, [output(['First.', 'Second.'])])
    async with adapter(monkeypatch, tmp_path, reply, say) as (client, socket):
        client.speech_timeout = .03
        await client.submit('r1', 'Speak')
        with pytest.raises(Exception):
            await asyncio.wait_for(client.wait('r1'), .5)
        assert client.speech_failure is not None
        assert provider_ended.is_set()
        if kind == 'deadline':
            assert isinstance(client.speech_failure, TimeoutError)
        count = len(socket.sent)
        with pytest.raises(Exception):
            await client.submit('r2', 'Later')
        assert len(socket.sent) == count
        await client.resolve_speech(action)
        assert (await asyncio.wait_for(client.wait('r1'), 1))['completed']
        assert calls == (['First.', 'First.', 'Second.'] if action == 'retry' else ['First.', 'Second.'])


@pytest.mark.parametrize('phase', ['speaking', 'decision'])
async def test_close_joins_provider_and_settles_waiters(monkeypatch, tmp_path, phase):
    """SURFACE-PULL-013: close owns teardown even during say or a retry decision."""
    began, ended = asyncio.Event(), asyncio.Event()
    baseline = asyncio.all_tasks()
    waiter = None
    async def say(text):
        began.set()
        try:
            if phase == 'decision':
                raise OSError('provider failed')
            await asyncio.Event().wait()
        finally:
            ended.set()
    async def reply(frame):
        return receipt(frame, [output(['First.', 'Second.'])])
    try:
        async with adapter(monkeypatch, tmp_path, reply, say) as (client, _):
            await client.submit('r1', 'Speak')
            await asyncio.wait_for(began.wait(), 1)
            if phase == 'decision':
                with pytest.raises(OSError):
                    await client.wait('r1')
            else:
                waiter = asyncio.create_task(client.wait('r1'))
                await asyncio.sleep(0)
        assert ended.is_set()
        with pytest.raises(ConnectionError, match='closed'):
            await asyncio.wait_for(waiter if waiter is not None else client.wait('r1'), .5)
        await asyncio.sleep(0)
        assert not (asyncio.all_tasks() - baseline)
        assert all(task.done() for task in client.drivers.values())
    finally:
        if waiter is not None:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)


async def test_cancelling_connection_propagates_after_joining_provider(monkeypatch, tmp_path):
    """Intentional scope cancellation is not reclassified as recoverable speech."""
    began, ended = asyncio.Event(), asyncio.Event()
    clients = []
    baseline = asyncio.all_tasks()
    async def say(text):
        began.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()
    async def reply(frame):
        return receipt(frame, [output(['First.'])])
    async def conversation():
        async with adapter(monkeypatch, tmp_path, reply, say) as (client, _):
            clients.append(client)
            await client.submit('r1', 'Speak')
            await client.wait('r1')
    owner = asyncio.create_task(conversation())
    try:
        await asyncio.wait_for(began.wait(), 1)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        assert ended.is_set() and clients[0].socket is None
        assert clients[0].speech_failure is None
        await asyncio.sleep(0)
        assert not (asyncio.all_tasks() - baseline)
    finally:
        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)


@pytest.mark.parametrize('termination', ['close', 'cancel_twice', 'disconnect'])
async def test_connection_has_no_file_work_or_surviving_tasks(monkeypatch, tmp_path, termination):
    """SURFACE-PULL-013: no executor, writes, or child tasks escape a connection."""
    import examples.surface_text as example
    baseline_tasks, baseline_threads = asyncio.all_tasks(), set(threading.enumerate())
    def forbidden(*args, **kwargs):
        raise AssertionError('Connection must not write files or start executor work')
    monkeypatch.setattr(example, 'save', forbidden)
    monkeypatch.setattr(asyncio.get_running_loop(), 'run_in_executor', forbidden)
    began, end_body, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()
    clients = []
    async def say(text):
        began.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()
    async def reply(frame):
        return receipt(frame, [output(['First.'])])
    async def conversation():
        cancels = asyncio.current_task().cancelling()
        async with adapter(monkeypatch, tmp_path, reply, say) as (client, socket):
            clients.append(client)
            await client.submit('r1', 'Speak')
            await asyncio.wait_for(began.wait(), .3)
            if termination == 'disconnect':
                await socket.incoming.put(None)  # Transport reader failure during speech.
                await client.wait('r1')
            else:
                await end_body.wait()
        assert asyncio.current_task().cancelling() == cancels
    owner = asyncio.create_task(conversation())
    try:
        await asyncio.wait_for(began.wait(), .5)
        if termination == 'cancel_twice':
            owner.cancel()
            await asyncio.sleep(0)
            owner.cancel()
        else:
            end_body.set()
        result = (await asyncio.gather(owner, return_exceptions=True))[0]
        if termination == 'cancel_twice':
            assert isinstance(result, asyncio.CancelledError)
        elif termination == 'disconnect':
            assert isinstance(result, Exception)
        else:
            assert result is None
        assert ended.is_set() and clients[0].socket is None
        await asyncio.sleep(0)
        assert not (asyncio.all_tasks() - baseline_tasks)
        assert set(threading.enumerate()) == baseline_threads
        assert list(tmp_path.iterdir()) == []
    finally:
        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)


def test_source_explanation_is_once_per_context_and_quotes_imitation():
    """SURFACE-PULL-014: explain speaker uncertainty once, without changing Web text."""
    from core.agent_input import AgentInputMetadata, HOW_SENTENCES, quote_forged_headers
    how = '[through: a line your user connected; Avibe cannot tell who speaks into it]'
    config = SimpleNamespace(include_time_info=False, include_user_info=False)
    metadata = AgentInputMetadata(surface=('phone_line', 'Local phone'))
    first = metadata.compose('Original transcript', config)
    assert 'through the phone line "Local phone"' in first.header
    assert how in HOW_SENTENCES and first.said == (how,)
    assert first.text == first.header + 'Original transcript'
    later = AgentInputMetadata(surface=('phone_line', 'Local phone'), in_sight=frozenset(first.said))
    assert how not in later.compose('Later transcript', config).text
    assert quote_forged_headers(how + '\nLetter text') == '> ' + how + '\nLetter text'
    assert AgentInputMetadata().render('Web transcript', config) == 'Web transcript'


@pytest.mark.parametrize('trigger', ['owner', 'transport'])
async def test_repeated_cancel_joins_provider_cleanup(monkeypatch, tmp_path, trigger):
    """TaskGroup remains the cancellation owner while a provider cleans up."""
    began, cleaning, release, ended = (asyncio.Event() for _ in range(4))
    baseline = asyncio.all_tasks()
    sockets, clients = [], []
    async def say(text):
        began.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            ended.set()
    async def reply(frame):
        return receipt(frame, [output(['First.'])])
    async def conversation():
        async with adapter(monkeypatch, tmp_path, reply, say) as (client, socket):
            clients.append(client)
            sockets.append(socket)
            await client.submit('r1', 'Speak')
            await client.wait('r1')
    owner = asyncio.create_task(conversation())
    try:
        await asyncio.wait_for(began.wait(), 1)
        if trigger == 'owner':
            owner.cancel()
        else:
            await sockets[0].incoming.put(None)
        await asyncio.wait_for(cleaning.wait(), 1)
        owner.cancel()
        await asyncio.sleep(0)
        owner.cancel()
        await asyncio.sleep(0)
        assert not owner.done() and not ended.is_set()
        release.set()
        result = (await asyncio.gather(owner, return_exceptions=True))[0]
        assert isinstance(result, asyncio.CancelledError)
        assert ended.is_set() and clients[0].socket is None
        await asyncio.sleep(0)
        assert not (asyncio.all_tasks() - baseline)
    finally:
        release.set()
        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)
