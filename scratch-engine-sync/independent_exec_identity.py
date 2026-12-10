"""Fail closed if an installed/started engine differs from the pinned ELF."""
import hashlib
import os
from pathlib import Path
import subprocess

import pytest


def sha(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


@pytest.fixture(autouse=True)
def exact_engine_exe(monkeypatch):
    orig = subprocess.Popen
    expected = os.environ['REGRESSION_BIN_SHA']
    root = Path(os.environ['REGRESSION_IDENTITY'])

    def spawn(args, *rest, **kwargs):
        path = Path(args[0]) if isinstance(args, (list, tuple)) else None
        if path is None or path.name != 'cli-proxy-api':
            return orig(args, *rest, **kwargs)
        assert sha(path) == expected
        proc = orig(args, *rest, **kwargs)
        if any(str(arg) in ('--help', '-h', '--version', '-version', 'version') for arg in args[1:]):
            return proc
        try:
            active = Path(f'/proc/{proc.pid}/exe')
            assert sha(active) == expected
            assert os.readlink(f'/proc/{proc.pid}/ns/net') == os.readlink('/proc/self/ns/net')
            (root / str(proc.pid)).write_text(expected, encoding='ascii')
        except BaseException:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            raise
        return proc

    monkeypatch.setattr(subprocess, 'Popen', spawn)
