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
READ_ID = 'toolu_read_fixture'
SEED_ANSWER = 'seed-reply-615'
FRESH_ANSWER = 'fresh-reply-616'
BACK_ANSWER = 'rollback-reply-617'
EXTRA = 'question-before-damage-618'
LOST = 'private-before-reminder-619'
RETURNED = 'private-after-reminder-620'
FRESH_END = 'fresh-after-reminder-621'
TAGS = {OLD: 'old', FAILED: 'failed', AFTER: 'fresh', BACK: 'back', FIXTURE: 'file',
        READ_ID: 'call', SEED_ANSWER: 'old-reply', EXTRA: 'extra', LOST: 'lost', RETURNED: 'returned',
        FRESH_ANSWER: 'fresh-first', FRESH_END: 'fresh-end'}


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
        path = self.path.split('?')[0]
        count = path.endswith('/count_tokens')
        messages = body.get('messages') or []
        transcript = json.dumps(messages)
        wire = json.dumps(body)
        seen = {x for x in TAGS if x in transcript}
        offered = any(t.get('name') == 'read' for t in body.get('tools') or [])
        results = [b for m in messages if m.get('role') == 'user' and isinstance(m.get('content'), list)
                   for b in m['content'] if b.get('type') == 'tool_result']
        paired = (len(results) == 1 and results[0].get('tool_use_id') == READ_ID
                  and not results[0].get('is_error') and FIXTURE in json.dumps(results[0].get('content')))
        with self.server.lock:
            phase = self.server.phase
            seq = len(self.server.posts) + 1
            send = path.endswith('/messages')
            labels = [label for value, label in TAGS.items() if value in wire]
            self.server.posts.append((phase, labels))
            # Setup probes and title requests must never spend the scripted read.
            chat = send and offered and bool(seen)
            tool = chat and phase == 'seed' and seen == {OLD} and not results and not self.server.seen
            if chat:
                self.server.seen.append((seen, bool(tool), paired))
            mark('wire', phase=phase, post=seq, send=send, count=count, tags=labels, read_offered=offered,
                 issue_read=tool, results=len(results), paired=paired, stream=bool(body.get('stream')))
        if count:
            return self.emit({'input_tokens': 20})
        if not send:
            return self.send_error(404)
        reason = 'tool_use' if tool else 'end_turn'
        if tool:
            block = dict(type='tool_use', id=READ_ID, name='read', input={})
            delta = dict(type='input_json_delta', partial_json=json.dumps({'path': str(self.server.fixture)}))
        else:
            block = dict(type='text', text='')
            answer = f'fixture-answer-{seq}'
            if chat and EXTRA in seen:
                answer = RETURNED if LOST in seen else LOST
            elif chat and paired:
                answer = SEED_ANSWER
            elif chat and BACK in seen:
                answer = BACK_ANSWER
            elif chat and AFTER in seen:
                answer = FRESH_END if FRESH_ANSWER in seen else FRESH_ANSWER
            delta = dict(type='text_delta', text=answer)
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
assert importlib.metadata.version('avibe-os') == OLD_VERSION
snapshot = asyncio.run(SQLiteTranscriptStore(get_cached_sqlite_engine()).load_for_run('ses_main'))
assert sum(is_conversation_reset(row) for row in snapshot.entries) == 1
loaded = repr([r.message for r in snapshot.entries])
assert all(tag in loaded for tag in LIVE) and not any(tag in loaded for tag in DROPPED)
'''


def rows(db, sql):
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        return conn.execute(sql, (SID,)).fetchall()


def history(db):
    return {(table, *row) for table in ('messages', 'agent_events') for row in rows(db,
        f'SELECT id,context_seq,content_json,metadata_json FROM {table} WHERE session_id=? AND context_seq IS NOT NULL')}


def reset_receipt(db, before):
    # A fifth row alone does not establish a reset. Check the committed cut and the exact
    # original records independently, including when a later browser assertion fails.
    cuts = rows(db, '''SELECT context_seq, json_extract(content_json, '$.mode'),
        json_extract(content_json, '$.first_kept_seq'), json_extract(content_json, '$.summary')
        FROM agent_events WHERE session_id=? AND event_type='context_compaction' ''')
    head = max(row[2] for row in before) + 1
    cut = cuts == [(head, 'dropped', head, '')]
    after = history(db)
    preserved = before <= after
    mark('reset-storage', cuts=len(cuts), exact_cut=cut, original_rows=len(before),
         preserved=preserved, added_rows=len(after - before))
    return cut and preserved and len(after) == len(before) + 1


def completed(db):
    return len(rows(db, "SELECT id FROM session_turns WHERE session_id=? AND state='terminal' AND terminal_outcome='completed'"))


def check_completion(db, api, question, answer):
    # A Web partner speaks by send. Its model's final block is private, unlike a failure notice.
    # Verify the exact last response together with its own accepted, completed Turn, not a bubble.
    records = rows(db, '''SELECT m.type, m.content_text, m.content_json, t.terminal_evidence_json
        FROM messages m JOIN session_turns t ON t.session_id=m.session_id
          AND t.id=json_extract(m.metadata_json, '$.turn_id')
        WHERE m.session_id=? AND m.context_seq IS NOT NULL AND m.author='agent' AND m.source='agent'
          AND t.start_receipt_outcome='accepted' AND t.state='terminal' AND t.terminal_outcome='completed'
        ORDER BY m.context_seq DESC LIMIT 1''')
    assert len(records) == 1
    kind, display, raw, evidence = records[0]
    msg = json.loads(raw)['model']['message']
    private = json.loads(evidence).get('speaks_by_send') is True
    exact = [(b['type'], b.get('text')) for b in msg['content']] == [('text', answer)]
    page = api.rows()
    questions = sum(r.get('type') == 'user' and r.get('text') == question for r in page)
    exposed = sum(answer in (r.get('text') or '') for r in page)
    mark('completion', exact=exact, private=private, hidden=kind == 'assistant' and not display,
         question_rows=questions, exposed=exposed)
    assert exact and msg['role'] == 'assistant' and msg['stop_reason'] == 'stop'
    assert private and kind == 'assistant' and not display and exposed == 0
    assert questions == 1


def check_reminder(db, api, first, last):
    # The first final, private harness line and second final must be consecutive within one Turn.
    records = rows(db, '''SELECT id, context_seq, author, author_name, content_text, content_json,
        json_extract(metadata_json, '$.turn_id') FROM messages WHERE session_id=? AND context_seq IS NOT NULL
        ORDER BY context_seq DESC LIMIT 3''')
    end, line, initial = records
    assert initial[6] and initial[6] == line[6] == end[6]
    assert initial[1] + 1 == line[1] == end[1] - 1
    assert line[2:4] == ('harness', 'closing_net') and line[4]
    shown = api.rows()
    assert not any(r['id'] == line[0] or first in (r.get('text') or '') for r in shown)
    for record, answer in ((initial, first), (end, last)):
        message = json.loads(record[5])['model']['message']
        assert record[2] == 'agent' and not record[4] and message['stop_reason'] == 'stop'
        assert [b.get('text') for b in message['content']] == [answer]
    mark('private-reminder', one_turn=True, first_seq=initial[1], hidden=True)
    return initial[0]


def run(args, home, model, case):
    # Select this checkout's test package, not an unrelated dependency's top-level tests.
    # Leave product imports in wheel mode to site-packages. Child processes have their own path below.
    sys.path.insert(0, str(ROOT))
    import tests
    assert Path(tests.__file__).resolve() == ROOT / 'tests' / '__init__.py'
    if args.mode == 'wheel':
        sys.path.pop(0)
        sys.path.append(str(ROOT))
    from tests.e2e.drivers import browser_main_flow_harness as smoke
    smoke.REPO_ROOT = ROOT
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

    def stop_for_hop():
        processes = tuple(inst._processes)
        inst.stop()
        assert len(processes) == 2 and all(p.poll() is not None for p in processes)
        # Require the new controller to create its own dispatch socket in the same synthetic home.
        inst._sock_dir = tempfile.TemporaryDirectory(prefix='reset-hop-')
        inst.dispatch_socket_path = Path(inst._sock_dir.name) / 'd.sock'

    def boot(hop):
        current = hop in ('upgrade', 'reopen')
        python = sys.executable if current else args.old_python
        source = current and args.mode == 'source'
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

        version = NEW_VERSION if current else OLD_VERSION
        if not source:
            child('wheel-origin', 'import core, storage, vibe, importlib.metadata, sys, pathlib\n'
                  f'assert importlib.metadata.version("avibe-os") == {version!r}\n'
                  'assert all(pathlib.Path(m.__file__).is_relative_to(sys.prefix) for m in (core, storage, vibe))')
        if hop == 'start':
            child('stage-engine', 'from vibe.model_hub_runtime.installer import EngineRuntimeManager; EngineRuntimeManager().ensure()', stage_engine=True)
            child('seed-partner', f'MODEL={MODEL!r}\n' + SEED)
        mark('start-services', source=source, hop=hop, version='source' if source else version)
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
        if hop == 'rollback':
            child('cold-old-reader', f'OLD_VERSION={OLD_VERSION!r}\nLIVE={LIVE!r}\nDROPPED={DROPPED!r}\n' + CHECK_OLD)
        elif hop == 'start':
            mark('configure-standin')
            api.configure(endpoint)
        return api

    def advance(phase, expected):
        with model.lock:
            mark('requests', phase=model.phase, posts=len(model.posts), chat=len(model.seen),
                 context_rows=len(history(db)), completed=completed(db))
            assert model.seen == expected
            for at, labels in model.posts:
                assert 'failed' not in labels
                if at == 'unreadable':
                    assert not labels
                if at in ('fresh', 'rollback', 'done'):
                    assert set(labels) <= {'fresh', 'fresh-first', 'fresh-end', 'back'}
            model.phase = phase

    try:
        api = boot('start')
        advance('seed', [])
        mark('seed-settled-tool')
        api.send(OLD)
        wait('first completed Turn', lambda: completed(db) == 1)
        expected = [({OLD}, True, False), ({OLD, READ_ID, FIXTURE}, False, True)]
        advance('prepare', expected)
        check_completion(db, api, OLD, SEED_ANSWER)
        original = history(db)
        assert len(original) == 4
        seed_ids = [r['id'] for r in api.rows()]
        stop_for_hop()
        if case == 'before-reminder':
            # Exercise the additional completion proof, not merely the previous writer's last answer.
            api = boot('upgrade')
            assert history(db) == original
            mark('seed-private-reminder')
            api.send(EXTRA)
            wait('completed reminder Turn', lambda: completed(db) == 2)
            start = {OLD, READ_ID, FIXTURE, SEED_ANSWER, EXTRA}
            expected.extend([(start, False, True), (start | {LOST}, False, True)])
            advance('unreadable', expected)
            check_completion(db, api, EXTRA, RETURNED)
            damaged = check_reminder(db, api, LOST, RETURNED)
            assert original <= history(db) and len(history(db)) == 8
            seed_ids = [r['id'] for r in api.rows()]
            stop_for_hop()
        else:
            advance('unreadable', expected)
        prior = completed(db)
        mark('damage-offline', case=case)
        with closing(sqlite3.connect(db)) as conn, conn:
            if case == 'before-reminder':
                changed = conn.execute("UPDATE messages SET content_json=json_set(content_json,'$.model.version',999) "
                    "WHERE session_id=? AND id=? AND author='agent' AND context_seq IS NOT NULL", (SID, damaged))
            else:
                changed = conn.execute("UPDATE agent_events SET content_json=json_set(content_json,'$.version',999) "
                    "WHERE session_id=? AND event_type='tool_result' AND context_seq IS NOT NULL", (SID,))
            assert changed.rowcount == 1
        before = history(db)
        api = boot('reopen' if case == 'before-reminder' else 'upgrade')
        assert [r['id'] for r in api.rows()][:len(seed_ids)] == seed_ids
        assert before == history(db) and not api.notices('backend_failure')
        mark('fail-one-turn')
        api.send(FAILED)
        wait('failure notice', lambda: api.notices('backend_failure'))
        wait('failure settled', lambda: not rows(db, "SELECT id FROM session_turns WHERE session_id=? AND state!='terminal'"))
        notices = api.notices('backend_failure')
        assert len(notices) == 1 and notices[0]['metadata']['error_kind'] == 'TranscriptError'
        advance('unreadable', expected)
        assert before == history(db) and not api.notices('conversation_reset')
        mark('browser-confirm')
        result = subprocess.run([sys.executable, str(Path(__file__).with_name('verify_partner_reset_ui.py')),
            '--base-url', api.url, '--session-id', SID, '--lang', 'en'], capture_output=True, timeout=120)
        if result.returncode:
            report_errors(result.stderr.decode(errors='replace'))
            try:
                reset_receipt(db, before)
            except Exception as diagnostic:
                mark('reset-storage-unavailable', kind=type(diagnostic).__name__)
            raise RuntimeError('browser-confirm')
        proof = json.loads(result.stdout)
        assert proof['ok'] and proof['clipboard_isolated'] and not proof['screenshots_saved']
        mark('browser-passed', failure_rows=proof['api_transcript_error_rows'], dividers=proof['api_reset_divider_rows'],
             clipboard=proof['clipboard_stubbed_paths'], captures=0)
        assert reset_receipt(db, before)
        advance('fresh', expected)
        mark('fresh-request')
        api.send(AFTER)
        wait('post-reset answer', lambda: completed(db) == prior + 1)
        expected.extend([({AFTER}, False, False), ({AFTER, FRESH_ANSWER}, False, False)])
        advance('rollback', expected)
        check_completion(db, api, AFTER, FRESH_END)
        check_reminder(db, api, FRESH_ANSWER, FRESH_END)
        assert before <= history(db)
        original_ids = [r['id'] for r in api.rows()]
        stop_for_hop()
        mark('rollback-same-home')
        api = boot('rollback')
        assert [r['id'] for r in api.rows()][:len(original_ids)] == original_ids
        assert len(api.notices('conversation_reset')) == 1 and len(api.notices('backend_failure')) == 1
        assert before <= history(db)
        mark('rollback-send')
        api.send(BACK)
        wait('rollback answer', lambda: completed(db) == prior + 2)
        expected.append(({*LIVE, BACK}, False, False))
        advance('done', expected)
        check_completion(db, api, BACK, BACK_ANSWER)
        assert before <= history(db)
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
    advance('done', expected)
    assert not sandbox.read_egress_audit(), 'unexpected outbound connection'


def report_errors(raw):
    # Never upload a page, environment, transcript, full exception or child log.
    import re
    frames = re.findall(r'File "[^"\n]*/([A-Za-z0-9_.-]+\.py)", line (\d+)', raw)
    kinds = re.findall(r'^([A-Za-z0-9_.]+(?:Error|Exception|Timeout)):', raw, re.MULTILINE)
    tags = re.findall(r'^rc39-reset-ui: stage=([A-Za-z_]+) state=([A-Za-z0-9_:-]+)', raw, re.MULTILINE)
    missing = re.findall(r"No module named '([a-zA-Z0-9_.]+)'", raw)
    mark('frames', trace=frames[-8:], types=kinds[-4:], steps=tags[-1:], missing=missing[-1:])


def walk(args, case):
    mark('case', case=case)
    with tempfile.TemporaryDirectory(prefix='reset-') as folder, ThreadingHTTPServer(('127.0.0.1', 0), Model) as server:
        server.lock = threading.Lock()
        server.phase = 'setup'
        server.posts = []
        server.seen = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            run(args, Path(folder), server, case)
        except BaseException as exc:
            import traceback
            report_errors(traceback.format_exc())
            mark('failed', kind=type(exc).__name__, status=getattr(exc, 'code', None))
            sys.exit(1)
        finally:
            server.shutdown()
            thread.join()
    mark('case-passed', case=case, rollback=OLD_VERSION)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--old-python', required=True)
    parser.add_argument('--mode', choices=('source', 'wheel'), required=True)
    args = parser.parse_args()
    assert os.environ.get('GITHUB_ACTIONS') == 'true' and sys.platform == 'linux' and __debug__
    OLD_VERSION, NEW_VERSION = (os.environ[key].split('-')[1] for key in ('OLD_WHEEL_FILE', 'NEW_WHEEL_FILE'))
    assert OLD_VERSION != NEW_VERSION
    LIVE = (AFTER, FRESH_ANSWER, FRESH_END)
    DROPPED = (OLD, SEED_ANSWER, READ_ID, FIXTURE, EXTRA, LOST, RETURNED, FAILED)
    for damage in ('settled-result', 'before-reminder'):
        walk(args, damage)
    mark('passed', mode=args.mode, start=OLD_VERSION, rollback=OLD_VERSION, clipboard='native and fallback stubbed', masking='no captures')
