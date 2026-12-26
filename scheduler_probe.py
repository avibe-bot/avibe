"""Hosted, disposable two-folder check. No clock, scheduler or filesystem stubs.

A hung root must not delay a second project's work. Separate unit tests would
miss head-of-line blocking and replay when both schedulers share a controller.
The witnesses run inside the commands, not at enqueue or supervisor startup.
"""
import asyncio
import json
import shlex
import sys
from time import time

ROLES = ('owner', 'member', 'viewer')
KEYS = ('local', 'remote:member', 'remote:viewer')
POLL = 25
BODY = "Avibe can't read “project” right now."


def subscriptions(action):
    from storage import web_push_service as push
    from storage.db import sqlite_engine_scope

    assert action in ('seed', 'check')
    with sqlite_engine_scope() as engine, engine.begin() as conn:
        if action == 'seed':
            for key in KEYS:
                push.upsert_subscription(conn, user_key=key, payload={
                    'endpoint': f'https://push.example.test/{key}',
                    'keys': {'p256dh': f'{key}-p256dh', 'auth': f'{key}-auth'},
                })
        rows = push.list_enabled(conn)
        assert sorted(row['user_key'] for row in rows) == sorted(KEYS)
        if action == 'check':
            assert [row['user_key'] for row in rows if row.get('last_success_at')] == ['local']


def redirect_transport(endpoint):
    import httpx
    from core import web_push

    def send(*, subscription, payload):
        httpx.post(endpoint + '/push', trust_env=False, timeout=5, json={
            'key': subscription['user_key'], 'endpoint': subscription['endpoint'], 'payload': payload,
        }).raise_for_status()

    web_push.send_web_push = send


def receiver(app):
    from aiohttp import web
    received = []

    async def record(request):
        received.append((time(), await request.json()))
        return web.Response(status=201)

    app.router.add_post('/push', record)
    return received


def check_pushes(pushes, folder):
    notices = [(at, p) for at, p in pushes if p['payload'].get('tag') == 'folders']
    assert len(notices) == 1
    at, p = notices[0]
    assert p['key'] == 'local' and p['endpoint'] == 'https://push.example.test/local'
    assert p['payload']['body'] == BODY and p['payload']['title'] == 'Avibe'
    for _, packet in pushes:
        text = json.dumps(packet['payload'], ensure_ascii=False)
        assert str(folder.parent) not in text
        if packet is not p:
            assert folder.name not in text and 'folderSilent' not in text
    return at


def synthetic_readers(ui):
    # Unbound local Owner. Supply only identities at the event subscription
    # boundary for the two negative controls, not event or policy decisions.
    from vibe.authorization import AuthorizationContext
    original = ui._workbench_events_stream

    async def stream(**kwargs):
        role = ui.request.args.get('fixture')
        if role in ('member', 'viewer'):
            ui.g.authorization_context = AuthorizationContext(
                instance_role=role, subject=role, instance_access_source='organization_group',
                instance_kind='organization', is_remote=True,
            )
        context = ui.g.authorization_context
        assert context.instance_role == role and context.owns_instance == (role == 'owner')
        return await original(**kwargs)

    ui._workbench_events_stream = stream


async def listen(client, role, folder, history, snapshot=False):
    async with client.stream('GET', '/api/events', params={'fixture': role}, timeout=25) as response:
        response.raise_for_status()
        kind = ''
        async for line in response.aiter_lines():
            if line.startswith('event:'):
                kind = line[6:].strip()
            if not line.startswith('data:'):
                continue
            data = json.loads(line[5:])
            if role != 'owner':
                text = json.dumps(data, ensure_ascii=False)
                assert kind != 'folders.changed' and 'silent_folders' not in text
                assert str(folder) not in text and BODY not in text
            if kind == 'connected':
                if snapshot:
                    return data.get('silent_folders')
                assert not history
                if role == 'owner':
                    assert data['silent_folders'] == []
            if kind in ('connected', 'folders.changed', 'heartbeat', 'workbench.events.bridge.status'):
                history.append((kind, data, time()))
        raise RuntimeError('premature end of stream')


async def child(process, seconds=25):
    async with asyncio.timeout(seconds):
        while process.poll() is None:
            await asyncio.sleep(0.1)
    if process.returncode:
        print('child_exit', process.returncode, flush=True)
        raise RuntimeError


WITNESS = """import json,os,sys,time
with open(sys.argv[1], 'a') as log:
    print(json.dumps([time.time(),os.getcwd()]), file=log)
sys.exit(int(sys.argv[2]))
"""


async def exercise(probe, root, project, other, pushes, spawn, report, stage):
    mount = probe.mount
    dirs = {'cold': mount.root, 'warm': root / 'elsewhere'}
    sessions = {'cold': project, 'warm': other}
    markers = {f'{side}-{kind}': folder for side, folder in dirs.items() for kind in ('watch', 'task')}
    identities = {}
    observations = 0

    def stamps(name):
        path = root / name
        entries = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        assert all(cwd == str(markers[name]) for _, cwd in entries)
        return [t for t, _ in entries]

    async def install(name):
        stage('add_' + name)
        side, kind = name.split('-')
        watch = kind == 'watch'
        command = shlex.join([sys.executable, '-ISB', '-c', WITNESS, str(root / name), '75' if watch else '0'])
        args = (['--forever', '--retry-delay', str(POLL), '--session-id', sessions[side], '--message', 'Probe']
                if watch else ['--cron', '* * * * *', '--timezone', 'UTC'])
        await child(spawn('cli', kind, 'add', '--name', name, '--cwd', markers[name], *args, '--shell', command))

    async def inventory():
        nonlocal observations
        definitions = {}
        for group in ('tasks', 'watches'):
            for row in (await probe.request('/api/harness/' + group))[group]:
                name = row['name']
                if name not in markers:
                    continue
                assert row['cwd'] == str(markers[name]) and row['id'] == identities.setdefault(name, row['id'])
                assert name not in definitions and row['enabled'] and not row['retired_at']
                assert not row['last_error'] and not row['metadata'].get('watch_failure_backoff')
                if group == 'watches':
                    assert row['session_id'] == sessions[name.split('-')[0]]
                    assert row['last_exit_code'] in (None, 75) and row['retry_delay_seconds'] == POLL
                else:
                    assert row['last_exit_code'] in (None, 0) and row['cron'] == '* * * * *'
                definitions[name] = row
        assert definitions.keys() == markers.keys() and len(set(identities.values())) == 4
        observations += 1
        return definitions

    async def ledger(side):
        identifier = identities[side + '-task']
        result = await probe.request('/api/harness/runs?definition_id=' + identifier)
        assert not result['has_more'] and result['total'] == len(result['runs'])
        rows = result['runs']
        assert all(row['definition_id'] == identifier and not row['error'] for row in rows)
        return rows

    def completed(rows, count):
        assert len(rows) == count
        assert all(r['status'] == 'succeeded' and r['exit_code'] == 0 and r['completed_at'] for r in rows)

    stage('subscriptions')
    await child(spawn('subscriptions', 'seed'))
    stage('streams')
    events = {role: [] for role in ROLES}
    readers = [asyncio.create_task(listen(probe.client, role, mount.root, events[role])) for role in ROLES]

    def healthy_readers():
        for reader in readers:
            if reader.done():
                reader.result()
                raise RuntimeError

    def changes():
        return [d['data']['silent_folders'] for k, d, _ in events['owner'] if k == 'folders.changed']

    async def observe_until(deadline):
        while time() < deadline:
            healthy_readers()
            await inventory()
            if mount.frozen:
                assert mount.stopped() and len(stamps('cold-watch')) == 1 and not stamps('cold-task')
            await asyncio.sleep(min(2, max(0, deadline - time())))

    try:
        async with asyncio.timeout(20):
            while not all(events.values()) or not any(k == 'workbench.events.bridge.status' and d['data']['connected']
                                                      for k, d, _ in events['owner']):
                healthy_readers()
                await asyncio.sleep(0.2)
        report('ready_controls', subscriptions=3, sse=3, bridge=1)
        # Start early in a real UTC minute so the first due time is unambiguous.
        stage('align')
        if time() % 60 > 12:
            await asyncio.sleep(61 - time() % 60)
        due = 60 * (int(time()) // 60 + 1)
        for name in ('warm-task', 'cold-task', 'warm-watch', 'cold-watch'):
            await install(name)
        stage('initial_poll')
        async with asyncio.timeout(15):
            while True:
                state = await inventory()
                if all(state[side + '-watch']['last_exit_code'] == 75 for side in dirs):
                    break
                await asyncio.sleep(0.3)
        assert len(stamps('warm-watch')) == len(stamps('cold-watch')) == 1
        assert time() < due - 30 and not changes() and not stamps('warm-task') and not stamps('cold-task')
        stage('freeze')
        frozen = time()
        await mount.freeze()
        report('frozen', first_due_in_ms=round((due - frozen) * 1000), poll_seconds=POLL)
        for n in (1, 2):
            stage(f'boundary_{n}')
            await observe_until(due + 60 * (n - 1) + 9)
            warm, cold = await ledger('warm'), await ledger('cold')
            report('boundary', minute=n, healthy_tasks=len(stamps('warm-task')), healthy_polls=len(stamps('warm-watch')) - 1,
                   frozen_task_runs=len(cold), executed=len(stamps('cold-task')), alerts=len(pushes),
                   owner_changes=len(changes()), kernel_waiting=mount.waiting_count())
            completed(warm, n)
            assert len(cold) == 1 and cold[0]['status'] in ('queued', 'pending')
            assert not cold[0]['started_at'] and not cold[0]['completed_at'] and cold[0]['exit_code'] is None
            if n == 1:
                pending = cold[0]['id']
            assert cold[0]['id'] == pending
        stage('frozen_checks')
        assert mount.stopped() and len(changes()) == 1 and len(changes()[0]) == 1
        outage, = changes()[0]
        assert outage['folder'] == str(mount.root) and outage['reason'] == 'hang'
        alert = check_pushes(pushes, mount.root)
        assert frozen <= outage['since'] <= alert - 10
        snapshots = await asyncio.gather(*(listen(probe.client, r, mount.root, [], True) for r in ROLES))
        assert snapshots == [changes()[0], None, None]
        ticks = stamps('warm-watch')
        gaps = [b - a for a, b in zip(ticks, ticks[1:])]
        lags = [t - due - i * 60 for i, t in enumerate(stamps('warm-task'))]
        report('healthy', polls=len(gaps), max_gap_ms=round(max(gaps) * 1000), tasks=len(lags),
               first_lag_ms=round(lags[0] * 1000), second_lag_ms=round(lags[1] * 1000))
        assert len(gaps) >= 3 and all(POLL - 0.1 <= gap <= POLL + 3 for gap in gaps)
        assert time() - ticks[-1] <= POLL + 3 and all(0 <= lag < 6 for lag in lags) and len(lags) == 2
        assert len(stamps('cold-watch')) == 1 and not stamps('cold-task') and mount.stopped()
        stage('thaw')
        thaw = time()
        mount.thaw()
        report('thaw', frozen_ms=round((thaw - frozen) * 1000), missed_crons=2, single_pending=1,
               frozen_execs=0, alert_after_ms=round((alert - frozen) * 1000))
        async with asyncio.timeout(23):
            while not stamps('cold-task') or len(stamps('cold-watch')) < 2 or len(changes()) < 2:
                await observe_until(time() + 0.5)
        # Keep looking almost to the next normal poll, short of the next cron.
        stage('no_replay')
        await observe_until(stamps('cold-watch')[1] + POLL - 4)
        assert time() < due + 120
        watch_at, = stamps('cold-watch')[1:]
        task_at, = stamps('cold-task')
        assert min(watch_at, task_at) >= thaw and not mount.stopped()
        resumed = await ledger('cold')
        completed(resumed, 1)
        assert resumed[0]['id'] == pending
        completed(await ledger('warm'), 2)
        state = await inventory()
        for name, definition in state.items():
            assert definition['last_exit_code'] == (75 if name.endswith('watch') else 0)
        report('resumed', watch=1, task=1, watch_ms=round((watch_at - thaw) * 1000),
               task_ms=round((task_at - thaw) * 1000), observed_ms=round((time() - thaw) * 1000),
               replay=0, enabled=len(state), failure=0, samples=observations)
        stage('privacy')
        await child(spawn('subscriptions', 'check'))
        assert changes() == [[outage], []]
        check_pushes(pushes, mount.root)
        healthy_readers()
        beats = [sum(k == 'heartbeat' and frozen < at < thaw for k, _, at in events[role]) for role in ROLES]
        assert min(beats) >= 5 and not any(k == 'folders.changed' for role in ROLES[1:] for k, _, _ in events[role])
        report('privacy', owner_push=1, basename_only=1, member_push=0, viewer_push=0,
               owner_outage=1, owner_clear=1, member_changes=0, viewer_changes=0, reconnects=3,
               min_frozen_heartbeats=min(beats))
    finally:
        mount.thaw()
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
