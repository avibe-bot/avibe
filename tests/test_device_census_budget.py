"""Draining a previous service is only part of the single device-start budget."""
import subprocess
import sys

from tests.fake_pid_helpers import fake_pid
from vibe import device_cutover_handoff as handoff


def test_census_leaves_time_for_worker_to_report_quiet_wait(monkeypatch):
    # Only the pipe/exit timing is simulated. Use a real child and the real
    # parent timeout. No service, registry or released Health store is opened.
    program = """import sys,time
print('census', flush=True)
assert sys.stdin.readline() == 'wait\\n'
time.sleep(.35)
print('quiet', flush=True)
"""
    spawn = subprocess.Popen
    monkeypatch.setattr(handoff.subprocess, 'Popen', lambda cmd, **kw: spawn([sys.executable, '-I', '-c', program], **kw))
    monkeypatch.setattr(handoff.runtime, 'current_process_owns_service_instance', lambda: True)
    blocker = handoff.processes.Generation(fake_pid(), '1000.0', 'service')
    monkeypatch.setattr(handoff.processes, 'recorded_pids', set)
    monkeypatch.setattr(handoff.processes, 'discover', lambda **kw: {blocker})
    monkeypatch.setattr(handoff, '_BUDGET', 3.)
    assert handoff.prepare_device_storage() == handoff.QUIET
