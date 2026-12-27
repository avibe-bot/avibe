"""Exercise the installed service. Only the first wheel issues cookies; SQLite observations are read-only.

Two Bot main chats run concurrently on switches. A person's second input into their own Turn
would steer (T3), not queue. Instead, reverse the people in the second chat. Each initial
Turn should resume in place (T4); each waiting Delivery must then start its own Turn.
"""
from contextlib import closing
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import traceback

import requests

from stage import DIGESTS, NEW, OLD, record, verify, wheel
from standin import Fixture, MODEL, ROLES

ROOT = Path.cwd()
CLI = ROOT / 'env/bin/vibe'
LOCAL = 'http://127.0.0.1:5123'
HOST = 'fixture.avibe.bot'
ROUTE = 'acceptance-chat'


def command(*args, cwd=ROOT / 'work'):
    result = subprocess.run(args, capture_output=True, cwd=cwd, timeout=125)
    if result.returncode:
        diagnostics(result.stderr + result.stdout)
    result.check_returncode()
    return result.stdout


def diagnostics(raw=b''):
    # Retain startup evidence, never full logs, request data, credentials or model content.
    for log in (ROOT / 'state/logs').glob('*.log'):
        with log.open('rb') as f:
            f.seek(max(0, log.stat().st_size - 120000))
            raw += b'\n' + f.read()
    tokens = re.findall(r'\b(?:[A-Za-z]+(?:Exception|Error)|[a-z_]*migration[a-z_]*|[a-z_]*schema[a-z_]*|'
                        r'2026\d{4}_\d{4}|[a-z_]+\.py", line \d+|[a-z_]+_unavailable)\b', raw.decode(errors='replace'))
    record('diagnostics', keys=tokens[-70:])


def wait(predicate, seconds=75):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if result := predicate():
            return result
        time.sleep(.2)
    raise TimeoutError


def api(path, who=None, method='GET', payload=None, *, timeout=45):
    headers = {'Accept': 'application/json'}
    cookies = []
    if who:
        headers['Host'] = HOST
        cookies.append(browsers[who])
    if method != 'GET':
        csrf = api('/api/csrf-token', who)['csrf_token']
        headers.update({'Origin': 'https://' + HOST if who else LOCAL, 'X-Vibe-CSRF-Token': csrf})
        cookies.append('vibe_csrf_token=' + csrf)
    if cookies:
        headers['Cookie'] = '; '.join(cookies)
    r = requests.request(method, LOCAL + path, headers=headers, json=payload, allow_redirects=False, timeout=timeout)
    if not 200 <= r.status_code < 300:
        try:
            key = r.json().get('error')
        except (ValueError, AttributeError):
            key = None
        record('http_failure', route=path, who=who, status=r.status_code,
               key=key if re.fullmatch('[a-z_]{1,64}', str(key)) else None)
        raise RuntimeError
    return r.json()


def configure():
    from config import paths
    from config.v2_config import V2Config
    from vibe import remote_access

    assert paths.get_vibe_remote_dir() == ROOT / 'state' and not paths.get_config_path().exists()
    cfg = V2Config.default()
    cfg.setup_completed = True
    cfg.runtime.default_cwd = str(ROOT / 'work')
    cfg.platforms.enabled = []
    cfg.platforms.primary = cfg.platform = 'avibe'
    cfg.ui.setup_host, cfg.ui.setup_port, cfg.ui.open_browser = '127.0.0.1', 5123, False
    cfg.update.auto_update = cfg.update.notify_admins = cfg.update.model_hub_engine_auto_update = False
    cfg.update.check_interval_minutes = 0
    cloud = cfg.remote_access.vibe_cloud
    cloud.enabled, cloud.direct, cloud.auto_recovery = True, False, False
    cloud.instance_id, cloud.instance_kind = fixture.instance, 'personal'
    cloud.client_id = secrets.token_hex(12)
    cloud.session_secret, cloud.instance_secret = secrets.token_hex(32), secrets.token_hex(32)
    cloud.backend_url, cloud.public_url = fixture.origin, 'https://' + HOST
    cloud.authorization_endpoint = fixture.origin + '/oauth/authorize'
    cloud.redirect_uri = cloud.public_url + '/auth/callback'
    paths.ensure_data_dirs()
    cfg.save(paths.get_config_path())
    remote_access._replace_authorization_revision(V2Config.load(), fixture.revision)
    return paths.get_sqlite_state_path()


def issue():
    from config.v2_config import V2Config
    from vibe import remote_access

    cfg = V2Config.load()
    assert remote_access.binding_is_ready(cfg)
    for who in ROLES:
        cookie = remote_access.make_session_cookie(cfg, who + '@example.com', who, session_claims=fixture.claims(who))
        browsers[who] = remote_access.SESSION_COOKIE_NAME + '=' + cookie


def sessions(case, removed=False):
    for who, role in ROLES.items():
        data = api('/api/session', who)
        state = data.get('authorization_state')
        same = data.get('remote') and data.get('authenticated') and data.get('sub') == who
        record('original_cookie', case=case, who=who, authenticated=same, state=state, role=data.get('instance_role'))
        assert same and data.get('instance_kind') == 'personal'
        if removed and who == 'manager':
            assert state == 'revoked'
        else:
            assert state == 'current' and data['instance_role'] == role and data['capabilities']['can_manage_instance']


def route():
    record('model_setup')
    wait(lambda: api('/api/models/runtime/status')['runtime']['status'].get('health') == 'ok', 120)
    source = api('/api/models/sources', method='POST', timeout=120, payload=dict(
        kind='api_key', vendor='custom', display_name='Local Chat', base_url=fixture.origin + '/v1',
        key=secrets.token_hex(18), protocol='openai_chat'))['source']
    base = '/api/models/agents/vibey'
    models = api(base + '/models')['agent'].get('catalog_models') or []
    api(base + '/models', method='PUT', payload=dict(baseline=models, models=[*models, dict(id=ROUTE, origin='manual')]))
    api(base + '/chain?model=' + ROUTE, method='PUT', payload=dict(hops=[dict(source_id=source['id'], model_id=MODEL)]))
    command(CLI, 'agent', 'update', 'vibey', '--model', ROUTE)


def query(sql, *args):
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(sql, args)]


def revision():
    row, = query('SELECT version_num FROM alembic_version')
    return row['version_num']


def install(version, previous=None):
    from vibe.runtime import read_service_instance_lock_record

    def ready():
        lock = read_service_instance_lock_record() or {}
        if lock.get('phase') != 'running' or lock.get('avibe_version') != version or lock['pid'] == previous:
            return None
        try:
            status = api('/status', timeout=3)
        except (requests.RequestException, ValueError, RuntimeError):
            return None
        if status.get('running') and status.get('service_pid') == lock['pid']:
            return lock['pid']

    verify(wheel(ROOT, version), DIGESTS[version])
    if previous:
        record('switch', target=version, previous_pid=previous, schema=revision())
        command(sys.executable, '-m', 'pip', 'install', '--no-index', '--no-compile', '--no-deps',
                '--force-reinstall', wheel(ROOT, version))
    try:
        if previous:
            command(CLI, 'restart')
        else:
            command(CLI, 'start', '--no-open-browser')
        pid = wait(ready, 95)
    except Exception:
        lock = read_service_instance_lock_record() or {}
        record('rollback_start_blocked' if previous and version == OLD else 'start_blocked',
               target=version, phase=lock.get('phase'), version=lock.get('avibe_version'), pid=lock.get('pid'))
        raise  # No retry, downgrade, repair or restore.
    schema = revision()
    record('ready', pid=pid, version=version, sha256=DIGESTS[version], schema=schema)
    assert schema == ('20261227_0152' if previous else '20261226_0151')
    return pid


@dataclass
class Input:
    who: str
    chat: str
    key: str
    tag: str

    @classmethod
    def send(cls, who, chat, hold=False):
        tag = fixture.register(hold=hold)
        data = api(f'/api/sessions/{chat}/messages', who, 'POST', {'text': 'input-' + tag})
        key = data.get('delivery_id') or data['id']
        record('sent', chat=chat, who=who, id=key, state=data.get('delivery_state') or data.get('state'))
        return cls(who, chat, key, tag)

    def inspect(self):
        row, = query('SELECT * FROM message_deliveries WHERE id=? AND session_id=?', self.key, self.chat)
        events = json.loads(row['delivery_history_json'])['events']
        last = events[-1]
        reason = (last.get('receipt') or {}).get('denials', {}).get(self.key) or last.get('reason')
        turns = query('SELECT id,state,terminal_outcome,start_receipt_outcome,settled_by FROM session_turns '
                      'WHERE initial_delivery_id=?', self.key)
        runs = sum(t['start_receipt_outcome'] == 'accepted' for t in turns)
        inputs = query("SELECT id,context_seq FROM messages WHERE author='user' AND instr(content_text,?)>0",
                       'input-' + self.tag)
        replies = query("SELECT id,session_id,type,context_seq,json_extract(metadata_json,'$.turn_id') AS turn_id "
                        "FROM messages WHERE author='agent' AND instr(content_text,?)>0", 'reply-' + self.tag)
        return dict(who=self.who, chat=self.chat, id=self.key, state=row['state'], message=row['message_id'],
                    turn=row['turn_id'], role=row['turn_role'], turns=turns, runs=runs, inputs=inputs, replies=replies,
                    model_calls=fixture.calls[self.tag], waits_for=[e.get('turn_id') for e in events
                    if e.get('outcome') == 'waits_for_next_turn'], outcome=last.get('outcome'), reason=reason,
                    web_unsent=last.get('web_unsent', False))

    def answered(self, data):
        if not (data['state'] == 'accepted' and data['role'] == 'initial' and data['runs'] == 1
                and len(data['inputs']) == len(data['replies']) == 1):
            return False
        user, answer = data['inputs'][0], data['replies'][0]
        return (user['id'] == data['message'] and user['context_seq'] is not None
                and answer['type'] == 'result' and answer['session_id'] == self.chat
                and answer['turn_id'] == data['turn'] and answer['context_seq'] > user['context_seq']
                and any(t['id'] == data['turn'] and t['terminal_outcome'] == 'completed' for t in data['turns']))


def prepare(case, chat, sender):
    running = Input.send('owner' if sender == 'manager' else 'manager', chat, hold=True)
    try:
        wait(lambda: fixture.calls[running.tag] and running.inspect()['runs'] == 1)
    except TimeoutError:
        record('busy_timeout', case=case, **running.inspect())
        raise
    queued = Input.send(sender, chat)
    wait(lambda: queued.inspect()['state'] != 'reserved')
    return running, queued


def before(case, pairs, version, *, sent_revision=None):
    for running, queued in pairs:
        active, pending = running.inspect(), queued.inspect()
        record('before', case=case, version=version, running=active, waiting=pending)
        assert active['state'] == 'accepted' and active['turns'][0]['state'] == 'active' and not active['replies']
        assert pending['state'] == 'queued' and active['turn'] in pending['waits_for']
        assert not any(pending[k] for k in ('turns', 'inputs', 'replies', 'model_calls'))
        row, = query('SELECT snapshot_json FROM message_deliveries WHERE id=?', queued.key)
        auth = json.loads(json.loads(row['snapshot_json'])['metadata_json'])['resource_user_context']
        identity = auth.get('web_bot_conversation', {})
        captured = auth.get('vibe_instance_authorization_revision')
        record('stored_identity', case=case, id=queued.key, matched=identity.get('sub') == queued.who,
               keys=sorted(identity), captured_revision=captured)
        assert identity.get('sub') == queued.who
        if sent_revision is not None:
            assert captured == sent_revision


def watermark():
    # A fresh interpreter reads the persisted revision, not the syncing process's cache.
    return int(command(sys.executable, '-B', ROOT / 'drive.py', 'watermark', cwd=ROOT))


def change_list(version, event):
    # Only the installed product moves its watermark and resolves the actual grant.
    previous = watermark()
    assert previous == fixture.revision
    if event == 'removed':
        fixture.removed_at.add(previous + 1)
    fixture.revision += 1
    command(sys.executable, '-B', ROOT / 'drive.py', 'sync', str(fixture.revision), cwd=ROOT)
    current = watermark()
    record(event, version=version, previous_revision=previous, revision=current)
    assert current == previous + 1 == fixture.revision
    return current


def grants_current():
    # On rc30 the Personal cookie check schedules an asynchronous refresh. Let it
    # finish after the observation, so the next case starts with up-to-date claims.
    rows = query("SELECT subject, claims_json FROM remote_access_authorizations "
                 "WHERE instance_id=? AND scope_kind='instance' AND authorization_state='current'", fixture.instance)
    return {row['subject'] for row in rows if json.loads(row['claims_json']).get(
        'vibe_instance_authorization_revision') == fixture.revision} == set(ROLES)


def finish(case, pairs, version, *, switched, removed):
    for running, _ in pairs:
        fixture.gates[running.tag].set()
    try:
        wait(lambda: all(any(t['state'] == 'terminal' for t in q.inspect()['turns'])
                         or q.inspect()['state'] == 'retired' for _, q in pairs), 95)
    except TimeoutError:
        record('settlement_timeout', case=case)
    time.sleep(1)
    passed = True
    for running, queued in pairs:
        active, pending = running.inspect(), queued.inspect()
        record('after', case=case, version=version, running=active, waiting=pending)
        if case in ('old_list_observation', 'list_change_elsewhere'):
            # Capture the issuer's answers BEFORE either browser checks its cookie again.
            record('manager_lookup', case=case, revision=fixture.revision, role=ROLES['manager'],
                   grants=fixture.grants['manager', fixture.revision], denials=fixture.denials[fixture.revision])
            assert fixture.denials[fixture.revision] == 0
            if case == 'old_list_observation':
                record('observation', case=case, id=queued.key, state=pending['state'], runs=pending['runs'],
                       replies=len(pending['replies']), reason=pending['reason'])
                return None
        ok = (running.answered(active) and active['turn'] in pending['waits_for']
              and (not switched or active['model_calls'] >= 2))
        if removed:
            visible = api(f'/api/sessions/{queued.chat}/queue', 'owner')['queued']
            item = next((r for r in visible if r['id'] == queued.key), {})
            denials = fixture.denials[fixture.revision]
            record('owner_queue', case=case, id=queued.key, denials=denials, keys=sorted(item),
                   **{k: item.get(k) for k in ('error', 'state', 'unsent', 'unconfirmed', 'reason', 'retry_reason')})
            ok = (ok and denials > 0 and pending['state'] == 'retired' and pending['web_unsent']
                  and pending['reason'] == 'remote_chat_access_forbidden' and item.get('unsent') is True
                  and not any(pending[k] for k in ('runs', 'inputs', 'replies', 'model_calls')))
        else:
            ok = ok and queued.answered(pending) and pending['model_calls'] == 1
        passed &= bool(ok)
    record('case', case=case, passed=passed)
    return passed


def check():
    global fixture, database, browsers
    fixture, browsers = Fixture(), {}
    database = configure()
    pid = install(OLD)
    issue()
    sessions('initial')
    route()
    chats = [json.loads(command(CLI, 'bot', 'create', '--name', name, '--handle', name.lower(),
                                '--role', 'Inventory', '--model', ROUTE))['bot']['session_id']
             for name in ('Elm', 'Ash', 'Oak', 'Pine')]
    results = {}
    version = OLD
    observed = []
    for case, target in [('old_control', None), ('old_list_observation', None), ('upgrade', NEW),
                         ('new_control', None), ('list_change_elsewhere', None),
                         ('rollback', OLD), ('reupgrade', NEW), ('removal', None),
                         ('return_to_old', OLD), ('removal_upgrade', NEW)]:
        removed = case in ('removal', 'removal_upgrade')
        record('begin', case=case, version=version)
        sessions(case + '_before')
        drift = case in ('old_list_observation', 'list_change_elsewhere')
        chat = chats[3] if drift else chats[0] if target else chats[2]
        pairs = [prepare(case, chat, 'manager')]
        if target and not removed:
            pairs.append(prepare(case, chats[1], 'owner'))
        sent_revision = fixture.revision if drift else None
        before(case, pairs, version, sent_revision=sent_revision)
        if drift:
            assert version == (OLD if case == 'old_list_observation' else NEW)
            current = change_list(version, 'list_advanced_elsewhere')
            before(case, pairs, version, sent_revision=sent_revision)
            running, queued = pairs[0]
            record('before_model_release', case=case, version=version, running=running.inspect(), waiting=queued.inspect(),
                   captured_revision=sent_revision, current_revision=current, manager_grants=fixture.grants['manager', current])
        if removed:
            assert version == (OLD if target else NEW)
            change_list(version, 'removed')
            before(case, pairs, version)
        if target:
            pid = install(target, pid)
            version = target
            for running, queued in pairs:
                record('before_model_release', case=case, version=version,
                       running=running.inspect(), waiting=queued.inspect())
            # Do not let the removed browser refresh the grant before queue dispatch.
            if not removed:
                sessions(case + '_after')
        result = finish(case, pairs, version, switched=bool(target), removed=removed)
        if drift:
            sessions(case + '_after')
            wait(grants_current, 20)
            if case == 'old_list_observation':
                continue  # The published wheel's behavior is evidence, not a gate.
        results[case] = result
        if removed:
            sessions(case, removed=True)
            if case == 'removal':
                change_list(version, 'readmitted')
                sessions('readmitted')
        else:
            observed.extend(q for _, q in pairs)
    for q in observed:
        data = q.inspect()
        record('final_recheck', **data)
        assert q.answered(data) and data['model_calls'] == 1
    record('summary', results=results)
    assert all(results.values())
    command(CLI, 'stop')
    fixture.shutdown()


if __name__ == '__main__':
    assert __debug__ and ROOT == Path(__file__).parent and Path(sys.prefix).resolve() == ROOT / 'env'
    assert Path.home() == ROOT / 'home' and os.environ['AVIBE_HOME'] == str(ROOT / 'state')
    assert not os.getenv('GH_TOKEN') and not os.getenv('GITHUB_TOKEN') and os.getuid()
    if sys.argv[1] == 'cache':
        from vibe.model_hub_runtime.installer import EngineRuntimeManager

        cache = EngineRuntimeManager(offline=False)
        asset = cache._manifest_archive_for_platform(cache.bundled_manifest())
        assert asset is not None and cache._resolve_manifest_archive(asset) is not None
        assert EngineRuntimeManager()._resolve_manifest_archive(asset) is not None
        record('cached_engine')
    else:
        assert socket.if_nameindex() == [(1, 'lo')]
        if sys.argv[1] == 'watermark':
            from config.v2_config import V2Config
            from vibe.remote_access import current_authorization_revision

            print(current_authorization_revision(V2Config.load()))
        elif sys.argv[1] == 'sync':
            from vibe.remote_access import sync_authorization_revision_once

            assert sync_authorization_revision_once().get('authorization_revision') == int(sys.argv[2])
        else:
            try:
                check()
            except Exception as error:
                record('halt', kind=type(error).__name__, frames=[(Path(f.filename).name, f.lineno, f.name)
                       for f in traceback.extract_tb(error.__traceback__)[-12:]])
                diagnostics()
                raise
