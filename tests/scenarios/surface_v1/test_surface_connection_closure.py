"""Cross-ingress ordering, bounded handoff and trusted model provenance."""
import asyncio
from types import SimpleNamespace

import pytest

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
            # Second is accepted a moment before its handoff lets go of the only slot: retry as the receipt says.
            async with asyncio.timeout(8):
                while True:
                    await _send(socket, third)
                    again = await _recv(socket)
                    assert again['delivery_id'] == full['delivery_id']
                    if again.get('dispatch_error') is None:
                        break
                    assert again['retryable']
                    await asyncio.sleep(.02)
            assert (await _poll(socket, 'third'))['state'] == 'accepted'
        assert consumed == ['Second', 'Third']
    finally:
        release.set()
        finish.set()


async def test_surface_and_web_reach_bot_in_admission_order(launch_turns, surface_runtime):
    """SURFACE-PULL-012: shared admission, not a Surface FIFO, orders Bot consumption.

    What is being consumed stays first. Whether the Surface's or the Web's message reaches
    admission next is not promised (docs/surface-text.md): each looks its Session up before.
    """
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
            # Third has its durable receipt by now; that is no place in the order yet.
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
        assert consumed[0] == 'Second' and sorted(consumed[1:]) == ['Third', 'Web correction']
    finally:
        release.set()
        finish.set()
        if web is not None:
            await asyncio.gather(web, return_exceptions=True)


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
