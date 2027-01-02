"""Proof only: inject a final rmdir race on a hosted runner."""
from contextlib import contextmanager
import errno
import os
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from tests.test_device_pairing_v2 import short_root


def test_real_enotempty_survives_reporting(monkeypatch, capsys):
    rmdir = os.rmdir
    failures = []

    def racing_rmdir(path, *args, **kwargs):
        if Path(path) == root:
            (root / 'late-entry').write_bytes(b'hidden-content')
        try:
            return rmdir(path, *args, **kwargs)
        except OSError as exc:
            failures.append(exc)
            raise

    def inaccessible():
        raise psutil.AccessDenied(42)

    with pytest.raises(OSError) as raised:
        with contextmanager(short_root.__wrapped__)() as root:
            monkeypatch.setattr(os, 'rmdir', racing_rmdir)
            monkeypatch.setattr(psutil, 'process_iter', lambda: iter([
                SimpleNamespace(cmdline=inaccessible),
                SimpleNamespace(pid=4242, name=lambda: 'test-listener', cmdline=lambda: [str(root), 'hidden-arg']),
                SimpleNamespace(pid=3131, name=lambda: 'other', cmdline=lambda: ['unrelated']),
            ]))
    assert failures == [raised.value] and raised.value.errno == errno.ENOTEMPTY
    out = capsys.readouterr().out
    assert "'late-entry': size=14 mtime_ns=" in out and "(4242, 'test-listener')" in out
    assert '3131' not in out.split('matching processes')[-1] and 'hidden-' not in out
    with capsys.disabled():
        print('TEARDOWN-PROOF: one ENOTEMPTY, original exception propagated;', out, flush=True)
    (root / 'late-entry').unlink()
    rmdir(root)
