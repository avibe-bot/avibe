"""Undo each piece once, on a hosted runner: unchanged first and green, then every piece away and red. PIECES is written in by the caller."""
import subprocess, sys
PIECES = [('nobody asks what it did before', 'storage/turn_speech.py', ' or _has_spoken(conn, session_id))', ')', 'tests/test_every_session_speaks.py tests/test_speech_route.py'), ('a letter to itself counts', 'storage/turn_speech.py', 'a.room_message_id.is_not(None), a.sender_turn_id', 'a.sender_turn_id', 'tests/test_every_session_speaks.py tests/test_speech_route.py'), ('a numbered final counts', 'storage/turn_speech.py', ', a.sender_turn_id.is_not(None)).limit(1)', ').limit(1)', 'tests/test_every_session_speaks.py tests/test_speech_route.py'), ('letters to others are looked at', 'storage/turn_speech.py', 'a.sender_session_id == session_id, a.receiver_session_id == session_id,', 'a.sender_session_id == session_id,', 'tests/test_every_session_speaks.py tests/test_speech_route.py')]
def run(tests):
    r = subprocess.run([sys.executable, '-m', 'pytest', '-q', '--tb=line', '-p', 'no:cacheprovider', *tests.split()], capture_output=True, text=True)
    out = r.stdout.strip().split('\n'); return r.returncode, out[-1][:90], sorted({l.split(' - ')[0][7:150] for l in out if l.startswith('FAILED')})[:3], [l[:140] for l in out if 'Error' in l][:2]
bad = 0
for tests in dict.fromkeys(p[4] for p in PIECES):
    code, line, *_ = run(tests); print('UNCHANGED', code, line, flush=True); bad += bool(code)
for name, path, a, b, tests in PIECES:
    src = open(path).read()
    if src.count(a) != 1: print('NOT FOUND', name, src.count(a)); bad += 1; continue
    open(path, 'w').write(src.replace(a, b)); code, line, red, why = run(tests); open(path, 'w').write(src)
    print('RED ' if code else 'STAYS GREEN', name, '|', line, red, why, flush=True); bad += not code
sys.exit(bool(bad))
