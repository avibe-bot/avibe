"""Fail the test even if a product exception handler swallows an I/O error.

A guard covers all threads with a running asyncio loop, including a TestClient's
ASGI thread. Register actual test-owned roots, not a guess from the machine's
HOME. A hook cannot be uninstalled, so only install it once and scope the
observations (and the stat wrappers CPython needs) to the requesting test.
"""
from __future__ import annotations

import asyncio
import os
import sys
from functools import wraps

import pytest

_EVENTS = {'open', 'os.listdir', 'os.scandir', 'os.mkdir', 'os.remove', 'os.rmdir', 'os.rename',
           'os.link', 'os.symlink', 'os.chmod', 'os.truncate', 'os.chdir', 'sqlite3.connect'}
# (module, function): reason. Do not whitelist a whole module or directory.
_EXCEPTIONS: dict[tuple[str, str], str] = {}
_active = None


def _observe(event, path):
    state = _active
    if state is None or path is None or isinstance(path, int):
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    try:
        candidate = os.path.normcase(os.path.abspath(os.fsdecode(path)))
    except (OSError, ValueError, TypeError):
        return
    roots, violations = state
    if not any(candidate == root or candidate.startswith(root + os.sep) for root in roots):
        return
    frame = sys._getframe(2)
    while frame is not None:
        module = frame.f_globals.get('__name__') or ''
        if module.startswith(('tests.', 'test_', '_pytest.', 'asyncio.')):
            return  # A test preparing its inputs or inspecting the result.
        if module.startswith(('core.', 'modules.', 'vibe.', 'config.', 'storage.')):
            function = frame.f_code.co_name
            if (module, function) not in _EXCEPTIONS:
                violations.add(f'{module}.{function}:{frame.f_lineno} {event}')
            return
        frame = frame.f_back


def _audit(event, args):
    if _active is not None and event in _EVENTS and args:
        _observe(event, args[0])
        if event in ('os.rename', 'os.link', 'os.symlink'):
            _observe(event, args[1])


sys.addaudithook(_audit)


def _watch(operation):
    @wraps(operation)
    def checked(path, *args, **kwargs):
        _observe('os.' + operation.__name__, path)
        return operation(path, *args, **kwargs)
    return checked


@pytest.fixture
def guard_loop_folders(monkeypatch):
    """Call with the user folders of the scenario before invoking the service."""
    global _active
    roots, violations = set(), set()

    def register(*paths):
        roots.update(os.path.normcase(os.path.abspath(path)) for path in paths)

    for name in ('stat', 'lstat', 'readlink', 'access'):
        monkeypatch.setattr(os, name, _watch(getattr(os, name)))
    _active = roots, violations
    try:
        yield register
    finally:
        _active = None
        if violations:
            pytest.fail('User folder I/O on an event loop:\n' + '\n'.join(sorted(violations)))
