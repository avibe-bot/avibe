"""Hosted Linux backend fixture: installed rc31 seed, candidate, matching master.

Usage outside the checkout: python3 -I wordtime.py ABS_RC31_PY ABS_CANDIDATE_PY ABS_MASTER_PY
The release installers fetch their verified dependencies once; the model is always a
loopback stand-in. Fresh copies of a stopped, entirely synthetic home, same paths.
No patching the service, serializer, clocks, or database. No UI or screen capture.

The adapter tests cannot see a changed wire body after the live switch, or a shared
Hub stall between submitting five partner Turns and receiving their first visible
words. Compare whole POST bodies, and observe transcript events before finals exist.
"""

import contextlib
import hashlib
import http.cookiejar
import json
import math
import os
import secrets
import shutil
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


MODEL = 'claude-memory-lab'
HOST = '127.0.0.1'
CLOCK = time.monotonic_ns
# Threshold 170904 on this 200k route. Grow a 131k usage anchor by ~44k,
# above the synchronous threshold with room for a normal checkpoint.
GROW = 176000
SUMMARY = 'fold-proof'
EDIT = 'keep the blue umbrella'
READ_PROOF = 'standin-read-ok'
MEASURED_WAVES = 3


def log(*facts):
    print('WORDTIME', *facts, flush=True)


class Failure(Exception):
    pass


def check(value, code):
    if not value:
        raise Failure(code)


def diagnostic(where, exc):
    # Neither exception strings from dependencies nor service logs or response
    # bodies are safe to print. Failure messages are fixture-owned literals.
    lines = [f.lineno for f in traceback.extract_tb(exc.__traceback__) if f.filename == __file__]
    log(where, type(exc).__name__, lines, str(exc) if isinstance(exc, Failure) else '-')


def environment(py, *, installing=False):
    result = dict(HOME=str(root), AVIBE_HOME=str(home), AGENT_DEFAULT_CWD=str(project), LANG='C.UTF-8',
                  TZ='UTC', TMPDIR=str(root), PATH=f'{Path(py).parent}:/usr/bin:/bin:/usr/sbin:/sbin',
                  AVAULT_STORE='file', AVAULT_HOME=str(root / 'ipc-vault'), VIBE_SHOW_RUNTIME_OFFLINE='1',
                  AVIBE_WEB_UI_SUPERVISOR='fixture', XDG_RUNTIME_DIR=str(root / 'run'),
                  VIBE_INSTALL_SKIP_ASKILL='1', VIBE_ASKILL_AUTO_UPDATE='0', VIBE_TMUX_RUNTIME_OFFLINE='1',
                  PYTHONNOUSERSITE='1', NO_PROXY='127.0.0.1,localhost,::1', XDG_CONFIG_HOME=str(root / 'config'),
                  XDG_CACHE_HOME=str(root / 'cache'), XDG_STATE_HOME=str(root / 'state'), XDG_DATA_HOME=str(root / 'data'))
    if not installing:
        result.update(VIBE_MODEL_HUB_ENGINE_OFFLINE='1', HTTP_PROXY='http://127.0.0.1:1', HTTPS_PROXY='http://127.0.0.1:1')
    return result


def setup():
    project.mkdir(parents=True)
    (root / 'run').mkdir(mode=0o700)
    (project / 'probe.txt').write_text(READ_PROOF + '\n')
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
cfg.model_hub.enabled = cfg.model_hub.runtime_default_applied = True
cfg.update.auto_update = cfg.update.model_hub_engine_auto_update = False
cfg.update.check_interval_minutes = 0
cfg.include_time_info = False
cfg.save(Path(os.environ['AVIBE_HOME'])/'config/config.json')
manager = EngineRuntimeManager()
manager.ensure()
assert manager.resolve_binary()
from vibe.api import ensure_avault_installed
assert ensure_avault_installed().get('ok')
'''
    result = subprocess.run([old, '-I', '-c', cmd, str(port)], env=environment(old, installing=True),
                            cwd=project, capture_output=True, timeout=240, stdin=subprocess.DEVNULL)
    if result.returncode:
        lines = [int(line.split(b'line ')[1].split(b',')[0]) for line in result.stderr.splitlines()
                 if b'File "<string>", line ' in line and line.split(b'line ')[1].split(b',')[0].isdigit()]
        log('setup lines', lines)
        raise Failure('verified-dependency-setup')


class Local(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise Failure('redirect')


def opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), Local(),
                                       urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def request(client, path, data=None, method=None):
    headers = {'Origin': base}
    raw = None
    if data is not None:
        headers['X-Vibe-CSRF-Token'] = call('/api/csrf-token', client=client)['csrf_token']
        headers['Content-Type'] = 'application/json'
        raw = json.dumps(data).encode()
    return urllib.request.Request(base + path, data=raw, headers=headers, method=method)


def receive(client, req):
    try:
        with client.open(req, timeout=5 if req.selector == '/ready' else 45) as res:
            return json.loads(res.read() or b'{}')
    except urllib.error.HTTPError as exc:
        with exc:
            if req.selector != '/ready':
                log('http', req.get_method(), req.selector.partition('/api/')[2].partition('/')[0], exc.code)
                if exc.code >= 500:
                    # Never emit the error, which may include SQL, arguments, paths or credentials.
                    raw = exc.read(65536).lower()
                    known = ('readonly database', 'disk i/o error', 'database is locked', 'database is malformed',
                             'no such table', 'no such column', 'unable to open database', 'operationalerror',
                             'permission denied', 'is not defined', 'has no attribute', 'unexpected keyword',
                             'cannot import', 'no module named', 'connection refused', 'timed out')
                    log('server error matched classes', [key for key in known if key.encode() in raw])
        raise


def call(path, payload=None, method=None, *, client=None):
    client = client or lab.api
    return receive(client, request(client, path, payload, method))


def rows(sql, *params):
    with contextlib.closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=3)) as conn:
        return conn.execute(sql, params).fetchall()


def journal(sid):
    saved = rows('SELECT value_json FROM state_meta WHERE key=?', 'checkpoint_work:' + sid)
    return json.loads(saved[0][0])[1] if saved else None


def private(sid):
    return bool(rows('SELECT 1 FROM state_meta WHERE key=?', 'checkpoint_owner:' + sid))


def folds(sid):
    return rows("SELECT content_json FROM agent_events WHERE session_id=? AND event_type='context_compaction'", sid)


def check_fold(sid):
    found = folds(sid)
    check(len(found) == 1 and EDIT in found[0][0] and SUMMARY in found[0][0], 'one-complete-fold')
    check(not journal(sid) and not private(sid), 'retired-work')


def audit(sid):
    return rows("SELECT count(*) FROM agent_events WHERE session_id=? AND visibility='audit' "
                "AND json_extract(content_json,'$.background')=1", sid)[0][0]


def wait(predicate, code, timeout=45):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        check(not lab.failed.is_set(), 'observer-failed')
        check(lab.proc.poll() is None, 'service-exited')
        check(lab.listener.poll() is None, 'api-exited')
        if predicate():
            return
        time.sleep(.025)
    raise Failure(code)


def ready():
    try:
        return call('/ready').get('ready') is True
    except (OSError, ValueError):
        time.sleep(.2)
        return False


def healthy():
    runtime = call('/api/models/runtime/status')['runtime']
    detail = runtime['status']
    return runtime['enabled'] and detail['health'] == 'ok' and detail.get('verified') and detail.get('listening')


def ignore_special(directory, names):
    return [name for name in names if (Path(directory) / name).is_socket() or (Path(directory) / name).is_fifo()]


def stop_owned(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=55)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
            raise Failure('shutdown-timeout') from None


def check_no_listener():
    with socket.socket() as sock:
        sock.settimeout(1)
        check(sock.connect_ex((HOST, port)) != 0, 'previous-api-still-listening')


@contextlib.contextmanager
def service(py, stage, *, seed=False):
    log('start', stage)
    # The controller and HTTP API are independent installed processes. Do not
    # copy or replace a home under a live listener with pooled SQLite handles.
    check_no_listener()
    if not seed:
        if root.exists():
            shutil.rmtree(root)
        shutil.copytree(snapshot, root, symlinks=True, ignore=ignore_special)
    check(not flag.exists(), 'dirty-marker')
    lab.api, lab.active, lab.capture = opener(), {}, None
    lab.parents, lab.parent_lock, lab.continuations = {}, threading.Lock(), 0
    lab.closing = threading.Event()
    lab.events = None
    lab.listener = None
    receipt = root.parent / (stage + '.bind')
    check(not receipt.exists(), 'stale-bind-receipt')
    proc = lab.proc = subprocess.Popen([py, '-I', '-m', 'vibe.service_main'], cwd=project, env=environment(py),
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        # Same installed API entry point as runtime.ui_server_argv. The fresh
        # bind receipt is written only once this process owns the listener.
        command = 'from vibe.ui_server import run_ui_server; import sys; run_ui_server(sys.argv[1], int(sys.argv[2]))'
        lab.listener = subprocess.Popen([py, '-c', command, HOST, str(port)], cwd=project,
                                        env=dict(environment(py), AVIBE_UI_BIND_RESULT_PATH=str(receipt)),
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait(lambda: receipt.exists() and receipt.stat().st_size > 0, 'api-bind-receipt', 60)
        check(receipt.read_bytes() == b'listening', 'api-bind-conflict')
        wait(ready, 'ready', 90)
        inode = db.stat().st_ino
        log('fresh API bound; controller ready; SQLite session count', rows('SELECT count(*) FROM agent_sessions')[0][0])
        wait(lambda: any(a['backend'] == 'vibey' for a in call('/api/agents')['agents']), 'vibey')
        check(db.stat().st_ino == inode, 'database-replaced-while-serving')
        if not healthy():
            call('/api/models/runtime/start', {})
            wait(healthy, 'hub-readiness', 30)
        if not seed:
            source, = call('/api/models/sources')['sources']
            check(source['id'] == lab.source, 'different-source')
        yield
        check(proc.poll() is None and lab.listener.poll() is None and not lab.failed.is_set(), 'service-or-observer')
    except Exception:
        # Only fixture state and counts, never headers, text, IDs or logs.
        turns = list(lab.active.values())
        log('failure counts: submitted/held/word/visible/final/total-model-requests',
            len(turns), sum(t.entered.is_set() for t in turns), sum(bool(t.arrived) for t in turns),
            sum(bool(t.word) for t in turns), sum(bool(t.final_sent) for t in turns),
            sum(len(t.kinds) for t in turns))
        raise
    finally:
        lab.closing.set()
        for turn in list(lab.active.values()):
            turn.release.set()
            turn.visible.set()
        try:
            stop_owned(proc)
        finally:
            stop_owned(lab.listener)
        check_no_listener()
        if lab.events:
            lab.events.join(timeout=5)
            check(not lab.events.is_alive(), 'stream-shutdown')
        log('end', stage, 'controller/api exits', proc.returncode, getattr(lab.listener, 'returncode', None),
            'listener closed; resolved continuations', lab.continuations)
    check(not lab.failed.is_set(), 'observer-shutdown')


def configure():
    api = '/api/models/agents/vibey/'
    check(not call('/api/models/sources')['sources'], 'nonempty-source-list')
    call('/api/models/sources', dict(kind='api_key', vendor='anthropic', protocol='anthropic',
                                    display_name='Synthetic', base_url=f'http://{HOST}:{lab.server_port}', key=lab.dummy))
    source, = call('/api/models/sources')['sources']
    sid = lab.source = source['id']
    if call(api + 'sources')['agent']['sources']['order'] != [sid]:
        call(api + 'sources', {'order': [sid]}, 'PUT')
    catalog = call(api + 'models')['agent']['catalog_models']
    item = next((m for m in catalog if m['id'] == MODEL), None)
    if item is None:
        item = next(m for m in call(api + 'models/candidates')['candidates']['providers'] if m['id'] == MODEL)
        supplier, = item['suppliers']
        check((supplier['source_id'], supplier['model_id']) == (sid, MODEL), 'supplier')
    fields = ('id', 'display_name', 'origin', 'models_dev_id', 'context_window', 'max_output_tokens',
              'input_modalities', 'output_modalities', 'supports_tools', 'supports_reasoning', 'reasoning_efforts')
    original = [{k: m[k] for k in fields if k in m} for m in catalog]
    add = {k: item[k] for k in fields if k in item}
    add.update(context_window=200000, max_output_tokens=4096, input_modalities=['text', 'image'],
               output_modalities=['text'], supports_tools=True, supports_reasoning=False)
    desired = [m for m in original if m['id'] != MODEL] + [add]
    call(api + 'models', dict(baseline=original, models=desired,
                              expected_suppliers={MODEL: [dict(source_id=sid, model_id=MODEL)]}), 'PUT')
    check(call(api + 'chain?model=' + MODEL)['chain']['chain'][0]['source_id'] == sid, 'chain')
    project_id = call('/api/projects', {'folder_path': str(project)})['id']
    lab.cases = [call('/api/sessions', dict(project_id=project_id, agent_backend='vibey', model=MODEL))['id']
                 for _ in range(3)]
    call('/api/bots')
    partners = []
    for name in ('amber', 'birch', 'cedar', 'dune', 'elm', 'fjord', 'grove', 'hill'):
        bot = call('/api/bots', dict(display_name=name.title(), handle=name, model=MODEL))['bot']
        partners.append(bot['session_id'])
    check(len(set(partners)) == 8, 'partner-count')
    lab.busy, lab.readers = partners[:3], partners[3:]


@dataclass
class Turn:
    sid: str
    label: str
    pad: int = 0
    usage: int = 7000
    hold: bool = False
    timed: bool = False
    retired: bool = False
    kinds: list = field(default_factory=list)
    saved: bool = False
    owner: bool = False
    carried: bool = False
    entered: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    left: threading.Event = field(default_factory=threading.Event)
    visible: threading.Event = field(default_factory=threading.Event)
    start: int = 0
    arrived: int = 0
    word: int = 0
    final_sent: int = 0

    @property
    def tag(self):
        return 'WORDLAB' + self.label + 'Z'

    @property
    def answer(self):
        return 'finished-' + self.label + '-done'

    @property
    def prose(self):
        # Six nonempty lines cross the ordinary transcript-visible interim threshold.
        return 'Beginning' + self.label + '\nChecking\nCounting\nReading\nComparing\nReviewing'

    def settled(self):
        return bool(rows("SELECT 1 FROM messages WHERE session_id=? AND type='result' AND content_text LIKE ?",
                         self.sid, '%' + self.answer + '%')) and not rows(
            "SELECT 1 FROM session_turns WHERE session_id=? AND state!='terminal'", self.sid)

    def prepare(self):
        client = opener()
        ident = hashlib.sha256(self.tag.encode()).hexdigest()[:32]
        data = dict(content=dict(text=self.tag + ' ' + 'x' * self.pad, attachments=[]),
                    metadata=dict(client_message_id=ident))
        req = request(client, f'/api/sessions/{self.sid}/messages', data)
        lab.active[self.sid] = self
        return client, req


def submit(group):
    # Independent cookie jars. Fetch CSRF and encode inputs before the clock;
    # include the POST, dispatch and delivery to an already subscribed client.
    jobs = [(t, *t.prepare()) for t in group]
    barrier = threading.Barrier(len(jobs), timeout=10)

    def post(job):
        t, client, req = job
        barrier.wait()
        t.start = CLOCK()
        receive(client, req)

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        list(pool.map(post, jobs))


def finish(group):
    wait(lambda: all(t.settled() for t in group), 'terminal-answer', 60)


def ordinary(t):
    submit([t])
    finish([t])
    check(t.kinds == ['answer'], 'unexpected-checkpoint')
    return t


class Server(ThreadingHTTPServer):
    request_queue_size = 64

    def handle_error(self, request, client_address):
        self.failed.set()
        log('upstream socket error')


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def valid(self):
        return self.headers.get('x-api-key') == lab.dummy or self.headers.get('Authorization') == 'Bearer ' + lab.dummy

    def reply(self, obj, status=200):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.valid():
            return self.reply({}, 403)
        if self.path.split('?')[0] != '/v1/models':
            return self.reply({}, 404)
        self.reply(dict(data=[dict(id=MODEL, type='model', display_name=MODEL, created_at='2026-01-01T00:00:00Z')],
                        has_more=False))

    def do_POST(self):
        try:
            self.process()
        except Exception as exc:
            diagnostic('upstream', exc)
            lab.failed.set()

    def process(self):
        n = int(self.headers['Content-Length'])
        check(0 < n < 8 * 1024 * 1024, 'request-size')
        raw = self.rfile.read(n)
        arrived = CLOCK()
        path = self.path.split('?')[0]
        if lab.capture is not None:
            # Record before decoding, routing, or filtering: no rebuilt JSON, no
            # ignored fields, no equivalent-text comparison, no discarded retry.
            lab.capture.append((path, raw))
        if not self.valid():
            return self.reply({}, 403)
        if path == '/v1/messages/count_tokens':
            return self.reply(dict(input_tokens=128))
        if path != '/v1/messages' and not lab.active and lab.capture is None:
            return self.reply({}, 404)
        check(path == '/v1/messages', 'unexpected-endpoint')
        req = json.loads(raw)
        if not req.get('model') or not req.get('messages'):
            check(lab.capture is None, 'probe-in-comparison')
            return self.reply(dict(type='error', error=dict(type='invalid_request_error', message='model is required')), 400)
        if not lab.active and lab.capture is None:
            # A connection probe before any Turn is registered is not a chat.
            if req['model'] != MODEL or not req.get('stream'):
                return self.reply({}, 400)
            return self.stream(Turn('', 'probe'), 'answer', 'available', None)
        check(req['model'] == MODEL and req.get('stream'), 'wrong-model-or-mode')
        messages = req['messages']
        thread = req.get('thread', {}).get('type')
        check(thread in (None, 'create', 'continue'), 'unexpected-thread')
        parent_sid = None
        if thread == 'continue':
            # The upstream receives just a suffix, often a lone tool result.
            # Follow only the named single-use reply from this service run.
            # This effective history is for attribution and tool checks only;
            # lab.capture above still holds the exact POST including its ID.
            previous = req['thread']['previous_message_id']
            with lab.parent_lock:
                parent = lab.parents.pop(previous, None)
                check(parent is not None, 'unknown-or-reused-parent')
                lab.continuations += 1
            parent_sid, prefix = parent
            messages = [*prefix, *messages]
        text = json.dumps(messages, ensure_ascii=False)
        matches = [turn for turn in lab.active.copy().values() if turn.tag in text]
        if len(matches) != 1:
            log('attribution: thread, suffix size, effective size, matches', thread, len(req['messages']),
                len(messages), len(matches))
            raise Failure('unattributed-request')
        turn, = matches
        check(parent_sid is None or parent_sid == turn.sid, 'cross-session-parent')
        fork = '<context-checkpoint-request>' in text
        last = messages[-1]['content']
        results = [b for b in last if b.get('type') == 'tool_result'] if isinstance(last, list) else []
        tool = None
        words = None
        if fork:
            path = state / 'agent_core' / 'scratch' / turn.sid / 'mind.md'
            if not results:
                kind = 'edit'
                check('(none yet: agreements)' in path.read_text(), 'scratch-not-fresh')
                edit = dict(oldText='(none yet: agreements)', newText='- ' + EDIT)
                tool = ('edit', dict(path=str(path), edits=[edit]))
            else:
                kind = 'summary'
                check(len(results) == 1 and results[0]['tool_use_id'] == 'edit_' + turn.label
                      and not results[0].get('is_error'), 'wrong-edit-result')
                step = journal(turn.sid)
                turn.saved = step is not None
                if turn.saved:
                    check(step['rounds'] == 1 and not step['complete'] and EDIT in step['files']['mind.md'],
                          'invalid-saved-edit')
                turn.owner = private(turn.sid)
                words = '<checkpoint>\n' + SUMMARY + '\n' + 'Keep the notes in order. ' * 32 + '\n</checkpoint>'
        elif turn.timed and not results:
            kind = 'word'
            turn.arrived = arrived
            words = turn.prose
            tool = ('read', dict(path=str(project / 'probe.txt')))
        else:
            kind = 'answer'
            turn.carried = SUMMARY in text
            if turn.timed:
                check(len(results) == 1 and results[0]['tool_use_id'] == 'read_' + turn.label
                      and not results[0].get('is_error') and READ_PROOF in json.dumps(results), 'wrong-read-result')
                # The first word must be visible before this response even exists.
                check(turn.visible.wait(30), 'no-visible-interim')
                turn.final_sent = CLOCK()
            words = turn.answer
        check(kind not in turn.kinds, 'extra-model-call')
        turn.kinds.append(kind)
        try:
            self.stream(turn, kind, words, tool, messages if thread else None)
        except (ConnectionResetError, BrokenPipeError):
            if not (kind == 'summary' and turn.retired):
                raise
        finally:
            if kind == 'summary':
                turn.left.set()

    def stream(self, turn, kind, words, tool, history=None):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()

        def frame(event, **fields):
            body = json.dumps(dict(type=event, **fields))
            self.wfile.write(f'event: {event}\ndata: {body}\n\n'.encode())
            self.wfile.flush()

        msg = dict(id='msg_' + turn.label + '_' + kind, type='message', role='assistant', model=MODEL, content=[],
                   stop_reason=None, stop_sequence=None, usage=dict(input_tokens=turn.usage, output_tokens=0))
        content = []
        frame('message_start', message=msg)
        if words:
            content.append(dict(type='text', text=words))
            frame('content_block_start', index=0, content_block=dict(type='text', text=''))
            frame('content_block_delta', index=0, delta=dict(type='text_delta', text=words))
            if kind == 'summary' and turn.hold:
                turn.entered.set()
                check(turn.release.wait(120), 'held-checkpoint-expired')
            frame('content_block_stop', index=0)
        if tool:
            name, args = tool
            index = int(bool(words))
            block = dict(type='tool_use', name=name, id=name + '_' + turn.label, input={})
            content.append({**block, 'input': args})
            frame('content_block_start', index=index, content_block=block)
            frame('content_block_delta', index=index, delta=dict(type='input_json_delta', partial_json=json.dumps(args)))
            frame('content_block_stop', index=index)
        frame('message_delta', delta=dict(stop_reason='tool_use' if tool else 'end_turn', stop_sequence=None),
              usage=dict(output_tokens=12))
        if history is not None and not turn.retired:
            with lab.parent_lock:
                check(msg['id'] not in lab.parents, 'duplicate-parent')
                lab.parents[msg['id']] = (turn.sid, [*history, dict(role='assistant', content=content)])
        frame('message_stop')


def seed_home():
    with service(old, 'rc31', seed=True):
        configure()
        ordinary(Turn(lab.cases[0], 'committed'))
        for i, sid in enumerate(lab.cases[1:] + lab.busy):
            ordinary(Turn(sid, f'history{i}', pad=200000, usage=131000))
    root.rename(snapshot)
    log('seeded stopped home; 8 partner Sessions, 3 project Sessions, 1 Source')


def sequence(sid, expect_saved):
    check(bool(rows("SELECT 1 FROM messages WHERE session_id=? AND type='result' AND content_text LIKE ?",
                    sid, '%finished-committed-done%')), 'committed-history')
    lab.capture = []
    ordinary(Turn(sid, 'grow', pad=200000, usage=131000))
    turn = Turn(sid, 'condense', pad=GROW)
    submit([turn])
    finish([turn])
    check(turn.kinds == ['edit', 'summary', 'answer'] and turn.carried, 'synchronous-order')
    check(turn.saved == expect_saved and not turn.owner, 'step-saving')
    check_fold(sid)
    check(ordinary(Turn(sid, 'after')).carried, 'fold-not-replayed')
    observed, lab.capture = lab.capture, None
    check(sum(path == '/v1/messages' for path, _ in observed) == 5, 'missing-request')
    log('synchronous bodies', [len(raw) for _, raw in observed], 'recoverable edit during fold', turn.saved)
    return observed


def compare(left, right, label):
    same = left == right
    log('whole ordered POSTs vs', label, 'equal', same, 'counts', len(left), len(right))
    if not same:
        for i, ((a_path, a), (b_path, b)) in enumerate(zip(left, right)):
            if a_path != b_path or a != b:
                first = next((n for n, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
                fields = ('model', 'messages', 'tools', 'system', 'max_tokens', 'stream')
                aa, bb = json.loads(a), json.loads(b)
                log('unequal POST index, offset, lengths, different known fields', i, first, len(a), len(b),
                    [k for k in fields if aa.get(k) != bb.get(k)])
    return same


def held(group, background):
    submit(group)
    wait(lambda: all(t.entered.is_set() for t in group), 'not-all-held')
    if background:
        finish(group)
    verify_holds(group, background)
    log('checkpoint streams concurrently held', len(group), 'private', background,
        'trigger replies already terminal', sum(t.settled() for t in group))


def verify_holds(group, background):
    for t in group:
        check(t.entered.is_set() and not t.left.is_set() and not t.release.is_set(), 'hold-lost')
        check(t.saved and t.owner == background and private(t.sid) == background, 'wrong-lane')
        check(not folds(t.sid) and not journal(t.sid)['complete'], 'premature-fold')
        check(t.settled() == background and not t.carried, 'foreground-status')
        check(t.kinds.count('answer') == int(background), 'answer-order')


def release(group, background):
    for t in group:
        t.release.set()
    wait(lambda: all(t.left.is_set() for t in group), 'upstream-release')
    if background:
        wait(lambda: all((journal(t.sid) or {}).get('complete') for t in group), 'private-completion')
        for t in group:
            check(not folds(t.sid) and audit(t.sid) > 0, 'missing-private-audit')
            check(ordinary(Turn(t.sid, t.label + 'publish')).carried, 'missing-publication')
    else:
        finish(group)
        check(all(t.carried and t.kinds == ['edit', 'summary', 'answer'] for t in group), 'control-order')
    for t in group:
        check_fold(t.sid)


def row_three():
    same, live, back = lab.cases
    with service(master, 'master-default'):
        default = sequence(same, True)
    with service(master, 'master-off'):
        flag.touch(exist_ok=False)
        disabled = sequence(same, False)
    with service(candidate, 'candidate-live'):
        inode = db.stat().st_ino
        old_work = Turn(live, 'active', pad=GROW, usage=175000, hold=True)
        held([old_work], True)
        old_work.retired = True
        flag.touch(exist_ok=False)
        # The private response still lacks its terminal frames. The very next
        # Turn must not wait for them or recover the old accepted tool round.
        fresh = Turn(live, 'fresh')
        try:
            submit([fresh])
            finish([fresh])
            check(fresh.kinds == ['edit', 'summary', 'answer'] and fresh.carried, 'did-not-start-fresh')
            check_fold(live)
        finally:
            old_work.release.set()
        wait(old_work.left.is_set, 'retired-upstream')
        log('live marker while private reply held; next Turn fresh edit, synchronous fold, answer')
        observed = sequence(same, False)
        equal_off = compare(observed, disabled, 'master-off')
        equal_default = compare(observed, default, 'master-default')
        flag.unlink()
        restored = Turn(back, 'restored', pad=GROW, hold=True)
        held([restored], True)
        release([restored], True)
        check_fold(live)
        check(db.stat().st_ino == inode and lab.proc.poll() is None, 'service-replaced')
        log('marker removed same service; next Turn private again; saved step, late publication verified')
    return equal_off and equal_default


def listen():
    connected = threading.Event()
    closing = lab.closing

    def read_events():
        try:
            api = opener()
            with api.open(request(api, '/api/events'), timeout=60) as res:
                check(res.headers.get_content_type() == 'text/event-stream', 'not-events')
                data = []
                remaining = (MEASURED_WAVES + 1) * len(lab.readers)
                while remaining:
                    line = res.readline()
                    if not line:
                        raise Failure('event-eof')
                    if closing.is_set():
                        return
                    if line.startswith(b': stream connected'):
                        connected.set()
                    if line.startswith(b'data:'):
                        data.append(line[5:].strip())
                    if line.strip() or not data:
                        continue
                    at = CLOCK()
                    event = json.loads(b'\n'.join(data))
                    data.clear()
                    if event.get('type') not in ('message.new', 'message.updated'):
                        continue
                    msg = event.get('data') or {}
                    turn = lab.active.get(msg.get('session_id'))
                    if not turn or not turn.timed or turn.visible.is_set():
                        continue
                    if msg.get('type') == 'interim' and msg.get('text', '').strip() == turn.prose:
                        turn.word = at
                        turn.visible.set()
                        remaining -= 1
        except Exception as exc:
            if not closing.is_set():
                diagnostic('event-stream', exc)
                lab.failed.set()

    lab.events = threading.Thread(target=read_events, daemon=True)
    lab.events.start()
    wait(connected.is_set, 'event-handshake')


def wave(block, arm, number):
    group = [Turn(sid, f'wave{number}person{i}', timed=True) for i, sid in enumerate(lab.readers)]
    submit(group)
    wait(lambda: all(t.visible.is_set() for t in group), 'first-word', 30)
    finish(group)
    check(max(t.start for t in group) < min(t.word for t in group), 'nonoverlapping-turns')
    for t in group:
        check(t.kinds == ['word', 'answer'] and t.start < t.arrived < t.word < t.final_sent, 'first-word-order')
    samples = [(t.word - t.start) / 1e6 for t in group]
    skew = (max(t.start for t in group) - min(t.start for t in group)) / 1e6
    log('wave', block, arm, number, 'submit-skew-ms', round(skew, 3), 'submit-to-interim-ms',
        [round(v, 3) for v in samples])
    return samples


def distribution(values):
    return {key: round(value, 3) for key, value in dict(n=len(values), min=min(values),
            median=statistics.median(values), mean=statistics.mean(values), sd=statistics.stdev(values),
            p95=sorted(values)[math.ceil(.95 * len(values)) - 1], max=max(values)).items()}


def row_four():
    # Balanced order: every arm runs once in every position and follows every
    # other arm once. Never run competing builds simultaneously on the host.
    arms = {'A': (candidate, True), 'B': (master, True), 'C': (candidate, False), 'D': (master, False)}
    samples = {key: [] for key in arms}
    log('A candidate three private holds; B master three synchronous holds; C candidate idle; D master idle')
    log('one warm-up wave 0 (reported separately), three measured waves per fresh home, five partners each')
    for block, order in enumerate(('ABDC', 'BCAD', 'CDBA', 'DACB'), 1):
        for arm in order:
            py, loaded = arms[arm]
            with service(py, f'block-{block}-{arm}'):
                group = []
                if loaded:
                    group = [Turn(sid, f'busy{i}', pad=GROW, hold=True) for i, sid in enumerate(lab.busy)]
                    held(group, py == candidate)
                listen()
                wave(block, arm, 0)
                batch = []
                for number in range(1, MEASURED_WAVES + 1):
                    batch.extend(wave(block, arm, number))
                samples[arm].append(batch)
                log('block ms', block, arm, distribution(batch))
                if loaded:
                    verify_holds(group, py == candidate)
                    release(group, py == candidate)
    for key, batches in samples.items():
        log('pooled ms', key, distribution([v for batch in batches for v in batch]))
    for left, right in ('AB', 'CD', 'AC', 'BD'):
        deltas = [statistics.median(a) - statistics.median(b) for a, b in zip(samples[left], samples[right])]
        log('paired block median differences ms', left + '-' + right, [round(v, 3) for v in deltas],
            'median', round(statistics.median(deltas), 3))
    log('Local waiting only: POST to first full visible interim SSE, not vendor latency, token time or screen paint.')
    log('Fresh clones; waves and partners share a service. Four blocks, correlated samples, runner noise and order')
    log('effects remain. Descriptive, not an equivalence test; no timing outlier exclusions or speed threshold.')


def run():
    global old, candidate, master, root, snapshot, project, home, state, db, flag, port, base, lab
    check(sys.platform == 'linux' and os.environ.get('GITHUB_ACTIONS') == 'true'
          and os.environ.get('RUNNER_OS') == 'Linux' and sys.flags.isolated, 'hosted-linux-isolated-only')
    old, candidate, master = sys.argv[1:]
    check(len(set(sys.argv[1:])) == 3 and all(Path(p).is_absolute() and Path(p).is_file() for p in sys.argv[1:]),
          'three-installed-interpreters')
    with tempfile.TemporaryDirectory(prefix='wt-', dir='/tmp') as directory:
        root = Path(directory) / 'run'
        snapshot = Path(directory) / 'seed'
        project = root / 'work'
        home = root / '.avibe'
        state = home / 'state'
        db = state / 'vibe.sqlite'
        flag = state / 'disable-checkpoint-work'
        with socket.socket() as sock:
            sock.bind((HOST, 0))
            port = sock.getsockname()[1]
        base = f'http://{HOST}:{port}'
        setup()
        with Server((HOST, 0), Model) as lab:
            lab.dummy = secrets.token_hex(24)
            lab.failed = threading.Event()
            worker = threading.Thread(target=lab.serve_forever, daemon=True)
            worker.start()
            try:
                seed_home()
                equal = row_three()
                row_four()
                check(equal, 'model-request-byte-mismatch')
                check(not lab.failed.is_set(), 'late-error')
            finally:
                lab.shutdown()
                worker.join(timeout=5)
    log('PASS functional checks rows 3 and 4; inspect timings separately')


if __name__ == '__main__':
    try:
        run()
    except Exception as exc:
        diagnostic('failed', exc)
        sys.exit(1)
