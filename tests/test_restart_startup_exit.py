"""Startup overlap, fresh-process import boundaries and final interpreter teardown."""
from __future__ import annotations

import builtins
import logging
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import main
from vibe import system_secrets


@pytest.mark.parametrize("failure", [None, "config", "import"])
def test_controller_import_overlaps_one_joined_config_read(monkeypatch, failure):
    original = builtins.__import__
    started, importing, finished = threading.Event(), threading.Event(), threading.Event()
    config, runtime = object(), object()

    def resolve(source):
        try:
            assert source is config
            started.set()
            assert importing.wait(5)
            if failure == "config":
                raise ValueError("config")
            return runtime
        finally:
            finished.set()

    def load(name, *args, **kwargs):
        if name == "core.controller" and threading.current_thread() is threading.main_thread():
            assert started.wait(5)
            importing.set()
            if failure == "import":
                raise ImportError("import")
        return original(name, *args, **kwargs)

    read = Mock(side_effect=resolve)
    monkeypatch.setattr(system_secrets, "controller_config", read)
    monkeypatch.setattr(builtins, "__import__", load)
    logger = logging.getLogger(__name__)
    if failure:
        with pytest.raises(ValueError if failure == "config" else ImportError, match=failure):
            main._load_controller(config, logger)
    else:
        controller, result = main._load_controller(config, logger)
        assert result is runtime and controller is sys.modules["core.controller"].Controller
    assert finished.is_set()
    read.assert_called_once_with(config)


def test_storage_refusal_never_resolves_credentials(monkeypatch):
    from core import managed_skills, process_diagnostics

    config = SimpleNamespace(runtime=SimpleNamespace(log_level="INFO", default_cwd="."))
    monkeypatch.setattr(main.device_channel_release, "SHIPS_V1", False)
    for name in (
        "acquire_service_instance_lock", "release_service_instance_lock", "note_service_home",
        "clear_service_start_failure", "setup_logging", "shutdown_service_logging", "configure_service_gc",
        "raise_open_file_limit", "observe_service_startup", "start_macos_session_diagnostics",
    ):
        monkeypatch.setattr(main, name, Mock(return_value=None))
    monkeypatch.setattr(managed_skills, "prepare_builtin_skills", Mock())
    monkeypatch.setattr(process_diagnostics, "log_process_snapshot", Mock())
    monkeypatch.setattr(main, "load_config", lambda: config)
    prepare = Mock(side_effect=RuntimeError("storage refused"))
    monkeypatch.setattr(main, "prepare_sqlite_state", prepare)
    read = Mock()
    monkeypatch.setattr(system_secrets, "controller_config", read)
    with pytest.raises(SystemExit) as stopped:
        main.main()
    assert stopped.value.code == 1
    prepare.assert_called_once_with(config)
    read.assert_not_called()


def _child(tmp_path, script, *args):
    root = Path(__file__).resolve().parents[1]
    code = "import sys; sys.path.insert(0, sys.argv[1])\n" + textwrap.dedent(script)
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code, str(root), *args], cwd=tmp_path,
        capture_output=True, text=True, timeout=45,
    )
    exited = time.monotonic_ns()
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines(), exited


@pytest.mark.parametrize("module", ["core.controller", "vibe.ui_server"])
def test_optional_imports_are_cold_until_first_use(tmp_path, module):
    _child(tmp_path, """
        __import__(sys.argv[2])
        assert 'aiohttp' not in sys.modules
        if sys.argv[2] == 'core.controller':
            assert 'modules.agents.antigravity.auth' not in sys.modules
            from core.agent_auth_service import ANTIGRAVITY_AUTH_MODES, resolve_antigravity_cli_path
            from modules.agents.antigravity import auth
            assert ANTIGRAVITY_AUTH_MODES is auth.ANTIGRAVITY_AUTH_MODES
            assert resolve_antigravity_cli_path is auth.resolve_antigravity_cli_path
            from core.audio_asr import aiohttp
            assert aiohttp is sys.modules['aiohttp']
        else:
            assert 'vibe.board_cache' not in sys.modules
            from vibe.ui_server import ClientSession
            import aiohttp
            assert ClientSession is aiohttp.ClientSession
    """, module)


@pytest.mark.skipif(sys.implementation.name != "cpython", reason="CPython refcount and final GC ordering")
def test_controller_cycle_released_before_exit_without_losing_finalizers(tmp_path):
    def tail(mode):
        lines, exited = _child(tmp_path, """
            import atexit, gc, time
            from core.controller import Controller

            class Owner:
                def __init__(self, controller):
                    self.controller = controller
                    self.cache = [[i] for i in range(300_000)]

                def __del__(self):
                    print('finalized', flush=True)

            controller = Controller.__new__(Controller)
            controller._service_lock_safe_to_release = True
            controller.session_turns = Owner(controller)
            gc.collect()
            gc.freeze()
            atexit.register(lambda: print(time.monotonic_ns(), flush=True))
            if sys.argv[2] == 'release':
                controller.release_shutdown_references()
                controller.release_shutdown_references()
            else:
                gc.unfreeze()  # previous listener shutdown path
            controller = None
        """, mode)
        assert len(lines) == 2 and lines.count("finalized") == 1
        assert lines.index("finalized") == (0 if mode == "release" else 1)
        lines.remove("finalized")
        return (exited - int(lines[0])) / 1e6

    before = tail("retained")
    after = tail("release")
    # A descheduled parent can notice an already exited child late. Repeat
    # only a noisy measurement; the finalizer ordering must pass every time.
    if after >= before:
        after = min(after, tail("release"))
    assert after < before, (before, after)
