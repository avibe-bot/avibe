"""Linux-only, standalone regression driver. Run with the checkout's Python at repo root.

The parent owns a synthetic FUSE server (initially running), FROZEN_ROOT, FUSE_PID
and EXPECT_RED=0/1. A missing prerequisite, startup error or failed control is
never evidence of the bug. The only stand-in is the model: resolve its one hop
locally and answer real Chat Completions HTTP streams. No filesystem patches.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
from time import monotonic

HOST = '127.0.0.1'
MODEL = 'folder-probe'
SOURCE = 'src_folderprobe'
COUNT = 20
SCRIPT = Path(__file__).resolve()
STAGE = 'setup'


def stage(name):
    global STAGE
    STAGE = name
    print(name, flush=True)


def report(name, **counts):
    print(name, *(f'{key}={int(n)}' for key, n in counts.items()), flush=True)


def ms(start):
    return round(1000 * (monotonic() - start))


def require(value):
    if not value:
        raise AssertionError


def local_only(event, args):
    # Reject even a DNS lookup before making it. IPC uses the private Unix socket.
    if event in ('socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyaddr'):
        host = args[0]
    elif event in ('socket.connect', 'socket.sendto', 'socket.bind') and isinstance(args[1], tuple):
        if args[0].family not in (socket.AF_INET, socket.AF_INET6):
            return
        host = args[1][0]
    else:
        return
    if isinstance(host, bytes):
        host = host.decode('ascii')
    if host not in (HOST, '::1', 'localhost', None):
        raise PermissionError


def environment(root, repo):
    for name in ('home', 'state', 'tmp', 'default', 'elsewhere'):
        (root / name).mkdir(mode=0o700)
    catalog = root / 'catalog.json'
    catalog.write_text('{}')
    return {
        'HOME': str(root / 'home'), 'AVIBE_HOME': str(root / 'state'),
        'XDG_CACHE_HOME': str(root / 'home/.cache'), 'XDG_CONFIG_HOME': str(root / 'home/.config'),
        'XDG_DATA_HOME': str(root / 'home/.local/share'), 'XDG_STATE_HOME': str(root / 'home/.local/state'),
        'TMPDIR': str(root / 'tmp'), 'PATH': f'{Path(sys.executable).parent}:/usr/bin:/bin',
        'LANG': 'C.UTF-8', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0',
        'VIBE_INTERNAL_DISPATCH_SOCKET': str(root / 'dispatch.sock'),
        'AVIBE_WEB_UI_SUPERVISOR': 'folder-driver', 'VIBE_STARTUP_DEPENDENCY_RECONCILE': '0',
        'VIBE_INSTALL_SKIP_ASKILL': '1', 'VIBE_ASKILL_AUTO_UPDATE': '0',
        'VIBE_SHOW_RUNTIME_OFFLINE': '1', 'VIBE_TMUX_OFFLINE': '1', 'VIBE_GIT_OFFLINE': '1',
        'VIBE_RIPGREP_OFFLINE': '1', 'VIBE_VOICE_CODEC_OFFLINE': '1', 'VIBE_CLOUDFLARED_OFFLINE': '1',
        'VIBE_MODEL_HUB_ENGINE_OFFLINE': '1', 'VIBE_MODEL_HUB_ENABLED': '1',
        'AVIBE_MODELS_DEV_URL': catalog.as_uri(),
        'AVIBE_BACKEND_MODEL_CATALOG_URL': (repo / 'vibe/data/backend_models.json').as_uri(),
    }


def service(port, model_port):
    from config import paths
    from config.v2_config import (
        ModelHubBackendModelConfig, ModelHubModelConfig, ModelHubRouteConfig,
        ModelHubRouteHopConfig, ModelHubSourceConfig, ModelHubSourceStateConfig, V2Config,
    )
    endpoint = f'http://{HOST}:{model_port}'
    config = V2Config.default()
    config.setup_completed = True
    config.runtime.default_cwd = str(Path.cwd() / 'default')
    config.platforms.enabled = []
    config.platforms.primary = config.platform = 'avibe'
    config.ui.setup_host, config.ui.setup_port = HOST, port
    config.ui.open_browser = False
    config.update.auto_update = config.update.notify_admins = False
    config.update.model_hub_engine_auto_update = False
    config.update.check_interval_minutes = 0
    config.remote_access.vibe_cloud.enabled = False
    for name in ('claude', 'codex', 'antigravity', 'opencode'):
        getattr(config.agents, name).enabled = False
    hub = config.model_hub
    hub.enabled = True
    hub.sources = [ModelHubSourceConfig(
        id=SOURCE, vendor='custom', kind='api_key', display_name='Local fixture', protocol='openai_chat',
        supply_channel='hub', billing='metered', state=ModelHubSourceStateConfig(status='active'),
        models=[ModelHubModelConfig(MODEL, 'manual')], base_url=endpoint + '/v1',
        credential_ref='synthetic-placeholder',
    )]
    agent = hub.agents['vibey']
    agent.sources.order = [SOURCE]
    agent.models = [ModelHubBackendModelConfig(
        id=MODEL, context_window=131072, max_output_tokens=4096, supports_tools=True,
        supports_reasoning=False, input_modalities=['text'], output_modalities=['text'],
    )]
    agent.routes = {MODEL: ModelHubRouteConfig((ModelHubRouteHopConfig(SOURCE, MODEL),))}
    hub.vibey_supply_pending = False
    paths.ensure_data_dirs()
    require(not paths.get_config_path().exists())
    config.save(paths.get_config_path())
    require(V2Config.load(recover=False).model_hub.agents['vibey'].models[0].id == MODEL)
    Path('configured').touch()

    from modules.agents.model_hub import ModelHubLaunch, ModelHubRuntimeRouter

    async def local_model(self, backend, requested_model, **kwargs):
        require(backend == 'vibey' and requested_model == MODEL)
        return ModelHubLaunch(
            backend=backend, channel='hub', requested_model=MODEL, target_model=MODEL, runtime_model=MODEL,
            source_id=SOURCE, source_identity='sha256:folder-probe', provider='custom', protocol='openai_chat',
            gateway_base_url=endpoint, gateway_token='synthetic-placeholder',
            context_window=131072, max_output_tokens=4096, supports_tools=True, supports_reasoning=False,
        )

    ModelHubRuntimeRouter.resolve = local_model
    import main
    main.main()
    # main can return with a tainted shutdown. Do not count it as a clean exit.
    require(not main.service_instance_lock_attached_to_process())
    Path('returned').touch()


def api(fd):
    import uvicorn
    from vibe import api as ui_api
    # Provide only discovery as in the workspace endpoint test. The sentinel
    # executable cannot produce a skills response: dispatch must stop before it.
    resolve = ui_api.resolve_cli_path
    ui_api.resolve_cli_path = lambda name, *args, **kwargs: (
        '/usr/bin/false' if name == 'askill' else resolve(name, *args, **kwargs)
    )
    from vibe.ui_server import app
    # Serve the real routes, middleware and controller IPC without optional UI workers.
    server = uvicorn.Server(uvicorn.Config(app, loop='asyncio', lifespan='off', proxy_headers=False,
                                           access_log=False, log_config=None))
    server.run(sockets=[socket.socket(fileno=fd)])


TOOLS = {
    'read': ({'path': 'read.txt'}, 'Nothing was read:', 'read-sentinel'),
    'write': ({'path': 'written.txt', 'content': 'write-sentinel\n'}, 'Nothing was written:', 'Successfully wrote'),
    'edit': ({'path': 'edit.txt', 'edits': [{'oldText': 'edit-original', 'newText': 'edit-changed'}]},
             'Nothing was written:', 'Successfully replaced'),
    'bash': ({'command': 'cat read.txt && echo ran > command.txt && echo command-ran'},
             'The command was not started:', 'command-ran'),
}


class StandIn:
    def __init__(self, folder):
        self.folder = folder
        self.started_tool = {}
        self.tool_results = {}
        self.seen = set()
        self.answers = {}
        self.started = asyncio.Event()
        self.closed = asyncio.Event()
        self.notes = set()
        self.instructions = set()
        self.skill = set()

    async def respond(self, request):
        from aiohttp import web
        body = await request.json()
        require(body['model'] == MODEL and body['stream'] is True)
        messages = body['messages']
        user = [m['content'] for m in messages if m['role'] == 'user']
        key = re.findall(r'PROBE([a-z0-9]+)END', json.dumps(user))[-1]
        self.seen.add(key)
        prompt = json.dumps(messages)
        if 'does not answer' in prompt:
            self.notes.add(key)
        if '<project_instructions path=' in prompt and '/AGENTS.md' in prompt:
            self.instructions.add(key)
        if '- parked: test-only skill' in prompt:
            self.skill.add(key)
        hop = {'provider': 'custom', 'api': 'openai_chat', 'model': MODEL, 'source': SOURCE}
        stream = web.StreamResponse(headers={'Content-Type': 'text/event-stream', 'x-avibe-served-hop': json.dumps(hop)})
        await stream.prepare(request)

        async def chunk(delta, reason=None):
            data = {'id': 'chatcmpl-local', 'object': 'chat.completion.chunk', 'model': MODEL,
                    'choices': [{'index': 0, 'delta': delta, 'finish_reason': reason}]}
            await stream.write(('data: ' + json.dumps(data) + '\n\n').encode())

        await chunk({'role': 'assistant'})
        if key.startswith(('coldtool', 'warmtool')):
            name = key[8:]
            args, refusal, success = TOOLS[name]
            call = 'call_' + key
            if key not in self.started_tool:
                self.started_tool[key] = monotonic()
                await chunk({'tool_calls': [{'index': 0, 'type': 'function', 'id': call,
                                             'function': {'name': name, 'arguments': json.dumps(args)}}]})
                await chunk({}, 'tool_calls')
                await stream.write(b'data: [DONE]\n\n')
                await stream.write_eof()
                return stream
            matches = [m for m in messages if m['role'] == 'tool' and m.get('tool_call_id') == call]
            text = json.dumps(matches[-1]['content']) if matches else ''
            elapsed = ms(self.started_tool[key])
            valid = (refusal in text and 'did not answer within' in text and elapsed <= 3500
                     if key.startswith('cold') else success in text and 'did not answer' not in text)
            report('tool_' + key, paired=len(matches), valid=valid, ms=elapsed)
            self.tool_results[key] = len(matches) == 1 and valid
        if key == 'hold':
            # No terminal event. Only a real Stop can abandon this still-live stream.
            self.started.set()
            while request.transport is not None and not request.transport.is_closing():
                await asyncio.sleep(0.04)
            self.closed.set()
            return stream
        answer = self.answers.setdefault(key, 'Answer' + secrets.token_hex(12))
        if key == 'linked':
            answer += f"\n\n![picture]({(self.folder / 'picture.png').as_uri()})\n\n[report]({(self.folder / 'read.txt').as_uri()})"
        await chunk({'content': answer})
        await chunk({}, 'stop')
        await stream.write(b'data: [DONE]\n\n')
        await stream.write_eof()
        return stream


class Mount:
    def __init__(self, folder, pid):
        require(pid > 1 and pid not in (os.getpid(), os.getppid()))
        self.fd = os.pidfd_open(pid)
        self.status = Path(f'/proc/{pid}/status')
        self.root = folder.resolve(strict=True)
        require(self.root.is_dir() and not self.stopped())
        minor = os.minor(self.root.stat().st_dev)
        self.waiting = Path(f'/sys/fs/fuse/connections/{minor}/waiting')
        self.frozen = False

    def stopped(self):
        return any(line.startswith('State:') and line.split()[1] == 'T'
                   for line in self.status.read_text().splitlines())

    def waiting_count(self):
        try:
            return int(self.waiting.read_text())
        except OSError:
            return -1

    async def freeze(self):
        require(not self.stopped())
        self.frozen = True
        signal.pidfd_send_signal(self.fd, signal.SIGSTOP)
        async with asyncio.timeout(3):
            while not self.stopped():
                await asyncio.sleep(0.01)

    def thaw(self):
        if self.frozen:
            signal.pidfd_send_signal(self.fd, signal.SIGCONT)
            self.frozen = False


class Probe:
    def __init__(self, client, model, mount):
        self.client, self.model, self.mount = client, model, mount
        self.admitted = set()
        self.results = set()
        self.sent = {}
        self.tasks = {}
        self.latency = {}
        self.linked = ''

    async def request(self, path, payload=None):
        response = (await self.client.get(path) if payload is None
                    else await self.client.post(path, json=payload))
        if not 200 <= response.status_code < 300:
            report('request_failed', status=response.status_code)
            raise RuntimeError
        return response.json()

    async def sessions(self, folder, count):
        project = await self.request('/api/projects', {'folder_path': str(folder)})
        if folder == self.mount.root:
            self.frozen_project = project['id']
        result = []
        for i in range(count):
            row = await self.request('/api/sessions', {
                'project_id': project['id'], 'agent_name': 'vibey', 'model': MODEL, 'title': f'Probe {i}',
            })
            require(row['workdir'] == str(folder) and row['agent_backend'] == 'vibey')
            result.append(row['id'])
        return result

    def send(self, session, key):
        self.sent[key] = monotonic()
        self.tasks[key] = asyncio.create_task(self.request(
            f'/api/sessions/{session}/messages', {'text': f'PROBE{key}END'},
        ))

    async def observe(self, session, key):
        task = self.tasks[key]
        if task.done():
            receipt = task.result()
            if (receipt.get('delivery_state') or receipt.get('state')) in ('claimed', 'accepted'):
                self.admitted.add(key)
        if key in self.results:
            return
        rows = (await self.request(f'/api/sessions/{session}/messages?tail=1'))['messages']
        # A claim is visible before the native start and even if the HTTP wake is still pending.
        # A 2xx, a reservation, a queued input or a model hit alone is not a completed turn.
        prompt = f'PROBE{key}END'
        for row in rows:
            if row.get('text') == prompt and (row.get('projection') == 'claimed_delivery' or row.get('type') == 'user'):
                self.admitted.add(key)
            if (row.get('type') == 'result' and key in self.model.answers
                    and self.model.answers[key] in (row.get('text') or '')):
                if key == 'linked':
                    self.linked = row['text']
                self.results.add(key)
                self.latency[key] = ms(self.sent[key])

    async def until_answer(self, session, key, seconds=12):
        self.send(session, key)
        async with asyncio.timeout(seconds):
            while key not in self.results or key not in self.admitted:
                await self.observe(session, key)
                await asyncio.sleep(0.1)
            await self.tasks[key]
        report(key, admitted=1, answers=1, ms=self.latency[key])

    async def idle(self, session):
        async with asyncio.timeout(8):
            while True:
                state = await self.request(f'/api/sessions/{session}/turn-state')
                if state.get('foreground') == 'idle' and state.get('connection') != 'disconnected':
                    return
                await asyncio.sleep(0.1)

    async def stop_and_resume(self, session):
        await self.idle(session)
        self.send(session, 'hold')
        async with asyncio.timeout(10):
            await self.model.started.wait()
            await self.tasks['hold']
            await self.observe(session, 'hold')
            require('hold' in self.admitted and not self.model.closed.is_set())
            state = await self.request(f'/api/sessions/{session}/turn-state')
            require(state['foreground'] == 'running')
        start = monotonic()
        async with asyncio.timeout(10):
            stop = await self.request(f'/api/sessions/{session}/cancel', {})
            require(stop.get('ok') and stop.get('status') in ('cancel_requested', 'canceled'))
            await self.model.closed.wait()
            await self.idle(session)
        report('stop', stopped=1, ms=ms(start))
        await self.until_answer(session, 'afterstop')
        await self.idle(session)

    async def tools(self, projects, frozen):
        phase = 'coldtool' if frozen else 'warmtool'
        stage(phase)
        backing = self.mount.root.parent / 'backing'
        for sid, name in zip(projects[2:6], TOOLS, strict=True):
            require(self.mount.stopped() == frozen)
            await self.idle(sid)
            await self.until_answer(sid, phase + name)
            await self.idle(sid)
        require(self.mount.stopped() == frozen)
        require(all(self.model.tool_results.get(phase + name) for name in TOOLS))
        if frozen:
            self.verify_untouched(backing)
        else:
            require((backing / 'written.txt').read_text() == 'write-sentinel\n')
            require((backing / 'edit.txt').read_text() == 'edit-changed\n')
            require((backing / 'command.txt').read_text() == 'ran\n')
        report(phase, checked=4, verified_disk=1)

    @staticmethod
    def verify_untouched(backing):
        require(not (backing / 'written.txt').exists() and not (backing / 'command.txt').exists())
        require((backing / 'edit.txt').read_text() == 'edit-original\n')

    async def healthy_files(self):
        stage('healthy_files')
        target = Path(os.environ['HOME']).parent / 'elsewhere' / 'healthy.txt'
        target.write_text('before')
        start = monotonic()
        listing = await self.client.get('/api/files/list', params={'path': str(target.parent)})
        listed = ms(start)
        require(listing.status_code == 200 and any(e['name'] == target.name for e in listing.json()['entries']))
        start = monotonic()
        saved = await self.client.put('/api/files/write', json={'path': str(target), 'content': 'saved'})
        written = ms(start)
        report('files', list_ms=listed, save_ms=written, status=saved.status_code, waiting=self.mount.waiting_count())
        require(saved.status_code == 200 and saved.json()['ok'] and target.read_text() == 'saved')
        require(listed < 1000 and written < 1000 and self.mount.stopped())

    async def project_endpoints(self):
        stage('project_endpoints')
        require(self.mount.stopped())
        project = self.frozen_project
        start = monotonic()
        listed = await self.client.get('/api/skills', params={'scope': 'project', 'project_id': project})
        list_ms = ms(start)
        start = monotonic()
        saved = await self.client.put(f'/api/projects/{project}/agents-md', json={'content': 'must not replace sentinel'})
        save_ms = ms(start)
        for name, response, elapsed in [('skills', listed, list_ms), ('instructions', saved, save_ms)]:
            code = response.json().get('error', {}).get('code') if response.status_code == 423 else None
            report('project_' + name, status=response.status_code, silent=code == 'folder_silent',
                   unchanged=code == 'folder_silent_unchanged', unknown=code == 'outcome_unknown', ms=elapsed)
            require(response.status_code == 423 and elapsed <= 3500)
            require(code == ('folder_silent' if name == 'skills' else 'folder_silent_unchanged'))
        require(self.mount.stopped())

    async def picture_and_thaw(self, sid):
        stage('link_frozen')
        await self.idle(sid)
        await self.until_answer(sid, 'linked')
        await self.idle(sid)
        media = re.findall(r'/api/media/([a-zA-Z0-9_-]+)', self.linked)
        report('linked_media', count=len(media), frozen=self.mount.stopped(), raw=self.linked.count('file://'),
               shape=self.linked.count(']('), chars=len(self.linked))
        if len(set(media)) != 2:
            for delay in (0, .3, 1, 3):
                await asyncio.sleep(delay)
                replies = (await self.request(f'/api/sessions/{sid}/messages?limit=100'))['messages']
                for row in replies:
                    text = row.get('text') or ''
                    if self.model.answers['linked'] in text:
                        report('linked_recheck', ms=ms(self.sent['linked']), raw=text.count('file://'),
                               media=text.count('/api/media/'), chars=len(text), shape=text.count(']('),
                               result=row.get('type') == 'result', projected=bool(row.get('projection')))
        require(self.mount.stopped() and len(set(media)) == 2)
        stage('picture_chat')
        browser = await asyncio.create_subprocess_exec(
            os.environ['PROBE_NODE'], 'picture.mjs', str(self.client.base_url).rstrip('/'), sid,
            self.model.answers['linked'], media[0], cwd=Path.cwd() / 'ui', stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            async with asyncio.timeout(130):
                ready = False
                while line := await browser.stdout.readline():
                    text = line.decode().strip()
                    if text == 'READY':
                        require(not ready and self.mount.stopped())
                        ready = True
                        await self.healthy_files()
                        stage('picture_thaw')
                        self.mount.thaw()
                    elif text.startswith('PASS '):
                        print('PAGE', text[:230], flush=True)
                    elif text.startswith('ERROR stage='):
                        print('PAGE', text.split(':')[0][:55], flush=True)
                code = await browser.wait()
                report('page_done', code=code, ready=ready)
                require(ready and code == 0)
        finally:
            if browser.returncode is None:
                browser.kill()
                await browser.wait()
        download = await self.client.get('/api/media/' + media[1])
        require(download.status_code == 200 and download.content == b'read-sentinel\n')
        report('linked_file_thawed', bytes=len(download.content))

    async def wave(self, projects, other, red):
        stage('frozen')
        await self.mount.freeze()
        start = monotonic()
        pairs = {f'project{i}': sid for i, sid in enumerate(projects)}
        keys = set(pairs)
        for key, sid in pairs.items():
            self.send(sid, key)
        # Put the independent request behind actual project claims, not just scheduled clients.
        async with asyncio.timeout(10):
            while True:
                await asyncio.gather(*(self.observe(sid, k) for k, sid in pairs.items() if k not in self.admitted))
                if keys & self.admitted and (keys <= self.admitted or ms(start) >= 2000):
                    break
                await asyncio.sleep(0.15)
        report('project_start', admitted=len(keys & self.admitted), ms=ms(start))
        await asyncio.sleep(0.65)
        report('before_outside', waiting=self.mount.waiting_count(), ms=ms(start))
        self.send(other, 'outside')
        pairs['outside'] = other
        deadline = monotonic() + 10
        while True:
            await asyncio.gather(*(self.observe(sid, k) for k, sid in pairs.items() if k not in self.results))
            if set(pairs) <= self.results or monotonic() >= deadline:
                break
            await asyncio.sleep(0.25)
        require(self.mount.stopped())
        report('project_frozen', admitted=len(keys & self.admitted), calls=len(keys & self.model.seen),
               answers=len(keys & self.results), notices=len(keys & self.model.notes),
               waiting=self.mount.waiting_count(), ms=ms(start))
        report('outside_frozen', admitted='outside' in self.admitted, calls='outside' in self.model.seen,
               answers='outside' in self.results, ms=self.latency.get('outside', ms(self.sent['outside'])))
        if not red:
            require(self.mount.waiting_count() > 0 or keys <= self.model.notes)
        if red:
            # Red requires loss of the independent turn as well as the stalled project,
            # followed by recovery of the SAME submissions without a replay by the driver.
            require(keys & self.admitted and not (set(pairs) & (self.results | self.model.seen)))
            self.mount.thaw()
            stage('release')
            released = monotonic()
            async with asyncio.timeout(45):
                while not set(pairs) <= self.results:
                    await asyncio.gather(*(self.observe(sid, k) for k, sid in pairs.items() if k not in self.results))
                    await asyncio.sleep(0.2)
            report('released', admitted=len(set(pairs) & self.admitted), answers=len(set(pairs) & self.results),
                   ms=ms(released))
        require(set(pairs) <= self.results and set(pairs) <= self.admitted)
        await asyncio.gather(*(self.tasks[k] for k in pairs))
        stage('stop_after_release' if red else 'stop_frozen')
        await self.stop_and_resume(other)
        if not red:
            require(keys <= self.model.notes)
            await self.tools(projects, True)
            await self.project_endpoints()
            await self.picture_and_thaw(projects[6])
        stage('folder_recovery')
        await self.idle(projects[0])
        await self.until_answer(projects[0], 'reopened')
        report('folder_context', instructions='reopened' in self.model.instructions, skill='reopened' in self.model.skill)
        await self.idle(projects[0])
        if not red:
            require('reopened' in self.model.instructions and 'reopened' in self.model.skill)
            self.verify_untouched(self.mount.root.parent / 'backing')
            require((self.mount.root.parent / 'backing/AGENTS.md').read_text() == 'local sentinel\n')
            await self.tools(projects, False)
            # Establish a fresh pending kernel request; don't test exit against a thawed mount.
            stage('refreeze')
            await self.mount.freeze()
            await self.until_answer(projects[1], 'refrozen')
            await self.idle(projects[1])
            require(self.mount.stopped())
            waiting = self.mount.waiting_count()
            report('refrozen', waiting=waiting)
            require(waiting > 0 or 'refrozen' in self.model.notes)


async def wait_exit(process, seconds):
    async with asyncio.timeout(seconds):
        while process.poll() is None:
            await asyncio.sleep(0.05)
    return process.returncode


async def run(repo, root, mount, red):
    import httpx
    from aiohttp import web
    model = StandIn(mount.root)
    app = web.Application(client_max_size=8 * 1024 * 1024)
    app.router.add_post('/v1/chat/completions', model.respond)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
    await runner.setup()
    children = []
    probe = None

    def spawn(*args, pass_fds=()):
        child = subprocess.Popen([sys.executable, '-I', '-B', str(SCRIPT), str(repo), *map(str, args)],
                                 cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, pass_fds=pass_fds, start_new_session=True)
        children.append(child)
        return child

    try:
        with socket.socket() as model_listener, socket.socket() as ui_listener:
            for sock in (model_listener, ui_listener):
                sock.bind((HOST, 0))
                sock.listen(128)
                sock.setblocking(False)
            await web.SockSite(runner, model_listener.dup()).start()
            port = ui_listener.getsockname()[1]
            origin = f'http://{HOST}:{port}'
            start = monotonic()
            stage('configuration')
            controller = spawn('service', port, model_listener.getsockname()[1])
            async with asyncio.timeout(45):
                while not (root / 'configured').exists():
                    require(controller.poll() is None)
                    await asyncio.sleep(0.1)
            stage('startup')
            ui = spawn('api', ui_listener.fileno(), pass_fds=(ui_listener.fileno(),))
        async with httpx.AsyncClient(base_url=origin, trust_env=False, timeout=35) as client:
            async with asyncio.timeout(90):
                while True:
                    require(controller.poll() is None and ui.poll() is None)
                    try:
                        ready = await client.get('/ready', timeout=3)
                        if ready.status_code == 200 and ready.json().get('ready'):
                            break
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(0.25)
            report('ready', ms=ms(start))
            probe = Probe(client, model, mount)
            token = (await probe.request('/api/csrf-token'))['csrf_token']
            client.headers.update({'Origin': origin, 'X-Vibe-CSRF-Token': token})
            stage('sessions')
            projects = await probe.sessions(mount.root, COUNT)
            other, = await probe.sessions(root / 'elsewhere', 1)
            require(len(set([*projects, other])) == COUNT + 1)
            report('created', project=len(projects), outside=1)
            stage('control')
            await probe.until_answer(other, 'baseline', seconds=30)
            await probe.idle(other)
            await probe.wave(projects, other, red)
            stage('shutdown_released' if red else 'shutdown_frozen')
            require(controller.poll() is None and ui.poll() is None)
            start = monotonic()
            controller.terminate()
            code = await wait_exit(controller, 20)
            require(code == 0 and (root / 'returned').exists())
            require(mount.stopped() == (not red))
            report('service_exit', clean=1, frozen=not red, ms=ms(start))
        ui.terminate()
        require(await wait_exit(ui, 10) in (0, -signal.SIGTERM))
        require(mount.stopped() == (not red))
    except Exception:
        if probe:
            report('observed', sends=len(probe.tasks), admitted=len(probe.admitted),
                   calls=len(model.seen), answers=len(probe.results), streams_closed=model.closed.is_set())
        raise
    finally:
        mount.thaw()
        if probe:
            for task in probe.tasks.values():
                task.cancel()
            await asyncio.gather(*probe.tasks.values(), return_exceptions=True)
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
                try:
                    await wait_exit(child, 10)
                except TimeoutError:
                    child.kill()
                    await wait_exit(child, 5)
        await runner.cleanup()


def main():
    require(sys.platform == 'linux')
    sys.addaudithook(local_only)
    if len(sys.argv) > 1:
        root = Path.cwd()
        require(root.parent == Path('/tmp') and root.name.startswith('fp-'))
        require(os.environ.get('HOME') == str(root / 'home') and os.environ.get('AVIBE_HOME') == str(root / 'state'))
        sys.path.insert(0, sys.argv[1])
        if sys.argv[2] == 'service':
            service(int(sys.argv[3]), int(sys.argv[4]))
        else:
            require(sys.argv[2] == 'api')
            api(int(sys.argv[3]))
        return
    logging.disable(logging.CRITICAL)
    repo = Path.cwd()
    require((repo / 'main.py').is_file() and os.environ['EXPECT_RED'] in ('0', '1'))
    red = os.environ['EXPECT_RED'] == '1'
    mount = Mount(Path(os.environ['FROZEN_ROOT']), int(os.environ['FUSE_PID']))
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='fp-', dir='/tmp') as temp:
        root = Path(temp)
        node, browsers = os.environ['PROBE_NODE'], os.environ['PROBE_BROWSERS']
        os.environ.clear()
        os.environ.update(environment(root, repo), PROBE_NODE=node, PLAYWRIGHT_BROWSERS_PATH=browsers)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
        try:
            asyncio.run(asyncio.wait_for(run(repo, root, mount, red), timeout=240))
        finally:
            mount.thaw()
            os.close(mount.fd)
    stage('RED' if red else 'GREEN')


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('FAILED', STAGE, type(error).__name__, flush=True)
        sys.exit(1)
