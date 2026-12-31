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
def test_shared_or_mapped_pages_do_not_authorize_a_stop(monkeypatch):
    # A dying process and a file-backed model are not private anonymous bytes.
    files = {'/proc/loadavg': b'0 0 0 1/25 24'}
    for pid in (21, 22, 23, 25):
        files[f'/proc/{pid}/stat'] = f'{pid} (odd ) name) S 20 20 20 '.encode() + b'0 ' * 15 + b'900 0'
        leader = 21 if pid == 25 else pid
        files[f'/proc/{pid}/status'] = f'Name: test\nTgid:\t{leader}\nVmRSS: 9000000 kB\nRssAnon: 2000000 kB\nVmSwap: 0 kB\n'.encode()
        files[f'/proc/{pid}/smaps_rollup'] = b'Pss_File: 7000000 kB\nPss_Anon: 650000 kB\nSwapPss: 100 kB\n'
    def read(path):
        if path == '/proc/23/smaps_rollup':
            raise PermissionError
        return files[path]
    monkeypatch.setattr(job_resources, '_read', read)
    monkeypatch.setattr(os, 'listdir', lambda path: ['20', '21', '22', '23', '24'])
    monkeypatch.setattr(os, 'getpgid', lambda pid: 20 if pid != 24 else 24)
    reader = job_resources._Linux()
    sample = reader.sample(20, 3 * 1024**3)
    assert sample.processes == 3 and sample.memory == 1300200 * 1024
    # A thread is addressable by a numeric proc path even though the directory
    # listing omitted it. Counting this next PID charged the UI build repeatedly.
    files['/proc/loadavg'] = b'0 0 0 1/25 25'
    assert reader.sample(20, 3 * 1024**3, 3) == sample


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
    job = await host.start('(sleep 0.4; sleep 5 & sleep 5 & wait) >/dev/null 2>&1 & exit 7',
                           cwd=str(tmp_path), env={'PATH': '/bin:/usr/bin'}, timeout_s=None, call=instance())
    try:
        assert await host.wait(job, deadline_s=3) == JobStatus('exited', 7)
        for _ in range(60):
            if host.stop_reason(job):
                break
            await asyncio.sleep(0.05)
        assert host.stop_reason(job) == 'processes:3:2'
        assert host.status(job) == JobStatus('exited', 7)
        notices = await asyncio.to_thread(host.late_stops)
        assert len(notices) == 1
        meta, line = next(iter(notices.values()))
        assert meta['session_id'] == 'ses_test' and meta['job_id'] == job
        assert line.startswith('This command had ended with code 7.')
    finally:
        await host.kill(job)
