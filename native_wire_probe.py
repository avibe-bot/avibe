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

    async def responses(self, request):
        credential = request.headers.get('Authorization')
        if request.method == 'POST':
            await self.requests.put((None, credential, await request.json(), 0))
            return web.Response(text='data: ' + json.dumps(completed('resp_ordinary')) + '\n\n',
                                content_type='text/event-stream')
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.connections += 1
        connection = self.connections
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                break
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


async def receipt(ws, submitted, generation, observed_bytes, expected_id):
    terminal = None
    while True:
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


async def strict(client, url, peer):
    peer.mode = 'held'
    async with client.ws_connect(url, protocols=[V2], headers=headers('a')) as ws:
        admitted = await ready(ws, V2, 'a')
        assert peer.connections == 0
        seed = frame('a')
        await ws.send_json(seed)
        conn, credential, body, size = await peer.next()
        assert conn is not None and credential == 'Bearer fixture-a'
        assert body['type'] == 'response.create' and body['model'] == 'sample'
        assert 'event_id' not in body and 'previous_response_id' not in body
        for key in ('input', 'instructions', 'tools', 'store'):
            assert body[key] == seed[key], (key, body[key])
        # The engine may buffer one local create, but cannot send it while the first provider turn is open.
        nxt = frame('a', parent='resp_seed')
        await ws.send_json(nxt)
        await peer.quiet()
        peer.hold.set()
        await receipt(ws, seed, admitted['generation'], size, 'resp_seed')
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
