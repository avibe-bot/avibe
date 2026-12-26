"""One disposable Linux CLI installation, real service and real command host; never run on a workstation."""
import http.cookiejar
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from time import monotonic as now

import model_route
import wire

ROOT = Path(__file__).resolve().parent
CLI = ROOT / 'env/bin/vibe'
UI = 'http://127.0.0.1:5123'
WEB = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
WEB.addheaders = [('X-Avibe-Input-Source', 'browser')]
IDS, SENT, TURNS, PROCS = {}, {}, {}, {}


def wait(fn, what, seconds=60, interval=.15):
    limit = now() + seconds
    while now() < limit:
        if value := fn():
            return value
        time.sleep(interval)
    raise TimeoutError(what)


def http(path, body=None, method=None):
    headers = {'Origin': UI, 'Content-Type': 'application/json'}
    if body is not None:
        headers['X-Vibe-CSRF-Token'] = http('/api/csrf-token')['csrf_token']
    req = urllib.request.Request(UI + path, None if body is None else json.dumps(body).encode(), headers, method=method)
    try:
        with WEB.open(req, timeout=10) as response:
            result = json.load(response)
    except urllib.error.HTTPError as e:
        try:
            code = str(json.load(e).get('code', ''))
            print('HTTP', e.code, path, code if re.fullmatch(r'[a-z_]{1,64}', code) else '-')
        except (AttributeError, ValueError):
            pass
        raise
    assert result.get('ok') is not False, path
    return result


def room(key):
    return 'ses_' + wire.BOT[key]


def rows(sql):
    # Read only through this installation's own diagnostic CLI. Do not expose result text to CI.
    p = subprocess.run([CLI, 'data', 'query', '--sql-file', '-', '--format', 'json'], input=sql,
                       text=True, capture_output=True, timeout=25)
    assert p.returncode == 0, ('query', p.returncode, re.findall(r'\b\w+Error\b', p.stderr)[-3:])
    return json.loads(p.stdout)['rows']


def delivery_rows():
    data = rows('''select d.id,d.state,d.session_id,d.turn_id,t.state as phase,t.terminal_outcome as outcome
                   from message_deliveries d left join session_turns t on t.id=d.turn_id
                   where d.session_id in ('ses_juniper','ses_kestrel','ses_elm','ses_linden','ses_cedar','ses_pine','ses_spruce')''')
    return {k: r for k, did in IDS.items() for r in data if r['session_id'] == room(k) and r['id'] in (did, 'topic:' + did)}


def say(k):
    assert k not in SENT
    SENT[k] = now()
    IDS[k] = http('/api/sessions/' + room(k) + '/messages', dict(text=f'ticket {k}: inventory please',
                  metadata=dict(client_message_id=str(uuid.uuid4()))))['delivery_id']
    print('submitted', k, round(SENT[k], 3))


def accepted():
    found = delivery_rows()
    if len(found) != len(IDS) or any(not r['turn_id'] or r['state'] != 'accepted' for r in found.values()):
        return False
    assert all(r['phase'] != 'terminal' for r in found.values())
    for k, r in found.items():
        assert TURNS.setdefault(k, r['turn_id']) == r['turn_id']
    print('accepted, active', TURNS)
    return True


def proc(pid):
    path = Path('/proc') / str(pid)
    try:
        if path.stat().st_uid == os.getuid():
            f = (path / 'stat').read_text().rsplit(')', 1)[1].split()
            if f[0] not in ('Z', 'X'):
                return pid, int(f[19])
    except (FileNotFoundError, ProcessLookupError):
        pass


def argv(pid):
    try:
        return (Path('/proc') / str(pid) / 'cmdline').read_bytes().rstrip(b'\0').split(b'\0')
    except OSError:
        return []


def sleepers():
    return [p for d in Path('/proc').glob('[0-9]*') if (p := proc(int(d.name))) and
            argv(p[0]) in ([b'sleep', b'300'], [b'/bin/sleep', b'300'], [b'/usr/bin/sleep', b'300'])]


def job(k, stage):
    path = ROOT / f'{k}-{stage}'
    return json.loads(path.read_text()) if path.is_file() else None


def live(k):
    pid, birth = PROCS[k]
    if proc(pid) != (pid, birth):
        return False
    return PROCS[k] in sleepers() if k == 'E1' else not job(k, 'finish') and argv(pid)[-2:] == [os.fsencode(ROOT / 'job.py'), k.encode()]


def observe(stage):
    alive = {k: live(k) for k in PROCS}
    print(stage, round(now(), 3), 'pid/birth', PROCS, 'alive', alive)
    assert all(alive.values())


def holder():
    # Nonintrusive: do not even briefly acquire the lock the next service needs.
    from vibe.runtime import get_service_lock_path
    st = get_service_lock_path().stat()
    target = f'{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}'
    return [int(fields[4]) for line in Path('/proc/locks').read_text().splitlines()
            if (fields := line.split())[1] == 'FLOCK' and fields[5] == target]


def ready(n):
    from vibe.runtime import read_service_instance_lock_record
    record = read_service_instance_lock_record() or {}
    if record.get('phase') != 'running' or record.get('avibe_version') != '3.2.15rc' + str(n):
        return None
    pid = record['pid']
    if holder() != [pid] or not proc(pid):
        return None
    assert (ROOT / f'model-{pid}').is_file(), 'fixture model not attached'
    try:
        status = http('/status')
        if status.get('service_pid') == pid and status.get('running'):
            print('ready', record['avibe_version'], proc(pid), round(now(), 3))
            return proc(pid)
    except (OSError, ValueError):
        return None


def unread():
    with wire.LOCK:
        return not any(w['k2_any'] for w in wire.WIRE)


def upgrade(old):
    observe('before swap')
    swap = now()
    wheel, = ROOT.glob('avibe_os-3.2.15rc28-*.whl')
    subprocess.run([sys.executable, '-m', 'pip', 'install', '--no-deps', '--no-index', '--no-compile', str(wheel)],
                   check=True, timeout=40)
    assert proc(old[0]) == old and holder() == [old[0]] and unread()
    observe('before restart')
    cut = now()
    with (ROOT / 'restart.out').open('wb') as out:
        restart = subprocess.Popen([CLI, 'restart'], stdout=out, stderr=subprocess.STDOUT)
    wait(lambda: proc(old[0]) != old and not holder(), 'no observed service gap', 50, .005)
    death = now()
    observe('old gone, lock free')
    assert not holder() and unread()
    print('old exited; no K2 anywhere on wire; swap s', round(cut-swap, 3), 'stop s', round(death-cut, 3))
    new = wait(lambda: ready(28), 'rc28 serving', 85)
    up = now()
    assert new != old and proc(old[0]) != old
    # Linux start ticks prove this was the actual inter-service gap, not a later free lock.
    assert new[1] / os.sysconf('SC_CLK_TCK') >= death - .02
    observe('rc28 ready')
    print('start s', round(up-death, 3), 'restart total s', round(up-cut, 3))
    assert restart.wait(timeout=30) == 0
    return death


def page(k):
    return http('/api/sessions/' + room(k) + '/messages?limit=200')['messages']


def text(m):
    return (m.get('text') or m.get('content_text') or '').strip()


def expected(k):
    if k in ('K2', 'L2', 'S3'):
        return 'receipt ' + k
    if b := job(k, 'finish'):
        return f"receipt {k} {b['word'][-10:]}"


def one(items):
    assert len(items) == 1, len(items)
    return items[0]


def audit(k, pages, after, death):
    r = after[k]
    assert r['state'] == 'accepted' and r['turn_id'] == TURNS[k] and r['phase'] == 'terminal' and r['outcome'] == 'completed'
    first = one([w['at'] for w in wire.WIRE for letter in w['new'] if letter == k])
    assert max(w['copies'][k] for w in wire.WIRE) == 1
    assert (first > death) == (k in ('K2', 'L1', 'L2', 'D1'))
    one([w for w in wire.WIRE if w['action'] == k])
    sid, mid = one([(sid, m['id']) for sid, messages in pages.items() for m in messages if text(m).startswith('receipt ' + k)])
    assert sid == room(k) and one([text(m) for m in pages[sid] if m['id'] == mid]) == expected(k)
    assert re.fullmatch(r'[a-zA-Z0-9_:.\-]+', mid)
    speech = one(rows(f"""select t.id,t.terminal_outcome as outcome from messages m join session_turns t
        on t.id=json_extract(m.metadata_json,'$.turn_id') and t.session_id=m.session_id
        where m.id='{mid}' and m.author='agent' and m.session_id='{sid}'"""))
    assert speech['outcome'] == 'completed'
    print(k, 'one new input, one page answer, original and speech completed', TURNS[k], speech['id'],
          'new input s', round(first-SENT[k], 3))
    if k == 'K2':
        assert speech['id'] == TURNS['K1']
    return speech['id']


def score(k, answer_turn, death):
    a, b = job(k, 'start'), job(k, 'finish')
    assert (a['pid'], a['birth']) == PROCS[k] == (b['pid'], b['birth'])
    elapsed = b['at'] - a['at']
    assert elapsed >= a['delay'] and death < b['at']
    assert (a['at'] < death) == (k in ('J1', 'K1'))
    assert (ROOT / f'{k}-lines').read_text().splitlines() == [f"{s} {a['pid']}" for s in ('start', 'finish')]
    launch = one([w for w in wire.WIRE if w['action'] == 'launch-' + k])
    calls = {cid for w in wire.WIRE for cid, cmd in w['commands'].items() if cmd.endswith(f'/job.py {k}')}
    call = one(list(calls))
    assert call == launch['call'] and re.fullmatch(r'[A-Za-z0-9_-]+', call)
    resumed = [w for w in wire.WIRE if call in w['results']][0]
    assert resumed['at'] > death
    watch = resumed['handoffs'].get(call)
    token = b['word']
    at, via = one([(w['at'], c) for w in wire.WIRE for s, c in w['fresh_payloads'] if s == token])
    assert at >= b['at'] and max(sum(s == token for s, c in w['payloads']) for w in wire.WIRE) == 1
    tool = one(rows(f"""select turn_id,json_extract(content_json,'$.details.watch_id') as watch from agent_events
        where session_id='{room(k)}' and context_seq is not null and event_type='tool_result'
        and json_extract(content_json,'$.message.tool_call_id')='{call}'"""))
    assert tool['turn_id'] == TURNS[k] and tool['watch'] == watch
    output = one(rows(f"""select event_type as kind,turn_id from agent_events where context_seq is not null
        and (instr(content_json,'{token}') or instr(content_text,'{token}'))
        union all select type as kind,json_extract(metadata_json,'$.turn_id') from messages where instr(content_text,'{token}')"""))
    if watch:
        assert k != 'D1'
        assert not via and output['kind'] != 'tool_result' and answer_turn != TURNS[k]
    else:
        assert k not in ('K1', 'L1') and via == call and output['kind'] == 'tool_result' and output['turn_id'] == answer_turn == TURNS[k]
    print(k, 'start/finish once', PROCS[k], 'elapsed s', round(elapsed, 3), 'one tool answer s',
          round(resumed['at']-a['at'], 3), 'output once via', watch or 'call', 'output s', round(at-a['at'], 3))


def judge(death):
    seen = {}
    deadline = now() + 215
    while now() < deadline and len(seen) != 3:
        assert not wire.REFUSED.is_set(), 'send refused'
        for k in IDS.keys() - seen.keys():
            if (word := expected(k)) and any(text(m) == word for m in page(k)):
                seen[k] = now()
                print(k, 'page after submission s', round(seen[k] - SENT[k], 3), 'K live', live('K1'),
                      'from command start s', round(seen[k] - job(k[0]+'1', 'start')['at'], 3))
        time.sleep(.3)
    wait(lambda: not rows("""select id from session_turns where session_id in ('ses_juniper','ses_kestrel') and state!='terminal'
         union all select id from message_deliveries where session_id in ('ses_juniper','ses_kestrel')
         and state in ('queued','reserved','claimed')"""), 'settle', 40, 1)
    time.sleep(2)
    assert not any(w['k2_any'] for w in wire.WIRE if w['at'] <= death)
    assert all(launch['at'] < death for launch in wire.WIRE if launch['action'] in ('launch-J1', 'launch-K1'))
    pages = {room(k): page(k) for k in ('J1', 'K1')}
    after = delivery_rows()
    failures = []
    for k in IDS:
        try:
            turn = audit(k, pages, after, death)
            if k != 'K2':
                score(k, turn, death)
            assert k in seen
        except Exception as e:
            import traceback
            failures.append(k)
            print('incomplete', k, type(e).__name__, traceback.extract_tb(e.__traceback__)[-3:])
    assert not failures, failures
    print('K2 before K finish:', seen['K2'] < job('K1', 'finish')['at'])


def main():
    assert sys.platform == 'linux' and os.getuid() != 0 and socket.if_nameindex() == [(1, 'lo')]
    assert ROOT == Path(os.environ['ROW_ROOT']) == Path.cwd() and Path.home() == ROOT / 'home'
    assert Path(sys.prefix) == ROOT / 'env' and not any(os.environ.get(k) for k in ('GITHUB_TOKEN', 'GH_TOKEN', 'SSH_AUTH_SOCK'))
    import vibe
    assert Path(vibe.__file__).is_relative_to(sys.prefix) and vibe.__version__ == '3.2.15rc27'
    (ROOT / 'isolated').touch(exist_ok=False)
    server = wire.start()
    model_route.configure(ROOT)
    with (ROOT / 'start.out').open('wb') as out:
        subprocess.run([CLI, 'start', '--no-open-browser'], stdout=out, stderr=subprocess.STDOUT, check=True, timeout=90)
    old = wait(lambda: ready(27), 'rc27 serving')
    wire.TOPICS = sys.argv[1] != 'commands-off'
    topic = '/api/settings/experimental/topic-list'
    http(topic, dict(enabled=wire.TOPICS), 'PUT')
    assert http(topic)['enabled'] is wire.TOPICS
    print('topics', wire.TOPICS)
    keys = ('J1', 'K1') if sys.argv[1].startswith('commands') else ('E1',)
    for k in ('F1', *keys):
        bot = wire.BOT[k]
        created = http('/api/bots', dict(display_name=bot.title(), handle=bot, model=model_route.MODEL, role='Looks after the stock.'))
        assert created['bot']['session_id'] == room(k)
    say('F1')
    def baseline_reply():
        assert not wire.REFUSED.is_set(), 'send refused'
        return [m for m in page('F1') if text(m) == 'receipt F1']
    one(wait(baseline_reply, 'baseline reply missing', 20))
    wait(lambda: rows("select id from session_turns where session_id='ses_fir' and terminal_outcome='completed'"), 'baseline end', 20)
    one(baseline_reply())
    assert sum(w['action'] == 'F1' for w in wire.WIRE) == 1
    print('baseline once on page s', round(now()-SENT['F1'], 3))
    IDS.pop('F1')
    baseline = sleepers()
    for k in keys:
        say(k)
    for k in keys:
        if k == 'E1':
            PROCS[k] = one(wait(lambda: [p for p in sleepers() if p not in baseline], 'plain sleep'))
            assert one([w for w in wire.WIRE if w['action'] == 'launch-E1'])['new'] == ['E1']
            assert PROCS[k][1] / os.sysconf('SC_CLK_TCK') >= SENT[k] - .02
        else:
            a = wait(lambda: job(k, 'start'), k)
            PROCS[k] = a['pid'], a['birth']
    observe('running')
    wait(accepted, 'admission', 15)
    if 'K1' in keys:
        say('K2')
        wait(accepted, 'K2 admission', 15)
        assert TURNS['K1'] == TURNS['K2'] and unread()
    death = upgrade(old)
    assert http(topic)['enabled'] is wire.TOPICS
    if 'K1' in keys:
        judge(death)
    else:
        print('control passed s from submission', round(now() - SENT['E1'], 3))
    if sys.argv[1] == 'steering':
        from steering import run
        run(sys.modules[__name__], death)
    server.shutdown()


if __name__ == '__main__':
    try:
        main()
    except Exception:
        # Nothing credentialed, no prompts, receipts or raw service logs in runner output.
        for filename in ('start.out', 'restart.out'):
            p = ROOT / filename
            if p.is_file():
                print(filename, 'exception classes', re.findall(r'\b[A-Za-z]+(?:Exception|Error)\b', p.read_text(errors='replace'))[-6:])
        print('model attaches', len(list(ROOT.glob('model-[0-9]*'))), 'requests', len(wire.WIRE))
        if IDS:
            try:
                print('delivery phases', {k: (v['state'], v['phase'], v['outcome']) for k, v in delivery_rows().items()})
            except Exception:
                pass
        raise
