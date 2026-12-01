"""Portable J5 disk retention: no subprocesses, live services or production paths."""

import json
import os
import time
from pathlib import Path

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
    host = LocalJobHost(str(root))
    # Avoid starting a process: pin the otherwise real status/decision check's live-wrapper branch.
    real_alive = LocalJobHost._alive
    monkeypatch.setattr(LocalJobHost, "_alive", lambda host, name: name == running or real_alive(host, name))
    scan_steps = []
    for _ in range(20):
        before = sum(counts)
        ready = host.prepare_prune()
        scan_steps.append(sum(counts) - before)
        if ready:
            break
    assert ready and len(scan_steps) > 1 and max(scan_steps) == 512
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
        assert 0 < len(checked) - before <= 512
        removed.update(batch)
        if i == 0:
            assert 2560 <= len(backlog - removed) <= 2564
    assert checked == backlog | {unsettled, watched}
    assert removed == backlog
    assert {name for name in os.listdir(root) if (root / name).is_dir()} == {running, young, unsettled, watched}
    assert len(counts) == 1  # Reads after discovery (including the restarted pass) used only the worklist.
