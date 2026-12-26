"""Real foreground workload. No part of the output token exists before the sleep ends."""
import json
import os
import secrets
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
assert sys.platform == 'linux' and os.getuid() == ROOT.stat().st_uid != 0
assert (ROOT / 'isolated').is_file() and not (ROOT / 'isolated').is_symlink()
key, = sys.argv[1:]
delay = {'J1': 100, 'K1': 150, 'L1': 60, 'D1': 60}[key]


def record(stage, **data):
    pid = os.getpid()
    birth = int(Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19])
    with (ROOT / f'{key}-lines').open('a') as f:
        f.write(f'{stage} {pid}\n')
        f.flush()
        os.fsync(f.fileno())
    p = ROOT / f'{key}-{stage}'
    tmp = p.with_suffix('.tmp')
    with tmp.open('x') as f:
        json.dump(dict(pid=pid, birth=birth, **data), f)
        f.flush()
        os.fsync(f.fileno())
    os.link(tmp, p)
    tmp.unlink()


start = time.monotonic()
record('start', at=start, delay=delay)
time.sleep(delay)
word = f'ROW-{key}-{secrets.token_hex(10)}'
record('finish', at=time.monotonic(), word=word)
print(word, flush=True)
