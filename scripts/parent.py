"""Hosted Linux paired walk: one stock service per installed wheel, only the model simulated.

#6691: reuse a verified conversation parent once, then keep the fork private.
All clocks below are perf_counter_ns on the loopback stand-in. Request bytes
are actual JSON body bytes, excluding headers. Read is just rfile.read after
headers (some bytes may already be buffered). First byte runs from read return
through a one-byte SSE body write and flush, including JSON decoding, fixture
checks and HTTP headers. Write runs from there through the message_stop flush,
including the rest of message_start and generation of the remaining frames.
These are server observations, not client TTFB, network speed or inference time.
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
REQUEST = '<context-checkpoint-request>'
FOLDED = '<context-checkpoint>'
EDIT = 'private_edit_'+secrets.token_hex(8)
OLD = '(none yet: mission)'
PHASES = ('seed', 'parent', 'checkpoint', 'private', 'folded', 'follow')
# Reported tokens, not a tokenizer. W=200000, O=4096, T=170904.
# The 60kB second input is too large to continue the seed, but fits the
# 20k-token retained tail along with the ~1.5k-token threshold crossing.
USAGE = (56000, 169900, 175000, 175200, 29000, 29100)
OUTPUT = (12, 12, 100, 200, 12, 12)


def log(*values):
    print('PARENT', *values, flush=True)


def check(ok, code):
    if not ok:
        raise AssertionError(code)


def diagnose(where, exc):
    frames = traceback.extract_tb(exc.__traceback__)
    log('failed', where, type(exc).__name__, [f.lineno for f in frames if f.filename == __file__])
    if isinstance(exc, AssertionError) and exc.args and re.fullmatch('[a-z-]{1,60}', str(exc.args[0])):
        log('check', exc.args[0])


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
    # Use the same released bootstrap for both fresh homes. The only service
    # subsequently started in this home is the wheel under test.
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
    proc = subprocess.run([rc31, '-I', '-c', cmd, str(port)], env=env(rc31), cwd=project,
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
            data = res.read()
            return json.loads(data or b'{}')
    except urllib.error.HTTPError as exc:
        if path != '/ready':
            log('http', req.get_method(), path.partition('/api/')[2].partition('/')[0], exc.code)
        exc.close()
        raise


def rows(sql):
    with contextlib.closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=4)) as conn:
        return conn.execute(sql, (lab.sid,)).fetchall()


def stop(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
            raise


@contextlib.contextmanager
def service(py):
    global client
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), Local(),
                                         urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def spawn(*argv):
        return subprocess.Popen([py, *argv], cwd=project, env=env(py), stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)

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
    try:
        controller = spawn('-I', '-m', 'vibe.service_main')
        api = spawn('-c', 'from vibe.ui_server import run_ui_server; import sys; '
                    'run_ui_server(sys.argv[1], int(sys.argv[2]))', HOST, str(port))
        wait(ready, 'ready', 100)
        wait(lambda: any(a['backend'] == 'vibey' for a in call('/api/agents')['agents']), 'vibey')
        if not healthy():
            call('/api/models/runtime/start', {})
            wait(healthy, 'engine', 30)
        yield
        check(controller.poll() is None and api.poll() is None, 'lost-service')
    finally:
        try:
            stop(controller)
        finally:
            stop(api)
    check(controller.returncode == 0 and not lab.errors, 'shutdown')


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
    model = next((m for m in catalog if m['id'] == MODEL), None)
    if model is None:
        model = next(m for m in call(api+'models/candidates')['candidates']['providers'] if m['id'] == MODEL)
        supplier, = model['suppliers']
        check((supplier['source_id'], supplier['model_id']) == (sid, MODEL), 'supplier')
    fields = ('id', 'display_name', 'origin', 'models_dev_id', 'context_window', 'max_output_tokens',
              'input_modalities', 'output_modalities', 'supports_tools', 'supports_reasoning', 'reasoning_efforts')
    baseline = [{k: m[k] for k in fields if k in m} for m in catalog]
    add = {k: model[k] for k in fields if k in model}
    add.update(context_window=200000, max_output_tokens=4096, input_modalities=['text'],
               output_modalities=['text'], supports_tools=True, supports_reasoning=False)
    desired = [m for m in baseline if m['id'] != MODEL] + [add]
    call(api+'models', dict(baseline=baseline, models=desired,
                            expected_suppliers={MODEL: [dict(source_id=sid, model_id=MODEL)]}), 'PUT')
    check(call(api+'chain?model='+MODEL)['chain']['chain'][0]['source_id'] == sid, 'chain')
    pid = call('/api/projects', {'folder_path': str(project)})['id']
    lab.sid = call('/api/sessions', dict(project_id=pid, agent_backend='vibey', model=MODEL))['id']
    scratch = home/'state'/'agent_core'/'scratch'/lab.sid
    lab.mind, lab.memo = scratch/'mind.md', scratch/'memo.md'
    lab.edit = dict(path=str(lab.mind), edits=[dict(oldText=OLD, newText=mission)])


def blocks(messages):
    for m in messages:
        body = m['content']
        if isinstance(body, str):
            yield dict(type='text', text=body)
        else:
            yield from body


def events(kind):
    check(kind in ('context_compaction', 'fork_turn'), 'event-type')
    return [json.loads(value) for value, in rows(
        f"SELECT content_json FROM agent_events WHERE session_id=? AND event_type='{kind}'")]


def originals():
    return rows("SELECT context_seq,id,content_text,content_json FROM messages "
                "WHERE session_id=? AND type='user' ORDER BY context_seq")


def unmarked(block):
    return {k: v for k, v in block.items() if k != 'cache_control'}


def logical(body):
    # Ignore only transport thread state, planner breakpoints and the equivalent
    # single text/string representation. Never strip anything inside a tool input.
    def content(value):
        if isinstance(value, str):
            return [dict(type='text', text=value)]
        return [unmarked(b) for b in value]

    return {**body, 'system': content(body['system']), 'tools': [unmarked(t) for t in body['tools']],
            'messages': [dict(m, content=content(m['content'])) for m in body['messages']]}


def paired(body):
    # Fresh installed homes and sessions necessarily have distinct identities.
    return json.dumps(logical(body), sort_keys=True).replace(str(root), '<home>').replace(lab.sid, '<session>')


def resolve(req, phase):
    thread = req.get('thread', {})
    mode = thread.get('type', 'full')
    check(mode in ('create', 'continue', 'full'), 'thread-mode')
    parent = None
    body = {k: v for k, v in req.items() if k != 'thread'}
    if mode == 'continue':
        check('system' not in req and 'tools' not in req and set(thread) == {'type', 'previous_message_id'},
              'continuation-shape')
        record = lab.parents.pop(thread['previous_message_id'], None)
        check(record is not None, 'unknown-or-reused-parent')
        parent, prior, expires = record
        check(time.monotonic() < expires, 'expired-parent')
        check(req['model'] == prior['model'], 'parent-model')
        body.update(system=prior['system'], tools=prior['tools'], messages=prior['messages']+req['messages'])
    else:
        check((thread == {'type': 'create'} or 'thread' not in req) and req.get('system') and req.get('tools'),
              'full-shape')
    if phase == 'parent':
        check(mode == 'create', 'parent-not-created')
    if phase == 'checkpoint':
        if lab.stage == 'master':
            check(mode == 'create', 'base-not-create')
        else:
            check(parent == 'parent', 'not-chat-parent')
        # Compare even the full base upload against its own actual prior chat
        # request + exact assistant reply, before checking equality across arms.
        prior = logical(lab.chat_parent)
        current = logical(body)
        n = len(prior['messages'])
        check(current['messages'][:n] == prior['messages'] and current['system'] == prior['system'] and
              current['tools'] == prior['tools'], 'parent-prefix')
        suffix = current['messages'][n:]
        check(suffix and all(m['role'] == 'user' for m in suffix) and
              len(json.dumps(suffix).encode()) < (USAGE[1]+OUTPUT[1])//3, 'checkpoint-delta')
        added = json.dumps(suffix)
        check(inputs[2] in added and REQUEST in added and before not in added and answers[1] not in added,
              'checkpoint-suffix')
    elif phase == 'private':
        check(parent == 'checkpoint' and [b['type'] for b in blocks(req['messages'])] == ['tool_result'] and
              all(m['role'] == 'user' for m in req['messages']), 'not-private-child')
    elif phase == 'follow':
        check(parent in (None, 'folded'), 'wrong-follow-parent')
    else:
        check(parent is None, 'foreground-inherited-parent')
    return body, mode, parent


def respond(body, phase):
    messages = body['messages']
    parts = list(blocks(messages))
    text = '\n'.join(b['text'] for b in parts if b['type'] == 'text')
    check(all(b['type'] in ('text', 'tool_use', 'tool_result') for b in parts), 'unknown-block')
    tools = [b for b in parts if b['type'] != 'text']
    turn = lab.turn
    if phase in ('checkpoint', 'private'):
        check(turn == 2 and not events('context_compaction'), 'not-synchronous')
        check(text.count(REQUEST) == 1 and 'This consolidation cannot be used yet:' not in text, 'repair')
        sequence = [inputs[0], answers[0], inputs[1], answers[1], inputs[2], REQUEST]
        check(all(text.count(s) == 1 for s in sequence) and
              [text.index(s) for s in sequence] == sorted(text.index(s) for s in sequence), 'checkpoint-history')
        memo = lab.memo.read_bytes()
        if phase == 'checkpoint':
            check(not tools and not lab.side and lab.mind.read_text().count(OLD) == 1, 'initial-files')
            lab.expected_mind = lab.mind.read_text().replace(OLD, mission)
            lab.initial_memo = memo
            line, = memo.decode().splitlines()
            check(line.startswith(f'- [ ] (#{lab.originals[0][0]}) ') and before not in line and
                  'Current memo.md:\n'+line in text, 'memo-input')
            lab.side.append(phase)
            return None, lab.edit
        check(lab.side == ['checkpoint'] and memo == lab.initial_memo and
              lab.mind.read_text() == lab.expected_mind, 'scratch-mismatch')
        use, result = tools
        check(use['type'] == 'tool_use' and use['name'] == 'edit' and use['id'] == EDIT and
              use['input'] == lab.edit and result['type'] == 'tool_result' and result['tool_use_id'] == EDIT and
              not result.get('is_error') and 'Successfully replaced 1 block(s)' in json.dumps(result['content']),
              'edit-failed')
        # Copy the anchor from the resolved history, never from the expected seed.
        found, = re.findall(r'prior-[a-f0-9]{20}', text)
        lab.now = found+' '+summary+'\n'+('Keep the inventory in order. '*25).rstrip()
        lab.side.append(phase)
        return '<checkpoint>\n'+lab.now+'\n</checkpoint>', None

    check(turn == len(lab.chat) and not tools and REQUEST not in text and EDIT not in json.dumps(body) and
          'Successfully replaced 1 block(s)' not in text and '<checkpoint>' not in text, 'private-leak')
    if turn < 2:
        check(all(text.count(s) == 1 for s in inputs[:turn+1]+answers[:turn]) and
              not lab.side and FOLDED not in text, 'early-history')
    else:
        fold, = events('context_compaction')
        check(lab.side == ['checkpoint', 'private'] and text.count(FOLDED) == 1 and
              fold['summary'] in text and inputs[0] not in text, 'fold-prefix')
        # Inputs and replies are separate units: only the large seed input
        # leaves the tail. Its short reply still fits before the second input.
        markers = [mission, before, summary, answers[0], inputs[1], answers[1], inputs[2]]
        if turn == 3:
            markers += [answers[2], inputs[3]]
        check(all(text.count(s) == 1 for s in markers), 'anchor-count')
        check([text.index(s) for s in markers] == sorted(text.index(s) for s in markers), 'anchor-order')
    lab.chat.append(turn)
    return answers[turn], None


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
            check(0 < n < 16*1024*1024, 'request-size')
            start = time.perf_counter_ns()
            raw = self.rfile.read(n)
            read = time.perf_counter_ns()
            check(len(raw) == n, 'short-body')
            req = json.loads(raw)
            path = self.path.partition('?')[0]
            if path == '/v1/messages/count_tokens':
                return self.reply(dict(input_tokens=128))
            if path != '/v1/messages':
                return self.reply({}, 404)
            if not req.get('model') or not req.get('messages'):
                return self.reply(dict(type='error', error=dict(type='invalid_request_error', message='model is required')), 400)
            check(req['model'] == MODEL and req.get('stream'), 'wrong-route')
            with lab.lock:
                if lab.turn is None:
                    check('previous_message_id' not in req.get('thread', {}) and REQUEST not in str(req) and
                          not any(s in str(req) for s in (before, later, summary, EDIT)), 'late-request')
                    lab.probes += 1
                    return self.stream('incidental', None, 128, 12, None, None)
                i = len(lab.samples)
                check(i < len(PHASES) and lab.turn == (0, 1, 2, 2, 2, 3)[i], 'extra-request')
                phase = PHASES[i]
                body, mode, owner = resolve(req, phase)
                text, tool = respond(body, phase)
                first, end = self.stream(text, tool, USAGE[i], OUTPUT[i], phase, body if mode != 'full' else None)
                lab.samples.append(dict(phase=phase, mode=mode, from_phase=owner or 'none', body_bytes=n,
                                        body_read_ns=read-start, read_to_first_body_byte_ns=first-read,
                                        sse_write_ns=end-first, input_tokens=USAGE[i], output_tokens=OUTPUT[i]))
                lab.logical.append(paired(body))
        except Exception as exc:
            lab.errors.append(type(exc).__name__)
            diagnose('model', exc)

    def stream(self, text, tool, tokens, output, phase, body):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()

        def frame(event, **fields):
            data = json.dumps(dict(type=event, **fields))
            payload = f'event: {event}\ndata: {data}\n\n'.encode()
            if event == 'message_start':
                self.wfile.write(payload[:1])
                self.wfile.flush()
                self.first_byte_ns = time.perf_counter_ns()
                payload = payload[1:]
            self.wfile.write(payload)
            self.wfile.flush()

        ident = 'msg_'+secrets.token_hex(16)
        frame('message_start', message=dict(id=ident, type='message', role='assistant', model=MODEL, content=[],
              stop_reason=None, stop_sequence=None, usage=dict(input_tokens=tokens, output_tokens=0)))
        if tool:
            lab.tools += 1
            block = dict(type='tool_use', name='edit', id=EDIT, input={})
            delta = dict(type='input_json_delta', partial_json=json.dumps(tool))
            completed = dict(block, input=tool)
        else:
            block = dict(type='text', text='')
            delta = dict(type='text_delta', text=text)
            completed = dict(block, text=text)
        frame('content_block_start', index=0, content_block=block)
        frame('content_block_delta', index=0, delta=delta)
        frame('content_block_stop', index=0)
        frame('message_delta', delta=dict(stop_reason='tool_use' if tool else 'end_turn', stop_sequence=None),
              usage=dict(output_tokens=output))
        frame('message_stop')
        end = time.perf_counter_ns()
        if body is not None:
            # Under the same lock as resolution. Save only actual messages and
            # the block just streamed. Do not infer an omitted prefix from inputs.
            prior = dict(body, messages=[*body['messages'], dict(role='assistant', content=[completed])])
            lab.parents[ident] = (phase, prior, time.monotonic()+300)
            if phase == 'parent':
                lab.chat_parent = prior
        return self.first_byte_ns, end


def receipts(audit):
    chats = [json.loads(value)['model'] for value, in rows(
        "SELECT content_json FROM messages WHERE session_id=? AND type='result' ORDER BY context_seq")]
    side = audit['cache_attempts']
    check(len(chats) == 4 and len(side) == 2, 'audit-count')
    for i, item in enumerate(chats[:2]+side+chats[2:]):
        sample = lab.samples[i]
        usage = item['usage'] if i in (2, 3) else item['message']['usage']
        check((usage['input_tokens'], usage['output_tokens']) == (USAGE[i], OUTPUT[i]), 'usage-mismatch')
        attempt, = item['cache']['thread_attempts']
        check(attempt['mode'] == sample['mode'] and not attempt.get('failure') and
              attempt['body_bytes'] > 0, 'wire-audit')
        if i in (1, 2, 3):
            check(attempt.get('binding') == 'bound', 'unbound-reply')
        # The installed adapter measures a different hop, before model-hub forwarding.
        sample['adapter_bytes'] = attempt['body_bytes']
        sample['bound'] = int(attempt.get('binding') == 'bound')
        log(lab.stage, json.dumps(sample, sort_keys=True))


def walk(stage):
    configure()
    path = f'/api/sessions/{lab.sid}'
    for number, text in enumerate(inputs):
        lab.turn = number
        log(stage, 'turn', number+1)
        call(path+'/messages', dict(content=dict(text=text, attachments=[]),
                                    metadata=dict(client_message_id=secrets.token_hex(16))))

        def ended():
            turns = rows('SELECT state,terminal_outcome FROM session_turns WHERE session_id=?')
            if len(turns) != number+1 or any(s != 'terminal' for s, _ in turns):
                return False
            check(all(outcome == 'completed' for _, outcome in turns), 'failed-turn')
            return True

        wait(ended, 'turn-not-terminal')
        lab.turn = None
        results = rows("SELECT content_text FROM messages WHERE session_id=? AND type='result' ORDER BY context_seq")
        check(len(results) == number+1 and all(a in (r[0] or '') for a, r in zip(answers, results)), 'missing-answer')
        if number == 1:
            lab.originals = originals()
            check([row[2] for row in lab.originals] == inputs[:2], 'input-seed')
            check(not events('context_compaction') and not lab.side, 'premature-fold')
    check(originals()[:2] == lab.originals and [row[2] for row in originals()[2:]] == inputs[2:], 'lost-original')
    fold, = events('context_compaction')
    audit, = events('fork_turn')
    with lab.lock:
        check(not lab.errors and len(lab.samples) == len(lab.logical) == 6 and lab.chat == list(range(4)) and
              lab.side == ['checkpoint', 'private'] and lab.tools == 1, 'request-count')
    check(audit['outcome'] == 'completed' and audit['rounds'] == 1 and not audit.get('repair') and
          not audit.get('error') and not rows("SELECT 1 FROM agent_events WHERE session_id=? AND event_type='model_attempt'"),
          'repair-or-retry')
    receipts(audit)
    first_reply = rows("SELECT min(context_seq) FROM messages WHERE session_id=? AND type='result'")[0][0]
    check(fold['mode'] == 'normal' and fold['reason'] == 'threshold' and
          USAGE[1]+OUTPUT[1] < fold['threshold'] == 170904 <= fold['tokens_before'] < 175000 and
          fold['summarizer']['rounds'] == 1 and fold['first_kept_seq'] == first_reply, 'fold-shape')
    check(fold['mind'] == lab.expected_mind.rstrip('\n') and lab.mind.read_text() == lab.expected_mind and
          fold['checkpoint'] == lab.now and not fold['mind_truncated'] and fold['mind'] in fold['summary'], 'lost-content')
    check(not fold['memo'] and lab.memo.read_bytes() == lab.initial_memo, 'memo-changed')
    check(not rows("SELECT 1 FROM state_meta WHERE key='checkpoint_work:' || ?"), 'unpublished-work')
    check(not rows("SELECT 1 FROM agent_events WHERE session_id=? AND event_type='tool_result' AND context_seq IS NOT NULL"),
          'private-result-in-chat')
    sizes = [sample['body_bytes'] for sample in lab.samples]
    log(stage, 'requests', len(sizes), 'bytes', sum(sizes), 'checkpoint-bytes', sum(sizes[2:4]),
        'threshold', fold['threshold'], 'before', fold['tokens_before'], 'probes-excluded', lab.probes,
        'edits', lab.tools, 'repairs', 0, 'folds', 1, 'postfold', 2)
    return lab.logical, (fold['mind'], fold['checkpoint']), sizes


def arm(py, stage):
    global root, home, project, db, port, base, lab
    log('start', stage)
    with tempfile.TemporaryDirectory(prefix='parent-', dir=os.environ['RUNNER_TEMP']) as temp:
        root = Path(temp)
        home, project = root/'.avibe', root/'work'
        project.mkdir()
        (root/'run').mkdir(mode=0o700)
        db = home/'state'/'vibe.sqlite'
        with socket.socket() as sock:
            sock.bind((HOST, 0))
            port = sock.getsockname()[1]
        base = f'http://{HOST}:{port}'
        setup()
        with ThreadingHTTPServer((HOST, 0), Model) as lab:
            lab.dummy = secrets.token_hex(24)
            lab.errors, lab.chat, lab.side, lab.parents = [], [], [], {}
            lab.stage, lab.turn, lab.lock = stage, None, threading.Lock()
            lab.samples, lab.logical = [], []
            lab.tools = lab.probes = 0
            threading.Thread(target=lab.serve_forever, daemon=True).start()
            try:
                with service(py):
                    return walk(stage)
            finally:
                lab.shutdown()


if __name__ == '__main__':
    if not (sys.platform == 'linux' and sys.flags.isolated and os.environ.get('GITHUB_ACTIONS') == 'true'
            and os.environ.get('RUNNER_OS') == 'Linux' and len(sys.argv) == 4
            and all(Path(p).is_absolute() and Path(p).is_file() for p in sys.argv[1:])):
        sys.exit('Expected hosted Linux and three absolute installed interpreter paths under isolated Python')
    rc31, candidate, master = sys.argv[1:]
    before, later, summary = [tag+'-'+secrets.token_hex(10) for tag in ('prior', 'later', 'now')]
    mission = '- [ ] Reconcile inventory '+secrets.token_hex(10)
    inputs = ['x'*200000+' '+before, 'z'*60000+' record totals', 'y'*6000+' '+later, 'check-'+secrets.token_hex(10)]
    answers = ['reply-'+secrets.token_hex(10) for _ in inputs]
    try:
        original, old_result, old_sizes = arm(master, 'master')
        candidate_requests, new_result, new_sizes = arm(candidate, 'candidate')
        for phase, left, right in zip(PHASES, original, candidate_requests):
            check(left == right, 'different-logical-'+phase)
        check(old_result == new_result, 'different-mind-or-now')
        saved = old_sizes[2]-new_sizes[2]
        check(saved > len(inputs[0])+len(inputs[1]), 'no-prefix-saving')
        log('PASS', 'paired-arms', 2, 'same-logical-requests', 6, 'same-mind-and-now', 1,
            'first-checkpoint-bytes-saved', saved, 'both-checkpoint-bytes-saved', sum(old_sizes[2:4])-sum(new_sizes[2:4]))
    except Exception as exc:
        diagnose('walk', exc)
        sys.exit(1)
