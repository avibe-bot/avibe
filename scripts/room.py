"""Hosted Linux paired walk: one stock service per installed wheel, only the model simulated.

A sparse mind with a long Lessons section can be stored in full yet reach
later requests only in part. Check the repair itself and both subsequent
engine requests, not just the success of the fold or the scratch file.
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
REFUSAL = 'mind.md is over its length limits: Lessons is about 6,500 tokens, at most 1,500'
EDIT = 'room_mind'
LESSON_HEADER = '# 4. Lessons\n'


def lessons_body(head, tail):
    # Checkpoint editorial units are four UTF-8 bytes, including the heading.
    # Use ASCII throughout, with whole distinct lines and a unique final line.
    start, end = '- '+head+'\n', '\n- '+tail
    room = 6500*4 - len(LESSON_HEADER+start+end)
    body = ''.join(f'- Sample {i:03}: verify the count against the original inventory.\n' for i in range(500))
    lessons = start+body[:room-80].rsplit('\n', 1)[0]
    pad = 6500*4 - len(LESSON_HEADER+lessons+end+'\n- ')
    lessons += '\n- '+'v'*pad+end
    check(len((LESSON_HEADER+lessons).encode()) == 26000, 'section-size')
    return lessons


def log(*values):
    print('ROOM', *values, flush=True)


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
    add.update(context_window=200000, max_output_tokens=8192, input_modalities=['text'],
               output_modalities=['text'], supports_tools=True, supports_reasoning=False)
    desired = [m for m in baseline if m['id'] != MODEL] + [add]
    call(api+'models', dict(baseline=baseline, models=desired,
                            expected_suppliers={MODEL: [dict(source_id=sid, model_id=MODEL)]}), 'PUT')
    check(call(api+'chain?model='+MODEL)['chain']['chain'][0]['source_id'] == sid, 'chain')
    pid = call('/api/projects', {'folder_path': str(project)})['id']
    lab.sid = call('/api/sessions', dict(project_id=pid, agent_backend='vibey', model=MODEL))['id']
    scratch = home/'state'/'agent_core'/'scratch'/lab.sid
    lab.mind, lab.memo = scratch/'mind.md', scratch/'memo.md'
    lab.edit = dict(path=str(lab.mind), edits=[dict(oldText='(none yet: mission)', newText=mission),
                                               dict(oldText='(none yet: lessons)', newText=lessons)])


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


def checkpoint(messages, text):
    check(lab.turn == 2 and not events('context_compaction'), 'not-synchronous')
    check(all(text.count(value) == 1 for value in inputs[:3]), 'missing-prefix')
    check(text.count(answers[0]) == 1 and text.count(answers[1]) == 1, 'missing-prefix-answer')
    memo = lab.memo.read_bytes()
    tools = [b for b in blocks(messages) if b['type'] in ('tool_use', 'tool_result')]
    if not tools:
        check(not lab.side and text.count(REQUEST) == 1, 'duplicate-first-step')
        lab.initial_memo = memo
        lab.expected_mind = lab.mind.read_text()
        for edit in lab.edit['edits']:
            check(lab.expected_mind.count(edit['oldText']) == 1, 'missing-template')
            lab.expected_mind = lab.expected_mind.replace(edit['oldText'], edit['newText'])
        check(lab.expected_mind.rstrip('\n').endswith(LESSON_HEADER+lessons) and
              '## Mission\n'+mission in lab.expected_mind and '- [x]' not in lab.expected_mind, 'mind-input')
        lines = memo.decode().splitlines()
        check(len(lines) == 2 and all(line.startswith(f'- [ ] (#{row[0]}) ') and not line.endswith(' ')
                                      for line, row in zip(lines, lab.originals)), 'memo-input')
        check('Current memo.md:\n'+memo.decode() in text, 'memo-not-on-wire')
        lab.side.append('edit')
        return None, lab.edit, 171000

    check(memo == lab.initial_memo, 'memo-modified')
    check(len(tools) == 2, 'tool-count')
    use, result = tools
    check(use['type'] == 'tool_use' and use['name'] == 'edit' and use['id'] == EDIT and
          use['input'] == lab.edit and result['type'] == 'tool_result' and result['tool_use_id'] == EDIT and
          not result.get('is_error') and 'Successfully replaced 2 block(s)' in json.dumps(result['content']), 'edit-failed')
    check(lab.mind.read_text() == lab.expected_mind, 'mind-not-edited')
    if text.count(REQUEST) == 1:
        check(lab.side == ['edit'] and REFUSAL not in text, 'unexpected-followup')
        lab.side.append('now')
        # The planted word is beyond the preview and even the fallback memo
        # truncation. Copy it from the actual prefix, never the scratch list.
        found, = re.findall(r'prior-[a-f0-9]{20}', text)
        lab.now = found+' '+summary+'\n'+('Keep the inventory in order. '*25).rstrip()
    else:
        # Return exactly the same now again; never shorten the file or put the
        # missing tail into the repair answer. Reject unrelated repair reasons.
        problem = text.rpartition('This consolidation cannot be used yet: ')[2].partition('. Correct it as asked above')[0]
        check(lab.side == ['edit', 'now'] and text.count(REQUEST) == 2 and problem.startswith(REFUSAL) and
              'memo.md' not in problem and 'structure' not in problem and text.count(lab.now) == 1, 'wrong-repair')
        lab.repair = problem
        lab.side.append('repair')
    return '<checkpoint>\n'+lab.now+'\n</checkpoint>', None, 178000


def respond(messages, thread):
    parts = list(blocks(messages))
    text = '\n'.join(b['text'] for b in parts if b['type'] == 'text')
    turn = lab.turn
    check(turn is not None and all(b['type'] != 'image' for b in parts), 'unexpected-request')
    if REQUEST in text:
        return checkpoint(messages, text)
    check(turn == len(lab.chat), 'duplicate-answer')
    if turn < 2:
        check(all(text.count(value) == 1 for value in inputs[:turn+1]) and not lab.side and FOLDED not in text,
              'unexpected-early-fold')
    else:
        fold, = events('context_compaction')
        check(lab.side and thread != 'continue', 'missing-new-prefix')
        check(text.count(FOLDED) == 1 and fold['summary'] in text and REQUEST not in text, 'wire-fold')
        check(inputs[0] not in text and inputs[1] not in text and text.count(inputs[2]) == 1, 'bad-cut')
        markers = [mission, head, before, summary, after]
        lab.tail_counts.append(text.count(tail))
        lab.whole_counts.append(text.count(LESSON_HEADER+lessons))
        if turn == 3:
            markers += [answers[2], inputs[3]]
        check(all(text.count(mark) == 1 for mark in markers), 'anchor-count')
        check([text.index(mark) for mark in markers] == sorted(text.index(mark) for mark in markers), 'anchor-order')
        lab.folded_sends += 1
    lab.chat.append(turn)
    # W=200000, O=8192, threshold=166808. The second reported usage
    # plus 140000 ASCII characters gives ~168k, with room for the large
    # Edit and a repair. The last input alone exceeds the 20k kept tail.
    return answers[turn], None, (56000, 133000, 50000, 57000)[turn]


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
            if thread == 'continue':
                # Resolve only the exact upstream prefix previously sent for
                # this parent. A thread continuation transmits a suffix alone.
                previous = req['thread']['previous_message_id']
                prefix = lab.parents.pop(previous, None)
                check(prefix is not None, 'unknown-parent')
                messages = [*prefix, *messages]
                lab.deltas += 1
            if lab.turn is None and REQUEST not in json.dumps(messages):
                lab.probes += 1
                return self.stream('incidental', None, 128, None)
            lab.uploads.append(n)
            self.stream(*respond(messages, thread), messages if thread else None)
        except Exception as exc:
            lab.errors.append(type(exc).__name__)
            diagnose('model', exc)

    def stream(self, text, tool, tokens, history):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()

        def frame(event, **fields):
            body = json.dumps(dict(type=event, **fields))
            self.wfile.write(f'event: {event}\ndata: {body}\n\n'.encode())
            self.wfile.flush()

        ident = 'msg_'+secrets.token_hex(8)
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
              usage=dict(output_tokens=6800 if tool else 12))
        if history is not None:
            lab.parents[ident] = [*history, dict(role='assistant', content=[completed])]
        frame('message_stop')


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
    log(stage, 'requests', len(lab.uploads), 'bytes', sum(lab.uploads), 'continuations', lab.deltas,
        'chat', len(lab.chat), 'checkpoint', len(lab.side), 'edits', lab.tools, 'repairs', lab.side.count('repair'),
        'probes', lab.probes, 'folds', 1, 'post-fold-requests', lab.folded_sends, 'memo-kept', len(fold['memo']),
        'lesson-tokens', len((LESSON_HEADER+lessons).encode())//4, 'tail-hits', lab.tail_counts,
        'whole-section-hits', lab.whole_counts, 'truncated', int(fold['mind_truncated']))
    baseline = stage == 'master'
    check(lab.side == ['edit', 'now'] + (['repair'] if baseline else []), 'repair-count')
    check(audit['outcome'] == 'completed' and audit['rounds'] == 1 and
          audit.get('repair') == lab.repair and bool(lab.repair) == baseline, 'repair-audit')
    check(lab.tools == 1 and lab.folded_sends == 2 and len(lab.uploads) == 6+int(baseline), 'request-count')
    check(fold['mode'] == 'normal' and fold['reason'] == 'threshold' and fold['tokens_before'] >= fold['threshold'] and
          fold['summarizer']['rounds'] == 1 and fold['first_kept_seq'] == originals()[2][0], 'fold-shape')
    check(fold['mind'] == lab.expected_mind.rstrip('\n') and lab.mind.read_text() == lab.expected_mind and
          fold['mind'].count(tail) == 1 and fold['checkpoint'] == lab.now, 'lost-content')
    check(not fold['memo'] and lab.memo.read_bytes() == lab.initial_memo, 'memo-changed')
    check(fold['mind_truncated'] is baseline and fold['summary'].count(tail) == int(not baseline), 'summary-fit')
    check((fold['mind'] in fold['summary']) == (not baseline), 'whole-mind')
    check(lab.tail_counts == lab.whole_counts == [int(not baseline)]*2, 'outbound-fit')
    check(not rows("SELECT 1 FROM state_meta WHERE key='checkpoint_work:' || ?"), 'unpublished-work')
    return fold['mind'], fold['checkpoint']


def arm(py, stage):
    global root, home, project, db, port, base, lab
    log('start', stage)
    with tempfile.TemporaryDirectory(prefix='room-', dir=os.environ['RUNNER_TEMP']) as temp:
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
            lab.errors, lab.chat, lab.side, lab.parents, lab.uploads = [], [], [], {}, []
            lab.turn = lab.repair = None
            lab.tail_counts, lab.whole_counts = [], []
            lab.tools = lab.probes = lab.deltas = lab.folded_sends = 0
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
    before, after, head, tail, summary = [tag+'-'+secrets.token_hex(10) for tag in ('prior', 'later', 'head', 'tail', 'now')]
    mission = '- [ ] Reconcile inventory '+secrets.token_hex(10)
    lessons = lessons_body(head, tail)
    # Bound the final follow-up above the thread-delta budget to inspect
    # the actual full body twice, not a reconstructed thread witness.
    inputs = ['x'*200000+' '+before, 'z'*36000+' record totals', 'y'*140000+' '+after,
              'q'*30000+' check-'+secrets.token_hex(10)]
    answers = ['reply-'+secrets.token_hex(10) for _ in inputs]
    try:
        original = arm(master, 'master')
        fixed = arm(candidate, 'candidate')
        check(original == fixed, 'different-mind-or-now')
        log('PASS', 'paired-arms', 2, 'same-mind-and-now', 1, 'repairs-saved', 1)
    except Exception as exc:
        diagnose('walk', exc)
        sys.exit(1)
