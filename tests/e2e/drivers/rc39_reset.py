"""Hosted synthetic rollback walk. Only the model is a stand-in. No page or request saved."""
from __future__ import annotations

import argparse
from contextlib import closing
import http.cookiejar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[3]
SID = 'ses_main'
MODEL = 'claude-smoke-partner'
OLD = 'history-before-cut-610'
FAILED = 'question-while-unreadable-611'
AFTER = 'question-after-cut-612'
BACK = 'question-after-rollback-613'
FIXTURE = 'synthetic-file-result-614'


def mark(stage, **facts):
    print(json.dumps(dict(stage=stage, **facts), sort_keys=True), flush=True)


def wait(what, predicate, seconds=45):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if predicate():
            return
        time.sleep(.2)
    raise TimeoutError(what)


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def emit(self, obj, mime='application/json'):
        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(200)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith('/models-dev.json'):
            model = dict(id=MODEL, name='Synthetic partner', tool_call=True,
                         modalities=dict(input=['text'], output=['text']), limit=dict(context=200000, output=8192))
            self.emit({'anthropic': dict(id='anthropic', name='Anthropic', models={MODEL: model})})
        else:
            self.emit({'data': [dict(id=MODEL, type='model')]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path.split('?')[0].endswith('/count_tokens'):
            return self.emit({'input_tokens': 20})
        if not self.path.split('?')[0].endswith('/messages'):
            return self.send_error(404)
        transcript = json.dumps(body['messages'])
        seen = {x for x in (OLD, FAILED, AFTER, BACK, FIXTURE) if x in transcript}
        self.server.seen.append(seen)
        seq = len(self.server.seen)
        tool = OLD in seen and seq == 1
        reason = 'tool_use' if tool else 'end_turn'
        if tool:
            block = dict(type='tool_use', id='toolu_read_fixture', name='read', input={})
            delta = dict(type='input_json_delta', partial_json=json.dumps({'path': str(self.server.fixture)}))
        else:
            block = dict(type='text', text='')
            delta = dict(type='text_delta', text=f'fixture-answer-{seq}')
        message = dict(id=f'msg_fixture_{seq}', type='message', role='assistant', model=MODEL, content=[],
                       stop_reason=None, stop_sequence=None, usage=dict(input_tokens=20, output_tokens=1))
        if not body.get('stream'):
            if tool:
                block['input'] = json.loads(delta['partial_json'])
            else:
                block['text'] = delta['text']
            return self.emit(dict(message, content=[block], stop_reason=reason))
        events = [dict(type='message_start', message=message), dict(type='content_block_start', index=0, content_block=block),
                  dict(type='content_block_delta', index=0, delta=delta), dict(type='content_block_stop', index=0),
                  dict(type='message_delta', delta=dict(stop_reason=reason, stop_sequence=None), usage=dict(output_tokens=8)),
                  dict(type='message_stop')]
        self.emit(''.join('event: ' + e['type'] + '\ndata: ' + json.dumps(e) + '\n\n' for e in events).encode(), 'text/event-stream')


class Local:
    def __init__(self, port):
        self.url = f'http://127.0.0.1:{port}'
        self.jar = http.cookiejar.CookieJar()
        self.client = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(self.jar))

    def api(self, path, payload=None, method=None):
        headers = {}
        if payload is not None:
            headers = {'Origin': self.url, 'Content-Type': 'application/json',
                       'X-Vibe-CSRF-Token': next(c.value for c in self.jar if c.name == 'vibe_csrf_token')}
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(self.url + '/api/' + path, data=data, headers=headers, method=method)
        with self.client.open(req, timeout=30) as resp:
            return json.loads(resp.read() or '{}')

    def send(self, value):
        r = self.api(f'sessions/{SID}/messages', {'text': value, 'metadata': {'client_message_id': value}})
        assert r['session_id'] == SID and r['type'] == 'user'

    def rows(self):
        return self.api(f'sessions/{SID}/messages')['messages']

    def notices(self, event):
        return [r for r in self.rows() if (r.get('metadata') or {}).get('event') == event]

    def configure(self, endpoint):
        self.api('models/runtime/install', {})
        wait('offline engine', lambda: self.api('models/runtime/status')['runtime']['status']['health'] == 'ok')
        src = self.api('models/sources', dict(kind='api_key', vendor='custom', display_name='Local fixture',
                       base_url=endpoint, key=secrets.token_hex(22), protocol='anthropic'))['source']
        current = self.api('models/agents/vibey/models')['agent'].get('catalog_models') or []
        if not any(m.get('id') == MODEL for m in current):
            self.api('models/agents/vibey/models', dict(baseline=current, models=[*current, dict(id=MODEL, origin='manual')]), 'PUT')
        self.api('models/agents/vibey/chain?model=' + MODEL, {'hops': [dict(source_id=src['id'], model_id=MODEL)]}, 'PUT')


SEED = '''
from core.bots import BotService
from core.vibe_agents import VibeAgentStore
from storage.db import get_cached_sqlite_engine
store = VibeAgentStore(track_changes=False)
store.ensure_builtin_default_agents(['vibey'])
store.set_default_agent_name('vibey')
store.close()
with BotService() as bots:
    bots.ensure_main_bot()
with get_cached_sqlite_engine().begin() as conn:
    assert conn.exec_driver_sql("UPDATE agents SET model=? WHERE id=(SELECT agent_id FROM agent_sessions WHERE id='ses_main')", (MODEL,)).rowcount == 1
    assert conn.exec_driver_sql("UPDATE agent_sessions SET model=? WHERE id='ses_main'", (MODEL,)).rowcount == 1
'''

CHECK_OLD = '''
import asyncio, importlib.metadata
from storage.db import get_cached_sqlite_engine
from storage.agent_transcript import SQLiteTranscriptStore
from core.agent_core.harness.projection import is_conversation_reset
assert importlib.metadata.version('avibe-os') == '3.2.15rc36'
snapshot = asyncio.run(SQLiteTranscriptStore(get_cached_sqlite_engine()).load_for_run('ses_main'))
assert sum(is_conversation_reset(row) for row in snapshot.entries) == 1
assert 'question-after-cut-612' in repr([r.message for r in snapshot.entries])
'''


def rows(db, sql):
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        return conn.execute(sql, (SID,)).fetchall()


def history(db):
    return {(table, *row) for table in ('messages', 'agent_events') for row in rows(db,
        f'SELECT id,context_seq,content_json,metadata_json FROM {table} WHERE session_id=? AND context_seq IS NOT NULL')}


def completed(db):
    return len(rows(db, "SELECT id FROM session_turns WHERE session_id=? AND state='terminal' AND terminal_outcome='completed'"))


def run(args, home, model):
    # Select this checkout's test package, not an unrelated dependency's top-level tests.
    # Leave product imports in wheel mode to site-packages. Child processes have their own path below.
    sys.path.insert(0, str(ROOT))
    import tests
    assert Path(tests.__file__).resolve() == ROOT / 'tests' / '__init__.py'
    if args.mode == 'wheel':
        sys.path.pop(0)
        sys.path.append(str(ROOT))
    from tests.e2e.drivers import browser_main_flow_harness as smoke
    sandbox = smoke.BrowserMainFlowHarness(root_dir=home)
    inst = sandbox.instances['a']
    db = inst.avibe_home / 'state' / 'vibe.sqlite'
    model.fixture = inst.work_dir / 'example.txt'
    model.fixture.write_text(FIXTURE, encoding='utf-8')
    endpoint = 'http://127.0.0.1:' + str(model.server_port)
    cfg = inst.avibe_home / 'config' / 'config.json'
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps(dict(mode='self_host', version='v2', setup_completed=True, language='en',
        runtime=dict(default_cwd=str(inst.work_dir), log_level='INFO'),
        ui=dict(setup_host='127.0.0.1', setup_port=inst.ui_port, auto_open_browser=False, open_browser=False),
        update=dict(auto_update=False, check_interval_minutes=0), model_hub=dict(enabled=True),
        agents=dict(default_backend='vibey', vibey=dict(enabled=True), claude=dict(enabled=False),
                    opencode=dict(enabled=False), codex=dict(enabled=False), antigravity=dict(enabled=False)))))
    cfg.chmod(0o600)
    sandbox.idp.start()
    base_env = inst._child_env

    def boot(python, source, initial):
        smoke.REPO_ROOT = ROOT if source else home

        def env(tag):
            e = base_env(tag)
            e['PATH'] = str(Path(python).parent) + os.pathsep + e['PATH']
            e['AVIBE_MODELS_DEV_URL'] = endpoint + '/models-dev.json'
            e['VIBE_MODEL_HUB_ENABLED'] = '1'
            e['PYTHONPATH'] = str(smoke.LOOPBACK_GUARD_SITE) + (os.pathsep + str(ROOT) if source else '')
            return e

        inst._child_env = env

        def child(stage, script, *, stage_engine=False):
            mark(stage)
            child_env = env(stage)
            if stage_engine:
                for key in ('AVIBE_LOOPBACK_GUARD_LOG', 'VIBE_MODEL_HUB_ENGINE_OFFLINE'):
                    child_env.pop(key, None)
            proc = subprocess.run([python, '-c', script], env=child_env, cwd=smoke.REPO_ROOT, capture_output=True, timeout=150)
            if proc.returncode:
                report_errors(proc.stderr.decode(errors='replace'))
                raise RuntimeError(stage)

        if not source:
            version = '3.2.15rc39' if initial else '3.2.15rc36'
            child('wheel-origin', 'import core, storage, vibe, importlib.metadata, sys, pathlib\n'
                  f'assert importlib.metadata.version("avibe-os") == {version!r}\n'
                  'assert all(pathlib.Path(m.__file__).is_relative_to(sys.prefix) for m in (core, storage, vibe))')
        if initial:
            child('stage-engine', 'from vibe.model_hub_runtime.installer import EngineRuntimeManager; EngineRuntimeManager().ensure()', stage_engine=True)
            child('seed-partner', f'MODEL={MODEL!r}\n' + SEED)
        mark('start-services', source=source, initial=initial)
        inst._spawn([python, str(ROOT / 'main.py')] if source else [python, '-m', 'vibe.service_main'], 'controller')
        inst._spawn([python, '-c', f'from vibe.ui_server import run_ui_server; run_ui_server("127.0.0.1", {inst.ui_port})'], 'ui_server')
        api = Local(inst.ui_port)

        def ready():
            assert all(p.poll() is None for p in inst._processes), 'service exited'
            if not inst.dispatch_socket_path.exists():
                return False
            try:
                return api.api('session').get('remote') is False
            except urllib.error.URLError:
                return False
        wait('service readiness', ready, 60)
        if not initial:
            child('cold-rc36-reader', CHECK_OLD)
        else:
            mark('configure-standin')
            api.configure(endpoint)
        return api

    try:
        api = boot(sys.executable, args.mode == 'source', True)
        mark('seed-settled-tool')
        api.send(OLD)
        wait('first completed Turn', lambda: completed(db) == 1)
        assert model.seen == [{OLD}, {OLD, FIXTURE}], 'one real file read and one answer expected'
        with closing(sqlite3.connect(db)) as conn, conn:
            # Change only the fixture's result version, after its independent completion facts are durable.
            assert conn.execute("UPDATE agent_events SET content_json=json_set(content_json,'$.version',999) "
                "WHERE session_id=? AND event_type='tool_result' AND context_seq IS NOT NULL", (SID,)).rowcount == 1
        before = history(db)
        mark('fail-one-turn')
        api.send(FAILED)
        wait('failure notice', lambda: api.notices('backend_failure'))
        wait('failure settled', lambda: not rows(db, "SELECT id FROM session_turns WHERE session_id=? AND state!='terminal'"))
        assert len(api.notices('backend_failure')) == 1 and len(model.seen) == 2
        assert before == history(db) and not api.notices('conversation_reset')
        mark('browser-confirm')
        result = subprocess.run([sys.executable, str(Path(__file__).with_name('verify_partner_reset_ui.py')),
            '--base-url', api.url, '--session-id', SID, '--lang', 'en'], capture_output=True, timeout=120)
        if result.returncode:
            report_errors(result.stderr.decode(errors='replace'))
            raise RuntimeError('browser-confirm')
        proof = json.loads(result.stdout)
        assert proof['ok'] and proof['clipboard_isolated'] and not proof['screenshots_saved']
        mark('browser-passed', failure_rows=proof['api_transcript_error_rows'], dividers=proof['api_reset_divider_rows'],
             clipboard=proof['clipboard_stubbed_paths'], captures=0)
        assert len(model.seen) == 2 and before <= history(db)
        assert len(rows(db, "SELECT id FROM agent_events WHERE session_id=? AND event_type='context_compaction'")) == 1
        mark('fresh-request')
        api.send(AFTER)
        wait('post-reset answer', lambda: completed(db) == 2)
        assert model.seen[2:] == [{AFTER}] and before <= history(db)
        original_ids = [r['id'] for r in api.rows()]
        inst.stop()
        # Stop removes the old private dispatch directory. Give the second service a fresh socket,
        # keeping the same database and home, and require that it (not the first service) accepts work.
        inst._sock_dir = tempfile.TemporaryDirectory(prefix='r10-back-')
        inst.dispatch_socket_path = Path(inst._sock_dir.name) / 'd.sock'
        mark('rollback-same-home')
        api = boot(args.old_python, False, False)
        assert [r['id'] for r in api.rows()][:len(original_ids)] == original_ids
        assert len(api.notices('conversation_reset')) == 1 and len(api.notices('backend_failure')) == 1
        assert before <= history(db)
        mark('rollback-send')
        api.send(BACK)
        wait('rollback answer', lambda: completed(db) == 3)
        assert model.seen[3:] == [{AFTER, BACK}] and before <= history(db)
        assert len(api.notices('backend_failure')) == 1
        mark('rollback-answered', unchanged_old_rows=len(before), requests=len(model.seen), old_rows_preserved=True)
    except BaseException:
        for role in ('controller', 'ui_server'):
            path = inst.root_dir / (role + '.log')
            if path.is_file():
                report_errors(path.read_text(errors='replace')[-24000:])
        if db.is_file():
            try:
                mark('diagnostic', turns=rows(db, 'SELECT state,terminal_outcome FROM session_turns WHERE session_id=?'),
                     context_rows=len(history(db)), requests=len(model.seen), egress=len(sandbox.read_egress_audit()))
            except Exception:
                pass
        raise
    finally:
        sandbox.stop()
    assert not sandbox.read_egress_audit(), 'unexpected outbound connection'


def report_errors(raw):
    # Never upload a page, environment, transcript, full exception or child log.
    import re
    frames = re.findall(r'File "[^"\n]*/([A-Za-z0-9_.-]+\.py)", line (\d+)', raw)
    kinds = re.findall(r'^([A-Za-z0-9_.]+(?:Error|Exception|Timeout)):', raw, re.MULTILINE)
    tags = re.findall(r'^rc39-reset-ui: stage=([A-Za-z_]+) state=([A-Za-z0-9_:-]+)', raw, re.MULTILINE)
    missing = re.findall(r"No module named '([a-zA-Z0-9_.]+)'", raw)
    mark('frames', trace=frames[-8:], types=kinds[-4:], steps=tags[-1:], missing=missing[-1:])


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--old-python', required=True)
    parser.add_argument('--mode', choices=('source', 'wheel'), required=True)
    args = parser.parse_args()
    assert os.environ.get('GITHUB_ACTIONS') == 'true' and sys.platform == 'linux' and __debug__
    with tempfile.TemporaryDirectory(prefix='r10-') as folder, ThreadingHTTPServer(('127.0.0.1', 0), Model) as server:
        server.seen = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            run(args, Path(folder), server)
        except BaseException as exc:
            import traceback
            report_errors(traceback.format_exc())
            mark('failed', kind=type(exc).__name__, status=getattr(exc, 'code', None))
            sys.exit(1)
        finally:
            server.shutdown()
            thread.join()
    mark('passed', mode=args.mode, rollback='3.2.15rc36', clipboard='native and fallback stubbed', masking='no captures')
