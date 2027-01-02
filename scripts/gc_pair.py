"""Hosted-runner scratch only. Keep the writer fixture and model the missing resident heap."""

import asyncio
import gc
import hashlib
import json
import sys
import threading
import time
import weakref
from collections import Counter
from pathlib import Path

import core.agent_core.messages as m
import main
from core.agent_core.harness.store import ContextEntry
from core.loop_watchdog import EventLoopWatchdog

clock = time.monotonic


def emit(kind, **data):
    print("GC_PAIR", json.dumps(dict(kind=kind, **data)), flush=True)


def memory():
    return {
        key[:-1]: int(value.split()[0])
        for key, value in (
            line.split(maxsplit=1)
            for line in Path("/proc/self/status").read_text().splitlines()
            if line.startswith(("VmRSS:", "VmHWM:", "VmSwap:", "Threads:"))
        )
    }


def census():
    counts = Counter(type(item).__name__ for item in gc.get_objects())
    return dict(
        tracked=sum(counts.values()),
        frozen=gc.get_freeze_count(),
        **{
            k: counts[k]
            for k in ("ContextEntry", "ToolResultMessage", "AssistantMessage", "Debt", "dict", "list", "tuple")
        },
    )


async def run(cfg, mix, *args):
    assert sys.version_info[:2] == (3, 12) and cfg.label in ("master", "candidate")
    for name in ("main", "core.loop_watchdog", "core.warm_gc_baseline"):
        assert Path(sys.modules[name].__file__).resolve() == cfg.repo / (name.replace(".", "/") + ".py")
    main.observe_service_startup()
    assert main.configure_service_gc() and gc.get_threshold() == (10000, 10, 10)
    watchdog = EventLoopWatchdog(asyncio.get_running_loop())
    watchdog.start()
    try:
        assert watchdog.arm_warm_freeze() == "armed"
        before = clock()
        if cfg.mode == "smoke":
            watchdog._apply_warm_freeze()
        else:
            rolling = [None] * 16
            tick = 0
            while watchdog._freeze_state != "frozen":
                assert clock() - before < 300, "no natural warm freeze"
                rolling[tick % len(rolling)] = [{"slot": tick, "parts": [i]} for i in range(6000)]
                tick += 1
                await asyncio.sleep(0.15)
            del rolling
        cfg.target = (10000, 10, 10 if cfg.label == "master" else 32)
        assert watchdog._freeze_state == "frozen" and gc.get_threshold() == cfg.target
        emit(
            "warm",
            side=cfg.label,
            mode=cfg.mode,
            version=sys.version,
            threshold=cfg.target,
            seconds=clock() - before,
            db=cfg.db_start,
        )
        await asyncio.to_thread(mix, cfg, *args)
        assert watchdog.rollback_warm_freeze() == "retired" and gc.get_threshold() == (10000, 10, 10)
    finally:
        watchdog.stop()


class Debt:
    # Known, synthetic old cycles, not a census of any user's objects.
    __slots__ = ("link", "__weakref__")

    def __init__(self):
        self.link = self


def batch(index, size):
    sid = str(index)
    origin = m.Origin("made", "openai_responses", "fake")
    rows, wire = [], []
    for i in range(size):
        key = f"{sid}:{i}"
        tool = m.ToolCallBlock(key, "read", {"edits": [{"line": i, "flags": [True, False]}], "source": sid})
        response = m.AssistantMessage((m.TextBlock("x" + key), tool), origin, "tool_use")
        result = m.ToolResultMessage(key, "read", (m.TextBlock(key + ("z" * 12300)),))
        for msg, kind in ((response, "response"), (result, "tool_result")):
            seq = len(rows) + 1
            rows.append(ContextEntry(sid, seq, kind, str(seq), msg))
            wire.append(m.message_to_dict(msg))
        if i % 64 == 0:
            assert m.message_from_dict(wire[-1]) == result
    return rows, wire


class Meter:
    def __init__(self):
        self.bins = [
            dict(n=0, ns=0, worst_ns=0, collected=0, uncollectable=0, over200=0, over200_ns=0, over500=0, over1000=0)
            for _ in range(3)
        ]
        self.full = []

    def observe(self, phase, info):
        stamp = time.perf_counter_ns()
        if phase == "start":
            self.stamp = stamp
            return
        ns = stamp - self.stamp
        b = self.bins[info["generation"]]
        b["n"] += 1
        b["ns"] += ns
        b["worst_ns"] = max(b["worst_ns"], ns)
        b["collected"] += info["collected"]
        b["uncollectable"] += info["uncollectable"]
        if ns > 200_000_000:
            b["over200"] += 1
            b["over200_ns"] += ns
            b["over500"] += ns > 500_000_000
            b["over1000"] += ns > 1_000_000_000
        if info["generation"] == 2:
            self.full.append(ns)


def measure(cfg, pool, ops, schedule, start, stop):
    smoke = cfg.mode == "smoke"
    width = 2 if smoke else 36
    steps = len(schedule) * 4
    slots, debt, histories = [], [], []
    refs = [None] * steps
    digest = hashlib.sha256()
    ready = threading.Event()
    go = threading.Event()
    meter = Meter()
    arrivals = [s for s, count in enumerate(schedule) for _ in range(count)]
    done = [None] * len(arrivals)
    busy = [0] * len(arrivals)
    latency = [0.0] * len(arrivals)
    late = max_lag = outstanding = 0

    def rotate():
        nonlocal late, max_lag, outstanding
        try:
            for i in range(width):
                histories.append(batch(i, 1080))
                slots.append(batch(i, 490))
                debt.append([Debt() for _ in range(220)])
            for i in range(width * 2):
                slots[i % width] = batch(i, 490)
        finally:
            ready.set()
        go.wait()
        for tick in range(steps):
            due = origin + tick / 4
            if due > clock():
                time.sleep(max(0, due - clock()))
            outstanding = max(outstanding, min(steps - tick, 1 + int((clock() - due) * 4)))
            i = tick % width
            slots[i] = batch(tick, 490)
            refs[tick] = weakref.ref(debt[i][0])
            debt[i] = [Debt() for _ in range(220)]
            rows, wire = slots[i]
            assert len(rows) == len(wire) == 980
            digest.update(wire[-1]["tool_call_id"].encode())
            lag = clock() - due
            late += lag > 0.25
            max_lag = max(max_lag, lag)
            if (tick + 1) % 240 == 0:
                assert gc.get_threshold() == cfg.target and gc.isenabled()
                emit(
                    "sample",
                    side=cfg.label,
                    steps=tick + 1,
                    seconds=clock() - origin,
                    mem=memory(),
                    writes=len(done) - done.count(None),
                    retries=sum(busy),
                    full=meter.bins[2],
                    late=late,
                )

    def work(i):
        op = ops[i % len(ops)]
        while True:
            try:
                result = op(i)
                if op.__name__ in ("meta", "bind"):
                    assert result
                done[i] = op.__name__
                latency[i] = clock() - (origin + arrivals[i])
                return
            except Exception as exc:
                # The original driver discarded BUSY. Retry only this precise refusal
                # on these idempotent synthetic assignments, counting every attempt.
                raw = getattr(exc, "orig", exc)
                if getattr(raw, "sqlite_errorname", None) != "SQLITE_BUSY" or busy[i] >= 20:
                    raise
                busy[i] += 1

    churn = pool.submit(rotate)
    ready.wait()
    try:
        if churn.done():
            churn.result()
        gc.collect(2)  # Identical preconditioning, never during the measured interval.
        counts = census()
        start(cfg)
        initial = memory()
        emit("start", side=cfg.label, mem=initial, counts=counts, expected=len(arrivals), steps=steps)
        baseline = gc.get_stats()
        gc.callbacks.append(meter.observe)
        origin = clock()
    finally:
        go.set()
    jobs = []
    for i, second in enumerate(arrivals):
        if origin + second > clock():
            time.sleep(max(0, origin + second - clock()))
        jobs.append(pool.submit(work, i))
    time.sleep(max(0, origin + len(schedule) - clock()))
    unfinished = done.count(None)
    for job in jobs:
        job.result()
    churn.result()
    elapsed = clock() - origin
    gc.disable()  # Latch the unpaid cycles only AFTER all work including drain.
    gc.callbacks.remove(meter.observe)
    end_stats = gc.get_stats()
    end = memory()
    units = cfg.units.copy()
    stop(cfg)
    owed = sum(ref() is not None for ref in refs)
    end_counts = census()
    t = time.perf_counter_ns()
    collected = gc.collect(2)
    cleanup = time.perf_counter_ns() - t
    after = memory()
    remaining = sum(ref() is not None for ref in refs)
    gc.enable()
    delta = [b["collections"] - a["collections"] for a, b in zip(baseline, end_stats)]
    emit(
        "result",
        mode=cfg.mode,
        side=cfg.label,
        threshold=gc.get_threshold(),
        seconds=elapsed,
        counts=delta,
        generations=meter.bins,
        full_ns=meter.full,
        expected=len(arrivals),
        done=Counter(done),
        retries=sum(busy),
        most_retries=max(busy),
        pending_at_check=unfinished,
        max_write_s=max(latency),
        p99_write_s=sorted(latency)[int(len(latency) * 0.99)],
        crc=units[0],
        json=units[1:],
        steps=len(refs),
        digest=digest.hexdigest(),
        late=late,
        max_step_s=max_lag,
        backlog=outstanding,
        start=initial,
        end=end,
        end_counts=end_counts,
        owed=owed,
        collected=collected,
        cleanup_ns=cleanup,
        after=after,
        remaining=remaining,
    )
    assert delta == [b["n"] for b in meter.bins] and gc.get_threshold() == cfg.target
    assert len(histories) == len(slots) == len(debt) == width and not remaining and all(units)
    assert done == [ops[i % len(ops)].__name__ for i in range(len(arrivals))]
    assert smoke or meter.full
