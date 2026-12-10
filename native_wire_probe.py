"""Exercise the measured Linux binaries against a strict, loopback-only provider."""

import argparse
import asyncio
import hashlib
import json
import os
import socket
import tarfile
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

KEY = 'fixture-gateway'
V1, V2 = 'responses.native.v1', 'responses.native.v2'
SEED_INPUT = [{'role': 'user', 'content': [{'type': 'input_text', 'text': 'complete context'}]}]
NEXT_INPUT = [{'role': 'user', 'content': [{'type': 'input_text', 'text': 'only the new turn'}]}]
TOOLS = [{'type': 'function', 'name': 'fixture', 'description': 'A local fixture',
          'parameters': {'type': 'object', 'properties': {}}, 'strict': True}]
ALLOWED = {
    'type', 'model', 'input', 'instructions', 'tools', 'stream', 'store', 'include',
    'max_output_tokens', 'previous_response_id', 'parallel_tool_calls', 'reasoning',
    'text', 'prompt_cache_key', 'tool_choice', 'service_tier',
}


def extract(manifest, archives, output):
    record = json.loads(manifest.read_bytes())
    assert record['source'] == 'avibe-bot/CLIProxyAPI'
    assert record['source_sha'] == '184455302a699af2f3cf8a7ce1087c7be8f1fff4'
    asset, = [item for item in record['assets'] if item['platform'] == 'linux-amd64']
    archive = archives / Path(urlparse(asset['url']).path).name
    assert archive.stat().st_size == asset['size_bytes']
    with archive.open('rb') as stream:
        assert hashlib.file_digest(stream, 'sha256').hexdigest() == asset['sha256']
    with tarfile.open(archive) as bundle:
        member, = [item for item in bundle if item.name == 'cli-proxy-api']
        assert member.isfile()
        with bundle.extractfile(member) as stream:
            binary = stream.read()
    assert hashlib.sha256(binary).hexdigest() == asset['binary_sha256']
    output.write_bytes(binary)
    output.chmod(0o700)
    print(record['asset_release_tag'], 'Linux archive and executable verified', flush=True)


def completed(response_id, parent=None):
    response = {'id': response_id, 'status': 'completed', 'output': []}
    if parent:
        response['previous_response_id'] = parent
    return {'type': 'response.completed', 'response': response}


class Peer:
    def __init__(self):
        self.requests = asyncio.Queue()
        self.hold = asyncio.Event()
        self.mode = None
        self.connections = 0
        self.handshakes = 0
        self.posts = 0
        self.writes = 0
        self.other_paths = []
        self.compress = False
        self.extensions = []

    def counts(self):
        return {'upgrade_attempts': self.handshakes, 'upgraded': self.connections,
                'model_writes': self.writes, 'posts': self.posts, 'other_paths': self.other_paths,
                'extensions': self.extensions}

    async def unexpected_path(self, request):
        self.other_paths.append((request.method, request.path, request.headers.get('Upgrade')))
        return web.Response(status=404)

    async def responses(self, request):
        credential = request.headers.get('Authorization')
        if request.method == 'POST':
            self.posts += 1
            await self.requests.put((None, credential, await request.json(), 0))
            return web.Response(text='data: ' + json.dumps(completed('resp_ordinary')) + '\n\n',
                                content_type='text/event-stream')
        self.handshakes += 1
        ws = web.WebSocketResponse(compress=self.compress)
        await ws.prepare(request)
        self.extensions.append((request.headers.get('Sec-WebSocket-Extensions'),
                                ws.headers.get('Sec-WebSocket-Extensions')))
        self.connections += 1
        connection = self.connections
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                break
            self.writes += 1
            body = json.loads(message.data)
            await self.requests.put((connection, credential, body, len(message.data.encode())))
            if self.mode != 'v1':
                unknown = set(body) - ALLOWED
                if unknown:
                    await ws.send_json({'type': 'error', 'error': {'type': 'invalid_request_error',
                                        'code': 'unknown_parameter'}})
                    break
            if self.mode == 'lost':
                request.transport.abort()  # provider read the model request but sends no receipt
                return ws
            parent = body.get('previous_response_id')
            if self.mode == 'missing' and parent is not None:
                await ws.send_json({'type': 'error', 'error': {'type': 'invalid_request_error',
                                    'code': 'previous_response_not_found', 'param': 'previous_response_id'}})
                break
            terminal = completed('resp_next' if parent else 'resp_seed', parent)
            response = terminal['response'] | {'status': 'in_progress'}
            await ws.send_json({'type': 'response.created', 'response': response})
            if self.mode == 'held' and parent is None:
                await self.hold.wait()
            await ws.send_json(terminal)
        return ws

    async def next(self):
        return await asyncio.wait_for(self.requests.get(), 8)

    async def quiet(self):
        try:
            request = await asyncio.wait_for(self.requests.get(), 0.3)
        except TimeoutError:
            return
        raise AssertionError(f'unexpected additional provider request: {request!r}')


def engine_config(port, peer_port, work):
    entries = []
    for prefix in ('a', 'b', 'off'):
        entries.append({'api-key': f'fixture-{prefix}', 'prefix': prefix,
                        'base-url': f'http://127.0.0.1:{peer_port}/v1',
                        'models': [{'name': 'sample', 'alias': 'sample'}],
                        'websockets': prefix != 'off'})
    return {'host': '127.0.0.1', 'port': port, 'auth-dir': str(work / 'auth'),
            'api-keys': [KEY], 'ws-auth': True, 'force-model-prefix': True,
            'disable-cooling': True, 'request-retry': 2,
            'disable-image-generation': 'passthrough', 'codex-api-key': entries,
            'remote-management': {'allow-remote': False, 'disable-control-panel': True,
                                  'disable-auto-update-panel': True}}


@asynccontextmanager
async def running(binary, work):
    work.mkdir()
    (work / 'auth').mkdir()
    peer = Peer()
    app = web.Application()
    app.router.add_route('*', '/v1/responses', peer.responses)
    app.router.add_route('*', '/{path:.*}', peer.unexpected_path)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        with socket.socket() as port_socket:
            port_socket.bind(('127.0.0.1', 0))
            port = port_socket.getsockname()[1]
        config = work / 'config.yaml'
        config.write_text(json.dumps(engine_config(port, runner.addresses[0][1], work)))
        base = f'http://127.0.0.1:{port}'
        env = {'HOME': str(work), 'PATH': os.defpath, 'XDG_CONFIG_HOME': str(work)}
        with (work / 'engine.log').open('wb') as log:
            process = await asyncio.create_subprocess_exec(str(binary), '-config', str(config),
                                                           env=env, cwd=work, stdout=log, stderr=log)
            try:
                async with ClientSession(timeout=ClientTimeout(total=8), trust_env=False,
                                         headers={'Authorization': f'Bearer {KEY}'}) as client:
                    for _ in range(100):
                        try:
                            async with client.get(f'{base}/v1/models') as reply:
                                if reply.status == 200:
                                    models = {model['id'] for model in (await reply.json())['data']}
                                    if {'a/sample', 'b/sample', 'off/sample'} <= models:
                                        break
                        except OSError:
                            pass
                        if process.returncode is not None:
                            raise AssertionError('engine exited during start')
                        await asyncio.sleep(0.1)
                    else:
                        raise AssertionError('engine did not register the fixture models')
                    yield client, base + '/v1/responses', peer
            except Exception:
                print(f'FAILED: provider stage counts: {peer.counts()}', flush=True)
                print((work / 'engine.log').read_text(errors='replace')[-12000:], flush=True)
                raise
            finally:
                peer.hold.set()
                if process.returncode is None:
                    process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), 4)
                    except TimeoutError:
                        process.kill()
                        await process.wait()
    finally:
        await runner.cleanup()


def frame(prefix, *, parent=None):
    body = {'type': 'response.create', 'event_id': str(uuid.uuid4()), 'model': f'{prefix}/sample',
            'input': SEED_INPUT, 'instructions': 'Keep all context fields', 'tools': TOOLS,
            'stream': True, 'store': True}
    if parent:
        body.update(input=NEXT_INPUT, previous_response_id=parent)
    return body


def headers(prefix):
    return {'X-Responses-Prefix': prefix, 'X-Responses-Model': f'{prefix}/sample'}


async def ready(ws, protocol, prefix):
    got = await ws.receive_json(timeout=8)
    expected = {'type', 'generation', 'auth_index', 'registration_epoch', 'credential_version', 'model'}
    if protocol == V2:
        expected |= {'capability', 'engine_version'}
        assert got['capability'] == V2 and got['engine_version'].removeprefix('v') == '8.1.12'
    assert set(got) == expected and ws.protocol == protocol
    assert got['type'] == 'native.ready' and got['model'] == f'{prefix}/sample'
    return got


async def first_write(ws, peer):
    provider = asyncio.create_task(peer.next())
    local = asyncio.create_task(ws.receive_json(timeout=9))
    try:
        done, _ = await asyncio.wait({provider, local}, return_when=asyncio.FIRST_COMPLETED)
        if provider in done and provider.exception() is None:
            if local in done:
                # A local nonterminal might arrive along with the provider write.
                # Do not consume it from the ordinary receipt path here.
                return provider.result(), local.result()
            return provider.result(), None
        if local in done:
            detail = local.result()
            if detail.get('type') == 'native.event':
                return await provider, detail
        else:
            detail = 'no local frame by first-write deadline'
        raise AssertionError(f'no provider write: local={detail!r}; counts={peer.counts()}')
    finally:
        for task in (provider, local):
            if not task.done():
                task.cancel()
        await asyncio.gather(provider, local, return_exceptions=True)


async def receipt(ws, submitted, generation, observed_bytes, expected_id, first=None):
    terminal = None
    while True:
        if first is not None:
            msg, first = first, None
        else:
            msg = await ws.receive_json(timeout=8)
        assert msg['event_id'] == submitted['event_id']
        if msg['type'] != 'native.event':
            break
        if msg['event']['type'] == 'response.completed':
            terminal = msg['event']['response']['id']
    assert terminal == expected_id
    assert msg['type'] == 'native.committed' and msg['generation'] == generation
    assert msg['frame_bytes'] == observed_bytes


async def ordinary(client, url, peer):
    entered = frame('off')
    del entered['type'], entered['event_id']
    async with client.post(url, json=entered) as response:
        response.raise_for_status()
        downstream = [json.loads(line.removeprefix('data: ')) for line in (await response.text()).splitlines()
                      if line.startswith('data: {')]
    connection, credential, request, _ = await peer.next()
    assert connection is None and credential == 'Bearer fixture-off'
    assert request['input'] == SEED_INPUT and request['model'] == 'sample'
    assert any(ev['type'] == 'response.completed' for ev in downstream)
    await peer.quiet()
    return request, downstream


async def refused_compression(client, url, peer, entered):
    peer.compress = True  # Original fixture's aiohttp server default.
    async with client.ws_connect(url, protocols=[V2], headers=headers('a')) as ws:
        await ready(ws, V2, 'a')
        await ws.send_json(entered)
        assert await ws.receive_json(timeout=8) == {'type': 'native.rejected',
                    'event_id': entered['event_id'], 'disposition': 'not_sent'}
        await peer.quiet()
    assert peer.handshakes == peer.connections == 1 and peer.writes == peer.posts == 0
    offer, returned = peer.extensions[0]
    assert 'server_no_context_takeover' in offer and 'client_no_context_takeover' in offer
    assert 'permessage-deflate' in returned and 'client_no_context_takeover' not in returned
    print(f'EXPECTED RED: incompatible compression negotiation; proven pre-write refusal {peer.counts()}',
          flush=True)
    peer.compress = False  # Negotiate no extension, without changing the engine or weakening its gate.


async def strict(client, url, peer):
    first = frame('a')
    await refused_compression(client, url, peer, first)
    peer.mode = 'held'
    async with client.ws_connect(url, protocols=[V2], headers=headers('a')) as ws:
        admitted = await ready(ws, V2, 'a')
        assert peer.connections == 1
        # An explicit fresh root on a different socket after proven no-write; exactly one full seed.
        seed = first
        await ws.send_json(seed)
        print(f'local negotiated {ws.protocol} and returned READY; counts={peer.counts()}', flush=True)
        (conn, credential, body, size), first = await first_write(ws, peer)
        assert conn is not None and credential == 'Bearer fixture-a'
        assert body['type'] == 'response.create' and body['model'] == 'sample'
        assert 'event_id' not in body and 'previous_response_id' not in body
        for key in ('input', 'instructions', 'tools'):
            assert body[key] == seed[key], (key, body[key])
        assert peer.writes == 1 and peer.posts == 0 and peer.extensions[-1][1] is None
        print(f'GREEN: same engine and seed after declining compression; counts={peer.counts()}', flush=True)
        # The engine may buffer one local create, but cannot send it while the first provider turn is open.
        nxt = frame('a', parent='resp_seed')
        await ws.send_json(nxt)
        await peer.quiet()
        peer.hold.set()
        await receipt(ws, seed, admitted['generation'], size, 'resp_seed', first=first)
        conn2, credential, body, size = await peer.next()
        assert conn2 == conn and credential == 'Bearer fixture-a'
        assert body['previous_response_id'] == 'resp_seed' and body['input'] == NEXT_INPUT
        assert 'event_id' not in body
        await receipt(ws, nxt, admitted['generation'], size, 'resp_next')
    peer.mode = None
    async with client.ws_connect(url, protocols=[V2], headers=headers('a')) as ws:
        await ready(ws, V2, 'a')
        wrong = frame('b')
        await ws.send_json(wrong)
        assert await ws.receive_json(timeout=8) == {'type': 'native.rejected',
                'event_id': wrong['event_id'], 'disposition': 'not_sent'}
        await peer.quiet()
    async with client.ws_connect(url, protocols=[V2], headers=headers('b')) as ws:
        other = await ready(ws, V2, 'b')
        assert other['auth_index'] != admitted['auth_index']
        seed = frame('b')
        await ws.send_json(seed)
        conn2, credential, body, size = await peer.next()
        assert conn2 != conn and credential == 'Bearer fixture-b' and 'event_id' not in body
        await receipt(ws, seed, other['generation'], size, 'resp_seed')
    peer.mode = 'lost'
    count = peer.connections
    async with client.ws_connect(url, protocols=[V2], headers=headers('a')) as ws:
        await ready(ws, V2, 'a')
        seed = frame('a')
        await ws.send_json(seed)
        _, credential, body, _ = await peer.next()
        assert credential == 'Bearer fixture-a' and 'event_id' not in body
        assert await ws.receive_json(timeout=8) == {'type': 'native.rejected', 'event_id': seed['event_id'],
                                                   'disposition': 'unknown'}
        assert (await ws.receive(timeout=8)).type in (WSMsgType.CLOSING, WSMsgType.CLOSED,
                                                    WSMsgType.CLOSE)
        await peer.quiet()
        assert peer.connections == count + 1
    peer.mode = 'missing'
    count, writes = peer.connections, peer.writes
    async with client.ws_connect(url, protocols=[V2], headers=headers('a')) as ws:
        admitted = await ready(ws, V2, 'a')
        seed = frame('a')
        await ws.send_json(seed)
        _, credential, _, size = await peer.next()
        assert credential == 'Bearer fixture-a'
        await receipt(ws, seed, admitted['generation'], size, 'resp_seed')
        delta = frame('a', parent='resp_seed')
        await ws.send_json(delta)
        _, credential, body, _ = await peer.next()
        assert credential == 'Bearer fixture-a' and 'event_id' not in body
        assert body['previous_response_id'] == 'resp_seed'
        assert await ws.receive_json(timeout=8) == {'type': 'native.rejected', 'event_id': delta['event_id'],
                                                    'disposition': 'unknown'}
        await peer.quiet()
    assert peer.connections == count + 1 and peer.writes == writes + 2 and peer.posts == 0
    print('PASS: v2 bare missing-parent error is unknown after exactly one delta and no resend', flush=True)
    peer.mode = 'v1'
    async with client.ws_connect(url, protocols=[V1], headers=headers('a')) as ws:
        admitted = await ready(ws, V1, 'a')
        seed = frame('a')
        await ws.send_json(seed)
        _, credential, body, size = await peer.next()
        assert credential == 'Bearer fixture-a' and body['event_id'] == seed['event_id']
        await receipt(ws, seed, admitted['generation'], size, 'resp_seed')
    print('PASS: v2 egress, full context, serialized provider writes, pin/credential isolation, '
          'ambiguous-write no retry, v1 READY and event_id unchanged', flush=True)


async def main(args):
    with tempfile.TemporaryDirectory(prefix='native-v2-wire-') as directory:
        work = Path(directory)
        baseline, candidate = work / 'baseline', work / 'candidate'
        extract(args.base, args.base_assets, baseline)
        extract(args.head, args.head_assets, candidate)
        async with running(baseline, work / 'baseline-home') as (client, url, peer):
            before = await ordinary(client, url, peer)
        async with running(candidate, work / 'candidate-home') as (client, url, peer):
            await strict(client, url, peer)
            assert before == await ordinary(client, url, peer)
        print('PASS: non-opted HTTP provider request and downstream response equal released -2', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('base', 'base-assets', 'head', 'head-assets'):
        parser.add_argument(f'--{name}', type=Path, required=True)
    asyncio.run(main(parser.parse_args()))
