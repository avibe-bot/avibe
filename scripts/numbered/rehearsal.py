"""Hosted Linux dummy-only handoff between two installed wheels, in one disposable home."""
import contextlib
import http.cookiejar
import json
import os
import re
import secrets
import socket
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
MODEL = 'claude-opus-5-6'
REQUEST = '<context-checkpoint-request>'
ENTRY = Path(__file__).resolve().with_name('entry.py')


def log(*values):
    print('REHEARSAL', *values, flush=True)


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


def setup(py):
    # Use the first installed wheel to provision one empty home; the second
    # wheel must consume the same installation and synthetic source row.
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
    proc = subprocess.run([py, '-I', '-c', cmd, str(port)], env=env(py), cwd=project,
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
def service(py, folder, cutoff):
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
        check(not folder.exists(), 'old-arm')
        controller = spawn('-I', str(ENTRY), str(folder), str(cutoff))
        api = spawn('-I', '-c', 'from vibe.ui_server import run_ui_server; import sys; '
                    'run_ui_server(sys.argv[1], int(sys.argv[2]))', HOST, str(port))
        wait(ready, 'ready', 100)
        wait(lambda: any(a['backend'] == 'vibey' for a in call('/api/agents')['agents']), 'vibey')
        if not healthy():
            call('/api/models/runtime/start', {})
            wait(healthy, 'engine', 30)
        yield controller, api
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
    if model is not None:
        # Existing provider/builtin rows already route through this sole source. The API accepts
        # expected_suppliers only for caller-added IDs. Do not overwrite an existing row's limits.
        # Check the effective route and the actual wire effort below rather than an optional list.
        log('catalog-existing')
        return sid
    model = next(m for m in call(api+'models/candidates')['candidates']['providers'] if m['id'] == MODEL)
    supplier, = model['suppliers']
    check((supplier['source_id'], supplier['model_id']) == (sid, MODEL), 'supplier')
    fields = ('id', 'display_name', 'origin', 'models_dev_id', 'context_window', 'max_output_tokens',
              'input_modalities', 'output_modalities', 'supports_tools', 'supports_reasoning', 'reasoning_efforts')
    baseline = [{k: m[k] for k in fields if k in m} for m in catalog]
    add = {k: model[k] for k in fields if k in model}
    add.update(context_window=200000, max_output_tokens=8192, input_modalities=['text'],
               output_modalities=['text'], supports_tools=True, supports_reasoning=True)
    if not add.get('reasoning_efforts'):
        add['reasoning_efforts'] = ['low', 'medium', 'high', 'xhigh', 'max']
    check('xhigh' in add['reasoning_efforts'], 'no-effort')
    desired = [m for m in baseline if m['id'] != MODEL] + [add]
    call(api+'models', dict(baseline=baseline, models=desired,
                            expected_suppliers={MODEL: [dict(source_id=sid, model_id=MODEL)]}), 'PUT')
    return sid


def verify_source(sid):
    api = '/api/models/agents/vibey/'
    source, = call('/api/models/sources')['sources']
    check(source['id'] == sid and call(api+'sources')['agent']['sources']['order'] == [sid], 'source-changed')
    chain, = call(api+'chain?model='+MODEL)['chain']['chain']
    check(chain['source_id'] == sid, 'chain')


def blocks(messages):
    for m in messages:
        body = m['content']
        if isinstance(body, str):
            yield dict(type='text', text=body)
        else:
            yield from body


def begin(prompt, history):
    fold = len(lab.results)+1
    check(fold <= 3 and lab.pending is None, 'unexpected-fold')
    match = re.search(r'Your scratch directory is (/.+?)\. It holds two files', prompt)
    check(match is not None, 'scratch-prompt')
    scratch = Path(match[1])
    check(scratch.is_relative_to(root) and '..' not in scratch.parts, 'scratch-root')
    heading = re.search(r'(?m)^Current mind\.md[^\n]*:\n', prompt)
    check(heading is not None, 'mind-prompt')
    displayed = prompt[heading.end():].partition('\n</context-checkpoint-request>')[0]
    labels, lines = {}, []
    for line in displayed.split('\n'):
        if lab.arm == 2 and line.strip() and not line.lstrip().startswith('#'):
            numbered = re.fullmatch(r'(@[0-9]+) (.+)', line)
            check(numbered is not None, 'missing-label')
            label, line = numbered.groups()
            check(label not in labels.values() and label != '@17', 'reserved-label')
            labels[len(lines)] = label
        lines.append(line)
    mind = '\n'.join(lines)
    check(re.search(r'@17(?![0-9])', mind) and '@999999' not in mind, 'literal-case')
    if lab.results:
        previous = lab.results[-1]
        check(mind == previous['mind'] and history.count(previous['now']) == 1, 'carry')
    elif lab.arm == 1:
        lab.initial = mind
    else:
        check(mind == lab.initial, 'different-seed')
    # Select a unique complete editable line from the request itself. Do not
    # change Mission membership or let new labels enter the lasting file.
    candidates = [i for i, line in enumerate(lines) if line.strip() and not line.lstrip().startswith(('#', '(none', '- [ ]', '- [x]'))
                  and '@' not in line and mind.count(line) == 1]
    check(candidates, 'no-control-line')
    index = candidates[-1]
    old = lines[index]
    new = old+' [record '+str(fold)+']'
    lines[index] = new
    now = 'Record '+str(fold)+': '+('Keep the inventory in order. '*25).rstrip()
    lab.pending = dict(fold=fold, mind='\n'.join(lines), now=now)
    attempts = []
    if fold == 1:
        # A real @17 occurs in the file. Only the numbered arm must reject
        # that bare address. On base, use a genuinely absent literal instead.
        attempts.append('@17' if lab.arm == 2 else '@999999')
    if fold == 2:
        attempts.append(labels[index]+' '+old if lab.arm == 2 else '@999999 '+old)
    attempts.append(labels[index] if lab.arm == 2 and fold != 2 else old)
    lab.calls = [(f'edit_{fold}_{i}', dict(path=str(scratch/'mind.md'), edits=[dict(oldText=value, newText=new)]))
                 for i, value in enumerate(attempts)]
    lab.prompt = prompt
    lab.sent = 0


def answer(req):
    # Reported usage is deliberately below the parent threshold so every
    # checkpoint POST must actually contain its complete history and receipts.
    check(req.get('model') == MODEL and req.get('stream') is True and
          req.get('output_config', {}).get('effort') == 'xhigh', 'model-effort')
    check(req.get('thread', {}).get('type') != 'continue', 'unexpected-continuation')
    parts = list(blocks(req['messages']))
    text = '\n'.join(b['text'] for b in parts if b['type'] == 'text')
    check(text.count(REQUEST) == 1 and text.count('</context-checkpoint-request>') == 1, 'non-checkpoint')
    history, _, suffix = text.partition(REQUEST)
    prompt = suffix.partition('</context-checkpoint-request>')[0]+'</context-checkpoint-request>'
    tools = [b for b in parts if b['type'] in ('tool_use', 'tool_result')]
    if not tools:
        begin(prompt, history)
    check(lab.pending is not None and lab.prompt == prompt and len(tools) == lab.sent*2, 'private-progress')
    for i in range(lab.sent):
        use, receipt = tools[2*i:2*i+2]
        ident, args = lab.calls[i]
        rejected = i+1 < len(lab.calls)
        check(use['type'] == 'tool_use' and use['id'] == ident and use['name'] == 'edit' and use['input'] == args,
              'call-changed')
        check(receipt['type'] == 'tool_result' and receipt['tool_use_id'] == ident and
              bool(receipt.get('is_error')) == rejected, 'receipt-outcome')
        content = json.dumps(receipt['content'])
        if not rejected:
            check('Successfully replaced 1 block(s)' in content, 'edit-not-applied')
    lab.posts += 1
    if lab.sent < len(lab.calls):
        ident, args = lab.calls[lab.sent]
        lab.sent += 1
        return dict(type='tool_use', name='edit', id=ident, input=args)
    lab.results.append(lab.pending)
    lab.pending = None
    return dict(type='text', text='<checkpoint>\n'+lab.results[-1]['now']+'\n</checkpoint>')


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
            with lab.lock:
                if not lab.released:
                    check(REQUEST not in str(req), 'early-fold')
                    lab.probes += 1
                    return self.stream(dict(type='text', text='incidental'))
                self.stream(answer(req))
        except Exception as exc:
            diagnose('model', exc)
            lab.errors.append(type(exc).__name__)

    def stream(self, block):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()

        def frame(event, **fields):
            data = json.dumps(dict(type=event, **fields))
            self.wfile.write(f'event: {event}\ndata: {data}\n\n'.encode())
            self.wfile.flush()

        frame('message_start', message=dict(id='msg_'+secrets.token_hex(16), type='message', role='assistant',
              model=MODEL, content=[], stop_reason=None, stop_sequence=None, usage=dict(input_tokens=8500, output_tokens=0)))
        tool = block['type'] == 'tool_use'
        if tool:
            initial = dict(block, input={})
            delta = dict(type='input_json_delta', partial_json=json.dumps(block['input']))
        else:
            initial = dict(type='text', text='')
            delta = dict(type='text_delta', text=block['text'])
        frame('content_block_start', index=0, content_block=initial)
        frame('content_block_delta', index=0, delta=delta)
        frame('content_block_stop', index=0)
        frame('message_delta', delta=dict(stop_reason='tool_use' if tool else 'end_turn', stop_sequence=None),
              usage=dict(output_tokens=100 if tool else 200))
        frame('message_stop')


def record(name):
    path = lab.folder/name
    check(not path.is_symlink() and path.is_file() and path.stat().st_size <= 4*1024*1024, 'record')
    return json.loads(path.read_bytes())


def inspect_results():
    done = record('done.json')
    if not done.get('ok'):
        log('stopped', done, 'model posts', lab.posts, 'at', record('failed.json') if (lab.folder/'failed.json').is_file() else [])
    check(done.get('ok') is True and done.get('drained') is True and done.get('folds') == 3, 'incomplete')
    check(len(lab.results) == 3 and lab.pending is None and lab.posts == 8, 'post-count')
    published = []
    for fold, expected in enumerate(lab.results, 1):
        metrics = record(f'metrics-{fold}.json')
        blind = record(f'blind-{fold}.json')
        edits = record(f'edits-{fold}.json')
        calls = edits['calls']
        rejected = int(fold != 3)
        check(metrics['fold'] == blind['fold'] == edits['fold'] == fold and metrics['completed'] is True and
              metrics['effort'] == 'xhigh' and metrics['requests'] == 2+rejected and not metrics['repairs'] and
              metrics['edits'] == metrics['tools'] == metrics['rounds'] == len(calls) == 1+rejected and
              metrics['rejected_edits'] == rejected and metrics['tokens']['input_tokens'] == 8500*(2+rejected),
              'metrics')
        check([c['rejected'] for c in calls] == ([True] if rejected else [])+[False] and
              all(c['target'] == 'mind.md' and c['tool'] == 'edit' for c in calls), 'edit-receipts')
        if fold == 1:
            check(calls[0]['edits'][0]['oldText'] == ('@17' if lab.arm == 2 else '@999999'), 'reserved-attempt')
        if fold == 2:
            check(metrics['label_plus_text'] == metrics['rejected_label_plus_text'] == 1, 'copied-attempt')
        kind = 'label_only' if lab.arm == 2 and fold != 2 else 'literal'
        check(calls[-1]['edits'][0]['kind'] == kind, 'success-kind')
        check(blind['mind'] == expected['mind'] and blind['now'] == expected['now'], 'settled-content')
        published.append((blind['mind'], blind['now'], blind['memo']))
        log('arm', lab.arm, 'fold', fold, 'requests', metrics['requests'], 'rejected', rejected, 'applied', kind)
    return published


def walk(py, arm, sid):
    lab.arm, lab.folder = arm, root/f'arm-{arm:02d}'
    lab.pending, lab.results, lab.posts = None, [], 0
    cutoff = int(time.time())+300
    with service(py, lab.folder, cutoff) as (controller, api):
        def exists(name):
            check(controller.poll() is None and api.poll() is None, 'service-exited')
            check(time.time() < cutoff, 'cutoff')
            return (lab.folder/name).is_file()

        wait(lambda: exists('ready.json'), 'arm-not-ready', 60)
        check(not lab.folder.is_symlink(), 'arm-link')
        ready = record('ready.json')
        # Field 22 after the parenthesized process name. Match only our child.
        ticks = Path(f'/proc/{controller.pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
        check(ready['pid'] == controller.pid and str(ready['birth_ticks']) == ticks, 'wrong-controller')
        if arm == 1:
            sid = configure()
        verify_source(sid)
        check(not exists('done.json') and not (lab.folder/'release.json').exists(), 'premature-done')
        tmp = lab.folder/'release.tmp'
        with tmp.open('x', encoding='utf-8') as out:
            json.dump(dict(arm=arm, row=sid), out)
        with lab.lock:
            lab.released = True
            tmp.replace(lab.folder/'release.json')
        wait(lambda: exists('done.json'), 'arm-not-done', 180)
        with lab.lock:
            published = inspect_results()
            lab.released = False
    return sid, published


def main():
    global root, home, project, port, base, lab
    check(sys.platform == 'linux' and sys.version_info[:2] == (3, 12) and sys.flags.isolated and
          os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('RUNNER_OS') == 'Linux' and
          len(sys.argv) == 3 and ENTRY.is_file(), 'hosted-arguments')
    first, second = map(Path, sys.argv[1:])
    check(all(p.is_absolute() and p.is_file() for p in (first, second)) and
          first.parent.resolve() != second.parent.resolve(), 'installed-interpreters')
    with tempfile.TemporaryDirectory(prefix='rehearse-', dir=os.environ['RUNNER_TEMP']) as temp:
        root = Path(temp).resolve()
        home, project = root/'.avibe', root/'work'
        project.mkdir()
        (root/'run').mkdir(mode=0o700)
        with socket.socket() as sock:
            sock.bind((HOST, 0))
            port = sock.getsockname()[1]
        base = f'http://{HOST}:{port}'
        setup(first)
        with ThreadingHTTPServer((HOST, 0), Model) as lab:
            lab.dummy = 'synthetic-'+secrets.token_hex(16)
            lab.errors, lab.lock, lab.released, lab.probes = [], threading.Lock(), False, 0
            threading.Thread(target=lab.serve_forever, daemon=True).start()
            try:
                sid, baseline = walk(first, 1, None)
                _, candidate = walk(second, 2, sid)
                check(candidate == baseline, 'different-publications')
                log('PASS', 'arms', 2, 'same-source', 1, 'same-mind-memo-now', 3, 'probes-excluded', lab.probes)
            finally:
                lab.shutdown()


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        diagnose('walk', exc)
        sys.exit(1)
