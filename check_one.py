"""Undo each piece once, on a hosted runner: unchanged first and green, then every piece away and red. PIECES is written in by the caller."""
import subprocess, sys
PIECES = [('a short word is a report too', 'core/closing_slip.py', 'if not turns and length >= REPORT and', 'if not turns and', 'tests/test_closing_slip.py'), ('a letter that answers somebody else is mine', 'core/closing_slip.py', 'WHERE number = came.answers AND sender_session_id = t.session_id)', 'WHERE number = came.answers)', 'tests/test_closing_slip.py'), ('only what is answered by number', 'core/closing_slip.py', 'WHERE sender_session_id = t.session_id AND receiver_session_id = came.sender_session_id"', 'WHERE 0"', 'tests/test_closing_slip.py'), ('the letter to itself', 'core/closing_slip.py', 'CASE WHEN came.sender_session_id = t.session_id THEN came.number ELSE', 'CASE WHEN 0 THEN 0 ELSE', 'tests/test_closing_slip.py'), ('the room he asked in', 'core/closing_slip.py', '(not (heard and heard["im_room"]) or reached_nobody(conn, turn_id, app_room=heard["im_room"]))', 'True', 'tests/test_closing_slip.py')]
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

