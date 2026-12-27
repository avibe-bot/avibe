"""Hosted backend exercise only. Two installed interpreters, one empty home, one synthetic upstream."""
import base64
import contextlib
import hashlib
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

assert os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('RUNNER_OS') == 'macOS'
old, new = sys.argv[1:]
root = Path(tempfile.mkdtemp(prefix='mem-', dir='/private/tmp'))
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
limit = 24 * 1024 * 1024


def log(*args):
    print('WALK', *args, flush=True)


def check(ok, code):
    if not ok:
        raise AssertionError(code)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def env(py):
    return dict(HOME=str(root), AVIBE_HOME=str(home), AGENT_DEFAULT_CWD=str(project), LANG='en_US.UTF-8',
                TMPDIR=str(root), PATH=f'{Path(py).parent}:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin',
                AVAULT_STORE='file', AVAULT_HOME=str(root/'ipc-vault'), VIBE_SHOW_RUNTIME_OFFLINE='1',
                VIBE_INSTALL_SKIP_ASKILL='1', VIBE_ASKILL_AUTO_UPDATE='0',
                PYTHONNOUSERSITE='1', NO_PROXY='127.0.0.1,localhost', XDG_CONFIG_HOME=str(root/'config'),
                XDG_CACHE_HOME=str(root/'cache'), XDG_STATE_HOME=str(root/'state'), XDG_DATA_HOME=str(root/'data'))


def setup():
    # Use only the wheel's verified dependencies on the disposable runner.
    cmd = '''
import os, random, sys
from pathlib import Path
from config import paths
from core.services import settings
from vibe.model_hub_runtime.installer import EngineRuntimeManager
from PIL import Image, ImageDraw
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
for i in range(16):
    w,h = (850,520) if i < 2 else (1400,1200)
    image = Image.frombytes('RGB', (w,h), random.Random(i).randbytes(3*w*h))
    d=ImageDraw.Draw(image)
    d.rectangle((8,8,510,118),fill='#eceff1')
    d.text((20,30),f'Fixture {i}: inventory',fill='black',font_size=38)
    image.save(f'{i}.png' if i<2 else f'{i}.webp', quality=90)
'''
    run = subprocess.run([old, '-I', '-c', cmd, str(port)], cwd=project, env=env(old), capture_output=True, timeout=180)
    if run.returncode:
        log('setup diagnostics', [line.split(b'line ')[1].split(b',')[0].decode() for line in run.stderr.splitlines()
                                 if b'File "<string>", line ' in line],
            *[s for s in ('AssertionError', 'FileNotFoundError', 'ImportError', 'AttributeError',
                                               'PermissionError', 'TypeError', 'ValueError') if s.encode() in run.stderr])
        raise AssertionError('setup')


class Local(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise RuntimeError('redirect')


def call(path, payload=None, method=None, *, binary=False):
    headers = {'Origin': base}
    data = None
    if payload is not None:
        headers.update({'X-Vibe-CSRF-Token': call('/api/csrf-token')['csrf_token'], 'Content-Type': 'application/json'})
        data = json.dumps(payload).encode()
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with client.open(req, timeout=45) as res:
            data = res.read()
            return data if binary else json.loads(data or b'{}')
    except urllib.error.HTTPError as exc:
        try:
            error = json.loads(exc.read()).get('error')
        except (ValueError, AttributeError):
            error = None
        if path != '/ready':
            log('http', req.get_method(), path.partition('/api/')[2].partition('/')[0], exc.code, enum(error))
        raise


def enum(value):
    return value if isinstance(value, str) and re.fullmatch('[a-z][a-z_]{1,50}', value) else '-'


def status():
    runtime = call('/api/models/runtime/status')['runtime']
    detail = runtime['status']
    log('runtime', enum(detail['health']), detail.get('verified') is True,
        bool(detail.get('listening')), enum(detail.get('error_key')), runtime['enabled'] is True)
    return detail['health']


def rows(sql, *args):
    with contextlib.closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=3)) as conn:
        return conn.execute(sql, args).fetchall()


def wait(fn, code, seconds=60):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        check(not lab.errors, 'upstream')
        if fn():
            return
        time.sleep(.2)
    raise AssertionError(code)


@contextlib.contextmanager
def service(py, stage):
    global client
    log('start', stage)
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), Local(),
                                         urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    with (root/f'{stage}.log').open('wb') as out:
        proc = subprocess.Popen([py, '-I', '-m', 'vibe.service_main'], cwd=project, env=env(py), stdout=out,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    try:
        def ready():
            check(proc.poll() is None, 'service-exited')
            try:
                return call('/ready').get('ready') is True
            except (OSError, ValueError):
                return False
        wait(ready, 'ready', 90)
        inode = db.stat().st_ino
        assert getattr(lab, 'inode', inode) == inode
        lab.inode = inode
        log('ready', stage, proc.pid, inode)
        wait(lambda: any(a['backend'] == 'vibey' for a in call('/api/agents')['agents']), 'vibey')
        if status() != 'ok':
            call('/api/models/runtime/start', {})
            wait(lambda: status() == 'ok', 'hub-readiness', 15)
        yield
        check(proc.poll() is None, 'lost-service')
    finally:
        lab.release.set()
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=50)
        log('end', stage, proc.returncode)


def configure():
    log('source')
    api = '/api/models/agents/vibey/'
    assert not call('/api/models/sources')['sources']
    lab.dummy = secrets.token_hex(24)
    call('/api/models/sources', dict(kind='api_key', vendor='anthropic', protocol='anthropic',
                                    display_name='Synthetic', base_url=f'http://127.0.0.1:{lab.server_port}',
                                    key=lab.dummy))
    source, = call('/api/models/sources')['sources']
    sid = source['id']
    if call(api+'sources')['agent']['sources']['order'] != [sid]:
        call(api+'sources', {'order': [sid]}, 'PUT')
    log('source-added')
    catalog = call(api+'models')['agent']['catalog_models']
    candidate = next((m for m in catalog if m['id'] == model), None)
    if candidate is None:
        candidate = next(m for m in call(api+'models/candidates')['candidates']['providers'] if m['id'] == model)
        supplier, = candidate['suppliers']
        assert (supplier['source_id'], supplier['model_id']) == (sid, model)
    fields = ('id', 'display_name', 'origin', 'models_dev_id', 'context_window', 'max_output_tokens',
              'input_modalities', 'output_modalities', 'supports_tools', 'supports_reasoning', 'reasoning_efforts')
    baseline = [{k: m[k] for k in fields if k in m} for m in catalog]
    add = {k: candidate[k] for k in fields if k in candidate}
    add.update(context_window=128000, max_output_tokens=4096, input_modalities=['text', 'image'],
               output_modalities=['text'], supports_tools=True, supports_reasoning=False)
    desired = [m for m in baseline if m['id'] != model] + [add]
    call(api+'models', dict(baseline=baseline, models=desired,
                             expected_suppliers={model: [dict(source_id=sid, model_id=model)]}), 'PUT')
    assert call(api+'chain?model='+model)['chain']['chain'][0]['source_id'] == sid
    lab.project_id = call('/api/projects', {'folder_path': str(project)})['id']
    log('configured')


def session():
    return call('/api/sessions', dict(project_id=lab.project_id, agent_backend='vibey', model=model))['id']


def file(i):
    return project / (f'{i}.png' if i < 2 else f'{i}.webp')


def images(data):
    if isinstance(data, list):
        for item in data:
            yield from images(item)
    if isinstance(data, dict):
        if data.get('type') == 'image':
            raw = base64.b64decode(data['source']['data'], validate=True)
            yield data['source']['media_type'], digest(raw), len(raw)
        elif 'content' in data:
            yield from images(data['content'])


def check_lookup(req, label):
    # The second user breakpoint moves with the conversation. Compare the full
    # prefix at the Read result, not just the two images, ignoring marker locations.
    def unmarked(value):
        if isinstance(value, list):
            return [unmarked(v) for v in value]
        if isinstance(value, dict):
            return {k: unmarked(v) for k, v in value.items() if k != 'cache_control'}
        return value

    messages = req['messages']
    index, = [i for i, m in enumerate(messages) if m['role'] == 'user' and isinstance(m['content'], list)
              and any(b.get('tool_use_id') == 'read_pair' for b in m['content'])]
    block = messages[index]['content'][-1]
    assert block['type'] == 'tool_result'
    # Cache writes and lookups need not mark the very same block. Verify the
    # original write, the replay prefix and the next marked lookup independently.
    blocks = [block]
    for message in messages[index+1:]:
        content = message['content']
        blocks.extend(content if isinstance(content, list) else [{}])
    points = [n for n, item in enumerate(blocks) if item.get('cache_control', {}).get('type') == 'ephemeral']
    log('Read and later markers', label, len(blocks), points)
    assert len(list(images(messages[:index+1]))) == 2
    parts = [req['model'], req['tools'], req['system'], messages[:index+1]]
    fingerprints = [digest(json.dumps(unmarked(part), ensure_ascii=False, separators=(',', ':'),
                                      sort_keys=True).encode()) for part in parts]
    if label == 'pair':
        assert points == [0]
        lab.lookup = fingerprints
    else:
        matched = [a == b for a, b in zip(lab.lookup, fingerprints)]
        log('cacheable prefix model tools system messages', matched)
        lab.prefix_ok = all(matched) and bool(points) and points[0] < 20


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
        listing = self.path.split('?')[0] == '/v1/models'
        log('discovery', listing, self.matches())
        if not self.matches():
            return self.reply({}, 403)
        if not listing:
            return self.reply({}, 404)
        self.reply(dict(data=[dict(id=model, type='model', display_name=model, created_at='2026-01-01T00:00:00Z')],
                        has_more=False))

    def do_POST(self):
        try:
            if not self.matches():
                return self.reply({}, 403)
            n = int(self.headers['Content-Length'])
            assert 0 < n < 45 * 1024 * 1024
            req = json.loads(self.rfile.read(n))
            path = self.path.split('?')[0]
            if path == '/v1/messages/count_tokens':
                return self.reply(dict(input_tokens=128))
            if path != '/v1/messages':
                return self.reply({}, 404)
            if not req.get('model') or not req.get('messages'):
                log('protocol-probe', n)
                return self.reply(dict(type='error', error=dict(type='invalid_request_error', message='model is required')), 400)
            if req.get('model') != model or not req.get('stream'):
                return self.reply({}, 400)
            messages = req['messages']
            label = lab.label
            raw = json.dumps(messages, ensure_ascii=False)
            if not label or ('synthetic-' + label not in raw and '<context-checkpoint-request>' not in raw):
                kind = 'incidental'
            elif '<context-checkpoint-request>' in raw:
                kind = 'continue' if 'edit_fixture' in raw else 'edit'
            elif lab.read is not None and 'read_' + label not in raw:
                kind = 'read'
            else:
                kind = 'answer'
            pics = list(images(messages))
            log('received', label, kind, n, len(pics), [p[0] for p in pics[:2]])
            if kind != 'incidental':
                lab.seen.append((kind, pics, n))
            if kind == 'continue':
                assert 'tool_result' in raw and 'HALF_REPLY' not in raw
            if kind == 'answer' and label in ('pair', 'replay'):
                check_lookup(req, label)
            if kind == 'answer' and label.startswith('resume'):
                assert 'summary_marker' in raw and 'HALF_REPLY' not in raw
            tool = kind in ('read', 'edit')
            if kind == 'edit':
                path = state/'agent_core'/'scratch'/lab.sid/'mind.md'
                assert path.exists() and '(none yet: agreements)' in path.read_text()
                args = {'path': str(path), 'edits': [{'oldText': '(none yet: agreements)', 'newText': '- keep the blue umbrella'}]}
            elif kind == 'read':
                args = {'path': str(file(lab.read))}
            elif kind == 'continue':
                reply = 'HALF_REPLY' if lab.hold else '<checkpoint>\nsummary_marker\n' + 'Keep the notes in order. ' * 32 + '\n</checkpoint>'
            else:
                reply = 'answer-' + label
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()

            def frame(event, **fields):
                body = json.dumps(dict(type=event, **fields))
                self.wfile.write(f'event: {event}\ndata: {body}\n\n'.encode())
                self.wfile.flush()

            msg = dict(id='msg_'+secrets.token_hex(8), type='message', role='assistant', model=model, content=[],
                       stop_reason=None, stop_sequence=None, usage=dict(input_tokens=90000 if label.startswith('long') else 7000,
                                                                        output_tokens=0))
            frame('message_start', message=msg)
            if tool:
                block = dict(type='tool_use', name=kind, id='edit_fixture' if kind == 'edit' else 'read_'+label, input={})
                delta = dict(type='input_json_delta', partial_json=json.dumps(args))
            else:
                block = dict(type='text', text='')
                delta = dict(type='text_delta', text=reply)
            frame('content_block_start', index=0, content_block=block)
            frame('content_block_delta', index=0, delta=delta)
            if kind == 'continue' and lab.hold:
                lab.entered.set()
                assert lab.release.wait(45)
                return
            frame('content_block_stop', index=0)
            frame('message_delta', delta=dict(stop_reason='tool_use' if tool else 'end_turn', stop_sequence=None),
                  usage=dict(output_tokens=12))
            frame('message_stop')
        except BaseException as exc:
            lab.errors.append(type(exc).__name__)
            log('upstream error', type(exc).__name__, traceback.extract_tb(exc.__traceback__)[-1].lineno)


def send(sid, label, *, attach=(), read=None, pad=0, hold=False):
    lab.sid, lab.label, lab.hold, lab.read = sid, label, hold, read
    lab.seen = []
    lab.entered, lab.release = threading.Event(), threading.Event()
    log('send', label)
    refs = []
    for i in attach:
        path = file(i)
        upload = call(f'/api/sessions/{sid}/attachments', dict(upload_id=secrets.token_hex(12), name=path.name,
                      mime='image/'+path.suffix[1:], data=base64.b64encode(path.read_bytes()).decode()))
        refs.append({'token': upload['token']})
        lab.originals[i] = upload['token']
    content = dict(text='synthetic-' + label + ' ' + 'x'*pad, attachments=refs)
    call(f'/api/sessions/{sid}/messages', dict(content=content, metadata=dict(client_message_id=secrets.token_hex(16))))
    if hold:
        wait(lab.entered.is_set, 'checkpoint-not-held')
        check(call(f'/api/sessions/{sid}/cancel', {}).get('ok'), 'stop')
        lab.release.set()
    else:
        wait(lambda: rows('SELECT 1 FROM messages WHERE session_id=? AND type=? AND content_text LIKE ?',
                          sid, 'result', '%answer-'+label+'%'), 'missing-result')
    wait(lambda: not rows("SELECT 1 FROM session_turns WHERE session_id=? AND state!='terminal'", sid), 'terminal')
    lab.label = ''
    return lab.seen


def original(i):
    assert call('/api/media/' + lab.originals[i], binary=True) == file(i).read_bytes()


def journal(sid):
    return rows('SELECT value_json FROM state_meta WHERE key=?', 'checkpoint_work:'+sid)


def stopped(name, off=False, sid=None):
    sid = sid or session()
    send(sid, 'long'+name, pad=200000)
    seen = send(sid, 'fold'+name, pad=78000, hold=True)
    assert [r[0] for r in seen] == ['edit', 'continue']
    saved = journal(sid)
    if off:
        assert not saved
    else:
        step = json.loads(saved[0][0])[1]
        assert step['rounds'] == 1 and not step['complete'] and len(step['messages']) == 2
        assert 'blue umbrella' in step['files']['mind.md'] and 'HALF_REPLY' not in saved[0][0]
    return sid


def resume(sid, label, fresh):
    seen = send(sid, 'resume'+label)
    assert [r[0] for r in seen] == (['edit'] if fresh else []) + ['continue', 'answer']
    folds = rows("SELECT content_json FROM agent_events WHERE session_id=? AND event_type='context_compaction'", sid)
    assert len(folds) == 1 and 'blue umbrella' in folds[0][0]


def walk():
    with service(old, 'baseline'):
        configure()
        partner = call('/api/sessions/main')['session']['id']
        assert partner == 'ses_main'
        call('/api/sessions/' + partner, {'model': model}, 'PATCH')
        a, b = session(), session()
        for sid, label in [(a, 'baseline6'), (b, 'baseline8')]:
            send(sid, label)
    with service(new, 'candidate'):
        direct = stopped('direct', sid=partner)
        resume(direct, 'direct', False)
        assert not journal(direct)
        log('main partner resumed Stop with one completed Edit')
        flag = state / 'disable-checkpoint-work'
        flag.touch()
        resume(stopped('off', True), 'off', True)
        flag.unlink()
        back = stopped('back')
        log('row 2 Stop, off and pending verified')
        seen = send(a, 'pair', attach=[0], read=1)
        assert [r[0] for r in seen] == ['read', 'answer']
        pair = seen[-1][1]
        assert len(pair) == 2 and len({p[1] for p in pair}) == 2
        for i, (mime, sha, size) in enumerate(pair):
            assert mime == 'image/webp' and size <= .9 * file(i).stat().st_size
        original(0)
        sent = []
        for i in range(2, 16):
            sent.append(digest(file(i).read_bytes()))
            _, pics, size = send(b, 'batch'+str(i), attach=[i])[-1]
            hashes = [p[1] for p in pics]
            assert hashes and hashes[-1] == sent[-1]
            if len(hashes) < len(sent):
                full = sum(4*((file(j).stat().st_size+2)//3) for j in range(2, i+1))
                assert full > limit and size <= limit and hashes == sent[-len(hashes):] and sent[0] not in hashes
                log('row 8 image base64 alone before cut, body after', full, size)
                break
            assert sent == hashes
        else:
            raise AssertionError('no-cut')
        original(2)
    with service(new, 'cold'):
        assert send(a, 'replay')[-1][1] == pair
        check(lab.prefix_ok, 'cold-prefix')
        original(0)
        assert send(b, 'cold')[-1][1] == pics
        reread = send(b, 'again', read=2)
        assert [r[0] for r in reread] == ['read', 'answer'] and reread[-1][1][-1][1] == sent[0]
        original(2)
        log('rows 6/8 cold replay and Read verified')
    with service(old, 'rollback'):
        resume(back, 'back', True)
        assert len(send(a, 'rollback6')[-1][1]) == 2
        assert send(b, 'rollback8')[-1][1][-1][1] == sent[0]
        original(0)
        original(2)
    with service(new, 'forward'):
        send(back, 'forward2')
        assert not journal(back)
        assert send(a, 'forward6')[-1][1] == pair
        assert send(b, 'forward8')[-1][1][-1][1] == sent[0]
        original(0)
        original(2)
    assert not lab.errors
    log('PASS 2 6 8')


try:
    setup()
    with ThreadingHTTPServer(('127.0.0.1', 0), Model) as lab:
        lab.label, lab.errors, lab.release, lab.originals = '', [], threading.Event(), {}
        threading.Thread(target=lab.serve_forever, daemon=True).start()
        try:
            walk()
        finally:
            lab.shutdown()
except Exception as exc:
    log('failed', type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__) if f.filename == __file__])
    if isinstance(exc, AssertionError) and exc.args:
        log('check', enum(str(exc.args[0]).replace('-', '_')))
    if db.exists():
        log('turns', rows('SELECT state,terminal_outcome,count(*) FROM session_turns GROUP BY 1,2'))
    for path in [*root.glob('*.log'), *(home/'logs').glob('*.log')]:
        content = path.read_text(errors='replace')
        for word in ('ValueError', 'RuntimeError', 'PermissionError', 'ImportError', 'FileNotFoundError', 'Traceback',
                     'AttributeError', 'ConnectionError', 'TypeError', 'KeyError', 'ModuleNotFoundError', 'OSError',
                     'avault_unavailable', 'engine_down', 'credential_unavailable', 'Keychain', 'engine_withdrawn',
                     'runtime_unavailable', 'not_ready', 'discovery_failed', 'encryption_failed', 'storage_failed'):
            if word in content:
                log('service-log', word, content.count(word))
    sys.exit(1)
