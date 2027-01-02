"""Scratch instrumentation. Linux runner, one CPython, only synthetic rows."""

import asyncio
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


def install(mp, cfg):
    import gc
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    assert lib.setup_probe() == 0
    if cfg.service_gc:
        from main import configure_service_gc

        configure_service_gc()
    cfg.sites = {"other": 0}
    cfg.active = False
    gc.callbacks.append(lambda phase, info: lib.gc_phase(int(phase == "start")))

    def tag(name):
        lib.tag_site(cfg.sites.setdefault(name, len(cfg.sites)))

    prefixes = tuple(str(cfg.repo / name) + "/" for name in ("storage", "core", "scripts", "modules"))

    @event.listens_for(Engine, "before_cursor_execute")
    def before(conn, cursor, statement, params, ctx, many):
        if not cfg.active:
            return
        f = sys._getframe(1)
        names = []
        while f and len(names) < 5:
            filename = f.f_code.co_filename
            if filename.startswith(prefixes) and not filename.endswith("/test_letters.py"):
                names.append(f"{os.path.basename(filename)}:{f.f_lineno}:{f.f_code.co_name}")
            f = f.f_back
        verb = statement.lstrip().split(None, 1)[0].upper()
        if verb not in ("PRAGMA", "SELECT", "BEGIN", "INSERT", "DELETE", "UPDATE", "WITH", "REPLACE"):
            verb = "OTHER"
        ctx.lab_site = ("many:" if many else "") + verb + ":" + "/".join(names)
        tag("exec:" + ctx.lab_site)

    @event.listens_for(Engine, "after_cursor_execute")
    def after(conn, cursor, statement, params, ctx, many):
        if cfg.active and hasattr(ctx, "lab_site"):
            tag("fetch:" + ctx.lab_site)

    @event.listens_for(Engine, "commit")
    def commit(conn):
        if cfg.active:
            tag("commit")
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
                    cfg.units[0] += 1
                stop.wait(0.045)
        else:
            while not stop.is_set():
                elapsed = (time.monotonic() - cfg.epoch) / cfg.scale
                if cfg.mix == "hour" and int(elapsed // 60) % 3 != 1:
                    stop.wait(0.05)
                    continue
                json.loads(payload)
                cfg.units[index] += 1

    import gc

    print("THRESHOLD", cfg.label, gc.get_threshold(), flush=True)
    cfg.epoch = time.monotonic()
    if cfg.pressure:
        for i in range(cfg.pressure + 1):
            t = threading.Thread(target=load, args=(i,), daemon=True)
            cfg.workers.append(t)
            t.start()
    cfg.active = True
    cfg.t0 = time.monotonic(), time.process_time()
    lib.begin_probe()


def stop(cfg):
    seconds = time.monotonic() - cfg.t0[0]
    cpu = time.process_time() - cfg.t0[1]
    threads = threading.active_count()
    cfg.run_seconds = seconds
    cfg.stopping.set()
    for t in cfg.workers:
        t.join()
    path = cfg.root / ("wal-" + cfg.label)
    lib.dump_probe(os.fsencode(path))
    cfg.active = False
    rows = sorted(struct.iter_unpack("21q", path.read_bytes()))
    # A warm write can finish without xRead, especially without data_version.
    assert any(r[3] and r[9] for r in rows), "missing WAL, statement or GIL hook"
    fields = "hold cpu gil step page_read sync page_write readonly_step".split()

    def summary(group):
        return dict(
            n=len(group),
            **{key: round(sum(row[i] for row in group) / 1e6, 3) for i, key in enumerate(fields)},
            calls=sum(r[9] for r in group),
            probe_calls=sum(r[15] for r in group),
            callback_calls=sum(r[16] for r in group),
            nested=sum(r[19] for r in group),
            gc_ms=round(sum(r[20] for r in group) / 1e6, 3),
            probe_ms=round(sum(r[17] for r in group) / 1e6, 3),
            callback_ms=round(sum(r[18] for r in group) / 1e6, 3),
            read_calls=sum(r[10] for r in group),
            sync_calls=sum(r[11] for r in group),
        )

    names = {i: name for name, i in cfg.sites.items()}
    for i, name in names.items():
        print("LOCATION", cfg.label, i, name, flush=True)
    lib.dump_sites()
    # Count every return during a real hold against the site which acquired it,
    # including calls later charged to commit or another SQL statement in SITE.
    owners = {}
    for row in rows:
        owners.setdefault(row[13], []).append(row)
    for owner, group in owners.items():
        returns = sorted(r[9] for r in group)
        print("OWNER", cfg.label, owner, json.dumps(dict(
            n=len(group), calls=sum(returns), median=returns[len(returns) // 2],
            minimum=returns[0], maximum=returns[-1], worst_ms=round(group[-1][0] / 1e6, 3),
            worst_calls=group[-1][9], over200=sum(r[0] >= 200000000 for r in group),
        )), flush=True)
    for r in rows[-10:]:
        print("LONG", cfg.label, names[r[13]], json.dumps(summary([r])), flush=True)
    for op in range(1, 6):
        matches = [r for r in rows if r[14] == op]
        if matches:
            print("BYOP", cfg.label, op, json.dumps(dict(
                n=len(matches),
                over200=sum(r[0] >= 200000000 for r in matches),
                calls=sum(r[9] for r in matches),
                median_calls=sorted(r[9] for r in matches)[len(matches) // 2],
                over1000=sum(r[0] >= 1000000000 for r in matches),
                median_ms=round(matches[len(matches)//2][0] / 1e6, 3),
                longest=summary(matches[-1:]),
            )), flush=True)
    print(
        "WAL",
        json.dumps(
            dict(
                label=cfg.label,
                elapsed=round(seconds, 2),
                cpu_pct=round(cpu * 100 / seconds, 2),
                cpu_sec=round(cpu, 4),
                json_per_sec=round(sum(cfg.units[1:]) / seconds),
                crc_per_sec=round(cfg.units[0] / seconds),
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


async def measure_mix(cfg, engine, db, req, sid, app):
    import httpx

    if cfg.switch:
        sys.setswitchinterval(cfg.switch / 1000)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:

        async def page():
            resp = await client.get("/internal/turn-state/" + sid)
            assert resp.status_code == 200 and resp.json()["in_flight"] is False, resp.status_code

        await page()
        if cfg.mix == "idle":
            t = time.monotonic()
            cp = time.process_time()
            await asyncio.sleep(3)
            quiet = (time.process_time() - cp) * 100 / (time.monotonic() - t)
            sample = []
            for _ in range(80):
                then = time.monotonic()
                await page()
                sample.append((time.monotonic() - then) * 1000)
            print(
                "QUIET",
                cfg.label,
                round(quiet, 4),
                "page_p50_ms",
                round(sorted(sample)[40], 3),
                "page_p90_ms",
                round(sorted(sample)[72], 3),
                flush=True,
            )
        cfg.started = threading.Event()
        task = asyncio.create_task(asyncio.to_thread(mix, cfg, engine, db, req, sid))
        while not cfg.started.is_set() and not task.done():
            await asyncio.sleep(0.005)
        sample = []
        if cfg.mix != "idle":
            while not task.done():
                due = time.monotonic() + 0.25
                await asyncio.sleep(0.25)
                if task.done():
                    break
                await page()
                sample.append((time.monotonic() - due) * 1000)
        await task
        if sample:
            sample.sort()
            print(
                "PAGE",
                cfg.label,
                len(sample),
                *[round(sample[int(q * (len(sample) - 1))], 3) for q in (0.5, 0.9, 1)],
                flush=True,
            )


def mix(cfg, engine, db, req, sid):
    from storage.sessions_service import SQLiteSessionsService
    from storage.background import SQLiteBackgroundTaskStore
    from storage.agent_session_rows import reserve_write_lock
    from storage.models import agent_runs
    from sqlalchemy import select

    if cfg.mix == "schema":
        from storage.device_registry import retire_binding

        start(cfg)
        cfg.started.set()
        retire_binding("synthetic-retirement", epoch="synthetic-epoch", now=1)
        stop(cfg)
        return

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
    # Invented workload. No production trace, clock or histogram.
    rng = random.Random(42)
    offset_jobs = 0
    schedule = [1] * 1000
    if cfg.mix == "hour":
        schedule = [0] * 3600
        for minute in range(60):
            for _ in range(rng.randint(8, 40)):
                schedule[minute * 60 + rng.randrange(60)] += 1
            if minute % 3 == 1:
                offset = minute * 60 + rng.randrange(45)
                for i in range(4):
                    schedule[offset + i] += rng.randint(4, 24) // (i + 1)
        if cfg.quarter is not None:
            offset = 900 * cfg.quarter
            offset_jobs = sum(schedule[:offset])
            schedule = schedule[offset:offset + 900]
        print("INVENTED", sum(schedule), max(schedule), flush=True)
    jobs = []
    failures = []

    def work(i):
        try:
            lib.tag_call(1 + i % len(ops))
            ops[i % len(ops)](i)
        except Exception as exc:
            failures.append((ops[i % len(ops)].__name__, type(exc).__name__, getattr(getattr(exc, "orig", exc), "sqlite_errorname", None)))

    workers = 37 - cfg.pressure if cfg.pressure else 38
    with ThreadPoolExecutor(workers) as pool:
        barrier = threading.Barrier(workers + 1)
        startup = [pool.submit(barrier.wait) for _ in range(workers)]
        barrier.wait()
        for job in startup:
            job.result()
        start(cfg)
        cfg.started.set()
        origin = time.monotonic()
        for second, n in enumerate(schedule):
            if not n:
                continue
            if cfg.mix != "idle":
                time.sleep(max(0, origin + second * cfg.scale - time.monotonic()))
            for _ in range(n):
                jobs.append(pool.submit(work, offset_jobs + len(jobs)))
                if cfg.mix == "idle":
                    jobs[-1].result()
        for job in jobs:
            job.result()
        if cfg.mix == "hour":
            time.sleep(max(0, origin + len(schedule) * cfg.scale - time.monotonic()))
        stop(cfg)
    from collections import Counter

    print(
        "MIX",
        cfg.label,
        len(jobs),
        len(failures),
        "successful_per_s",
        round((len(jobs) - len(failures)) / cfg.run_seconds, 2),
        Counter(failures),
        flush=True,
    )
