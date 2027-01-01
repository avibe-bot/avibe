"""Job limits: the deadline tests never overrun a group or exercise a late stop."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from core.agent_core.tools import job_resources, jobs
from core.agent_core.tools.base import JobStatus
from core.agent_core.tools.bash import _stopped_line
from core.watches import _job_status


@pytest.mark.parametrize('kind,amount,limit,detail,key', [
    ('processes', 810, 768, '810 processes at once; the limit on this computer is 768.', 'jobProcessLimit'),
    ('memory', 20508468838, 18 * 1024**3, '19.1 GB of memory; the limit on this computer is 18 GB.', 'jobMemoryLimit'),
])
def test_only_measured_numbers_reach_the_agent_and_job_watch(kind, amount, limit, detail, key):
    reason = f'{kind}:{amount}:{limit}'
    line = _stopped_line(reason, None)
    assert line.startswith('Command stopped by Avibe:') and line.endswith(detail)
    assert _job_status(None, JobStatus('gone'), reason, None) == (line, f'harness.watch.{key}', {}, False)
    uncertain = _stopped_line(reason, None, uncertain=True)
    assert 'tried to stop' in uncertain and 'may still be running' in uncertain and detail in uncertain
    assert _job_status(None, JobStatus('gone'), reason, None, uncertain=True) == (
        uncertain, 'harness.watch.jobLimitUnconfirmed', {}, False,
    )
    for invalid in (reason + '\nprivate', f'{kind}:{limit}:{amount}', 'memory:-5:1'):
        assert _stopped_line(invalid, None) == 'Command was stopped before it finished'


def test_linux_uses_the_tightest_ancestor_even_when_a_child_claims_more(monkeypatch):
    files = {'/proc/self/cgroup': b'0::/tenant/job\n', '/sys/fs/cgroup/memory.max': b'max',
             '/sys/fs/cgroup/tenant/memory.max': b'4294967296', '/sys/fs/cgroup/tenant/job/memory.max': b'8589934592'}
    monkeypatch.setattr(job_resources, '_read', files.__getitem__)
    monkeypatch.setattr(os, 'sysconf', lambda k: 4096 if k == 'SC_PAGE_SIZE' else 2**24, raising=False)
    monkeypatch.setattr(os, 'cpu_count', lambda: 192)
    assert job_resources._Linux().limits() == (1536, 3 * 1024**3)


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux procfs')
@pytest.mark.parametrize('counter', ['cgroup', 'host', 'neither'])
def test_shared_or_mapped_pages_do_not_authorize_a_stop(monkeypatch, counter):
    # A dying process and a file-backed model are not private anonymous bytes.
    current = '/sys/fs/cgroup/job/memory.current'
    files = {'/proc/loadavg': b'0 0 0 1/25 24', '/proc/self/cgroup': b'0::/job',
             '/sys/fs/cgroup/memory.max': b'max', '/sys/fs/cgroup/job/memory.max': b'4294967296'}

    def pressure(kib):
        if counter == 'cgroup':
            files[current] = str(kib * 1024).encode()
        elif counter == 'host':
            files['/proc/meminfo'] = f'MemAvailable: {6000000 - kib} kB\n'.encode()

    pressure(1500000)
    for pid in (21, 22, 23, 25):
        files[f'/proc/{pid}/stat'] = f'{pid} (odd ) name) S 20 20 20 '.encode() + b'0 ' * 15 + b'900 0'
        leader = 21 if pid == 25 else pid
        files[f'/proc/{pid}/status'] = f'Name: test\nTgid:\t{leader}\nVmRSS: 9000000 kB\nRssAnon: 2000000 kB\nVmSwap: 0 kB\n'.encode()
        files[f'/proc/{pid}/smaps_rollup'] = b'Pss_File: 7000000 kB\nPss_Anon: 650000 kB\nSwapPss: 100 kB\n'
    now = [1.0]
    walks = []
    monkeypatch.setattr(job_resources.time, 'monotonic', lambda: now[0])
    def read(path):
        if path.endswith('/smaps_rollup'):
            walks.append(path)
            now[0] += 0.01
        if path == '/proc/23/smaps_rollup' or path not in files:
            raise PermissionError
        return files[path]
    monkeypatch.setattr(job_resources, '_read', read)
    monkeypatch.setattr(os, 'listdir', lambda path: ['20', '21', '22', '23', '24'])
    monkeypatch.setattr(os, 'getpgid', lambda pid: 20 if pid != 24 else 24)
    reader = job_resources._Linux()
    monkeypatch.setattr(os, 'sysconf', lambda k: 4096 if k == 'SC_PAGE_SIZE' else 2**24)
    assert reader.limits()[1] == 3 * 1024**3
    sample = reader.sample(20, 3 * 1024**3)
    assert sample.processes == 3 and sample.memory == 1300200 * 1024
    # A thread is addressable by a numeric proc path even though the directory
    # listing omitted it. Counting this next PID charged the UI build repeatedly.
    files['/proc/loadavg'] = b'0 0 0 1/25 25'
    # A 30 ms walk buys 300 ms of quiet, or 90 ms without a comparable
    # counter. Process bursts must still be caught inside either interval.
    now[0] = 1.11 if counter == 'neither' else 1.32
    paused = reader.sample(20, 3 * 1024**3, 3)
    assert paused.processes == 3 and paused.memory == 0 and len(walks) == 3
    assert reader.sample(20, 3 * 1024**3, 2).processes == 3
    now[0] += 0.02
    assert reader.sample(20, 3 * 1024**3, 3) == sample
    assert len(walks) == 6
    if counter == 'neither':
        return
    # A blind pause missed real writes with no RSS change. Half the spare
    # 1,845,528 KiB advances one walk, not a kill or an endless rescan.
    pressure(1500000 + 922763)
    assert reader.sample(20, 3 * 1024**3).memory == 0 and len(walks) == 6
    pressure(1500000 + 922764)
    assert reader.sample(20, 3 * 1024**3) == sample and len(walks) == 9
    assert reader.sample(20, 3 * 1024**3).memory == 0 and len(walks) == 9
    files['/proc/21/smaps_rollup'] = files['/proc/22/smaps_rollup'] = b'Pss_Anon: 1800000 kB\n'
    pressure(3800000)
    assert reader.sample(20, 3 * 1024**3).memory == 3600000 * 1024


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux procfs')
def test_a_replaced_process_does_not_contribute_to_a_stop(monkeypatch):
    # The shared-page case has stable identities. Here one worker is replaced
    # during the sample, with the same PID and group but a different birth.
    reader = job_resources._Linux()
    births = iter((b'100', b'101'))
    monkeypatch.setattr(reader, 'identity', lambda pid, group: next(births) if pid == 21 else b'200')
    monkeypatch.setattr(os, 'getpgid', lambda pid: 20)
    monkeypatch.setattr(os, 'listdir', lambda path: ['21', '22'])
    files = {'/proc/loadavg': b'0 0 0 1/25 22', '/proc/21/status': b'Name: a\nTgid: 21\n',
             '/proc/22/status': b'Name: b\nTgid: 22\n'}
    monkeypatch.setattr(job_resources, '_read', files.__getitem__)
    assert reader.sample(20, 1024, 1).processes == 1


def test_one_mac_footprint_not_the_sum_and_only_while_still_a_member(monkeypatch):
    # Linux's PSS check cannot catch summing all copies of a Mac parent heap.
    # Recheck the identity after measurement, including for the largest process.
    reader = object.__new__(job_resources._Darwin)
    monkeypatch.setattr(reader, 'identity', lambda pid, group: None if pid == 3 else pid)
    members = [(1, 1, 200), (2, 2, 200), (3, 3, 288)]
    usage = job_resources._confirmed(reader, 5, members, largest_only=True)
    assert (usage.processes, usage.memory) == (2, 200)


@pytest.mark.parametrize('case', [
    'dead', 'live', 'wrapper', 'threads', 'missing', 'denied', 'hidden', 'changed', 'late', 'listing-error', 'delayed-exit',
])
def test_resource_report_distinguishes_dead_members_within_the_original_budget(monkeypatch, case):
    # A signal-zero probe can stay positive after all work is dead. The existing
    # end-to-end stop test doesn't control when the system reaps the children.
    import contextlib
    import io
    from types import SimpleNamespace

    clock = SimpleNamespace(now=0.0)
    host = object.__new__(jobs.LocalJobHost)
    monkeypatch.setattr(host, '_identity', lambda job: SimpleNamespace(pid=42))
    monkeypatch.setattr(jobs, 'sys', SimpleNamespace(platform='linux'))
    monkeypatch.setattr(jobs, '_WINDOWS', False)
    monkeypatch.setattr(jobs, 'time', SimpleNamespace(monotonic=lambda: clock.now,
                        sleep=lambda n: setattr(clock, 'now', clock.now + n)))
    scans = []

    def scan(path):
        assert path == '/proc'
        scans.append(clock.now)
        if case == 'listing-error':
            raise OSError('listing unavailable')
        if case == 'late':
            clock.now += 0.11
        return contextlib.nullcontext(SimpleNamespace(name=str(i)) for i in (42, 43, 51))

    def check_group(group, sig):
        assert group == 42 and sig == 0  # observation only, never retry the stop
        if case == 'delayed-exit' and clock.now >= 0.4:
            raise ProcessLookupError

    def read(path, *args, **kwargs):
        if path == '/proc/self/mountinfo':
            return io.BytesIO(b'1 2 0:3 / /proc rw - proc proc rw' + (b',hidepid=2' if case == 'hidden' else b''))
        pid = int(path.split('/')[2])
        assert pid in (42, 43)
        if pid == 43 and case == 'denied':
            raise PermissionError
        # The stop has been attempted; this member still hasn't exited at 300 ms.
        live = case == 'live' or (case == 'delayed-exit' and clock.now < 0.4)
        state = 'S' if (live and pid == 43) or (case == 'wrapper' and pid == 42) else 'Z'
        threads = 2 if case == 'threads' else 1
        birth = len(scans) if case == 'changed' else 123
        return io.BytesIO((f'{pid} (worker) \n) {state} 1 42 42 ' + '0 ' * 13 + f'{threads} 0 {birth} 0').encode())

    monkeypatch.setattr(jobs, 'open', read, raising=False)
    monkeypatch.setattr(jobs, 'os', SimpleNamespace(killpg=check_group, getpid=lambda: 7, readlink=lambda _: '7',
                        scandir=scan, getpgid=lambda pid: 51 if pid == 51 or case == 'missing' else 42))
    reason = 'processes:3:2'
    uncertain = host.unconfirmed_stop('job_1', reason)
    assert uncertain is (case != 'dead')
    assert len(scans) <= 2 and clock.now <= (0.34 if case == 'late' else 0.3)
    if case in ('delayed-exit', 'listing-error'):
        assert len(scans) == 1
        assert 'Some processes may still be running.' in _stopped_line(reason, None, uncertain=uncertain)
    if case == 'delayed-exit':
        assert clock.now == pytest.approx(0.3) and jobs._group_exists(42)
        clock.now = 0.4
        assert not jobs._group_exists(42)


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux procfs')
@pytest.mark.reap_processes
def test_unreaped_session_leader_is_dead_despite_positive_group_probe():
    # Exercise the real stat layout and the interval before the parent reaps.
    import subprocess
    import time

    if b'hidepid=' in Path('/proc/self/mountinfo').read_bytes():
        pytest.skip('Filtered procfs cannot prove group absence')
    with subprocess.Popen([sys.executable, '-I', '-S', '-c', 'pass'], start_new_session=True) as child:
        end = time.monotonic() + 5
        while os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
            assert time.monotonic() < end
            time.sleep(0.01)
        assert jobs._group_exists(child.pid)
        assert jobs._only_dead_members(child.pid, end)


@pytest.mark.skipif(sys.platform not in ('darwin', 'linux'), reason='POSIX group')
def test_recheck_before_signal_even_after_writing_the_stop(tmp_path, monkeypatch):
    # Host cancellation tests don't reach the wrapper's immediate signal path.
    from core.agent_core.tools import job_wrapper

    guard = object.__new__(job_resources.GroupGuard)
    guard.pid = 54321
    ownership = iter((True, False))
    monkeypatch.setattr(guard, 'owns_group', lambda: next(ownership))
    monkeypatch.setattr(os, 'killpg', lambda *_: pytest.fail('signalled without current proof'))
    monkeypatch.setattr(job_wrapper.signal, 'signal', lambda *_: None)
    job_wrapper._stop_at_limit(guard, str(tmp_path), 'processes:810:768', False)
    assert (tmp_path / 'stopped').read_text().strip() == 'processes:810:768'


@pytest.mark.parametrize('sample_index', [1, 2], ids=['before-poll', 'draining'])
def test_breach_after_shell_exit_is_late_even_before_exit_file(tmp_path, monkeypatch, sample_index):
    # The real delayed-child case below starts after exit is durable. Exercise
    # the interval between shell exit and the wrapper finishing its pipe drain.
    from types import SimpleNamespace
    from core.agent_core.tools import job_wrapper

    class Stopped(Exception):
        pass

    proc = SimpleNamespace(stdout=SimpleNamespace(fileno=lambda: 7), returncode=None)
    def poll():
        proc.returncode = 7
        return 7
    proc.poll = poll
    samples = iter([(True, None)] * (sample_index - 1) + [(True, 'processes:9:8')])
    guard = SimpleNamespace(check=lambda **kw: next(samples), next_check=0)
    log = SimpleNamespace(snapshot=lambda **kw: None)
    ready = iter([False, True])
    monkeypatch.setattr(job_wrapper, '_readable', lambda *_: next(ready))
    def stop(guard, job_dir, reason, late):
        assert late and (tmp_path / 'exit').read_text() == '7\n'
        raise Stopped
    monkeypatch.setattr(job_wrapper, '_stop_at_limit', stop)
    with pytest.raises(Stopped):
        job_wrapper._run(str(tmp_path), proc, log, None, guard)


@pytest.mark.skipif(sys.platform not in ('darwin', 'linux'), reason='POSIX group')
@pytest.mark.reap_processes
async def test_overrun_after_exit_with_no_pipe_stays_with_its_session(tmp_path, monkeypatch):
    """The old wrapper vanished at EOF. Use a real group but a two-process ceiling, not a stress test."""
    import asyncio
    from core.frozen_script import FrozenScript
    from tests.agent_core.tools.conftest import instance

    root = Path(jobs.__file__).parent
    helper = tmp_path / 'job_resources.py'
    # Change only the budget of this private wrapper, not how it measures or signals.
    helper.write_text((root / 'job_resources.py').read_text() + '\n' +
                      '_limits = GroupGuard.__init__\n'
                      'def small(self):\n    _limits(self)\n    self.process_limit = 2\n'
                      'GroupGuard.__init__ = small\n')
    monkeypatch.setattr(jobs, '_WRAPPER', FrozenScript(str(root / 'job_wrapper.py'), str(helper)))
    host = jobs.LocalJobHost(str(tmp_path / 'jobs'))
    # An external delay can itself be process three (shell, subshell, sleep).
    # Keep only the subshell waiting until the host has observed the original exit.
    os.mkfifo(tmp_path / 'gate')
    job = await host.start('(read -r -t 10 <>gate || exit 1; sleep 5 & sleep 5 & wait) >/dev/null 2>&1 & exit 7',
                           cwd=str(tmp_path), env={'PATH': '/bin:/usr/bin'}, timeout_s=None, call=instance())
    try:
        assert await host.wait(job, deadline_s=3) == JobStatus('exited', 7)
        assert not host.stop_reason(job)
        # Keep the FIFO open even if the subshell has not reached read yet.
        gate = os.open(tmp_path / 'gate', os.O_RDWR | os.O_NONBLOCK)
        try:
            os.write(gate, b'go\n')
            for _ in range(60):
                if host.stop_reason(job):
                    break
                await asyncio.sleep(0.05)
        finally:
            os.close(gate)
        assert host.stop_reason(job) == 'processes:3:2'
        assert host.status(job) == JobStatus('exited', 7)
        # A page of stale job links ahead of a real notice used to starve it
        # forever. Supply the order explicitly, not the filesystem's order.
        scan = os.scandir
        def stale_first(folder):
            from types import SimpleNamespace
            for i in range(16):
                yield SimpleNamespace(name=f'job_stale{i}', is_file=lambda **kw: True)
            with scan(folder) as entries:
                yield from entries
        with monkeypatch.context() as patch:
            patch.setattr(os, 'scandir', stale_first)
            assert not await asyncio.to_thread(host.late_stops)
            notices = await asyncio.to_thread(host.late_stops)
        assert len(notices) == 1
        meta, line = next(iter(notices.values()))
        assert meta['session_id'] == 'ses_test' and meta['job_id'] == job
        assert line.startswith('This command had ended with code 7.')
    finally:
        await host.kill(job)
