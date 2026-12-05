"""The Windows acceptance trace is not a storage switch or a general logger."""
import os
import re

import pytest

from vibe import device_start_trace as diag
from vibe import device_cutover_handoff as handoff


@pytest.mark.parametrize('enabled', [False, True])
def test_trace_observes_the_real_census_refusal_without_changing_it(tmp_path, monkeypatch, capsys, enabled):
    sink = tmp_path / diag.FILE
    sink.touch()
    monkeypatch.setattr(diag.paths, 'get_runtime_dir', lambda: tmp_path)
    monkeypatch.delenv(diag.SWITCH, raising=False)
    if enabled:
        monkeypatch.setenv(diag.SWITCH, '1')
    blocker = handoff.processes.Blocker(os.getpid(), None, 'process main.py', 'identity_unverified')
    def refused(**kwargs):
        raise handoff.processes.CoverageUnknown(blocker)
    monkeypatch.setattr(handoff.processes, 'discover', refused)
    monkeypatch.setattr(handoff.processes, 'recorded_pids', set)
    assert handoff._drained((), handoff.time.monotonic() + 1) is False
    diag.trace('census', reason='DO_NOT_LOG')
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ('', '')
    if enabled:
        assert re.fullmatch(r'census [0-9]+ wait identity_unverified none\n', sink.read_text())
    else:
        assert sink.read_bytes() == b''
    assert list(tmp_path.iterdir()) == [sink]
