"""Scratch instrumentation. Linux runner, one CPython, only synthetic rows."""

import ctypes
import json
import os
import random
import struct
import sys
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor

from storage import loop_writers

lib = ctypes.PyDLL(None)
lib.census.argtypes = (ctypes.c_double, ctypes.c_int)
lib.dump_probe.argtypes = (ctypes.c_char_p,)


def install(mp):
    assert lib.setup_probe() == 0
    close = loop_writers.CensusConnection._close

    def observed(self, record, wrote):
        since, changes = self._window
        if wrote and changes != self.total_changes and since < float("inf"):
            lib.census(since, int(changes is None))
        close(self, record, wrote)

    mp.setattr(loop_writers.CensusConnection, "_close", observed)


def start(cfg):
    if cfg.switch:
        sys.setswitchinterval(cfg.switch / 1000)
    cfg.stopping = stop = threading.Event()
    cfg.workers = []
    cfg.units = [0] * (1 + cfg.pressure)

    def load(index):
        # Separate Python work and independent native CPU. Measure actual CPU, not target.
        buf = b"x" * (1 << 20)
        payload = json.dumps([{"a": str(i), "b": i} for i in range(350)])
        if index == 0:
            while not stop.is_set():
                then = time.thread_time()
                while time.thread_time() - then < 0.006:
                    zlib.crc32(buf)
                    cfg.units[index] += 1
                stop.wait(0.045)
        else:
            while not stop.is_set():
                json.loads(payload)
                cfg.units[index] += 1

    if cfg.pressure:
        for i in range(cfg.pressure + 1):
            t = threading.Thread(target=load, args=(i,), daemon=True)
            cfg.workers.append(t)
            t.start()
    cfg.t0 = time.monotonic(), time.process_time()
    lib.begin_probe()


def stop(cfg):
    seconds = time.monotonic() - cfg.t0[0]
    cpu = time.process_time() - cfg.t0[1]
    threads = threading.active_count()
    cfg.stopping.set()
    for t in cfg.workers:
        t.join()
    path = cfg.root / ("wal-" + cfg.label)
    lib.dump_probe(os.fsencode(path))
    rows = sorted(struct.iter_unpack("14q", path.read_bytes()))
    assert any(r[10] and r[9] for r in rows), "missing WAL, statement, GIL or read hook"
    fields = "hold cpu gil step page_read sync page_write readonly_step".split()

    def summary(group):
        return dict(
            n=len(group),
            **{key: round(sum(row[i] for row in group) / 1e6, 3) for i, key in enumerate(fields)},
            calls=sum(r[9] for r in group),
            read_calls=sum(r[10] for r in group),
            sync_calls=sum(r[11] for r in group),
        )

    print(
        "WAL",
        json.dumps(
            dict(
                label=cfg.label,
                elapsed=round(seconds, 2),
                cpu_pct=round(cpu * 100 / seconds, 1),
                threads=threads,
                switch=sys.getswitchinterval(),
                all=summary(rows),
                tail=summary([r for r in rows if r[0] >= 200000000]),
                over1s=summary([r for r in rows if r[0] >= 1000000000]),
                worst=summary(rows[-1:]),
                max_acquire_ms=round(max(r[12] for r in rows) / 1e6, 3),
                p50_ms=round(rows[len(rows) // 2][0] / 1e6, 3),
                p99_ms=round(rows[int(len(rows) * 0.99)][0] / 1e6, 3),
            )
        ),
        flush=True,
    )


def mix(cfg, engine, db, req, sid):
    from storage.sessions_service import SQLiteSessionsService
    from storage.background import SQLiteBackgroundTaskStore
    from storage.agent_session_rows import reserve_write_lock
    from storage.models import agent_runs
    from sqlalchemy import select

    sessions = SQLiteSessionsService(db)
    bg = SQLiteBackgroundTaskStore(db)

    def watch(i):
        return bg.upsert_watch(
            dict(
                id="bench-watch-" + str(i % 40),
                name="proof",
                command=["true"],
                enabled=False,
                created_at="2026-01-01T00:00:00Z",
                metadata={"n": i},
            )
        )

    def bind(i):
        return sessions.bind_agent_session_by_id(session_id=sid, native_session_id=sid)

    def callback(i):
        return bg.update_callback_status(req.id, status="skipped")

    def meta(i):
        return bg.merge_running_run_metadata(req.id, "proof", {"n": i})

    def reserved(i):
        with engine.begin() as conn:
            reserve_write_lock(conn)
            assert conn.scalar(select(agent_runs.c.id).where(agent_runs.c.id == req.id)) == req.id
            conn.execute(agent_runs.update().where(agent_runs.c.id == req.id).values(pid=i + 1))

    ops = [watch, bind, callback, meta, reserved]
    for job in ops:
        job(0)
    # Recreate the per-second arrival-count distribution of one busy hour,
    # without publishing timestamps, IDs, prompts or original sequence.
    freq = {1: 892, 2: 295, 3: 84, 4: 28, 5: 15, 6: 6, 7: 1, 8: 3, 9: 1, 10: 4, 12: 1, 13: 1, 20: 1, 22: 1}
    schedule = [n for n, f in freq.items() for _ in range(f)]
    schedule += [0] * (3600 - len(schedule))
    random.Random(537).shuffle(schedule)
    assert sum(schedule) == 2104
    from scripts.gc_pair import measure

    assert cfg.mix == 'hour' and cfg.pressure == 4 and not cfg.switch and cfg.scale == 1
    # One thread goes to the real watchdog. The transcript churn uses one pool slot.
    workers = 37 - cfg.pressure
    with ThreadPoolExecutor(workers) as pool:
        barrier = threading.Barrier(workers + 1)
        startup = [pool.submit(barrier.wait) for _ in range(workers)]
        barrier.wait()
        for job in startup:
            job.result()
        measure(cfg, pool, ops, schedule[:1800] if cfg.mode == 'run' else [1] * 5, start, stop)
