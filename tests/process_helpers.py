"""Small psutil helpers shared by process-lifecycle tests."""

from __future__ import annotations

import os

import psutil

_EXITED_STATUSES = frozenset({psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD})


def deny_stamped_home(monkeypatch, home):
    """Refuse just the worker's stamped path, not the test store or other files."""
    stat = os.stat
    stamped = os.path.realpath(home)

    def denied(path, *args, **kwargs):
        if path == stamped:
            raise PermissionError
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", denied)


def process_exited(process: psutil.Process) -> bool:
    """Return True once ``process`` is gone, a zombie, or dead.

    ``is_running()`` and ``status()`` are separate queries: if the process
    exits between them, ``status()`` raises ``psutil.NoSuchProcess``, which
    means the process has already exited.
    """
    try:
        return not process.is_running() or process.status() in _EXITED_STATUSES
    except psutil.NoSuchProcess:
        return True
