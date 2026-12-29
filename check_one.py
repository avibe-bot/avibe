"""Undo each piece once, on a hosted runner: unchanged first and green, then every piece away and red. PIECES is written in by the caller."""
import subprocess, sys
PIECES = [('partners too', 'core/closing_slip.py', 'and length >= REPORT and _is_ordinary(conn, turn_id) and reached', 'and length >= REPORT and reached', 'tests/test_closing_slip.py tests/test_lost_words.py'), ('a daily task in the background', 'core/closing_slip.py', "SELECT s.visibility = 'foreground' FROM", 'SELECT 1 FROM', 'tests/test_closing_slip.py tests/test_lost_words.py'), ('any task is daily', 'core/closing_slip.py', "made.definition_type = 'scheduled' AND made.cron IS NOT NULL FROM", "made.definition_type = 'scheduled' FROM", 'tests/test_closing_slip.py tests/test_lost_words.py'), ('a watch is a task', 'core/closing_slip.py', "made.definition_type = 'scheduled' AND made.cron IS NOT NULL FROM", '1 FROM', 'tests/test_closing_slip.py tests/test_lost_words.py'), ('no daily task', 'core/closing_slip.py', 'his_task = his_task or again', 'his_task = False', 'tests/test_closing_slip.py tests/test_lost_words.py'), ('one step only', 'core/closing_slip.py', 'waiting += [origin] if origin else []', 'waiting += [origin] if origin and each == turn_id else []', 'tests/test_closing_slip.py tests/test_lost_words.py'), ('the turn that runs now', 'core/closing_slip.py', ' AND created_at < :until ORDER BY created_at DESC, id DESC LIMIT 1', ' AND :until <> 1 ORDER BY created_at DESC, id DESC LIMIT 1', 'tests/test_closing_slip.py tests/test_lost_words.py'), ('the work before the cut is not looked at', 'core/closing_slip.py', 'for each in work_of(conn, turn):', 'for each in [turn]:', 'tests/test_closing_slip.py tests/test_lost_words.py'), ('it was said before the cut', 'core/closing_slip.py', 'reached_nobody(conn, *work_of(conn, turn_id)):', 'reached_nobody(conn, turn_id):', 'tests/test_closing_slip.py tests/test_lost_words.py')]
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
