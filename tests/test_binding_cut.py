"""Real sockets through the UI's binding gate, without an issuer, tmux or a user shell."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import socket
import sys

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from config.v2_config import V2Config
from tests.test_remote_system_credentials import custody, paired  # noqa: F401
from vibe import binding_cut, binding_health, remote_access, ui_server


HOST = 'computer.example.test'


def _pair(root, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(root))
    config = V2Config.default()
    config.ui.trusted_public_origins = ['https://mine.example.test']
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.instance_id = 'computer'
    cloud.instance_secret = 'test-device'
    cloud.public_url = 'https://' + HOST
    config.save()
    return config


async def _listener(root):
    import uvicorn
    from starlette.websockets import WebSocket
    from core import file_browser_service, terminal_service
    from vibe.ui_files_routes import _FileContentStreamingResponse

    terminal_service.resolve_tmux_binary = lambda: None
    service = terminal_service.TerminalService()
    # Pause after the first real file read, not after all bytes are in TCP buffers.
    async def routes(scope, receive, send):
        if scope['type'] == 'websocket':
            ws = WebSocket(scope, receive, send)
            await ws.accept()
            if scope['path'].startswith('/api/terminal/'):
                await service.handle_websocket(ws, 'fixture', initial_cwd=str(root))
            else:
                await ws.send_text('connected')
                await ws.receive()
            return
        if scope['path'] == '/file':
            stream = file_browser_service.open_file_content_stream(str(root / 'sample.txt'), download=True)
            response = _FileContentStreamingResponse(stream, chunk_size=65536,
                                                      headers={'Content-Length': str(stream.content_length)})

            async def first(message):
                await send(message)
                if message['type'] == 'http.response.body':
                    await asyncio.Event().wait()

            await response(scope, receive, first)
            return
        await send({'type': 'http.response.start', 'status': 200})
        await send({'type': 'http.response.body', 'body': b'ok'})

    app = ui_server._SetupNetworkMiddleware(routes)
    server = uvicorn.Server(uvicorn.Config(app, lifespan='off', proxy_headers=False, log_level='critical'))
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        while not server.started and not task.done():
            await asyncio.sleep(.01)
        print(listener.getsockname()[1], flush=True)
        remote_access.instance_address.note_generation_hint = lambda _value: None
        remote_access._device_json_request = lambda *_: pytest.fail('unexpected fallback')
        while (command := await asyncio.to_thread(sys.stdin.readline)).strip():
            answer = {'authorization_revision': 41, 'hostname_generation': 0}
            if command.strip() == 'cut':
                answer['binding_ending'] = True
            binding_health.read_revision = lambda _: answer
            result = await asyncio.to_thread(remote_access.sync_authorization_revision_once,
                                             monitor=binding_health.RevisionMonitor())
            print(result['ok'], flush=True)
        server.should_exit = True
        await task


@asynccontextmanager
async def _running(root):
    child = await asyncio.create_subprocess_exec(
        sys.executable, '-m', 'tests.test_binding_cut', str(root),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        env={**os.environ, 'HOME': str(root), 'SHELL': str(root / 'recorder')},
    )

    async def ask(command):
        child.stdin.write(command + b'\n')
        assert await asyncio.wait_for(child.stdout.readline(), 10) == b'True\n'

    try:
        port = int(await asyncio.wait_for(child.stdout.readline(), 30))
        async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}', headers={'Host': HOST}, trust_env=False) as client:
            yield client, port, ask
    finally:
        child.stdin.close()
        try:
            await asyncio.wait_for(child.wait(), 10)
        except asyncio.TimeoutError:
            child.kill()
            await child.wait()
            raise
        assert child.returncode == 0


@pytest.mark.skipif(os.name != 'posix', reason='requires the POSIX web terminal')
@pytest.mark.reap_processes
async def test_cut_live_pty_events_download_and_first_read_after_restart(tmp_path, monkeypatch):
    cfg = _pair(tmp_path, monkeypatch)
    recorder = tmp_path / 'recorder'
    recorder.write_text('#!/bin/sh\nexec /usr/bin/tee received\n')
    recorder.chmod(0o700)
    (tmp_path / 'sample.txt').write_bytes(b'x' * 131072)
    async with _running(tmp_path) as (client, port, ask):
        def ws(path):
            return connect('ws://' + HOST + path, host='127.0.0.1', port=port, proxy=None)

        async with (ws('/api/terminal/test') as terminal, ws('/api/events') as events,
                    client.stream('GET', '/file') as download):
            assert 'ready' in await terminal.recv() and await events.recv() == 'connected'
            await terminal.send(b'before\n')
            async with asyncio.timeout(10):
                while not (tmp_path / 'received').exists() or not (tmp_path / 'received').stat().st_size:
                    await asyncio.sleep(.01)
            chunks = download.aiter_raw(chunk_size=65536)
            assert await anext(chunks) == b'x' * 65536
            await ask(b'cut')
            async with asyncio.timeout(1):
                try:
                    await terminal.send(b'after\n')
                except ConnectionClosed:
                    pass
                await asyncio.gather(events.wait_closed(), terminal.wait_closed())
                assert events.close_code == terminal.close_code == 1012
                with pytest.raises(httpx.RemoteProtocolError):
                    await anext(chunks)
            assert (tmp_path / 'received').read_bytes() == b'before\n'
        response = await client.get('/health')
        assert response.status_code == 503 and response.headers['cache-control'] == 'no-store'
        assert (await client.get('/', headers={'Host': '127.0.0.1'})).status_code == 200
        assert binding_health.member_push_held(cfg)
    async with _running(tmp_path) as (client, _, ask):
        await ask(b'cut')
        assert (await client.get('/')).status_code == 503
        await ask(b'normal')
        assert (await client.get('/')).status_code == 200 and not binding_health.member_push_held(cfg)
        await ask(b'cut')
        cfg.remote_access.vibe_cloud.instance_secret = 'replacement'
        cfg.save()
        async with asyncio.timeout(10):
            while (await client.get('/')).status_code == 503:
                await asyncio.sleep(.05)
        assert (await client.get('/')).status_code == 200 and not binding_health.member_push_held(cfg)


async def test_local_and_personal_proxy_are_not_bound_connections(tmp_path, monkeypatch):
    _pair(tmp_path, monkeypatch)
    monkeypatch.setenv(ui_server.TRUSTED_PROXY_IPS_ENV, '192.0.2.10')
    monkeypatch.delenv(ui_server.TRUSTED_PUBLIC_ORIGINS_ENV, raising=False)
    monkeypatch.setattr(binding_cut, 'latest', None)
    ready = asyncio.Queue()
    resume = asyncio.Event()

    async def handler(scope, receive, send):
        await send({'type': 'websocket.accept'})
        ready.put_nowait(True)
        await resume.wait()
        await send({'type': 'websocket.send', 'text': 'still here'})

    async def open_socket(peer, headers):
        sent = []

        async def send(frame):
            sent.append(frame)

        scope = dict(type='websocket', scheme='ws', path='/api/events', client=(peer, 5678), headers=headers)
        await ui_server._SetupNetworkMiddleware(handler)(scope, None, send)
        return sent[-1]

    local = asyncio.create_task(open_socket('127.0.0.1', [(b'host', b'localhost')]))
    proxy = asyncio.create_task(open_socket('192.0.2.10', [(b'host', b'localhost'), (b'x-forwarded-proto', b'https'),
                                                         (b'x-forwarded-host', b'mine.example.test')]))
    try:
        for _ in range(2):
            await asyncio.wait_for(ready.get(), 3)
        binding_cut.publish(True)
        assert (await open_socket('127.0.0.1', [(b'host', HOST.encode())]))['code'] == 1012
        resume.set()
        assert await asyncio.gather(local, proxy) == [{'type': 'websocket.send', 'text': 'still here'}] * 2
    finally:
        local.cancel()
        proxy.cancel()
        await asyncio.gather(local, proxy, return_exceptions=True)


@pytest.mark.parametrize('direction', ['upload', 'audio', 'show', 'paste', 'denial'])
async def test_message_check_is_immediate_even_before_idle_tick(tmp_path, monkeypatch, direction):
    from core.terminal_service import TerminalService
    _pair(tmp_path, monkeypatch)
    monkeypatch.setattr(binding_cut, 'latest', None)
    messages = []
    websocket = direction in ('show', 'paste', 'denial')

    def end():
        binding_cut.publish(True)

    async def receive():
        end()
        return {'type': 'http.request', 'body': b'private'}

    async def send(message):
        messages.append(message)

    async def app(scope, receive, send):
        if direction == 'upload':
            await receive()
        elif direction == 'denial':
            await send({'type': 'websocket.http.response.start', 'status': 503})
            end()
            await send({'type': 'websocket.http.response.body', 'body': b'private'})
        else:
            await send({'type': 'websocket.accept'} if websocket else {'type': 'http.response.start', 'status': 200})
            end()
            if direction == 'paste':
                # A frame was already handed off, then authority or PTY readiness waited.
                with (tmp_path / 'sink').open('wb') as sink:
                    await TerminalService()._write_all(sink.fileno(), b'private', scope['vibe_check_binding'])
            else:
                await send({'type': 'websocket.send', 'bytes': b'private'} if websocket else
                           {'type': 'http.response.body', 'body': b'private'})
        pytest.fail('message passed a closed gate')

    scope = {'type': 'websocket' if websocket else 'http'}
    await binding_cut.serve(app, scope, receive, send)
    if direction == 'denial':
        assert messages == [{'type': 'websocket.http.response.start', 'status': 503}]
    elif websocket:
        assert messages[-1] == {'type': 'websocket.close', 'code': 1012}
    else:
        assert messages[0]['status'] == (503 if direction == 'upload' else 200)
    assert all(b'private' not in message.values() for message in messages)


async def test_connection_opened_before_the_keys_were_sealed(paired, monkeypatch):
    from tests.test_remote_system_credentials import seal
    monkeypatch.setattr(binding_cut, 'latest', None)
    sent = []
    ready = asyncio.Event()
    resume = asyncio.Event()

    async def app(scope, receive, send):
        await send({'type': 'websocket.accept'})
        for i in range(30):
            if i == 3:
                ready.set()
                await resume.wait()
            await send({'type': 'websocket.send', 'text': str(i)})

    async def send(message):
        sent.append(message)

    task = asyncio.create_task(binding_cut.serve(app, {'type': 'websocket'}, None, send))
    await asyncio.wait_for(ready.wait(), 3)
    sealed = seal(paired)
    binding_health.observe_answer(sealed, binding_health.before_question(), ending=True)
    n = len(sent)
    resume.set()
    await task
    assert sent[n:] == [{'type': 'websocket.close', 'code': 1012}]


async def test_new_pairing_after_the_word_is_left_alone(tmp_path, monkeypatch):
    old = _pair(tmp_path, monkeypatch)
    new = V2Config.load()
    new.remote_access.vibe_cloud.instance_secret = 'replacement'
    monkeypatch.setattr(binding_cut, 'latest', None)
    binding_health.observe_answer(old, binding_health.before_question(), ending=True)
    assert binding_cut.held()
    new.save()
    async with asyncio.timeout(2):
        while binding_cut.held():
            await asyncio.sleep(.01)
    sent = []

    async def app(scope, receive, send):
        await send({'type': 'websocket.accept'})
        for i in range(12):
            await asyncio.sleep(0.1)
            await send({'type': 'websocket.send', 'text': str(i)})
        await send({'type': 'websocket.close'})

    async def send(message):
        sent.append(message)

    await binding_cut.serve(app, {'type': 'websocket'}, None, send)
    assert [m['text'] for m in sent if m['type'] == 'websocket.send'] == [str(i) for i in range(12)]


async def _outside_status(direct):
    async def app(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200})
        await send({'type': 'http.response.body', 'body': b'ok'})

    messages = []

    async def send(message):
        messages.append(message)

    scope = dict(type='http', method='GET', path='/', scheme='https', client=('127.0.0.1', 2000),
                 headers=[(b'host', b'computer.avibe.bot')])
    if direct:
        scope[ui_server.DIRECT_INGRESS_SCOPE_KEY] = {'peer': 'fixture'}
    wrapped = ui_server._DirectIngressLiveHostMiddleware(ui_server._SetupNetworkMiddleware(app))
    await wrapped(scope, None, send)
    return messages[0]['status']


async def test_automatic_sealing_cannot_lift_a_standing_word(paired, monkeypatch):
    from vibe import runtime, system_secrets as system

    monkeypatch.setattr(binding_cut, 'latest', None)
    monkeypatch.setattr(runtime, 'service_credential_migration_ready', lambda: True)
    monkeypatch.setattr(system, '_automatic_sealing_allowed', lambda: True)
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', True)
    binding_health.observe_answer(paired, binding_health.before_question(), ending=True)
    resolved = binding_health.pairing_epoch
    lookups = []

    def count(config):
        if config.remote_access.vibe_cloud.instance_secret_generation:
            lookups.append(True)
        return resolved(config)

    monkeypatch.setattr(binding_health, 'pairing_epoch', count)
    assert system.maintain_config_credentials()
    sealed = V2Config.load()
    assert sealed.remote_access.vibe_cloud.has_sealed_credentials()
    assert [await _outside_status(d) for d in (False, True)] == [503, 503]
    # Only the reader compares the new spelling with the original real key.
    async with asyncio.timeout(2):
        while not lookups:
            await asyncio.sleep(.01)
    system.invalidate_remote_access_cache()
    await asyncio.sleep(1.15)
    assert len(lookups) == 1
    assert [await _outside_status(d) for d in (False, True)] == [503, 503]
    binding_health.observe_answer(sealed, binding_health.before_question(), ending=False)
    assert [await _outside_status(d) for d in (False, True)] == [200, 200]


async def test_gate_never_asks_custody_and_an_unreadable_epoch_cannot_lift(paired, monkeypatch):
    from tests.test_remote_system_credentials import seal
    from vibe import system_secrets as system

    monkeypatch.setattr(binding_cut, 'latest', None)
    sealed = seal(paired)
    with monkeypatch.context() as guard:
        guard.setattr(system, 'resolve_remote_access', lambda *_: pytest.fail('ordinary admission opened custody'))
        assert [await _outside_status(d) for d in (False, True)] == [200, 200]
    binding_health.observe_answer(sealed, binding_health.before_question(), ending=True)
    system.invalidate_remote_access_cache()
    with monkeypatch.context() as guard:
        guard.setattr(system, '_unseal', lambda items: [dict(key=i['key'], ok=False, code='avault_unavailable') for i in items])
        binding_health.observe_answer(sealed, binding_health.before_question(), ending=False)
        assert binding_cut.held()
        guard.setattr(system, 'resolve_remote_access', lambda *_: pytest.fail('held admission opened custody'))
        assert [await _outside_status(d) for d in (False, True)] == [503, 503]
    system.invalidate_remote_access_cache()
    binding_health.observe_answer(sealed, binding_health.before_question(), ending=False)
    assert [await _outside_status(d) for d in (False, True)] == [200, 200]


@pytest.mark.parametrize('blocked', [False, True], ids=['five-minute-backoff', 'silent-issuer'])
async def test_new_pairing_opens_without_waiting_for_the_issuer(tmp_path, monkeypatch, blocked):
    import threading

    cfg = _pair(tmp_path, monkeypatch)
    monkeypatch.setattr(binding_cut, 'latest', None)
    binding_health.observe_answer(cfg, binding_health.before_question(), ending=True)
    monitor = binding_health.RevisionMonitor()
    monitor.due(cfg, 0)
    started, finish = threading.Event(), threading.Event()

    def hang(_):
        started.set()
        finish.wait(8)
        return {'authorization_revision': 3}

    monkeypatch.setattr(binding_health, 'read_revision', hang)
    monkeypatch.setattr(remote_access, '_device_json_request', lambda *_: pytest.fail('extra poll'))
    monkeypatch.setattr(remote_access.instance_address, 'note_generation_hint', lambda _: None)
    if not blocked:
        monitor.next_probe = remote_access.time.monotonic() + 300
    task = asyncio.create_task(asyncio.to_thread(remote_access.sync_authorization_revision_once, monitor=monitor))
    try:
        if blocked:
            assert await asyncio.to_thread(started.wait, 3)
        else:
            assert (await task)['error'] == 'authorization_revision_deferred'
        assert binding_cut.held()
        cfg.remote_access.vibe_cloud.instance_secret = 'different-key-same-id'
        cfg.save()
        async with asyncio.timeout(2):
            while binding_cut.held():
                await asyncio.sleep(.01)
        assert not binding_health.member_push_held(cfg)
        assert started.is_set() is blocked
    finally:
        finish.set()
        await task


def test_anyio_cancel_during_watcher_teardown_does_not_leak_bare_cancelled_error(monkeypatch):
    """Force the exact teardown ordering where an outer AnyIO CancelScope cancels
    binding_cut.serve right after watcher.cancel() and before watcher wakes up
    (same interleaving as Starlette WebSocketTestSession.__exit__)."""
    import anyio

    monkeypatch.setattr(binding_cut, 'latest', None)
    orig_sleep = asyncio.sleep

    async def scenario():
        with anyio.fail_after(2):
            with anyio.CancelScope() as cs:
                async def controlled_sleep(delay):
                    if delay != 0.5:
                        return await orig_sleep(delay)
                    fut = asyncio.get_running_loop().create_future()
                    # Registered before `await fut` attaches watcher.__wakeup, so cs.cancel()
                    # is scheduled ahead of watcher finishing its cancellation.
                    fut.add_done_callback(lambda _f: cs.cancel())
                    await fut

                monkeypatch.setattr(binding_cut.asyncio, 'sleep', controlled_sleep)

                async def app(_scope, _receive, _send):
                    await orig_sleep(0)

                await binding_cut.serve(app, {'type': 'websocket'}, lambda: orig_sleep(0), lambda _m: orig_sleep(0))
                assert cs.cancel_called
                await anyio.sleep_forever()
            assert cs.cancelled_caught

    anyio.run(scenario)


async def test_native_cancel_during_watcher_teardown_preserves_reason_and_drains_watcher(monkeypatch):
    """An external Task.cancel(reason) arriving during watcher teardown must wait for
    watcher to finish (even across an extra yield) and propagate the caller's exact
    cancellation message."""
    monkeypatch.setattr(binding_cut, 'latest', None)
    orig_sleep = asyncio.sleep
    watcher_ref = []
    seen_args = []
    drained_at_raise = []
    orig_create_task = asyncio.create_task

    def capture_task(coro, *args, **kwargs):
        task = orig_create_task(coro, *args, **kwargs)
        watcher_ref.append(task)
        return task

    monkeypatch.setattr(binding_cut.asyncio, 'create_task', capture_task)

    async def worker():
        owner = asyncio.current_task()

        async def controlled_sleep(delay):
            if delay != 0.5:
                return await orig_sleep(delay)
            fut = asyncio.get_running_loop().create_future()
            fut.add_done_callback(lambda _f: owner.cancel('caller-shutdown'))
            try:
                await fut
            finally:
                # Force watcher to take an extra loop turn so serve() must catch the
                # outer cancellation and keep draining until watcher.done().
                await orig_sleep(0)

        monkeypatch.setattr(binding_cut.asyncio, 'sleep', controlled_sleep)

        async def app(_scope, _receive, _send):
            await orig_sleep(0)

        try:
            await binding_cut.serve(app, {'type': 'websocket'}, lambda: orig_sleep(0), lambda _m: orig_sleep(0))
        except asyncio.CancelledError as exc:
            # Check reason and watcher drain at serve()'s boundary inside the task
            # (Python 3.10 does not forward Task.cancel(msg) to an outer `await task`).
            seen_args.append(exc.args)
            drained_at_raise.append(len(watcher_ref) == 1 and watcher_ref[0].done())
            raise

    task = orig_create_task(worker())
    with pytest.raises(asyncio.CancelledError):
        await task
    assert seen_args == [('caller-shutdown',)]
    assert drained_at_raise == [True]


if __name__ == '__main__':
    asyncio.run(_listener(Path(sys.argv[1])))
