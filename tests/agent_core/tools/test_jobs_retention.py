"""Portable J5 disk retention: no subprocesses, live services or production paths."""

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

from core.agent_core.tools import jobs as jobs_module
from core.agent_core.tools.jobs import LocalJobHost


def _job(root, name, timestamp, *, exited=True):
    directory = root / name
    directory.mkdir()
    (directory / "meta.json").write_text(json.dumps({"job_id": name}), encoding="utf-8")
    (directory / "decision").write_text("go", encoding="utf-8")
    if exited:
        (directory / "exit").write_text("0", encoding="utf-8")
    for entry in directory.iterdir():
        os.utime(entry, (timestamp, timestamp))
    return name


def test_prune_advances_a_bounded_worklist_across_a_restart(tmp_path, monkeypatch):
    # The old batch sorted the whole root on every call, and a fresh host rechecked its prefix.
    # Check root entries consumed as well as settlement candidates; counting only deletes would miss both.
    root = tmp_path / "jobs"
    root.mkdir()
    old = time.time() - 8 * 86400
    backlog = {_job(root, f"job_{i:04x}", old) for i in range(3072)}
    unsettled = _job(root, "job_unsettled", old)
    watched = _job(root, "job_watched", old)
    running = _job(root, "job_running", old, exited=False)
    malformed = _job(root, "job_malformed", old)
    malformed_meta = root / malformed / "meta.json"
    malformed_meta.write_text("[]", encoding="utf-8")
    os.utime(malformed_meta, (old, old))
    young = _job(root, "job_young", time.time())
    canonical_root = root.resolve()
    real_scandir = os.scandir
    counts = []

    class CountedScan:
        def __init__(self, entries):
            self.entries = entries
            counts.append(0)

        def __next__(self):
            entry = next(self.entries)
            counts[-1] += 1
            return entry

        def __iter__(self):
            return self

        def close(self):
            self.entries.close()

    def scandir(path):
        entries = real_scandir(path)
        return CountedScan(entries) if isinstance(path, (str, Path)) and Path(path) == canonical_root else entries

    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(jobs_module, "_PRUNE_SCAN_PAGE", 512)
    # Exercise the count limit, not the time limit. The latter may defer part of a page.
    monkeypatch.setattr(jobs_module, "time", SimpleNamespace(time=time.time, monotonic=lambda: 0.0))
    host = LocalJobHost(str(root))
    # Avoid starting a process: pin the otherwise real status/decision check's live-wrapper branch.
    real_alive = LocalJobHost._alive
    monkeypatch.setattr(LocalJobHost, "_alive", lambda host, name, inspection: name == running or real_alive(host, name, inspection))
    scan_steps = []
    for _ in range(20):
        before = sum(counts)
        ready = host.prepare_prune()
        scan_steps.append(sum(counts) - before)
        if ready:
            break
    assert ready and len(scan_steps) > 1 and max(scan_steps) <= 512
    assert len(counts) == 1

    checked: set[str] = set()
    removed: set[str] = set()

    def settled(meta):
        name = meta["job_id"]
        assert name not in checked  # In particular, the restart did not replay the first pass.
        checked.add(name)
        return name != unsettled

    for i in range(7):
        if i == 1:
            host = LocalJobHost(str(root))
        before = len(checked)
        batch = host.prune(settled, max_jobs=512, unsettled_watches=lambda jobs: {watched}.intersection(jobs))
        assert len(checked) - before <= 512
        removed.update(batch)
        if i == 0:
            assert 2560 <= len(backlog - removed) <= 2565
    assert checked == backlog | {unsettled, watched}
    assert removed == backlog
    present = {name for name in os.listdir(root) if (root / name).is_dir()}
    assert present == {running, young, unsettled, watched, malformed}
    assert len(counts) == 1  # Reads after discovery (including the restarted pass) used only the worklist.


def test_prune_reads_meta_once_per_inspection_and_rejects_changed_evidence(tmp_path, monkeypatch):
    old = time.time() - 8 * 86400
    jobs = ("job_remove", "job_recent", "job_changed", "job_pending", "job_owned", "job_live")
    for name in jobs:
        _job(tmp_path, name, old)
    host = LocalJobHost(str(tmp_path))
    calls = []
    original = host.meta

    def read(name):
        calls.append(name)
        return original(name)

    def owners(names):
        assert set(names) == set(jobs) - {"job_pending"}
        (tmp_path / "job_recent" / "output.log").write_bytes(b"more")
        # A replaced, even backdated job cannot inherit the old one's result.
        changed = tmp_path / "job_changed" / "meta.json"
        changed.write_text('{"job_id":"job_changed", "response_seq": 99}', encoding="utf-8")
        os.utime(changed, (old, old))
        live = tmp_path / "job_live"
        (live / "exit").unlink()
        (live / "pid").write_text(str(os.getpid()), encoding="ascii")
        os.utime(live / "pid", (old, old))
        return {"job_owned"}

    monkeypatch.setattr(host, "meta", read)
    removed = host.prune(lambda meta: meta["job_id"] != "job_pending", unsettled_watches=owners)
    assert removed == ["job_remove"]
    assert all((tmp_path / name).is_dir() for name in jobs[1:])
    assert calls.count("job_remove") == 2  # One fresh read, not a cache across the destructive boundary.
    assert calls.count("job_pending") == calls.count("job_owned") == 1


def test_prune_rechecks_only_the_unfinished_suffix_after_a_deadline_and_restart(tmp_path, monkeypatch):
    old = time.time() - 8 * 86400
    jobs = {_job(tmp_path, f"job_{i}", old) for i in range(4)}
    now = 0.0
    monkeypatch.setattr(jobs_module, "time", SimpleNamespace(time=time.time, monotonic=lambda: now))
    host = LocalJobHost(str(tmp_path))
    assert host.prepare_prune()
    checked = []

    def settled(meta):
        checked.append(meta["job_id"])
        return len(checked) > 1  # Leave a completed check on disk so a reset to offset zero is observable.

    def watch_lookup(names):
        nonlocal now
        assert names == checked[1:] and len(names) == 3
        now = 2.0  # Budget expires after settlement checks, before completing the deletion page.
        return set()

    removed = host.prune(settled, max_time_s=1, unsettled_watches=watch_lookup)
    assert set(checked) == jobs
    kept, deleted, deferred, pending = checked
    assert removed == [deleted]
    assert {name for name in jobs if (tmp_path / name).is_dir()} == {kept, deferred, pending}

    checked.clear()

    def settled_after_restart(meta):
        name = meta["job_id"]
        checked.append(name)
        return name != deferred

    host = LocalJobHost(str(tmp_path))
    assert host.prune(settled_after_restart, max_time_s=1) == [pending]
    assert checked == [deferred, pending]  # Neither completed check was replayed; pending checks were revalidated.
    assert (tmp_path / kept).is_dir() and (tmp_path / deferred).is_dir()
