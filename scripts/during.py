"""Hosted Linux, installed wheels only: python3 -I during.py RC_PY CANDIDATE_PY MASTER_PY.

A held checkpoint can overwrite a live suffix, or finish against a discarded history.
An adapter-only test can't tell whether the actual Turn owner admitted a steer, the
numbered Session message was delivered, or what the installed Hub sent next.
"""
import contextlib
import errno
import http.cookiejar
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if not (sys.flags.isolated and __debug__ and sys.platform == 'linux'
        and os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('RUNNER_OS') == 'Linux'):
    raise SystemExit('Requires an isolated hosted Linux job')
rc, candidate, master = sys.argv[1:]
assert all(Path(p).is_absolute() for p in (rc, candidate, master))
root = Path(tempfile.mkdtemp(prefix='during-', dir='/tmp'))
home = root / '.avibe'
project = root / 'work'
project.mkdir()
state = home / 'state'
db = state / 'vibe.sqlite'
model = 'claude-memory-lab'
with socket.socket() as sock:
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
base = f'http://127.0.0.1:{port}'


def log(*args):
    print('DURING', *args, flush=True)


def env(py):
    return dict(HOME=str(root), AVIBE_HOME=str(home), AGENT_DEFAULT_CWD=str(project), LANG='C.UTF-8',
                TMPDIR=str(root), PATH=f'{Path(py).parent}:/usr/bin:/bin:/usr/sbin:/sbin',
                AVIBE_WEB_UI_SUPERVISOR='fixture', VIBE_TMUX_RUNTIME_OFFLINE='1',
                AVAULT_STORE='file', AVAULT_HOME=str(root/'ipc-vault'), VIBE_SHOW_RUNTIME_OFFLINE='1',
                VIBE_INSTALL_SKIP_ASKILL='1', VIBE_ASKILL_AUTO_UPDATE='0', PYTHONNOUSERSITE='1',
                NO_PROXY='127.0.0.1,localhost', XDG_CONFIG_HOME=str(root/'config'), XDG_CACHE_HOME=str(root/'cache'),
                XDG_STATE_HOME=str(root/'state'), XDG_DATA_HOME=str(root/'data'), XDG_RUNTIME_DIR=str(root))


def setup():
    cmd = '''
import os, sys
from pathlib import Path
from config import paths
from core.services import settings
from vibe.model_hub_runtime.installer import EngineRuntimeManager
paths.ensure_data_dirs()
cfg = settings.default_config()
cfg.setup_completed = True
cfg.platforms.enabled = []
cfg.platforms.primary = 'avibe'
cfg.ui.setup_host = '127.0.0.1'
cfg.ui.setup_port = int(sys.argv[1])
cfg.ui.open_browser = False
cfg.ui.steer_session_messages = True
cfg.model_hub.enabled = cfg.model_hub.runtime_default_applied = True
cfg.update.auto_update = cfg.update.model_hub_engine_auto_update = False
cfg.update.check_interval_minutes = 0
cfg.save(Path(os.environ['AVIBE_HOME'])/'config/config.json')
manager = EngineRuntimeManager()
manager.ensure()
assert manager.resolve_binary()
from vibe.api import ensure_avault_installed
assert ensure_avault_installed().get('ok')
'''
    run = subprocess.run([rc, '-I', '-c', cmd, str(port)], cwd=project, env=env(rc), capture_output=True, timeout=180)
    if run.returncode:
        log('setup lines', re.findall(rb'File "<string>", line (\d+)', run.stderr))
        raise AssertionError('setup')


class Local(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise RuntimeError('redirect')


def call(path, payload=None, method=None):
    headers = {'Origin': base}
    data = None
    if payload is not None:
        headers.update({'X-Vibe-CSRF-Token': call('/api/csrf-token')['csrf_token'], 'Content-Type': 'application/json'})
        data = json.dumps(payload).encode()
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with client.open(req, timeout=5 if path == '/ready' else 45) as res:
            return json.loads(res.read() or b'{}')
    except urllib.error.HTTPError as exc:
        if path != '/ready':
            try:
                body = json.loads(exc.read())
                code = body.get('code') or body.get('error')
            except (ValueError, AttributeError):
                code = None
            log('http', req.get_method(), path.partition('/api/')[2].partition('/')[0], exc.code,
                code if isinstance(code, str) and re.fullmatch('[a-z_]{2,50}', code) else '-')
        raise


def rows(sql, *args):
    with contextlib.closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=3)) as conn:
        return conn.execute(sql, args).fetchall()


def wait(fn, code, seconds=45):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        assert not lab.errors, 'upstream'
        assert lab.controller.poll() is None, 'controller-exited'
        assert lab.listener.poll() is None, 'api-exited'
        if fn():
            return
        time.sleep(.1)
    raise AssertionError(code)


def no_listener():
    with socket.socket() as probe:
        probe.settimeout(1)
        assert probe.connect_ex(('127.0.0.1', port)) == errno.ECONNREFUSED, 'api-port-not-free'


def stop_owned(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=55)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
            raise AssertionError('shutdown-timeout') from None


@contextlib.contextmanager
def service(py, stage):
    global client
    log('start', stage)
    # An API started by the default watchdog can outlive a controller. Require a new
    # bind from this interpreter, not a ready response from a previous installation.
    no_listener()
    receipt = root / f'{stage}.bind'
    assert not receipt.exists(), 'stale-bind-receipt'
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), Local(),
                                         urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    lab.listener = None
    with (root/f'{stage}.log').open('wb') as out:
        lab.controller = subprocess.Popen([py, '-I', '-m', 'vibe.service_main'], cwd=project, env=env(py), stdout=out,
                                          stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    try:
        command = 'from vibe.ui_server import run_ui_server; import sys; run_ui_server(sys.argv[1], int(sys.argv[2]))'
        with (root/f'{stage}-api.log').open('wb') as out:
            lab.listener = subprocess.Popen([py, '-c', command, '127.0.0.1', str(port)], cwd=project,
                                            env=dict(env(py), AVIBE_UI_BIND_RESULT_PATH=str(receipt)),
                                            stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        wait(lambda: receipt.exists() and receipt.stat().st_size > 0, 'api-bind-receipt', 60)
        assert receipt.read_bytes() == b'listening', 'api-bind-conflict'

        def ready():
            try:
                return call('/ready').get('ready') is True
            except (OSError, ValueError):
                return False

        wait(ready, 'ready', 90)
        inode = db.stat().st_ino
        assert getattr(lab, 'inode', inode) == inode
        lab.inode = inode
        wait(lambda: any(a['backend'] == 'vibey' for a in call('/api/agents')['agents']), 'vibey')

        def healthy():
            return call('/api/models/runtime/status')['runtime']['status']['health'] == 'ok'

        if not healthy():
            call('/api/models/runtime/start', {})
            wait(healthy, 'hub-readiness', 20)
        log('fresh API bound and controller ready', stage)
        yield
        assert lab.controller.poll() is None and lab.listener.poll() is None and not lab.errors, 'service-or-upstream'
    finally:
        for case in lab.cases.values():
            case.release.set()
            case.answer.set()
        try:
            stop_owned(lab.controller)
        finally:
            stop_owned(lab.listener)
        no_listener()
        log('end', stage, 'controller/api exits', lab.controller.returncode, getattr(lab.listener, 'returncode', None),
            'listener closed')


def configure():
    api = '/api/models/agents/vibey/'
    assert not call('/api/models/sources')['sources']
    call('/api/models/sources', dict(kind='api_key', vendor='anthropic', protocol='anthropic',
                                    display_name='Synthetic', base_url=f'http://127.0.0.1:{lab.server_port}',
                                    key=lab.dummy))
    source, = call('/api/models/sources')['sources']
    sid = source['id']
    if call(api+'sources')['agent']['sources']['order'] != [sid]:
        call(api+'sources', {'order': [sid]}, 'PUT')
    catalog = call(api+'models')['agent']['catalog_models']
    item = next((m for m in catalog if m['id'] == model), None)
    if item is None:
        item = next(m for m in call(api+'models/candidates')['candidates']['providers'] if m['id'] == model)
        supplier, = item['suppliers']
        assert (supplier['source_id'], supplier['model_id']) == (sid, model)
    fields = ('id', 'display_name', 'origin', 'models_dev_id', 'context_window', 'max_output_tokens',
              'input_modalities', 'output_modalities', 'supports_tools', 'supports_reasoning', 'reasoning_efforts')
    baseline = [{k: m[k] for k in fields if k in m} for m in catalog]
    add = {k: item[k] for k in fields if k in item}
    add.update(context_window=200000, max_output_tokens=4096, input_modalities=['text', 'image'],
               output_modalities=['text'], supports_tools=True, supports_reasoning=False)
    desired = [m for m in baseline if m['id'] != model] + [add]
    call(api+'models', dict(baseline=baseline, models=desired,
                             expected_suppliers={model: [dict(source_id=sid, model_id=model)]}), 'PUT')
    assert call(api+'chain?model='+model)['chain']['chain'][0]['source_id'] == sid
    project_id = call('/api/projects', {'folder_path': str(project)})['id']

    def session():
        return call('/api/sessions', dict(project_id=project_id, agent_backend='vibey', model=model))['id']

    partner = call('/api/sessions/main')['session']['id']
    assert partner == 'ses_main'
    call('/api/sessions/' + partner, {'model': model}, 'PATCH')
    return session(), session(), session(), partner


MARK = re.compile(r'Z5([a-z]+)_([a-z]+)Z')


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def matches(self):
        return self.headers.get('x-api-key') == lab.dummy or self.headers.get('Authorization') == 'Bearer ' + lab.dummy

    def reply(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.matches():
            return self.reply({}, 403)
        if self.path.split('?')[0] != '/v1/models':
            return self.reply({}, 404)
        self.reply(dict(data=[dict(id=model, type='model', display_name=model, created_at='2026-01-01T00:00:00Z')],
                        has_more=False))

    def do_POST(self):
        try:
            if not self.matches():
                return self.reply({}, 403)
            n = int(self.headers['Content-Length'])
            assert 0 < n < 8 * 1024 * 1024
            req = json.loads(self.rfile.read(n))
            path = self.path.split('?')[0]
            if path == '/v1/messages/count_tokens':
                return self.reply(dict(input_tokens=128))
            if path != '/v1/messages':
                return self.reply({}, 404)
            if not req.get('model') or not req.get('messages'):
                return self.reply(dict(type='error', error=dict(type='invalid_request_error', message='model is required')), 400)
            if req.get('model') != model or not req.get('stream'):
                return self.reply({}, 400)
            # Anthropic continuation bodies contain only the new suffix. Restore precisely the
            # parent named on the wire, never a Session's latest history or the expected labels.
            thread = req.get('thread') or {}
            mode = thread.get('type', 'full')
            messages = req['messages']
            if mode == 'continue':
                parent = lab.parents.pop(thread['previous_message_id'])
                messages = parent + messages
            else:
                assert mode in ('full', 'create') and 'previous_message_id' not in thread
            raw = json.dumps(messages)
            tags = MARK.findall(raw)
            if not tags:
                return self.stream('incidental', 7000)
            name, label = tags[-1]
            case = lab.cases[name]
            tool = hold = None
            usage = 7000
            if '<context-checkpoint-request>' in raw:
                kind = 'finish' if 'edit_fixture' in raw else 'edit'
                case.private.append(kind)
                assert case.private == ['edit', 'finish'][:len(case.private)]
                assert case.tag('seed') in raw and case.tag('freeze') in raw
                assert not any(case.tag(k) in raw for k in ('input', 'steer', 'letter', 'replacement'))
                if kind == 'edit':
                    path = state/'agent_core'/'scratch'/case.sid/'mind.md'
                    tool = dict(path=str(path), edits=[dict(oldText='(none yet: agreements)',
                                                           newText='- Keep the blue umbrella: ' + case.tag('mind'))])
                    reply = ''
                else:
                    assert 'tool_result' in raw
                    reply = '<checkpoint>\n' + case.tag('summary') + '\n' + 'Keep the notes in order. ' * 32 + '\n</checkpoint>'
                    hold = (case.held, case.release)
            else:
                kind = label
                assert label not in ('probe', 'cold') or mode != 'continue', 'stale-parent'
                case.chat.append((label, messages))
                reply = case.tag(label+'ok')
                if label == 'seed':
                    usage = 131000
                elif name == 'live' and label in ('freeze', 'input', 'steer', 'letter'):
                    usage = 165000
                if label == 'input':
                    hold = (case.running, case.answer)
            log('wire', name, kind, n, mode, len(req['messages']), len(messages))
            self.stream(reply, usage, tool, hold, history=messages if mode != 'full' else None)
        except BaseException as exc:
            lab.errors.append(type(exc).__name__)
            log('upstream error', type(exc).__name__, traceback.extract_tb(exc.__traceback__)[-1].lineno)

    def stream(self, reply, usage, tool=None, hold=None, *, history=None):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()

        def frame(event, **fields):
            body = json.dumps(dict(type=event, **fields))
            self.wfile.write(f'event: {event}\ndata: {body}\n\n'.encode())
            self.wfile.flush()

        msg = dict(id='msg_'+secrets.token_hex(8), type='message', role='assistant', model=model, content=[],
                   stop_reason=None, stop_sequence=None, usage=dict(input_tokens=usage, output_tokens=0))
        frame('message_start', message=msg)
        if tool:
            block = dict(type='tool_use', name='edit', id='edit_fixture', input={})
            delta = dict(type='input_json_delta', partial_json=json.dumps(tool))
        else:
            block = dict(type='text', text='')
            delta = dict(type='text_delta', text=reply[:8] if hold else reply)
        frame('content_block_start', index=0, content_block=block)
        frame('content_block_delta', index=0, delta=delta)
        if hold:
            entered, release = hold
            entered.set()
            assert release.wait(120), 'stream-timeout'
            frame('content_block_delta', index=0, delta=dict(type='text_delta', text=reply[8:]))
        frame('content_block_stop', index=0)
        frame('message_delta', delta=dict(stop_reason='tool_use' if tool else 'end_turn', stop_sequence=None),
              usage=dict(output_tokens=210 if reply.startswith('<checkpoint>') else 12))
        if history is not None:
            # Bind only the input actually received plus the response just streamed, including
            # the assistant block omitted from a later delta. A held stream has no parent yet.
            completed = dict(block, input=tool) if tool else dict(block, text=reply)
            lab.parents[msg['id']] = history + [dict(role='assistant', content=[completed])]
        frame('message_stop')


class Case:
    def __init__(self, name, sid):
        self.name, self.sid = name, sid
        self.api = '/api/sessions/' + sid
        self.held, self.release = threading.Event(), threading.Event()
        self.running, self.answer = threading.Event(), threading.Event()
        self.chat, self.private = [], []
        self.expected = []
        lab.cases[name] = self

    def tag(self, key):
        return f'Z5{self.name}_{key}Z'

    def send(self, label, pad=0):
        # Put the seed marker outside even the truncated memo. It must disappear with the folded head.
        content = dict(text='x' * pad + ' ' + self.tag(label), attachments=[])
        result = call(self.api+'/messages', dict(content=content, metadata=dict(client_message_id=secrets.token_hex(16))))
        return result.get('delivery_id') or result['id']

    def done(self, *labels):
        self.expected.extend(labels)
        wait(lambda: rows("SELECT 1 FROM messages WHERE session_id=? AND type='result' AND instr(content_text,?)>0",
                          self.sid, self.tag(labels[-1]+'ok')), 'result-'+labels[-1])
        wait(lambda: not rows("SELECT 1 FROM session_turns WHERE session_id=? AND state!='terminal'", self.sid), 'terminal')
        assert [k for k, _ in self.chat] == self.expected, 'foreground-count'
        return self.chat[-1][1]

    def work(self):
        return {key.split(':')[0]: json.loads(data) for key, data in rows(
            'SELECT key,value_json FROM state_meta WHERE key IN (?,?)',
            'checkpoint_work:'+self.sid, 'checkpoint_owner:'+self.sid)}

    def folds(self):
        return [data for data, in rows("SELECT content_json FROM agent_events WHERE session_id=? "
                                       "AND event_type='context_compaction'", self.sid)]

    def audit(self):
        return [json.loads(data) for data, in rows("SELECT content_json FROM agent_events WHERE session_id=? "
                                                  "AND event_type='fork_turn' AND visibility='audit' "
                                                  "AND json_extract(content_json, '$.background')=1", self.sid)]

    def start(self):
        # 131k reported + ~34k new, above the 200k route's early start, below the usual threshold.
        self.send('seed', 200000)
        self.done('seed')
        self.send('freeze', 136000)
        wait(self.held.is_set, 'private-stream')
        self.done('freeze')
        assert self.private == ['edit', 'finish'] and not self.release.is_set()
        assert not self.folds() and not self.audit()
        work = self.work()
        step = work['checkpoint_work'][1]
        assert work['checkpoint_owner'] and step['base']['session'] == self.sid
        assert step['rounds'] == 1 and not step['complete'] and self.tag('mind') in step['files']['mind.md']

    def finish(self):
        assert not self.release.is_set() and not self.audit()
        self.release.set()
        # A closed socket alone is not completion. Wait for the private receipt, even for retired work.
        wait(self.audit, 'private-receipt')
        receipt, = self.audit()
        assert receipt['purpose'] == 'checkpoint' and receipt['rounds'] == 1
        assert receipt['usage']['output_tokens'] == 222, 'late-answer-not-consumed'
        assert self.private == ['edit', 'finish']
        if self.name == 'live':
            assert receipt['outcome'] == 'completed' and not self.folds()
            step = self.work()['checkpoint_work'][1]
            assert step['complete'] and self.tag('summary') in json.dumps(step['messages'])
        else:
            assert not self.work(), 'retired-work-came-back'

    def retained(self, messages, keys):
        # Exact order, multiplicity and speaker on the actual upstream messages, not a local preview.
        observed = [(msg['role'], name, label) for msg in messages
                    for name, label in MARK.findall(json.dumps(msg['content']))]
        expected = [('assistant' if k.endswith('ok') else 'user', self.name, k) for k in keys]
        # A partial truncation could keep a marker but lose the rest of a long input.
        wire = json.dumps(messages)
        for key, length in [('seed', 200000), ('freeze', 136000)]:
            assert wire.count('x' * length + ' ' + self.tag(key)) == int(key in keys), 'long-input-'+key
        if observed != expected:
            log('unexpected wire markers', observed)
            raise AssertionError('history-'+self.name)

    def letter_text(self, messages):
        # Ignore cache_control placement, but compare every character of the actual delivered
        # input (including the service's provenance header) across publication and restart.
        inputs = []
        for msg in messages:
            if msg['role'] != 'user':
                continue
            body = msg['content']
            if isinstance(body, list):
                body = ''.join(block.get('text', '') for block in body)
            if self.tag('letter') in body:
                inputs.append(body)
        assert len(inputs) == 1, 'letter-count'
        return inputs[0]

    def probe(self, label):
        self.send(label)
        messages = self.done(label)
        prior = ['probe', 'probeok'] if label == 'cold' else []
        if self.name == 'live':
            self.retained(messages, ['mind', 'summary', *self.tail, *prior, label])
            assert self.letter_text(messages) == self.delivered, 'letter-changed'
            fold, = self.folds()
            assert self.tag('summary') in fold and self.tag('mind') in fold
        elif self.name == 'rewrite':
            self.retained(messages, ['replacement', 'seedok', 'freeze', 'freezeok', *prior, label])
            assert not self.folds()
        else:
            self.retained(messages, [*prior, label])
            reset, = self.folds()
            cut = json.loads(reset)
            assert cut['mode'] == 'dropped' and cut['summary'] == '' and not MARK.search(reset)
            assert rows("SELECT context_seq FROM agent_events WHERE session_id=? AND event_type='context_compaction'",
                        self.sid) == [(cut['first_kept_seq'],)]
        assert not self.work() and self.private == ['edit', 'finish'] and len(self.audit()) == 1
        log('verified', self.name, label)


def append_live(case, sender):
    first = case.send('input')
    wait(case.running.is_set, 'foreground-stream')
    steer = case.send('steer')

    def admitted():
        return rows("SELECT d.id,d.turn_id,d.turn_role FROM message_deliveries d JOIN session_turns t ON t.id=d.turn_id "
                    "WHERE d.id IN (?,?) AND d.session_id=? AND d.state='accepted' AND t.state!='terminal' "
                    "ORDER BY d.turn_position", first, steer, case.sid)

    wait(lambda: len(admitted()) == 2, 'steer-not-admitted')
    original, correction = admitted()
    assert original[0] == first and original[2] == 'initial'
    assert correction == (steer, original[1], 'steer')
    case.answer.set()
    before = ['seed', 'seedok']
    case.tail = ['freeze', 'freezeok', 'input', 'inputok', 'steer', 'steerok']
    case.retained(case.done('input', 'steer'), before + case.tail[:-1])
    # Local Session-to-Session delivery, not an external mailbox or a user message imitating a header.
    send = subprocess.run([candidate, '-I', '-m', 'vibe', 'send', case.sid, '--no-reply'],
                          cwd=project, env=dict(env(candidate), AVIBE_SESSION_ID=sender),
                          input=case.tag('letter')+'\n', text=True, capture_output=True, timeout=35)
    assert send.returncode == 0, 'session-send'
    match = re.search(r'Sent as '+re.escape(case.sid)+r'/(\d+)\.', send.stdout)
    assert match, 'numbered-send'
    number = int(match.group(1))
    letter = case.done('letter')
    case.tail += ['letter', 'letterok']
    case.retained(letter, before + case.tail[:-1])
    # Prove who sent which number through the admission and accepted Delivery, independently
    # of how this version formats a Harness line. Never infer delivery from a CLI echo alone.
    delivered = rows('SELECT a.number, a.sender_session_id, a.receiver_session_id, d.state, t.state '
                     'FROM agent_messages a JOIN agent_runs r ON r.id=a.run_id '
                     'JOIN message_deliveries d ON d.id=r.delivery_id AND d.session_id=a.receiver_session_id '
                     'JOIN session_turns t ON t.id=d.turn_id AND t.session_id=d.session_id '
                     'WHERE r.source_kind=? AND r.source_actor=? AND r.session_id=? '
                     'AND instr(coalesce(r.prompt,r.message,\'\'),?)>0',
                     'agent', sender, case.sid, case.tag('letter'))
    case.delivered = case.letter_text(letter)
    prefix = case.delivered.partition(case.tag('letter'))[0]
    log('Session delivery: rows, Harness lines, sender, numbered address, exact short header',
        len(delivered), prefix.count('[Harness:'), sender in prefix, f'{sender}/{number}' in prefix,
        f'[Harness: message from {sender}/{number}]' in prefix)
    assert delivered == [(number, sender, case.sid, 'accepted', 'terminal')], 'letter-provenance'
    assert prefix.count('[Harness:') == 1, 'letter-header'
    assert not case.folds() and not case.work()['checkpoint_work'][1]['complete']
    log('ordinary input, same-Turn steer and numbered Session delivery while held')


def rewrite(case):
    endpoint = case.api+'/context-rewrite/'
    page = call(endpoint+'list', {'query': case.tag('seed')})
    assert page['ok'] and page['save_enabled']
    block, = page['blocks']
    ref = dict(id=block['id'], base_head=page['base_head'])
    parts = call(endpoint+'detail', ref)['parts']
    index, = [i for i, p in enumerate(parts) if p.get('editable') and case.tag('seed') in p['text']]
    change = dict(op='replace', id=block['id'], part=index, text=case.tag('replacement'))
    result = call(endpoint+'save', dict(base_head=page['base_head'], changes=[change]))
    assert result['ok'] and result['context_edited'] and result['saved_point_id']
    assert not case.work() and not case.folds(), 'rewrite-did-not-retire'


def walk():
    with service(rc, 'baseline'):
        live, sender, edit, partner = configure()
    with service(candidate, 'candidate'):
        for name in ('restore-points', 'context-rewrite'):
            path = '/api/settings/experimental/' + name
            call(path, {'enabled': True}, 'PUT')
            assert call(path)['enabled']
        for name, sid in [('live', live), ('rewrite', edit), ('reset', partner)]:
            case = Case(name, sid)
            case.start()
            if name == 'live':
                append_live(case, sender)
            elif name == 'rewrite':
                rewrite(case)
            else:
                result = call(case.api+'/reset', {})
                assert result['ok'] and result['message_id'] and not case.work() and len(case.folds()) == 1
            case.finish()
            case.probe('probe')
    with service(master, 'cold-master'):
        for case in lab.cases.values():
            case.probe('cold')
    assert not lab.errors
    log('PASS 5')


try:
    setup()
    with ThreadingHTTPServer(('127.0.0.1', 0), Model) as lab:
        lab.cases, lab.parents, lab.errors, lab.dummy = {}, {}, [], secrets.token_hex(24)
        threading.Thread(target=lab.serve_forever, daemon=True).start()
        try:
            walk()
        finally:
            lab.shutdown()
except Exception as exc:
    log('failed', type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__) if f.filename == __file__])
    if isinstance(exc, AssertionError) and exc.args and re.fullmatch('[a-z-]{2,60}', str(exc.args[0])):
        log('check', exc.args[0])
    if db.exists():
        log('turns', rows('SELECT state,terminal_outcome,count(*) FROM session_turns GROUP BY 1,2'))
    for path in [*root.glob('*.log'), *(home/'logs').glob('*.log')]:
        content = path.read_text(errors='replace')
        for word in ('ValueError', 'RuntimeError', 'PermissionError', 'ImportError', 'FileNotFoundError', 'Traceback',
                     'AttributeError', 'ConnectionError', 'TypeError', 'KeyError', 'ModuleNotFoundError', 'OSError',
                     'avault_unavailable', 'engine_down', 'credential_unavailable', 'engine_withdrawn',
                     'runtime_unavailable', 'not_ready', 'discovery_failed', 'encryption_failed', 'storage_failed',
                     'Checkpoint hard wait', 'Private checkpoint interrupted', 'Retired checkpoint work'):
            if word in content:
                log('service-log', word, content.count(word))
    sys.exit(1)
