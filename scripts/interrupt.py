"""Installed Linux checkpoint interruption walk. Only the model is simulated.

A frozen journal can outlive its caller. A test confined to one writer misses
lost tail actions, replay after process death and an older reader consuming the
same journal. Check both the durable originals and what the engine actually sent.
"""

import contextlib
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


HOST = '127.0.0.1'
MODEL = 'claude-memory-lab'
# W=200000 O=4096: T=170904, first lead=161232. Use the last response's
# measured usage plus 136000 ASCII characters, not a patched token estimator.
PADDING = {'seed': 200_000, 'lead': 136_000, 'hard': 160_000}
PRIVATE = '<context-checkpoint-request>'
FOLDED = '<context-checkpoint>'
SUCCESS = 'Successfully replaced 1 block(s) in '


def log(*values):
    print('INTERRUPT', *values, flush=True)


def check(ok, code):
    if not ok:
        raise AssertionError(code)


def wait(test, code, seconds=45):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        check(not lab.errors, 'upstream')
        if test():
            return
        time.sleep(.12)
    raise AssertionError(code)


def env(py):
    return dict(HOME=str(root), AVIBE_HOME=str(home), AGENT_DEFAULT_CWD=str(project), LANG='C.UTF-8',
                TMPDIR=str(root), PATH=f'{Path(py).parent}:/usr/bin:/bin', PYTHONNOUSERSITE='1',
                AVAULT_STORE='file', AVAULT_HOME=str(root/'ipc-vault'), VIBE_SHOW_RUNTIME_OFFLINE='1',
                AVIBE_WEB_UI_SUPERVISOR='fixture', VIBE_INSTALL_SKIP_ASKILL='1', VIBE_ASKILL_AUTO_UPDATE='0',
                NO_PROXY='127.0.0.1,localhost', XDG_CONFIG_HOME=str(root/'config'), XDG_CACHE_HOME=str(root/'cache'),
                XDG_STATE_HOME=str(root/'state'), XDG_DATA_HOME=str(root/'data'), XDG_RUNTIME_DIR=str(root/'run'))


def setup():
    # Same verified dependency bootstrap as the installed memory walk. No
    # checkout on sys.path and no inherited credentials, proxies or stores.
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
cfg.save(Path(os.environ['AVIBE_HOME'])/'config/config.json')
manager = EngineRuntimeManager()
manager.ensure()
assert manager.resolve_binary()
from vibe.api import ensure_avault_installed
assert ensure_avault_installed().get('ok')
'''
    proc = subprocess.run([old, '-I', '-c', cmd, str(port)], env=env(old), cwd=project,
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=240)
    if proc.returncode:
        log('bootstrap-lines', [int(n) for n in re.findall(rb'File "<string>", line (\d+)', proc.stderr)])
        raise AssertionError('bootstrap')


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
        with client.open(req, timeout=45 if path != '/ready' else 5) as res:
            return json.loads(res.read() or b'{}')
    except urllib.error.HTTPError as exc:
        if path != '/ready':
            log('http', req.get_method(), path.partition('/api/')[2].partition('/')[0], exc.code)
        exc.close()
        raise


def rows(sql, *args):
    with contextlib.closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=4)) as conn:
        return conn.execute(sql, args).fetchall()


def stop(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
            raise


@contextlib.contextmanager
def service(py, stage, *, crash=False):
    global client
    log('start', stage)
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), Local(),
                                         urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    # Own both installed processes by Popen handle: the API server must not
    # accidentally keep serving the previous wheel after a controller kill.
    def spawn(*argv):
        return subprocess.Popen([py, *argv], cwd=project, env=env(py), stdout=out,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)

    def ready():
        check(controller.poll() is None and api.poll() is None, 'service-exited')
        try:
            return call('/ready').get('ready') is True
        except (OSError, ValueError):
            return False

    def healthy():
        runtime = call('/api/models/runtime/status')['runtime']
        return runtime['enabled'] and runtime['status']['health'] == 'ok'

    controller = api = None
    with (root/f'{stage}.log').open('wb') as out:
        try:
            controller = spawn('-I', '-m', 'vibe.service_main')
            api = spawn('-c', 'from vibe.ui_server import run_ui_server; import sys; '
                        'run_ui_server(sys.argv[1], int(sys.argv[2]))', HOST, str(port))
            wait(ready, 'ready', 100)
            inode = db.stat().st_ino
            check(getattr(lab, 'inode', inode) == inode, 'database-replaced')
            lab.inode = inode
            wait(lambda: any(a['backend'] == 'vibey' for a in call('/api/agents')['agents']), 'vibey')
            if not healthy():
                call('/api/models/runtime/start', {})
                wait(healthy, 'engine', 30)
            yield
            check(controller.poll() is None and api.poll() is None, 'lost-service')
            # No gate opens until the process has exited, even for SIGTERM.
            started = time.monotonic()
            if crash:
                controller.kill()
            else:
                controller.terminate()
            rc = controller.wait(timeout=50)
            seconds = time.monotonic() - started
            log('exit', stage, rc, 'seconds', round(seconds, 3))
            lab.seconds[stage] = seconds
            check(rc == (-9 if crash else 0), 'unexpected-exit')
        finally:
            for gate in lab.gates:
                gate.abort.set()
            try:
                stop(controller)
            finally:
                stop(api)
    check(not lab.errors, 'upstream')


def configure():
    api = '/api/models/agents/vibey/'
    check(not call('/api/models/sources')['sources'], 'nonempty-home')
    call('/api/models/sources', dict(kind='api_key', vendor='anthropic', protocol='anthropic',
                                    display_name='Synthetic', base_url=f'http://{HOST}:{lab.server_port}', key=lab.dummy))
    source, = call('/api/models/sources')['sources']
    sid = source['id']
    if call(api+'sources')['agent']['sources']['order'] != [sid]:
        call(api+'sources', {'order': [sid]}, 'PUT')
    catalog = call(api+'models')['agent']['catalog_models']
    candidate = next((m for m in catalog if m['id'] == MODEL), None)
    if candidate is None:
        candidate = next(m for m in call(api+'models/candidates')['candidates']['providers'] if m['id'] == MODEL)
        supplier, = candidate['suppliers']
        check((supplier['source_id'], supplier['model_id']) == (sid, MODEL), 'supplier')
    fields = ('id', 'display_name', 'origin', 'models_dev_id', 'context_window', 'max_output_tokens',
              'input_modalities', 'output_modalities', 'supports_tools', 'supports_reasoning', 'reasoning_efforts')
    baseline = [{k: m[k] for k in fields if k in m} for m in catalog]
    add = {k: candidate[k] for k in fields if k in candidate}
    add.update(context_window=200000, max_output_tokens=4096, input_modalities=['text', 'image'],
               output_modalities=['text'], supports_tools=True, supports_reasoning=False)
    desired = [m for m in baseline if m['id'] != MODEL] + [add]
    call(api+'models', dict(baseline=baseline, models=desired,
                            expected_suppliers={MODEL: [dict(source_id=sid, model_id=MODEL)]}), 'PUT')
    check(call(api+'chain?model='+MODEL)['chain']['chain'][0]['source_id'] == sid, 'chain')
    lab.project_id = call('/api/projects', {'folder_path': str(project)})['id']


class Gate:
    """Hold after a flushed text delta, before block stop and message stop."""

    def __init__(self, poison=False):
        self.poison = poison
        self.entered = threading.Event()
        self.finish = threading.Event()
        self.abort = threading.Event()
        self.left = threading.Event()
        self.connection = None
        lab.gates.append(self)

    def pause(self, connection):
        self.connection = connection
        self.entered.set()
        try:
            end = time.monotonic() + 150
            while not self.abort.wait(.05):
                if self.finish.is_set():
                    check(not self.poison, 'released-interrupted-stream')
                    return True
                check(time.monotonic() < end, 'gate-timeout')
            return False
        finally:
            self.left.set()

    def held(self):
        check(self.entered.is_set() and not self.left.is_set() and not self.abort.is_set(), 'not-held')
        # A parked handler alone is not evidence that the engine still has
        # the stream open. Reject peer EOF without reading or sending data.
        try:
            check(self.connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT), 'disconnected')
        except BlockingIOError:
            pass


def blocks(messages):
    for m in messages:
        body = m['content']
        if isinstance(body, str):
            yield m['role'], dict(type='text', text=body)
        else:
            for item in body:
                yield m['role'], item


def verify_edit(messages, ident, args):
    tools = [(role, block) for role, block in blocks(messages) if block['type'] in ('tool_use', 'tool_result')]
    check(len(tools) == 2, 'edit-pair-count')
    (first, use), (second, result) = tools
    check(first == 'assistant' and use['type'] == 'tool_use' and use['id'] == ident and
          use['name'] == 'edit' and use['input'] == args, 'edit-call')
    check(second == 'user' and result['type'] == 'tool_result' and result['tool_use_id'] == ident and
          not result.get('is_error') and json.dumps(result['content']).count(SUCCESS + args['path']) == 1,
          'edit-result')
    return result['content']


class Case:
    def __init__(self, name):
        self.name = name
        self.sid = call('/api/sessions', dict(project_id=lab.project_id, agent_backend='vibey', model=MODEL))['id']
        self.key = secrets.token_hex(8)
        self.mind = state/'agent_core'/'scratch'/self.sid/'mind.md'
        self.file = project/(self.key+'.txt')
        self.file.write_text('before\n')
        self.edit_id = 'act_'+self.key
        self.edit = dict(path=str(self.file), edits=[dict(oldText='before', newText='before '+self.word('done'))])
        self.private_id = 'mind_'+self.key
        self.private_edit = dict(path=str(self.mind), edits=[dict(oldText='(none yet: agreements)',
                                 newText='- keep '+self.word('agreement'))])
        self.words = []
        self.private_calls = []
        self.foreground = []
        self.originals = {}
        self.question = None
        self.gate = None
        self.visible = None
        self.receipt = None
        self.published = False
        self.fold = None
        self.fold_on_wire = False
        self.did_edit = False
        self.nturns = 0
        lab.cases[self.key] = self

    def word(self, label):
        return f'w{self.key}q{label}w'

    def text(self, label):
        # Place the seed marker beyond any memo preview. It must be in the
        # actual prefix, not recoverable from checkpoint instructions alone.
        return ('x'*PADDING[label]+' ' if label in PADDING else '') + self.word(label)

    def folds(self):
        return [json.loads(value) for value, in rows(
            "SELECT content_json FROM agent_events WHERE session_id=? AND event_type='context_compaction'", self.sid)]

    def work(self):
        value = rows('SELECT value_json FROM state_meta WHERE key=?', 'checkpoint_work:'+self.sid)
        return value[0][0] if value else None

    def step(self, complete):
        value = self.work()
        check(value and self.word('poison') not in value and not self.folds(), 'step-visibility')
        step = json.loads(value)[1]
        check(step['rounds'] == 1 and step['complete'] is complete and len(step['messages']) == 2+int(complete),
              'step-shape')
        check(step['base']['session'] == self.sid and step['base']['reason'] == 'threshold' and
              step['base']['mode'] == 'normal', 'step-base')
        call, result = step['messages'][:2]
        check(sum(b.get('id') == self.private_id and b.get('arguments') == self.private_edit
                  for b in call['content']) == 1 and result['tool_call_id'] == self.private_id and
              not result['is_error'] and SUCCESS + str(self.mind) in json.dumps(result['content']), 'step-edit')
        check(step['files']['mind.md'].count(self.word('agreement')) == 1 and
              step['files']['mind.md'] == self.mind.read_text(), 'step-scratch')
        check(self.word('done') not in value and self.word('action') not in value, 'step-tail-leak')
        check((self.word('summary') in value) == complete, 'step-completeness')
        return value

    def verify_frozen(self, messages):
        raw = json.dumps(messages)
        check(self.word('poison') not in raw and FOLDED not in raw, 'bad-private-prefix')
        for label in ('seed', 'replyseed', 'lead'):
            check(raw.count(self.text(label)) == 1, 'private-anchor')
        check(not any(self.word(label) in raw for label in ('replylead', 'action', 'done', 'replyaction',
                                                            'resume', 'back', 'hard', 'visible')), 'not-frozen')
        if self.private_id not in raw:
            check(not self.private_calls and self.gate is not None, 'private-restarted')
            check('(none yet: agreements)' in self.mind.read_text(), 'scratch-seed')
            self.private_calls.append('edit')
            return '', (self.private_id, self.private_edit), 167000, None
        check(self.private_calls in (['edit'], ['edit', 'continue']), 'private-duplicate')
        verify_edit(messages, self.private_id, self.private_edit)
        self.step(False)
        self.private_calls.append('continue')
        # Copy only markers actually read from the frozen request. No later
        # question or action appears in this summary, even after a restart.
        prior = ' '.join(re.findall(r'w'+self.key+r'q(?:seed|replyseed)w', raw))
        check(prior == self.word('seed')+' '+self.word('replyseed'), 'private-order')
        text = '<checkpoint>\n'+prior+' '+self.word('summary')+'\n'+'Keep notes in order. '*35+'\n</checkpoint>'
        return text, None, 167000, self.gate

    def verify_wire(self, messages, folded, with_edit):
        raw = json.dumps(messages)
        check(self.word('poison') not in raw and self.private_id not in raw and PRIVATE not in raw, 'private-leak')
        check(raw.count(FOLDED) == int(folded), 'wire-fold')
        check(raw.count(self.word('summary')) == int(folded) and
              raw.count(self.word('agreement')) == int(folded), 'wire-mind')
        check(raw.count(self.text('seed')) == int(not folded), 'seed-not-replaced')
        if folded:
            fold, = self.folds()
            check(fold['summary'] in '\n'.join(b['text'] for _, b in blocks(messages) if b['type'] == 'text'),
                  'wire-summary')
        positions = []
        for label in self.words:
            marker = self.word(label)
            check(raw.count(marker) == 1, 'anchor-count')
            role = 'assistant' if label.startswith('reply') or label == 'narration' else 'user'
            if folded and label == 'replyseed':
                role = 'user'
            check(any(r == role and b['type'] == 'text' and marker in b['text'] for r, b in blocks(messages)),
                  'anchor-role')
            if label in ('lead', 'hard'):
                check(self.text(label) in raw, 'input-truncated')
            positions.append(raw.index(marker))
        check(positions == sorted(positions), 'anchor-order')
        if with_edit:
            result = verify_edit(messages, self.edit_id, self.edit)
            check(self.receipt is None or result == self.receipt, 'result-changed')
            self.receipt = result
            check(raw.count(self.word('done')) == 1 and self.file.read_text() == 'before '+self.word('done')+'\n',
                  'edit-effect')
            check(raw.index(self.word('narration')) < raw.index(self.edit_id) < raw.index(SUCCESS), 'tool-order')
            if 'replyaction' in self.words:
                check(raw.index(SUCCESS) < raw.index(self.word('replyaction')), 'answer-before-result')
        else:
            check(self.edit_id not in raw and self.word('done') not in raw, 'unexpected-action')

    def respond(self, messages):
        raw = json.dumps(messages)
        if PRIVATE in raw:
            return self.verify_frozen(messages)
        label = self.question
        check(label and label != 'hard' and self.word(label) in raw, 'unexpected-chat')
        folded = self.published or label == 'publish' or (label == 'back' and bool(self.folds()))
        check(len(self.folds()) == int(folded), 'publication-boundary')
        action = label == 'action' and self.edit_id not in raw
        if action:
            check(not self.did_edit and 'narration' not in self.words, 'repeated-action')
        self.verify_wire(messages, folded, self.did_edit or (label == 'action' and not action))
        self.foreground.append(label)
        if action:
            self.words.append('narration')
            return self.word('narration'), (self.edit_id, self.edit), 165000, None
        if label == 'visible':
            return self.word('unfinished'), None, 165000, self.visible
        tokens = 131000 if label == 'seed' else 7000 if folded or label in ('back', 'forward') else 165000
        return self.word('reply'+label), None, tokens, None

    def transcript(self):
        # Original inputs and answers remain intact even when no longer sent
        # verbatim. Compare identities and contents, not merely total rows.
        originals = {}
        texts = []
        for seq, ident, kind, text, payload in rows(
                'SELECT context_seq,id,type,content_text,content_json FROM messages '
                'WHERE session_id=? AND context_seq IS NOT NULL ORDER BY context_seq', self.sid):
            msg = json.loads(payload)['model']['message']
            originals[seq] = (ident, kind, text, msg)
            texts.append((kind, text or '', json.dumps(msg)))
        results = rows("SELECT context_seq,id,content_json FROM agent_events WHERE session_id=? "
                       "AND event_type='tool_result' AND context_seq IS NOT NULL", self.sid)
        check(len(results) == int(self.did_edit), 'action-result-count')
        if results:
            seq, ident, payload = results[0]
            msg = json.loads(payload)['message']
            check(msg['tool_call_id'] == self.edit_id and not msg['is_error'] and
                  SUCCESS + str(self.file) in json.dumps(msg), 'durable-tool-result')
            originals[seq] = (ident, 'tool_result', msg)
            check(sum(raw.count(self.word('done')) for _, _, raw in texts) == 1, 'durable-action-count')
            check(self.file.read_text() == 'before '+self.word('done')+'\n', 'file-replayed')
        check(all(originals.get(seq) == item for seq, item in self.originals.items()), 'transcript-changed')
        self.originals = originals
        for label in self.words:
            word = self.text(label)
            check(sum(raw.count(word) for _, _, raw in texts) == 1, 'durable-word-count')
            if label.startswith('reply'):
                check(sum(text.count(word) for kind, text, _ in texts if kind == 'result') == 1, 'missing-answer')
            elif label != 'narration':
                check(sum(text.count(word) for kind, text, _ in texts if kind == 'user') == 1, 'missing-original')
        for bad in ('poison', 'summary', 'agreement'):
            marker = self.word(bad)
            check(not rows('SELECT 1 FROM messages WHERE session_id=? AND '
                           '(instr(content_text,?)>0 OR instr(content_json,?)>0)', self.sid, marker, marker),
                  'private-chat-copy')
        check(not rows("SELECT 1 FROM agent_events WHERE session_id=? AND visibility='context' "
                       'AND instr(content_json,?)>0', self.sid, self.word('poison')), 'half-in-events')

    def start(self, label):
        check(self.question is None, 'overlapping-sends')
        self.question = label
        self.words.append(label)
        self.nturns += 1
        log('send', self.name, label)
        call(f'/api/sessions/{self.sid}/messages', dict(content=dict(text=self.text(label), attachments=[]),
             metadata=dict(client_message_id=secrets.token_hex(16))))

    def settle(self, canceled=False):
        def ended():
            turns = rows('SELECT state,terminal_outcome FROM session_turns WHERE session_id=?', self.sid)
            return len(turns) == self.nturns and all(s == 'terminal' for s, _ in turns)

        wait(ended, 'turn-not-terminal')
        label = self.question
        self.question = None
        if not canceled:
            self.words.append('reply'+label)
        self.did_edit |= label == 'action'
        check(self.foreground.count(label) == (2 if label == 'action' else 0 if label == 'hard' else 1),
              'chat-request-count')
        outcomes = [outcome for outcome, in rows('SELECT terminal_outcome FROM session_turns WHERE session_id=?', self.sid)]
        check(outcomes.count('canceled') == int('visible' in self.words or 'hard' in self.words) and
              set(outcomes) <= {'completed', 'canceled'}, 'turn-outcome')
        self.transcript()

    def send(self, label):
        self.start(label)
        self.settle()

    def held(self):
        wait(self.gate.entered.is_set, 'private-not-held')
        self.gate.held()
        check(self.step(False) == self.saved, 'lost-step')

    def prepare(self, *, poison=False):
        self.send('seed')
        self.gate = Gate(poison)
        self.send('lead')
        wait(self.gate.entered.is_set, 'private-not-started')
        self.saved = self.step(False)
        self.held()
        self.send('action')
        self.held()
        check(self.private_calls == ['edit', 'continue'], 'unexpected-private-calls')
        log('held', self.name, 'foreground-calls', len(self.foreground), 'edit-results', int(self.did_edit))
        return self

    def finish(self):
        self.held()
        self.gate.finish.set()
        wait(lambda: self.work() and json.loads(self.work())[1]['complete'], 'missing-final-step')
        wait(lambda: rows("SELECT 1 FROM agent_events WHERE session_id=? AND visibility='audit' "
                          "AND event_type='fork_turn' AND json_extract(content_json,'$.background')=1 "
                          "AND json_extract(content_json,'$.outcome')='completed'", self.sid),
             'no-background-audit')
        self.saved = self.step(True)
        check(self.private_calls.count('edit') == 1, 'edit-repeated')
        self.transcript()

    def verify_publication(self):
        folds = self.folds()
        check(not self.work() and len(folds) == int(self.published), 'journal-retirement')
        if folds:
            fold, = folds
            check(self.fold is None or self.fold == fold, 'fold-replaced')
            self.fold = fold
            check(fold['mode'] == 'normal' and fold['reason'] == 'threshold' and
                  fold['summarizer']['rounds'] == 1 and fold['mind'].count(self.word('agreement')) == 1 and
                  fold['summary'].count(self.word('summary')) == 1 and self.word('poison') not in str(fold),
                  'fold-shape')
            check(self.mind.read_text().count(self.word('agreement')) == 1, 'scratch-lost')
        self.transcript()
        log('proof', self.name, 'folds', len(folds), 'anchors', len(self.words), 'edit-pairs', int(self.did_edit),
            'scratch-edits', self.private_calls.count('edit'), 'private-continuations', self.private_calls.count('continue'))

    def publish(self):
        self.finish()
        self.send('publish')
        self.published = True
        self.verify_publication()
        self.send('after')
        self.verify_publication()

    def restart(self):
        check(self.step(False) == self.saved, 'cold-step-changed')
        self.gate = Gate()
        self.send('resume')
        self.held()
        check(self.private_calls == ['edit', 'continue', 'continue'], 'not-resumed')
        self.publish()

    def cancel(self, label):
        self.visible = Gate()
        self.start(label)
        wait(lambda: rows("SELECT 1 FROM session_turns WHERE session_id=? AND state='active'", self.sid) and
             rows('SELECT 1 FROM messages WHERE session_id=? AND context_seq IS NOT NULL AND instr(content_text,?)>0',
                  self.sid, self.word(label)), 'not-admitted')
        if label == 'visible':
            wait(self.visible.entered.is_set, 'no-visible-stream')
            self.visible.held()
        # Let the engine relay the delta, or the mandatory admission check
        # reach its wait. Verify the actual wait below, not just this delay.
        time.sleep(1.5)
        self.held()
        if label == 'visible':
            self.visible.held()
        check(call(f'/api/sessions/{self.sid}/cancel', {}).get('ok'), 'stop')
        self.settle(canceled=True)
        self.visible.abort.set()
        self.held()
        if label == 'hard':
            pattern = r'Checkpoint hard wait: [^\n]*?ms=(\d+)'

            def measured():
                # Exactly one mandatory wait in this walk. Prefer its process
                # log and never emit Session identifiers.
                data = (root/'candidate.log').read_text(errors='replace')
                found = re.findall(pattern, data)
                if found:
                    return found
                return [n for path in (home/'logs').glob('vibe_remote.log*')
                        for n in re.findall(pattern, path.read_text(errors='replace'))]

            wait(lambda: measured(), 'not-hard-wait', 8)
            elapsed, = measured()
            check(int(elapsed) > 0, 'empty-wait')
            log('hard-wait-ms', int(elapsed))
        check(not rows("SELECT 1 FROM messages WHERE session_id=? AND type='result' AND instr(content_text,?)>0",
                       self.sid, self.word('unfinished')), 'stop-finalized-reply')
        self.publish()


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def matches(self):
        return self.headers.get('x-api-key') == lab.dummy or self.headers.get('Authorization') == 'Bearer '+lab.dummy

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
        if self.path.partition('?')[0] != '/v1/models':
            return self.reply({}, 404)
        self.reply(dict(data=[dict(id=MODEL, type='model', display_name=MODEL, created_at='2026-01-01T00:00:00Z')],
                        has_more=False))

    def do_POST(self):
        try:
            if not self.matches():
                return self.reply({}, 403)
            n = int(self.headers['Content-Length'])
            check(0 < n < 45*1024*1024, 'request-size')
            req = json.loads(self.rfile.read(n))
            path = self.path.partition('?')[0]
            if path == '/v1/messages/count_tokens':
                return self.reply(dict(input_tokens=128))
            if path != '/v1/messages':
                return self.reply({}, 404)
            if not req.get('model') or not req.get('messages'):
                return self.reply(dict(type='error', error=dict(type='invalid_request_error', message='model is required')), 400)
            if req['model'] != MODEL or not req.get('stream'):
                return self.reply({}, 400)
            messages = req['messages']
            thread = req.get('thread', {}).get('type')
            check(thread in (None, 'create', 'continue'), 'unexpected-thread')
            if thread == 'continue':
                # This POST carries just a suffix. Resolve the exact, single-use
                # upstream parent, never the fixture's expected conversation.
                previous = req['thread']['previous_message_id']
                prefix = lab.parents.pop(previous, None)
                check(prefix is not None, 'unknown-thread-parent')
                log('thread', 'prior', len(prefix), 'suffix', len(messages))
                messages = [*prefix, *messages]
            raw = json.dumps(messages)
            matches = [case for key, case in list(lab.cases.items()) if 'w'+key+'q' in raw]
            if not matches and PRIVATE not in raw:
                return self.stream('incidental', None, 128, None, None)
            case, = matches
            # The first send after a fold must include the actual new prefix;
            # an old parent cannot stand in for it. Keep verifying every
            # subsequent request, including valid same-prefix continuations.
            if FOLDED in raw and not case.fold_on_wire:
                check(thread != 'continue', 'fold-inherited-parent')
                case.fold_on_wire = True
            log('wire', 'messages', len(messages), 'body-bytes', n, 'checkpoints', raw.count(FOLDED))
            self.stream(*case.respond(messages), case, messages if thread else None)
        except Exception as exc:
            lab.errors.append(type(exc).__name__)
            diagnose('model', exc)

    def stream(self, text, tool, tokens, gate, case, history=None):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()

        def frame(event, **fields):
            body = json.dumps(dict(type=event, **fields))
            self.wfile.write(f'event: {event}\ndata: {body}\n\n'.encode())
            self.wfile.flush()

        def delta(value):
            frame('content_block_delta', index=0, delta=dict(type='text_delta', text=value))

        message_id = 'msg_'+secrets.token_hex(8)
        content = []
        frame('message_start', message=dict(id=message_id, type='message', role='assistant',
              model=MODEL, content=[], stop_reason=None, stop_sequence=None, usage=dict(input_tokens=tokens, output_tokens=0)))
        if text:
            content.append(dict(type='text', text=text))
            frame('content_block_start', index=0, content_block=dict(type='text', text=''))
            if gate:
                if gate.poison:
                    # Even a parseable block is not a completed response.
                    delta('<checkpoint>\n'+case.word('poison')+'\n'+'Incomplete. '*65+'\n</checkpoint>')
                elif gate is case.visible:
                    delta(text)
                else:
                    delta(text[:12])
                if not gate.pause(self.connection):
                    return
                text = text[12:]
            delta(text)
            frame('content_block_stop', index=0)
        if tool:
            ident, args = tool
            content.append(dict(type='tool_use', name='edit', id=ident, input=args))
            index = int(bool(text))
            frame('content_block_start', index=index, content_block=dict(type='tool_use', name='edit', id=ident, input={}))
            frame('content_block_delta', index=index, delta=dict(type='input_json_delta', partial_json=json.dumps(args)))
            frame('content_block_stop', index=index)
        frame('message_delta', delta=dict(stop_reason='tool_use' if tool else 'end_turn', stop_sequence=None),
              usage=dict(output_tokens=12))
        if history is not None:
            lab.parents[message_id] = [*history, dict(role='assistant', content=content)]
        frame('message_stop')


def walk():
    with service(old, 'rc31'):
        configure()
    with service(master, 'master'):
        control = Case('control')
        for label in ('seed', 'lead', 'action'):
            control.send(label)
        check(not control.private_calls and not control.work() and not control.folds(), 'control-not-below-threshold')
    with service(new, 'term'):
        stopped = Case('term').prepare(poison=True)
    log('shutdown-seconds', 'master', round(lab.seconds['master'], 3), 'candidate', round(lab.seconds['term'], 3),
        'difference', round(lab.seconds['term']-lab.seconds['master'], 3))
    with service(new, 'kill', crash=True):
        stopped.restart()
        killed = Case('kill').prepare(poison=True)
    with service(new, 'candidate'):
        killed.restart()
        for label in ('visible', 'hard'):
            Case(label).prepare().cancel(label)
        published = Case('published').prepare()
        published.publish()
        complete = Case('complete').prepare()
        complete.finish()
        pending = Case('pending').prepare(poison=True)
    moments = (pending, complete, published)
    check(pending.step(False) == pending.saved and complete.step(True) == complete.saved, 'rollback-preconditions')
    published.verify_publication()
    with service(old, 'rollback'):
        for case in moments:
            case.transcript()
            before = len(case.private_calls)
            case.gate = None
            case.send('back')
            adopted = bool(case.folds())
            check(case is not published or adopted, 'lost-published-fold')
            check(len(case.private_calls)-before == int(case is pending and adopted), 'rollback-replay')
            case.published = adopted
            case.verify_publication()
            log('rc31', case.name, 'read' if case is published else 'resumed' if adopted else 'dropped')
    with service(new, 'forward'):
        for case in moments:
            before = len(case.private_calls)
            case.send('forward')
            case.send('verify')
            case.verify_publication()
            check(len(case.private_calls) == before, 'stale-replay')
        for case in lab.cases.values():
            case.verify_publication()
    check(not lab.errors, 'upstream')
    log('PASS', 'rows', 1, 2, 'rollbacks', len(moments), 'stops', 2, 'sessions', len(lab.cases),
        'folds', sum(len(c.folds()) for c in lab.cases.values()))


def diagnose(where, exc):
    log('failed', where, type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__) if f.filename == __file__])
    if isinstance(exc, AssertionError) and exc.args and re.fullmatch('[a-z-]{1,60}', str(exc.args[0])):
        log('check', exc.args[0])


if __name__ == '__main__':
    if not (sys.platform == 'linux' and sys.flags.isolated and os.environ.get('GITHUB_ACTIONS') == 'true'
            and os.environ.get('RUNNER_OS') == 'Linux' and len(sys.argv) == 4
            and all(Path(p).is_absolute() and Path(p).is_file() for p in sys.argv[1:])):
        sys.exit('Expected hosted Linux and three absolute installed interpreter paths under isolated Python')
    old, new, master = sys.argv[1:]
    with tempfile.TemporaryDirectory(prefix='interrupt-', dir=os.environ['RUNNER_TEMP']) as temp:
        root = Path(temp)
        home, project = root/'.avibe', root/'work'
        project.mkdir()
        (root/'run').mkdir(mode=0o700)
        state = home/'state'
        db = state/'vibe.sqlite'
        with socket.socket() as sock:
            sock.bind((HOST, 0))
            port = sock.getsockname()[1]
        base = f'http://{HOST}:{port}'
        try:
            setup()
            with ThreadingHTTPServer((HOST, 0), Model) as lab:
                lab.dummy = secrets.token_hex(24)
                lab.errors, lab.gates, lab.cases, lab.seconds, lab.parents = [], [], {}, {}, {}
                threading.Thread(target=lab.serve_forever, daemon=True).start()
                try:
                    walk()
                finally:
                    lab.shutdown()
        except Exception as exc:
            diagnose('walk', exc)
            if db.exists():
                with contextlib.suppress(sqlite3.Error):
                    log('turns', rows('SELECT state,terminal_outcome,count(*) FROM session_turns GROUP BY 1,2'))
            for path in [*root.glob('*.log'), *(home/'logs').glob('*.log')]:
                content = path.read_text(errors='replace')
                for word in ('ValueError', 'RuntimeError', 'PermissionError', 'ImportError', 'FileNotFoundError',
                             'Traceback', 'AttributeError', 'ConnectionError', 'TypeError', 'KeyError', 'OSError',
                             'avault_unavailable', 'engine_down', 'credential_unavailable', 'runtime_unavailable',
                             'discovery_failed', 'encryption_failed', 'storage_failed', 'Private checkpoint interrupted',
                             'Cannot resume checkpoint', 'Checkpoint hard wait'):
                    if word in content:
                        log('service-log', word, content.count(word))
            sys.exit(1)
