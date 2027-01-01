"""To bind this computer, or to take its binding away, is asked by the person at it, not by a program that Avibe started."""
import asyncio
import json
import logging
import threading
import time

import pytest

from tests.test_pairing_recovery import pairing_host as pairing_host
from tests.ui_server_test_helpers import csrf_headers
from vibe import local_caller, ui_server
from vibe.local_caller import HIDES, Caller, CallerGone

REMOTE = '/api/remote-access/'
CONFIRMATION = {'confirmation_id': 'x'}
STEPS = {
    'claims': {}, 'rebind/claims': {}, 'rebind/sign-in': {}, 'vibe-cloud/pair': {'pairing_key': 'key'},
    'rebind/claims/c1/reset/preview': {}, 'rebind/claims/c1/reset': CONFIRMATION,
    'rebind/claims/c1/reset/unbind/preview': {}, 'rebind/claims/c1/reset/unbind': CONFIRMATION,
    'rebind/claims/c1/reset/local-after-refusal/preview': {}, 'rebind/claims/c1/reset/local-after-refusal': CONFIRMATION,
    'rebind/damaged-reset/preview': {}, 'rebind/damaged-reset': CONFIRMATION, 'unbind/preview': {}, 'unbind/commit': CONFIRMATION,
}


@pytest.fixture
def reached(pairing_host, monkeypatch):
    """What lies behind each step, so that none is taken here and a test sees which one was reached."""
    from vibe import binding_reset, personal_claims as claims, remote_access

    seen = []

    def behind(name):
        def step(*_args, **_kwargs):
            seen.append(name)
            raise claims.ClaimError('behind_it')
        return step

    monkeypatch.setattr(claims.RedirectClaims, 'start', behind('bind'))
    monkeypatch.setattr(claims.SignInClaims, 'start', behind('sign in'))
    monkeypatch.setattr(claims.RebindClaims, 'reset_request', behind('reset'))
    monkeypatch.setattr(binding_reset, 'damaged_snapshot', behind('damaged'))
    monkeypatch.setattr(binding_reset, 'unbind_snapshot', behind('unbind'))
    monkeypatch.setattr(remote_access, 'pair', lambda *_a, **_k: seen.append('pair') or {'ok': False, 'error': 'behind_it'})
    return seen


def ask(path, body, monkeypatch, look):
    monkeypatch.setattr(local_caller, 'local_caller', look)
    browser = ui_server.app.test_client()
    browser.set_cookie('avibe_rebind_initiator', 'began-here', domain='localhost.local')
    return browser.post(REMOTE + path, base_url='http://localhost', headers=csrf_headers(browser), json=body)


def word(response):
    return word_of(response.get_json())


def word_of(body):
    return body.get('code') or body.get('error')


@pytest.mark.parametrize('path', STEPS)
@pytest.mark.parametrize('how', ['started by Avibe', 'carries a Session', 'in the shell of one', 'kept with Avibe by the system'])
def test_a_program_of_an_agent_is_refused_before_anything_happens(reached, monkeypatch, caplog, path, how):
    with caplog.at_level(logging.WARNING, logger=ui_server.logger.name):
        response = ask(path, STEPS[path], monkeypatch, lambda *_a, **_k: Caller('curl', how, 'ses1'))
    assert (response.status_code, word(response)) == (403, 'agent_opened_this') and not reached
    line, = [each.getMessage() for each in caplog.records if 'only the user does this' in each.getMessage()]
    assert 'curl' in line and how in line and 'ses1' in line


def gone(*_args, **_kwargs):
    raise CallerGone


def broken(*_args, **_kwargs):
    raise RuntimeError('the system answered something else')


@pytest.mark.parametrize('path', STEPS)
@pytest.mark.parametrize('look', [lambda *_a, **_k: Caller('Safari'), lambda *_a, **_k: Caller("another user's program"),
                                  lambda *_a, **_k: Caller('a program that hides', HIDES), gone, broken],
                         ids=['his browser', 'another user', 'hides', 'gone', 'broken'])
def test_whoever_was_not_seen_to_be_one_counts_as_the_person(reached, monkeypatch, path, look):
    response = ask(path, STEPS[path], monkeypatch, look)
    assert word(response) != 'agent_opened_this'
    # A commit without its preview ends at the confirmation; the look is taken before that.
    assert reached or word(response) == 'confirmation_expired'


def test_a_look_that_hangs_is_given_up(reached, monkeypatch):
    done = threading.Event()
    monkeypatch.setattr(ui_server, '_CALLER_LOOK_SECONDS', 0.05)
    try:
        response = ask('claims', {}, monkeypatch, lambda *_a, **_k: done.wait(30) and Caller('curl', 'started by Avibe'))
    finally:
        done.set()
    assert word(response) != 'agent_opened_this' and reached == ['bind']


@pytest.mark.parametrize('path', ['claims/c1/cancel', 'rebind/claims/c1/cancel', 'rebind/sign-in/c1/cancel'])
def test_to_leave_it_is_open_to_everybody(reached, monkeypatch, path):
    response = ask(path, {}, monkeypatch, lambda *_a, **_k: pytest.fail('nobody has to look here'))
    assert word(response) != 'agent_opened_this'


@pytest.mark.parametrize('extra', [{'X-Forwarded-For': '10.0.0.7'}, {'Forwarded': 'for=10.0.0.7'}, {'CF-Connecting-IP': '10.0.0.7'}])
@pytest.mark.parametrize('path', STEPS)
def test_a_header_spares_no_program_the_look(reached, monkeypatch, path, extra):
    monkeypatch.setattr(local_caller, 'local_caller', lambda *_a, **_k: Caller('curl', 'started by Avibe', 'ses1'))
    browser = ui_server.app.test_client()
    browser.set_cookie('avibe_rebind_initiator', 'began-here', domain='localhost.local')
    response = browser.post(REMOTE + path, base_url='http://localhost', headers={**csrf_headers(browser), **extra}, json=STEPS[path])
    assert response.status_code in (403, 503) and not reached


@pytest.mark.asyncio
@pytest.mark.parametrize('leaves', ['at once', 'before the look', 'with its half before the look'])
@pytest.mark.parametrize('path', STEPS)
async def test_who_leaves_gets_nothing_and_spends_nothing(reached, monkeypatch, path, leaves):
    """Over a real connection that was settled as this computer's before. The next one who asks and stays finds the step unspent."""
    from tests.test_ui_connector_origin import _listener

    looks, looked, leave = [], asyncio.Event(), []
    loop, look = asyncio.get_running_loop(), ui_server._an_agent_asks

    def watched(step):
        scope = ui_server.request._request.scope
        if leave:  # The request has been read. He leaves now, and the look comes after.
            loop.call_soon_threadsafe(leave.pop())
            until = time.monotonic() + 5
            while not ui_server.local_origin.hung_up(scope) and time.monotonic() < until:
                time.sleep(0.002)
        looks.append(look(step))
        loop.call_soon_threadsafe(looked.set)
        return looks[-1]

    who = local_caller.local_caller

    def his_browser(*ends, **how):
        who(*ends, **how)  # Whoever has left is not found by the system itself. These tests may run in an Agent's own shell.
        return Caller('his browser')

    monkeypatch.setattr(local_caller, 'local_caller', his_browser)
    monkeypatch.setattr(ui_server, '_an_agent_asks', watched)
    async with _listener() as client:
        origin = str(client.base_url).rstrip('/')
        headers = {'Origin': origin, 'Cookie': 'vibe_csrf_token=test; avibe_rebind_initiator=began-here', 'X-Vibe-CSRF-Token': 'test'}
        body = json.dumps(STEPS[path]).encode()
        lines = [f'POST {REMOTE}{path} HTTP/1.1', f'Host: {client.base_url.host}:{client.base_url.port}', 'Content-Type: application/json',
                 f'Content-Length: {len(body)}', *(f'{name}: {value}' for name, value in headers.items()), '', '']
        reader, writer = await asyncio.open_connection('127.0.0.1', client.base_url.port)
        try:
            writer.write(f'GET /api/remote-access/rebind HTTP/1.1\r\nHost: 127.0.0.1:{client.base_url.port}\r\n\r\n'.encode())
            head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 10)
            size = next(int(line.split(b':')[1]) for line in head.split(b'\r\n') if line.lower().startswith(b'content-length'))
            await reader.readexactly(size)
            if leaves != 'at once':
                leave.append(writer.close if leaves == 'before the look' else writer.write_eof)
            writer.write('\r\n'.join(lines).encode() + body)
            await writer.drain()
            if leaves == 'at once':
                writer.close()
            else:
                await asyncio.wait_for(looked.wait(), 10)
                assert looks == [True]
            assert not reached
        finally:
            writer.close()
        again = await client.post(REMOTE + path, headers=headers, json=STEPS[path])
        assert looks[-1] is False
        assert len(reached) == 1 or not reached and word_of(again.json()) == 'confirmation_expired', again.text
