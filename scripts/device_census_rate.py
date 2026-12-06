"""Measure the device census on a disposable regression VM (not a CI test).

Wheel: python -I /path/to/device_census_rate.py --starts 200 --noise-hz 20
Source: add --checkout /absolute/path/to/checkout. No service is started.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
from statistics import median
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch


@contextmanager
def noise(root, hz):
    if not hz:
        yield
        return
    other = root / 'other-program'
    other.mkdir()
    entry = other / 'main.py'  # _tokens recognizes this script; it is not an Avibe service.
    entry.write_text('pass\n')
    env = dict(os.environ, AVIBE_HOME=str(other))
    # Don't measure uncertainty about a newly created unrelated directory.
    time.sleep(5)
    stop = threading.Event()

    def churn():
        count = failures = 0
        while not stop.is_set():
            start = time.monotonic()
            try:
                subprocess.run([sys.executable, '-ISB', str(entry)], cwd=other, env=env, check=True, timeout=5)
                count += 1
            except (OSError, subprocess.SubprocessError):
                failures += 1  # Record and continue generating noise for the remaining starts.
            stop.wait(max(0, start + 1 / hz - time.monotonic()))
        return count, failures

    with ThreadPoolExecutor(1) as pool:
        start = time.monotonic()
        job = pool.submit(churn)
        try:
            yield
        finally:
            stop.set()
            count, failures = job.result()
            print(f'noise_actual_hz={count / (time.monotonic() - start):.2f} noise_failures={failures} '
                  'noise_failure_policy=count-and-continue')


def measure(root, args):
    home = root / 'instance'
    os.environ.update(HOME=str(root), USERPROFILE=str(root), AVIBE_HOME=str(home))
    for kind in ('CACHE', 'CONFIG', 'STATE', 'DATA'):
        os.environ[f'XDG_{kind}_HOME'] = str(root / kind.lower())
    if args.checkout:
        sys.path.insert(0, str(args.checkout.resolve()))
        import main as service
    else:
        from vibe import service_main as service
    from config import paths
    from config.v2_config import V2Config
    from core import device_channel_release
    from storage.db import dispose_cached_sqlite_engines
    from storage.importer import repair_sqlite_state, reset_ensured_sqlite_state
    from storage.mobile_store import MobileStore
    from vibe import device_cutover_handoff as handoff, runtime

    registry = paths.get_sqlite_state_path()
    assert registry.is_relative_to(home)
    cfg = V2Config.default()
    with patch.object(device_channel_release, 'SHIPS_V1', False):
        repair_sqlite_state(primary_platform=cfg.platform, include_counts=False)
        store = MobileStore(registry.parent / 'mobile' / 'mobile.sqlite3')
        store.create_request('health.connect', {'id': 'fixture', 'name': 'Fixture', 'owner': 'fixture',
                                                'owner_subject': 'fixture'}, names=['steps'])
    dispose_cached_sqlite_engines()
    seed = root / 'pre-cut-state'
    shutil.copytree(registry.parent, seed)

    def start():
        # Paired starts skip discovery. Restore just the pre-cut seed into the
        # same private home, between lock lifetimes, so every trial needs a census.
        dispose_cached_sqlite_engines()
        reset_ensured_sqlite_state()
        shutil.rmtree(registry.parent)
        shutil.copytree(seed, registry.parent)
        prepare_storage = handoff.prepare_device_storage
        elapsed = None
        doubts = Counter()
        discover = handoff.processes.discover

        def observed(**kwargs):
            try:
                return discover(**kwargs)
            except handoff.processes.CoverageUnknown as exc:
                doubts[exc.blocker.reason if exc.blocker else 'inventory'] += 1
                raise

        def timed(**kwargs):
            nonlocal elapsed
            before = time.monotonic()
            state = prepare_storage(**kwargs)
            elapsed = time.monotonic() - before
            return state

        try:
            with (patch.object(handoff, 'prepare_device_storage', timed),
                  patch.object(handoff.processes, 'discover', observed),
                  patch.object(handoff, '_drained', wraps=handoff._drained) as census,
                  service._shipping_preparation() as prepare):
                prepare(cfg)
            if prepare.device_storage.state == 'ready' and not census.called:
                raise RuntimeError('READY start did not exercise the census')
            return prepare.device_storage.state, elapsed, doubts
        finally:
            runtime.release_service_instance_lock()

    print(f'entry={service.__file__} budget_s={handoff._BUDGET} noise_target_hz={args.noise_hz}', flush=True)
    state, elapsed, _ = start()
    if state != 'ready':
        raise RuntimeError(f'unblocked preflight: expected ready, got {state} in {elapsed:.3f}s')
    counts = Counter()
    reasons = Counter()
    durations, waits = [], []
    with noise(root, args.noise_hz):
        for n in range(1, args.starts + 1):
            state, elapsed, doubts = start()
            reasons.update(doubts)
            counts['ready-after-doubt'] += bool(doubts and state == 'ready')
            durations.append(elapsed)
            if state == 'waiting':
                waits.append(elapsed)
            print(f'start={n} state={state} boundary_s={elapsed:.3f} doubts={sum(doubts.values())}', flush=True)
            # Same scheduling tolerance as device_test_helpers.is_budget_exhausted_waiting.
            key = ('waiting-after-budget' if elapsed >= handoff._BUDGET - .5 else 'waiting-before-budget')
            counts[key if state == 'waiting' else state] += 1
    print(f'starts={args.starts} READY={counts["ready"]} WAITING-before-budget={counts["waiting-before-budget"]} '
          f'WAITING-after-budget={counts["waiting-after-budget"]} UNUSABLE={counts["unusable"]} '
          f'doubts={sum(reasons.values())} READY-after-doubt={counts["ready-after-doubt"]} '
          f'median_s={median(durations):.3f} max_s={max(durations):.3f} max_waiting_s={max(waits, default=0):.3f}')
    if args.pre_fix:
        races = reasons['argv_unavailable'] + reasons['identity_unverified']
        if not races:
            raise SystemExit('preflight=INVALID: pre-fix wheel saw no read-race doubt; no valid comparison on this machine')
        print(f'preflight=valid pre_fix_read_race_doubts={races}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pre-fix', action='store_true', help='require a witnessed read race on the baseline wheel')
    parser.add_argument('--starts', type=int, default=200)
    parser.add_argument('--noise-hz', type=int, default=20, help='target short-lived interpreters/s (0 disables)')
    parser.add_argument('--checkout', type=Path, help='source root; otherwise use the installed wheel')
    args = parser.parse_args()
    if args.starts < 1 or args.noise_hz < 0:
        parser.error('expected positive starts and nonnegative noise-hz')
    with tempfile.TemporaryDirectory(prefix='device-census-') as tmp:
        measure(Path(tmp).resolve(), args)
