"""Scratch-only observation helpers for the existing isolated compatibility fixture."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

_seen = {}


def event(home, role, stage, **extra):
    assert Path(home).resolve() == Path(home).absolute() and (home/'instance').is_dir()
    root = home/'instance/state/mobile'
    files = {}
    for tail in ('','-wal','-shm','-journal'):
        p = root/('mobile.sqlite3'+tail)
        try:
            s = p.lstat()
        except FileNotFoundError:
            continue
        files[p.name] = [s.st_dev,s.st_ino,s.st_size,s.st_nlink]
        _seen[(s.st_dev,s.st_ino)] = p.name
    fds, locks = {}, []
    proc = Path('/proc/self/fd')
    if proc.is_dir():
        for p in proc.iterdir():
            try:
                name = os.readlink(p)
                if name.startswith(str(root)+'/'):
                    s = p.stat()
                    fds[p.name] = [Path(name).name,s.st_dev,s.st_ino,s.st_nlink]
            except FileNotFoundError:
                continue
        keys = {(os.major(d),os.minor(d),i) for d,i in _seen}
        for line in Path('/proc/locks').read_text().splitlines():
            cols = line.split()
            if len(cols) >= 8 and len(parts := cols[5].split(':')) == 3:
                if (int(parts[0],16),int(parts[1],16),int(parts[2])) in keys:
                    locks.append(cols[1:])
    elif Path('/dev/fd').is_dir():
        for fd in os.listdir('/dev/fd'):
            if not fd.isdigit():
                continue
            try:
                st = os.fstat(int(fd))
            except OSError:
                continue
            name = _seen.get((st.st_dev,st.st_ino))
            if name:
                fds[fd] = [name,st.st_dev,st.st_ino,st.st_nlink]
    with (home/'diagnostic-events.jsonl').open('a') as stream:
        print(json.dumps(dict(t=time.monotonic_ns(),role=role,pid=os.getpid(),stage=stage,
                              files=files,fds=fds,locks=locks,**extra)), file=stream)


def error(exc):
    return dict(error_type=type(exc).__name__, code=getattr(exc,'sqlite_errorcode',None),
                name=getattr(exc,'sqlite_errorname',None), message=str(exc)[:180], mobile=getattr(exc,'code',None))


def image(db):
    db.execute('BEGIN') if not db.in_transaction else None
    result = {}
    for name, sql in [('journal','PRAGMA journal_mode'),('header','PRAGMA user_version'),
                      ('integrity','PRAGMA integrity_check'),('seq','SELECT device_seq FROM device_private_devices'),
                      ('sync','SELECT metric,synced_at FROM device_private_metric_sync'),
                      ('days',"SELECT day,json_extract(item,'$.value.count'),received_at FROM device_private_health_days ORDER BY day")]:
        try:
            result[name] = [list(row) for row in db.execute(sql)]
        except sqlite3.Error as exc:
            result[name] = error(exc)
    return result


def build():
    import platform
    with sqlite3.connect(':memory:') as db:
        return dict(python=sys.version,system=platform.platform(),sqlite=sqlite3.sqlite_version,
                    source_id=db.execute('SELECT sqlite_source_id()').fetchone()[0],
                    options=sorted(r[0] for r in db.execute('PRAGMA compile_options')))
