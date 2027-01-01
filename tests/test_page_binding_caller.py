"""To bind this computer, or to take its binding away, is asked by the person at it, not by a program that Avibe started."""
import asyncio
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from tests.test_pairing_recovery import pairing_host as pairing_host
from tests.test_ui_connector_origin import _listener
from tests.ui_server_test_helpers import csrf_headers
from vibe import local_caller, local_origin, ui_server
from vibe.local_caller import ANOTHER_USER, HIDES, Caller, CallerGone

REMOTE = '/api/remote-access/'
CONFIRMATION = {'confirmation_id': 'x'}
RESETS = [f'{REMOTE}rebind/claims/c1/reset{action}' for action in ('', '/unbind', '/local-after-refusal')]
STEPS = {
    **dict.fromkeys((REMOTE + 'claims', REMOTE + 'rebind/claims', REMOTE + 'rebind/sign-in'), {}),
    REMOTE + 'vibe-cloud/pair': {'pairing_key': 'key'}, '/api/desktop/local-instance/prepare': {},
    **dict.fromkeys([reset + '/preview' for reset in RESETS], {}), **dict.fromkeys(RESETS, CONFIRMATION),
    REMOTE + 'rebind/damaged-reset/preview': {}, REMOTE + 'rebind/damaged-reset': CONFIRMATION,
    REMOTE + 'unbind/preview': {}, REMOTE + 'unbind/commit': CONFIRMATION,
}
AGENT = Caller('curl', 'started by Avibe', 'ses1')


@pytest.fixture
def reached(pairing_host, monkeypatch):
    """What lies behind each step, so that none is taken here and a test sees which one was reached."""
    from vibe import binding_reset, desktop_local_instance as local, personal_claims as claims, remote_access

    seen = []

    def behind(name, error=claims.ClaimError):
        def step(*_args, **_kwargs):
            seen.append(name)
            raise error('behind_it')
        return step

    monkeypatch.setattr(claims.RedirectClaims, 'start', behind('bind'))
    monkeypatch.setattr(claims.SignInClaims, 'start', behind('sign in'))
    monkeypatch.setattr(claims.RebindClaims, 'reset_request', behind('reset'))
    monkeypatch.setattr(binding_reset, 'damaged_snapshot', behind('damaged'))
    monkeypatch.setattr(binding_reset, 'unbind_snapshot', behind('unbind'))
    monkeypatch.setattr(local, 'prepare', behind('prepare', local.LocalInstanceError))
    monkeypatch.setattr(remote_access, 'pair', lambda *_a, **_k: seen.append('pair') or {'ok': False, 'error': 'behind_it'})
    return seen


@pytest.fixture
def look(monkeypatch):
    """Who is found at the other end, and how often somebody looked."""
    def answer(what):
        looks = []

        def found(*ends, **_how):
            looks.append(ends)
            return what() if callable(what) else what
        monkeypatch.setattr(local_caller, 'local_caller', found)
        return looks

    return answer


def browser_at(host='localhost'):
    browser = ui_server.app.test_client()
    browser.set_cookie('avibe_rebind_initiator', 'began-here', domain=f'{host}.local')
    return browser


def ask(path, body=None, **extra):
    browser = browser_at()
    return browser.post(path, base_url='http://localhost', headers={**csrf_headers(browser), **extra},
                        json=STEPS[path] if body is None else body)


def word(body):
    return body.get('code') or body.get('error')


def went_through(reached, response):
    # A commit without its preview ends at the confirmation; the look comes before that.
    return len(reached) == 1 or not reached and word(response) == 'confirmation_expired'


@pytest.mark.parametrize('path', STEPS)
@pytest.mark.parametrize('how', ['started by Avibe', 'carries a Session', 'in the shell of one', 'kept with Avibe by the system'])
def test_a_program_of_an_agent_is_refused_before_anything_happens(reached, look, caplog, path, how):
    began = look(Caller('curl\nforged line', how, 'ses1\nforged too'))
    with caplog.at_level(logging.WARNING, logger=ui_server.logger.name):
        response = ask(path)
    assert (response.status_code, word(response.get_json())) == (403, 'agent_opened_this') and not reached and len(began) == 1
    line, = [each.getMessage() for each in caplog.records if 'only the user does this' in each.getMessage()]
    assert 'curl' in line and how in line and 'ses1' in line and '\n' not in line


def gone():
    raise CallerGone


def broken():
    raise RuntimeError('the system answered something else')


@pytest.mark.parametrize('path', STEPS)
@pytest.mark.parametrize(('found', 'logged'), [
    (Caller('Safari'), None), (Caller(ANOTHER_USER), ANOTHER_USER), (Caller('a program that hides', HIDES), HIDES),
    (gone, 'CallerGone'), (broken, 'RuntimeError')], ids=['his browser', 'another user', 'hides', 'gone', 'broken'])
def test_whoever_was_not_seen_to_be_one_counts_as_the_person(reached, look, caplog, path, found, logged):
    began = look(found)
    with caplog.at_level(logging.WARNING, logger=ui_server.logger.name):
        response = ask(path)
    assert went_through(reached, response.get_json()) and len(began) == 1
    lines = [each.getMessage() for each in caplog.records if 'could not be seen' in each.getMessage()]
    assert lines == [] if logged is None else len(lines) == 1 and lines[0].endswith(logged)


@pytest.mark.parametrize('extra', [{'X-Forwarded-For': '10.0.0.7'}, {'Forwarded': 'for=10.0.0.7'}, {'CF-Connecting-IP': '10.0.0.7'}])
@pytest.mark.parametrize('path', STEPS)
def test_a_header_spares_no_program_the_look(reached, look, path, extra):
    began = look(AGENT)
    response = ask(path, **extra)
    assert not reached
    # Most steps are closed to whoever says that he was sent on. Where one is not, he is looked at as everybody is.
    assert word(response.get_json()) in (['agent_opened_this'] if began else ['direct_loopback_required', 'remote_access_host_mismatch'])


@pytest.mark.parametrize('path', [f'{REMOTE}{each}/cancel' for each in ('claims/c1', 'rebind/claims/c1', 'rebind/sign-in/c1')])
def test_to_leave_it_is_open_to_everybody(reached, look, path):
    began = look(AGENT)
    assert word(ask(path, {}).get_json()) != 'agent_opened_this' and not began


def test_the_return_of_the_browser_is_not_looked_at(reached, look):
    began = look(AGENT)
    answer = browser_at().get('/remote/claim/callback?claim_id=c1&state=s', base_url='http://localhost')
    assert answer.status_code == 303 and not began


@pytest.mark.parametrize('damaged', [False, True])
def test_a_refused_answer_leaves_the_question_to_the_person(pairing_host, look, monkeypatch, damaged):
    from vibe import binding_reset

    done = []
    monkeypatch.setattr(binding_reset, 'damaged_snapshot', lambda: {'instance': 'i1', 'has_synced_health_data': False})
    monkeypatch.setattr(binding_reset, 'unbind_snapshot', lambda: {'instance': 'i1'})
    monkeypatch.setattr(binding_reset, 'reset_damaged', lambda evidence: done.append(evidence['instance']) or {'state': 'unpaired'})
    monkeypatch.setattr(binding_reset, 'accept_unbind', lambda evidence: done.append(evidence['instance']) or {'state': 'unbinding'})
    question, answer = ((REMOTE + 'rebind/damaged-reset/preview', REMOTE + 'rebind/damaged-reset') if damaged
                        else (REMOTE + 'unbind/preview', REMOTE + 'unbind/commit'))
    browser = browser_at()

    def press(path, body):
        return browser.post(path, base_url='http://localhost', headers=headers, json=body)

    headers = csrf_headers(browser)
    look(Caller('Safari'))
    confirmation = {'confirmation_id': press(question, {}).get_json()['confirmation_id']}
    look(AGENT)
    assert word(press(answer, confirmation).get_json()) == 'agent_opened_this' and not done
    look(Caller('Safari'))
    assert press(answer, confirmation).status_code == 202 and done == ['i1']
    assert word(press(answer, confirmation).get_json()) == 'confirmation_expired' and done == ['i1']


@pytest.fixture
def looks(monkeypatch):
    """Looks of this test alone, so that one that hangs here holds up no other test."""
    def with_times(**times):
        monkeypatch.setattr(local_caller, 'looks', local_caller.Looks(**times))
        return local_caller.looks
    return with_times


def test_where_every_look_hangs_everybody_counts_as_the_person_at_once(reached, look, looks):
    free, ours = threading.Event(), looks(seconds=0.1)
    began = look(lambda: free.wait(30) and AGENT)
    try:
        for _ in range(2):
            assert word(ask(REMOTE + 'claims').get_json()) == 'behind_it'
        since = time.monotonic()
        for _ in range(5):
            assert word(ask(REMOTE + 'claims').get_json()) == 'behind_it'
        assert time.monotonic() - since < 5 and len(began) == 2  # No more of them wait behind the two that hang.
    finally:
        free.set()
    assert reached == ['bind'] * 7
    until = time.monotonic() + 10
    while ours._overdue and time.monotonic() < until:
        time.sleep(0.005)
    look(AGENT)
    assert word(ask(REMOTE + 'claims').get_json()) == 'agent_opened_this'


@pytest.mark.asyncio
async def test_one_look_that_hangs_takes_no_time_from_the_others(reached, look, looks):
    """One place is left for two, and each needs most of what one may. The second waits for the first and is looked at all the same."""
    free, hangs = threading.Event(), threading.Event()

    def found():
        if not hangs.is_set():
            hangs.set()
            free.wait(30)
        else:
            time.sleep(1.2)
        return AGENT

    began = look(found)
    looks(seconds=2.0)
    try:
        assert word((await asyncio.to_thread(ask, REMOTE + 'claims')).get_json()) == 'behind_it' and reached == ['bind']
        answers = await asyncio.gather(*(asyncio.to_thread(ask, REMOTE + 'claims') for _ in range(2)))
        assert [word(each.get_json()) for each in answers] == ['agent_opened_this'] * 2
    finally:
        free.set()
    assert reached == ['bind'] and len(began) == 3


def test_who_finds_no_place_is_told_to_come_again(reached, look, looks):
    began, ours = look(Caller('Safari')), looks(line=0.05)
    for _ in range(2):
        ours._free.acquire()
    for path in STEPS:
        response = ask(path)
        assert (response.status_code, word(response.get_json())) == (429, 'rate_limited')
    ours._free.release(2)
    assert not reached and not began and went_through(reached, ask(REMOTE + 'claims').get_json())


def test_a_look_that_cannot_begin_is_one_that_saw_nothing_and_gives_its_place_back(reached, look, looks, monkeypatch):
    ours = looks(line=0.05)
    monkeypatch.setattr(ours, '_pool', SimpleNamespace(submit=lambda _look: broken()))
    for _ in range(5):
        assert word(ask(REMOTE + 'claims').get_json()) == 'behind_it'
    assert reached == ['bind'] * 5


def raw(port, path, *, keep=True):
    """A whole request as its bytes, from somebody who passed every other check."""
    body = json.dumps(STEPS[path]).encode()
    lines = [f'POST {path} HTTP/1.1', f'Host: 127.0.0.1:{port}', 'Content-Type: application/json', f'Content-Length: {len(body)}',
             f'Origin: http://127.0.0.1:{port}', 'Cookie: vibe_csrf_token=test; avibe_rebind_initiator=began-here',
             'X-Vibe-CSRF-Token: test', *([] if keep else ['Connection: close']), '', '']
    return '\r\n'.join(lines).encode() + body


@pytest.mark.asyncio
async def test_a_crowd_hides_nobody(reached, look, looks):
    """Twelve at once, and together their looks last longer than one may: waiting in line is not a look that failed."""
    began = look(lambda: time.sleep(0.15) or AGENT)
    looks(seconds=0.5)
    async with _listener() as client:
        async def one():
            reader, writer = await asyncio.open_connection('127.0.0.1', client.base_url.port)
            writer.write(raw(client.base_url.port, REMOTE + 'claims', keep=False))
            try:
                return await asyncio.wait_for(reader.read(), 20)
            finally:
                writer.close()
        answers = await asyncio.gather(*(one() for _ in range(12)))
    assert all(b' 403 ' in each.split(b'\r\n')[0] and b'agent_opened_this' in each for each in answers)
    assert not reached and len(began) == 12


PROGRAM = '''
import socket, sys
with socket.create_connection(("127.0.0.1", int(sys.argv[1]))) as s:
    s.sendall(sys.stdin.buffer.read())
    print(b"".join(iter(lambda: s.recv(65536), b"")).decode())
'''


@pytest.mark.asyncio
@pytest.mark.parametrize('path', [REMOTE + 'claims', REMOTE + 'vibe-cloud/pair', REMOTE + 'unbind/preview'])
async def test_a_real_program_of_a_session_is_seen_by_the_system_itself(reached, path):
    async with _listener() as client:
        port = client.base_url.port
        child = await asyncio.create_subprocess_exec(
            sys.executable, '-c', PROGRAM, str(port), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            env={**os.environ, local_caller.AVIBE_SESSION_ID_ENV: 'sesfixture'})
        said, _ = await asyncio.wait_for(child.communicate(raw(port, path, keep=False)), 30)
    assert b' 403 ' in said.split(b'\r\n')[0] and b'agent_opened_this' in said and not reached


@pytest.mark.parametrize(('state', 'left'), [
    ({}, False), ({local_origin._KEY: SimpleNamespace(sock=None)}, False), ({local_origin._KEY: SimpleNamespace()}, False),
    ({local_origin._KEY: SimpleNamespace(sock=SimpleNamespace(fileno=broken))}, False)])
def test_a_connection_that_cannot_be_read_has_not_ended(state, left):
    assert local_origin.hung_up({'state': state}) is left and local_origin.hung_up({}) is False


def test_only_an_ended_connection_has_ended():
    local_origin._prepare_socket()
    with socket.create_server(('127.0.0.1', 0)) as server, socket.create_connection(server.getsockname()) as his:
        ours, _ = server.accept()
        scope = {'state': {local_origin._KEY: SimpleNamespace(sock=ours)}}
        assert local_origin.hung_up(scope) is False
        his.shutdown(socket.SHUT_WR)
        assert ours.recv(1) == b'' and local_origin.hung_up(scope) is True
        ours.close()
        assert local_origin.hung_up(scope) is True


@pytest.mark.asyncio
@pytest.mark.parametrize('found', ['by nobody', 'as his browser'])
@pytest.mark.parametrize('leaves', ['at once', 'before the look', 'with its half before the look'])
@pytest.mark.parametrize('path', STEPS)
async def test_who_leaves_gets_nothing_and_spends_nothing(reached, monkeypatch, path, leaves, found):
    """Over a real connection that was settled as this computer's before. The next one who asks and stays finds the step unspent."""
    leave, asked, served = [], [], asyncio.Event()
    loop, who, kept = asyncio.get_running_loop(), local_caller.local_caller, ui_server._kept_for_the_person

    def watched(step):
        sock = ui_server.request._request.scope['state'][local_origin._KEY].sock
        if leave:  # The request has been read. He leaves now, and the look comes after.
            loop.call_soon_threadsafe(leave.pop())
            until = time.monotonic() + 5
            while sock.fileno() >= 0 and time.monotonic() < until:  # The server closes its side when the other has ended.
                time.sleep(0.002)
            asked.append('left')
        else:
            asked.append('stayed' if sock.fileno() >= 0 else 'left')
        return kept(step)

    def caller(*ends, **how):
        # These tests may run in an Agent's own shell, so the system is asked only for one who is not there any more.
        return who(*ends, **how) if found == 'by nobody' and asked[-1] == 'left' else Caller('his browser')

    async def app(scope, receive, send):
        try:
            await ui_server.app(scope, receive, send)
        finally:
            if scope['method'] == 'POST':
                served.set()

    monkeypatch.setattr(local_caller, 'local_caller', caller)
    monkeypatch.setattr(ui_server, '_kept_for_the_person', watched)
    async with _listener(app) as client:
        port = client.base_url.port
        reader, writer = await asyncio.open_connection('127.0.0.1', port)
        try:
            writer.write(f'GET /api/remote-access/rebind HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n'.encode())
            head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 10)
            size = next(int(line.split(b':')[1]) for line in head.split(b'\r\n') if line.lower().startswith(b'content-length'))
            await reader.readexactly(size)
            if leaves != 'at once':
                leave.append(writer.close if leaves == 'before the look' else writer.write_eof)
            writer.write(raw(port, path))
            await writer.drain()
            if leaves == 'at once':
                writer.close()
            await asyncio.wait_for(served.wait(), 20)
        finally:
            writer.close()
        assert not reached and asked == ['left'] or leaves == 'at once' and not reached and not asked
        reader, writer = await asyncio.open_connection('127.0.0.1', port)
        try:
            writer.write(raw(port, path, keep=False))
            answer = await asyncio.wait_for(reader.read(), 20)
        finally:
            writer.close()
    assert asked[-1] == 'stayed' and went_through(reached, json.loads(answer.partition(b'\r\n\r\n')[2])), answer
