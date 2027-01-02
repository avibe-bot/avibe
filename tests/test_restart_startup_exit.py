"""Startup overlap, fresh-process import boundaries and final interpreter teardown."""
from __future__ import annotations

import ast
import builtins
import hashlib
import json
import logging
import os
import platform
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Mapping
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


def test_transport_code_not_clients_overlaps_runtime_config(monkeypatch):
    import importlib
    from config.platform_registry import PlatformDescriptor

    started, loaded = threading.Event(), threading.Event()
    config = SimpleNamespace(enabled_platforms=lambda: ['wechat', 'lark', 'avibe'])
    runtime = SimpleNamespace(enabled_platforms=lambda: [])  # Both transports paused.
    requested = []
    original = importlib.import_module

    def resolve(source):
        assert source is config
        started.set()
        assert loaded.wait(20), 'waited for config before importing transport code'
        return runtime

    def load(name, *args, **kwargs):
        if name in {'modules.im.wechat', 'modules.im.feishu', 'modules.im.discord',
                    'modules.im.slack', 'modules.im.telegram', 'modules.im.avibe'}:
            requested.append((name, threading.current_thread(), started.wait(5)))
            if name == 'modules.im.wechat':
                raise ImportError('paused transport unavailable')
            loaded.set()
        return original(name, *args, **kwargs)

    monkeypatch.setattr(system_secrets, 'controller_config', resolve)
    monkeypatch.setattr(importlib, 'import_module', load)
    create = Mock(side_effect=AssertionError('created a client before resolving runtime config'))
    monkeypatch.setattr(PlatformDescriptor, 'create_client', create)
    _, result = main._load_controller(config, logging.getLogger(__name__))
    assert result is runtime
    assert requested == [(name, threading.main_thread(), True) for name in ('modules.im.wechat', 'modules.im.feishu')]
    create.assert_not_called()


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


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows venv redirector')
def test_owned_venv_child_is_itself_the_parent_of_its_worker(tmp_path):
    """One launch misses the redirector inserted on the second, service-to-worker hop."""
    import site
    import venv

    from vibe import runtime

    selected = tmp_path / 'selected'
    venv.create(selected, with_pip=False)
    python = selected / 'Scripts' / 'python.exe'
    service = '''
import json, os, subprocess, sys
sys.path[:0] = sys.argv[1:]
from vibe import runtime

worker = 'import json, os, sys; print(json.dumps([os.getppid(), sys.executable, sys.prefix]))'
argv = [sys.executable, '-IB', '-c', worker]
out = subprocess.check_output(argv, timeout=30, **runtime._owned_python_options(argv, None))
print(json.dumps([os.getppid(), os.getpid(), sys.executable, sys.prefix, json.loads(out)]))
'''
    argv = [str(python), '-IB', '-c', service, str(Path(__file__).resolve().parents[1]), *site.getsitepackages()]
    out = subprocess.check_output(argv, cwd=tmp_path, timeout=60, **runtime._owned_python_options(argv, None))
    parent, pid, executable, prefix, worker = json.loads(out)
    assert parent == os.getpid() and python.samefile(executable) and selected.samefile(prefix)
    assert worker == [pid, executable, prefix]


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


@pytest.mark.skipif(os.name != "posix", reason="service prewarm uses inherited POSIX pipes")
@pytest.mark.parametrize("mode", ["go", "eof", "timeout", "truncated", "bad_env"])
def test_service_entry_imports_inertly_and_requires_complete_release(tmp_path, mode):
    # Exercise the entry itself, not pytest's already-imported main. The first
    # select is a deterministic observation point, even on slow import hosts.
    isolated = tmp_path / 'parked'
    isolated.mkdir()
    lines, _ = _child(isolated, """
        import atexit, errno, json, os, runpy, select, signal
        from pathlib import Path
        from vibe import service_prewarm

        mode = sys.argv[2]
        home = Path.cwd()
        os.environ.clear()
        os.environ.update(HOME=str(home), AVIBE_HOME=str(home), PATH='/initial', REMOVE='obsolete')
        reader, go = os.pipe()
        ack, writer = os.pipe()
        for fd in (reader, writer):
            os.set_inheritable(fd, True)
        os.environ.update(AVIBE_PREWARM_GO_FD=str(reader), AVIBE_PREWARM_ACK_FD=str(writer))
        expected = dict(HOME=str(home), AVIBE_HOME=str(home), PATH='/final', ADDED='你好')
        atexit.register(lambda: print('unexpected teardown', flush=True))
        defaults = [signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)]
        events = []
        def audit(event, args):
            if event == 'import' and args[0] == 'config.v2_config':
                if os.get_inheritable(reader) or os.get_inheritable(writer):
                    events.append('inheritable barrier during import')
                if {'AVIBE_PREWARM_GO_FD', 'AVIBE_PREWARM_ACK_FD'} & os.environ.keys():
                    events.append('barrier in environment during import')
            if event in ('sqlite3.connect', 'fcntl.flock', 'socket.connect', 'subprocess.Popen'):
                events.append(event)
            if event == 'open' and isinstance(args[0], str) and args[0].startswith(str(home) + os.sep):
                events.append('opened home file')
        sys.addaudithook(audit)

        def admitted():
            assert dict(os.environ) == expected
            for fd in (reader, writer):
                try:
                    os.fstat(fd)
                except OSError as exc:
                    assert exc.errno == errno.EBADF
                else:
                    raise AssertionError('barrier descriptor survived')
            assert os.read(ack, 2) == b'1' and os.read(ack, 1) == b''
            print('admitted', flush=True)
            os._exit(0)

        original = select.select
        def select_at_barrier(read, write, errors, timeout=None):
            if read == [reader] and not getattr(select_at_barrier, 'observed', False):
                select_at_barrier.observed = True
                if events:
                    print('unexpected events', events, flush=True)
                assert not events and not list(home.iterdir())
                assert [signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)] == defaults
                assert not any(os.get_inheritable(fd) for fd in (reader, writer))
                assert not {'AVIBE_PREWARM_GO_FD', 'AVIBE_PREWARM_ACK_FD'} & os.environ.keys()
                assert {'storage.db', 'storage.importer', 'storage.migrations', 'fastapi', 'uvicorn',
                        'core.controller'} <= sys.modules.keys()
                assert not {'alembic', 'aiohttp', 'modules.agents.antigravity.auth',
                            'core.avault_verification'} & sys.modules.keys()
                assert sys.modules['vibe.login_path']._runtime_path.cache_info().currsize == 0
                entry = sys.modules['__main__']
                entry._shipping_preparation = entry.acquire_service_instance_lock = admitted
                print('parked', flush=True)
                if mode != 'timeout':
                    payload = {'go': json.dumps(expected).encode(), 'truncated': b'{',
                               'eof': b'', 'bad_env': b'{"wrong": 123}'}[mode]
                    os.write(go, payload)
                    os.close(go)
            return original(read, write, errors, timeout)
        select.select = select_at_barrier
        if mode == 'timeout':
            service_prewarm._PARK_SECONDS = 0.1
        runpy.run_path(str(Path(sys.argv[1]) / 'main.py'), run_name='__main__')
    """, mode)
    assert lines == (["parked", "admitted"] if mode == "go" else ["parked"])
    assert not list(isolated.iterdir())


_AVAULT_TARGETS = (
    "macos-arm64",
    "macos-x64",
    "linux-x64",
    "linux-arm64",
    "windows-x64",
    "windows-arm64",
)
_FIXTURE_AVAULT_VERSION = "99.0.0"
_FIXTURE_AVAULT_BYTES = b"#!/bin/sh\n# avibe startup preload guard fixture\n"


def _prepare_real_avault_fixture(tmp_path: Path, mode: str) -> tuple[Path, Path, str, str]:
    """Create a digest-verified fixture avault binary, manifest, config, and envelope."""
    from config.v2_config import AgentsConfig, RuntimeConfig, SlackConfig, V2Config

    binary_name = "avault.exe" if os.name == "nt" else "avault"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake_bin = bin_dir / binary_name
    fake_bin.write_bytes(_FIXTURE_AVAULT_BYTES)
    if os.name != "nt":
        fake_bin.chmod(0o755)

    digest = hashlib.sha256(_FIXTURE_AVAULT_BYTES).hexdigest()
    manifest_path = tmp_path / "avault_verified_binaries.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "releases": {
                    _FIXTURE_AVAULT_VERSION: {
                        target: {"sha256": digest, "size": len(_FIXTURE_AVAULT_BYTES)}
                        for target in _AVAULT_TARGETS
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    key = "sys.im.slack.default.bot_token"
    config_generation = "a" * 32
    disk_generation = "b" * 32 if mode == "rotation" else config_generation

    disk_cfg = V2Config(
        mode="self_host",
        version="v2",
        slack=SlackConfig(bot_token="", app_token=""),
        runtime=RuntimeConfig(default_cwd="."),
        agents=AgentsConfig(),
    )
    disk_cfg.agents.avault.cli_path = str(fake_bin)
    if mode != "desktop":
        disk_cfg.slack.bot_token_ref = key
        disk_cfg.slack.bot_token_generation = disk_generation
        if mode == "disabled":
            disk_cfg.platforms.enabled = ["avibe"]
        envelope_path = (
            tmp_path
            / "state"
            / "vault"
            / "system"
            / "im.slack"
            / f"default.bot_token.{disk_generation}.envelope.json"
        )
        envelope_path.parent.mkdir(parents=True, exist_ok=True)
        envelope_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "key": key,
                    "generation": disk_generation,
                    "envelope": {"domain": "system", "key": key},
                }
            ),
            encoding="utf-8",
        )
    config_path = tmp_path / "config" / "config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    disk_cfg.save(config_path)

    if mode in ("agent", "agent_auth_error") and os.name != "nt":
        physical_home = Path(os.path.realpath(tmp_path))
        run_dir = physical_home / "run"
        run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        run_dir.chmod(0o700)
        stage_root = run_dir / "verified-avault"
        stage_root.mkdir(mode=0o700, exist_ok=True)
        stage_root.chmod(0o700)
        gen_dir = stage_root / f"{_FIXTURE_AVAULT_VERSION}-{digest[:16]}"
        gen_dir.mkdir(mode=0o700, exist_ok=True)
        gen_dir.chmod(0o700)
        gen_bin = gen_dir / binary_name
        gen_bin.write_bytes(_FIXTURE_AVAULT_BYTES)
        gen_bin.chmod(0o500)
        resolved_bin = gen_bin.resolve()
        st = resolved_bin.stat()
        store_args = (
            ["--store", "file"]
            if platform.system().lower() == "linux"
            and not any(Path(p).exists() for p in ("/dev/tpm0", "/dev/tpmrm0"))
            else []
        )
        sidecar = tmp_path / "run" / "avault.sock.binary.json"
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_text(
            json.dumps(
                {
                    "binary": str(resolved_bin),
                    "dev": st.st_dev,
                    "ino": st.st_ino,
                    "size": st.st_size,
                    "mtime_ns": st.st_mtime_ns,
                    "store_args": store_args,
                    "fingerprint": "fp-startup-preload-guard",
                }
            ),
            encoding="utf-8",
        )

    return manifest_path, fake_bin, key, config_generation


@pytest.mark.parametrize(
    "mode",
    [
        "desktop",
        "disabled",
        "cli",
        "cli_error",
        "rotation",
        pytest.param("agent", marks=pytest.mark.skipif(os.name == "nt", reason="resident avault agent uses Unix sockets on POSIX")),
        pytest.param("agent_auth_error", marks=pytest.mark.skipif(os.name == "nt", reason="resident avault agent uses Unix sockets on POSIX")),
    ],
)
def test_real_controller_config_never_starts_cold_imports_on_worker(tmp_path, mode):
    # Running in pytest's interpreter would warm both overlapping module trees.
    manifest_path, _fake_bin, key, config_generation = _prepare_real_avault_fixture(tmp_path, mode)
    _child(tmp_path, """
        import base64, importlib.machinery, json, logging, os, socket, subprocess, threading
        from pathlib import Path
        home = Path.cwd()
        os.environ['AVIBE_HOME'] = str(home)
        os.environ['HOME'] = str(home)
        os.environ['USERPROFILE'] = str(home)
        os.environ['LOCALAPPDATA'] = str(home / 'localappdata')
        mode = sys.argv[2]
        manifest_path = Path(sys.argv[3])
        key = sys.argv[4]
        config_generation = sys.argv[5]
        os.environ['AVIBE_DESKTOP_MANAGED_RUNTIME'] = '1' if mode == 'desktop' else '0'
        import main
        from config.v2_config import AgentsConfig, RuntimeConfig, SlackConfig, V2Config

        config = V2Config(mode='self_host', version='v2', slack=SlackConfig(bot_token='', app_token=''),
                          runtime=RuntimeConfig(default_cwd='.'), agents=AgentsConfig())
        if mode != 'desktop':
            config.slack.bot_token_ref = key
            config.slack.bot_token_generation = config_generation
            if mode == 'disabled':
                config.platforms.enabled = ['avibe']

        cold, cli_calls, agent_calls = [], [], []
        expected_socket = home / 'run' / 'avault.sock'

        orig_run = subprocess.run
        orig_popen = subprocess.Popen
        orig_socket = socket.socket

        def is_avault_cmd(cmd):
            if not cmd:
                return False
            exe = Path(str(cmd[0])).name.lower()
            return exe in ('avault', 'avault.exe')

        def intercept_run(cmd, *args, **kwargs):
            if is_avault_cmd(cmd):
                idx = cmd.index('--key')
                cli_calls.append((cmd[idx + 1], threading.current_thread() is threading.main_thread()))
                if mode == 'cli_error':
                    return subprocess.CompletedProcess(cmd, 77, stdout=b'', stderr=b'')
                return subprocess.CompletedProcess(cmd, 0, stdout=b'fixture', stderr=b'')
            if cmd and Path(str(cmd[0])).name.lower() == 'launchctl':
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='')
            return orig_run(cmd, *args, **kwargs)

        def intercept_popen(cmd, *args, **kwargs):
            if is_avault_cmd(cmd):
                raise FileNotFoundError('leaf spawn disabled for CLI fallback path')
            return orig_popen(cmd, *args, **kwargs)

        class FakeAgentSocket:
            def __init__(self):
                self._buf = bytearray()
                self._resp = bytearray()

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self.close()

            def settimeout(self, timeout):
                pass

            def close(self):
                pass

            def connect(self, address):
                if Path(address) != expected_socket:
                    raise FileNotFoundError(address)

            def sendall(self, data):
                self._buf.extend(data)
                while len(self._buf) >= 4:
                    size = int.from_bytes(self._buf[:4], 'big')
                    if len(self._buf) < 4 + size:
                        return
                    payload = json.loads(bytes(self._buf[4:4 + size]).decode('utf-8'))
                    del self._buf[:4 + size]
                    req_type = payload.get('type')
                    if req_type == 'pubkey':
                        reply = {'ok': True, 'result': {'fingerprint': 'fp-startup-preload-guard'}}
                    elif req_type == 'system.unseal':
                        for item in payload.get('items', []):
                            agent_calls.append((item['key'], threading.current_thread() is threading.main_thread()))
                        if mode == 'agent_auth_error':
                            reply = {
                                'ok': False,
                                'code': 'keychain_authorization_required',
                                'error': 'authorization required',
                            }
                        else:
                            reply = {
                                'ok': True,
                                'result': {
                                    'items': [
                                        {
                                            'key': item['key'],
                                            'ok': True,
                                            'plaintext_b64': base64.b64encode(b'fixture').decode('ascii'),
                                        }
                                        for item in payload.get('items', [])
                                    ]
                                },
                            }
                    else:
                        raise AssertionError(f'unexpected resident agent frame: {payload!r}')
                    body = json.dumps(reply, separators=(',', ':')).encode('utf-8')
                    self._resp.extend(len(body).to_bytes(4, 'big') + body)

            def recv(self, size):
                chunk = bytes(self._resp[:size])
                del self._resp[:size]
                return chunk

        def intercept_socket(family=socket.AF_INET, *args, **kwargs):
            if hasattr(socket, 'AF_UNIX') and family == socket.AF_UNIX:
                return FakeAgentSocket()
            return orig_socket(family, *args, **kwargs)

        subprocess.run = intercept_run
        subprocess.Popen = intercept_popen
        if mode in ('agent', 'agent_auth_error'):
            socket.socket = intercept_socket

        class ObserveImports:
            def find_spec(self, fullname, path, target=None):
                if threading.current_thread() is not threading.main_thread():
                    cold.append(fullname)
                if fullname != 'core.avault_verification':
                    return None
                # Keep the real import graph cold. Redirect only the digest
                # manifest file path to our temporary fixture binary.
                spec = importlib.machinery.PathFinder.find_spec(fullname, path)
                execute = spec.loader.exec_module
                def install(mod):
                    execute(mod)
                    mod.VERIFIED_BINARIES_PATH = manifest_path
                    mod._DIGEST_TABLE_CACHE = None
                spec.loader.exec_module = install
                return spec

        for mod_name in ('vibe.api', 'core.avault_verification', 'core.controller', 'storage.migrations'):
            assert mod_name not in sys.modules, mod_name
        sys.meta_path.insert(0, ObserveImports())
        controller, runtime = main._load_controller(config, logging.getLogger('startup'))
        assert not cold, cold
        assert controller is sys.modules['core.controller'].Controller
        expects_vault = mode not in ('desktop', 'disabled')
        assert ('vibe.api' in sys.modules) == expects_vault
        assert ('core.avault_verification' in sys.modules) == expects_vault
        if mode in ('cli', 'rotation'):
            assert cli_calls == [(key, False)] and not agent_calls
            assert runtime.slack.bot_token == 'fixture'
            assert not config.slack.bot_token
        elif mode == 'cli_error':
            assert cli_calls == [(key, False)] and not agent_calls
            assert runtime.slack.bot_token == ''
            assert 'slack' not in runtime.platforms['enabled']
            paused = set(runtime.system_credentials.approval) | set(runtime.system_credentials.reentry)
            assert 'slack' in paused
        elif mode == 'agent':
            assert agent_calls == [(key, False)] and not cli_calls
            assert runtime.slack.bot_token == 'fixture'
            assert not config.slack.bot_token
        elif mode == 'agent_auth_error':
            assert agent_calls == [(key, False)] and not cli_calls
            assert runtime.slack.bot_token == ''
            assert 'slack' not in runtime.platforms['enabled']
            paused = set(runtime.system_credentials.approval) | set(runtime.system_credentials.reentry)
            assert 'slack' in paused
        else:
            assert not cli_calls and not agent_calls
    """, mode, str(manifest_path), key, config_generation)


_UNCONDITIONAL_WORKER_TARGETS: tuple[tuple[str, tuple[str, ...] | None], ...] = (
    ("vibe/system_secrets.py", ("controller_secret_fields", "_referenced_fields")),
    ("config/v2_compat.py", ("to_app_config", "runtime_agent_cli_path")),
    ("vibe/cli_paths.py", ("resolve_cli_path",)),
    ("vibe/upgrade.py", ("is_desktop_managed_runtime",)),
    ("vibe/desktop_backends.py", ("is_desktop_backend_path", "resolve_published_desktop_backend")),
)

_REF_BACKED_WORKER_TARGETS: tuple[tuple[str, tuple[str, ...] | None], ...] = (
    (
        "vibe/system_secrets.py",
        (
            "controller_config",
            "controller_secret_fields",
            "_referenced_fields",
            "_resolved_runtime",
            "SystemSecretStore.resolve",
            "SystemSecretStore._read",
            "_unseal",
            "_error_code",
        ),
    ),
    ("config/v2_compat.py", ("to_app_config", "runtime_agent_cli_path")),
    ("vibe/cli_paths.py", ("resolve_cli_path",)),
    ("vibe/upgrade.py", ("is_desktop_managed_runtime",)),
    ("vibe/desktop_backends.py", ("is_desktop_backend_path", "resolve_published_desktop_backend")),
    (
        "vibe/api.py",
        (
            "avault_supports_system_secrets",
            "_avault_agent_manager",
            "avault_system_unseal",
            "_resolve_avault_cli_path",
            "_probe_avault_version",
            "_version_at_least",
            "_prepare_verified_avault_launch",
            "_avault_subprocess_env",
            "_avault_authorization_required",
            "_raise_if_agent_authorization_required",
        ),
    ),
    ("vibe/avault_agent.py", None),
    ("core/avault_verification.py", None),
    ("core/private_fs.py", None),
    ("config/v2_config.py", ("V2Config.load",)),
)

_WINDOWS_ONLY_MODULES = frozenset({
    "ctypes.wintypes",
    "winreg",
    "msvcrt",
    "core.agent_core.tools.windows_files",
})


def _extract_load_controller_preloads(
    main_source: str,
) -> tuple[list[tuple[str, str, str | None]], list[tuple[str, str, str | None]], list[tuple[str, str, str | None]]]:
    """Extract (unconditional, ref_backed, nt_only) preload imports from main._load_controller."""
    tree = ast.parse(main_source, filename="main.py")
    fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_load_controller"
    )
    unconditional: list[tuple[str, str, str | None]] = []
    ref_backed: list[tuple[str, str, str | None]] = []
    nt_only: list[tuple[str, str, str | None]] = []

    def _collect(stmts: list[ast.stmt]) -> list[tuple[str, str, str | None]]:
        found: list[tuple[str, str, str | None]] = []
        for stmt in stmts:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    found.append(("import", alias.name, None))
            elif isinstance(stmt, ast.ImportFrom):
                mod = stmt.module or ""
                for alias in stmt.names:
                    found.append(("from", mod, alias.name))
        return found

    def _is_nt_guard(test: ast.expr) -> bool:
        return (
            isinstance(test, ast.Compare)
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.Eq)
            and len(test.comparators) == 1
            and isinstance(test.left, ast.Attribute)
            and isinstance(test.left.value, ast.Name)
            and test.left.value.id == "os"
            and test.left.attr == "name"
            and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value == "nt"
        )

    for stmt in fn.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            unconditional.extend(_collect([stmt]))
        elif (
            isinstance(stmt, ast.If)
            and isinstance(stmt.test, ast.Call)
            and isinstance(stmt.test.func, ast.Name)
            and stmt.test.func.id == "controller_secret_fields"
        ):
            for sub in stmt.body:
                if isinstance(sub, (ast.Import, ast.ImportFrom)):
                    ref_backed.extend(_collect([sub]))
                elif isinstance(sub, ast.If) and _is_nt_guard(sub.test):
                    nt_only.extend(_collect(sub.body))
    return unconditional, ref_backed, nt_only


def _resolve_relative_module(rel_path: str, module: str | None, level: int) -> str:
    if level == 0:
        return module or ""
    pkg_parts = Path(rel_path).with_suffix("").parts[:-1]
    base = pkg_parts[: len(pkg_parts) - (level - 1)] if level - 1 <= len(pkg_parts) else ()
    return ".".join((*base, module)) if module else ".".join(base)


def _collect_reachable_worker_imports(
    root: Path,
    targets: tuple[tuple[str, tuple[str, ...] | None], ...],
    *,
    source_overrides: Mapping[str, str] | None = None,
) -> list[tuple[str, str, str, str | None]]:
    """Collect (location, kind, module, name) lazy imports reachable from worker entrypoints."""
    overrides = source_overrides or {}
    collected: list[tuple[str, str, str, str | None]] = []

    for rel_path, entrypoints in targets:
        source = overrides[rel_path] if rel_path in overrides else (root / rel_path).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel_path)
        funcs: dict[str, ast.AST] = {}
        by_bare_name: dict[str, list[str]] = {}
        class_hooks: dict[str, list[str]] = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                funcs[node.name] = node
                by_bare_name.setdefault(node.name, []).append(node.name)
            elif isinstance(node, ast.ClassDef):
                hooks: list[str] = []
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        qname = f"{node.name}.{item.name}"
                        funcs[qname] = item
                        by_bare_name.setdefault(item.name, []).append(qname)
                        if item.name in ("__init__", "__post_init__"):
                            hooks.append(qname)
                if hooks:
                    class_hooks[node.name] = hooks

        if entrypoints is None:
            selected = list(funcs.items())
        else:
            seen: set[str] = set()
            queue = list(entrypoints)
            selected = []
            while queue:
                name = queue.pop(0)
                if name in seen:
                    continue
                if name not in funcs:
                    raise AssertionError(f"Audited worker entrypoint {rel_path}:{name} no longer exists")
                seen.add(name)
                fn = funcs[name]
                selected.append((name, fn))
                cls_prefix = name.split(".", 1)[0] if "." in name else None
                for child in ast.walk(fn):
                    candidates: list[str] = []
                    if isinstance(child, ast.Call):
                        if isinstance(child.func, ast.Name):
                            if child.func.id in funcs:
                                candidates.append(child.func.id)
                            if child.func.id in class_hooks:
                                candidates.extend(class_hooks[child.func.id])
                            if child.func.id == "cls" and cls_prefix and cls_prefix in class_hooks:
                                candidates.extend(class_hooks[cls_prefix])
                        elif isinstance(child.func, ast.Attribute):
                            if (
                                isinstance(child.func.value, ast.Name)
                                and child.func.value.id in ("self", "cls")
                                and cls_prefix
                            ):
                                qname = f"{cls_prefix}.{child.func.attr}"
                                if qname in funcs:
                                    candidates.append(qname)
                                else:
                                    candidates.extend(by_bare_name.get(child.func.attr, ()))
                            elif (
                                isinstance(child.func.value, ast.Name)
                                and f"{child.func.value.id}.{child.func.attr}" in funcs
                            ):
                                candidates.append(f"{child.func.value.id}.{child.func.attr}")
                            else:
                                candidates.extend(by_bare_name.get(child.func.attr, ()))
                    elif isinstance(child, ast.Name):
                        if child.id in funcs:
                            candidates.append(child.id)
                        if child.id in class_hooks:
                            candidates.extend(class_hooks[child.id])
                    for cand in candidates:
                        if cand in funcs and cand not in seen:
                            queue.append(cand)

        for name, fn in selected:
            location = f"{rel_path}:{name}"
            for child in ast.walk(fn):
                if isinstance(child, ast.Import):
                    for alias in child.names:
                        collected.append((location, "import", alias.name, None))
                elif isinstance(child, ast.ImportFrom):
                    mod = _resolve_relative_module(rel_path, child.module, child.level)
                    for alias in child.names:
                        collected.append((location, "from", mod, alias.name))
                elif (
                    isinstance(child, ast.Call)
                    and child.args
                    and isinstance(child.args[0], ast.Constant)
                    and isinstance(child.args[0].value, str)
                    and (
                        (isinstance(child.func, ast.Name) and child.func.id in ("__import__", "import_module"))
                        or (isinstance(child.func, ast.Attribute) and child.func.attr == "import_module")
                    )
                ):
                    collected.append((location, "import", child.args[0].value, None))
    return collected


def _find_unpreloaded_worker_imports(
    tmp_path: Path,
    *,
    ref_backed: bool,
    targets: tuple[tuple[str, tuple[str, ...] | None], ...],
    source_overrides: Mapping[str, str] | None = None,
) -> list[str]:
    """Verify every reachable worker lazy import is preloaded in a fresh -I -B interpreter."""
    root = Path(__file__).resolve().parents[1]
    overrides = source_overrides or {}
    main_source = overrides["main.py"] if "main.py" in overrides else (root / "main.py").read_text(encoding="utf-8")
    unconditional, conditional, nt_only = _extract_load_controller_preloads(main_source)
    assert unconditional and conditional and nt_only, "failed to extract main._load_controller preloads"

    preloads = list(unconditional)
    if ref_backed:
        preloads.extend(conditional)
        if os.name == "nt":
            preloads.extend(nt_only)

    nt_preload_targets: set[str] = set()
    for kind, mod, name in nt_only:
        nt_preload_targets.add(mod if kind == "import" else (f"{mod}.{name}" if mod and name else mod))
    # msvcrt is Windows-only stdlib imported at top level of core.avault_verification.
    if ref_backed and any(
        (kind == "import" and mod == "core.avault_verification")
        or (kind == "from" and mod == "core" and name == "avault_verification")
        for kind, mod, name in conditional
    ):
        nt_preload_targets.add("msvcrt")

    worker_imports = _collect_reachable_worker_imports(root, targets, source_overrides=overrides)
    if not ref_backed:
        # controller_config itself only invokes _resolved_runtime/SystemSecretStore when refs exist,
        # so verify its direct local imports (PlatformCredentialHealth, to_app_config) here as well.
        worker_imports.extend(
            item
            for item in _collect_reachable_worker_imports(
                root, (("vibe/system_secrets.py", ("controller_config",)),), source_overrides=overrides
            )
            if item[0] == "vibe/system_secrets.py:controller_config"
        )

    payload = {
        "preloads": preloads,
        "imports": worker_imports,
        "nt_preload_targets": sorted(nt_preload_targets),
        "windows_only_modules": sorted(_WINDOWS_ONLY_MODULES),
    }
    lines, _ = _child(
        tmp_path,
        """
        import json, os
        from pathlib import Path
        home = Path.cwd()
        os.environ['AVIBE_HOME'] = str(home)
        os.environ['HOME'] = str(home)
        os.environ['USERPROFILE'] = str(home)
        payload = json.loads(sys.argv[2])
        import main

        ns = {}
        for kind, mod, name in payload['preloads']:
            stmt = f'import {mod}' if kind == 'import' else f'from {mod} import {name}'
            exec(stmt, ns, ns)

        preloaded = frozenset(sys.modules)
        nt_preloads = set(payload['nt_preload_targets'])
        windows_only = set(payload['windows_only_modules'])
        violations = []

        for location, kind, mod, name in payload['imports']:
            if kind == 'import':
                if os.name != 'nt' and mod in windows_only:
                    if mod not in nt_preloads:
                        violations.append(f'{location}: import {mod} missing from os.name == "nt" preload')
                    continue
                if mod not in preloaded:
                    violations.append(f'{location}: import {mod} not preloaded')
            else:
                sub = f'{mod}.{name}' if mod and name else mod
                if os.name != 'nt' and (mod in windows_only or sub in windows_only):
                    if sub not in nt_preloads and mod not in nt_preloads:
                        violations.append(f'{location}: from {mod} import {name} missing from os.name == "nt" preload')
                    continue
                if mod not in preloaded:
                    violations.append(f'{location}: from {mod} import {name} ({mod} not preloaded)')
                elif sub in preloaded:
                    continue
                elif name != '*' and name in vars(sys.modules[mod]):
                    continue
                else:
                    violations.append(f'{location}: from {mod} import {name} ({sub} not preloaded)')
        print(json.dumps(sorted(set(violations))))
        """,
        json.dumps(payload),
    )
    return json.loads(lines[-1])


def test_worker_call_graph_lazy_imports_are_preloaded_in_load_controller(tmp_path):
    unconditional_violations = _find_unpreloaded_worker_imports(
        tmp_path, ref_backed=False, targets=_UNCONDITIONAL_WORKER_TARGETS
    )
    assert not unconditional_violations, unconditional_violations

    ref_backed_violations = _find_unpreloaded_worker_imports(
        tmp_path, ref_backed=True, targets=_REF_BACKED_WORKER_TARGETS
    )
    assert not ref_backed_violations, ref_backed_violations


def test_worker_lazy_import_static_guard_rejects_unpreloaded_import(tmp_path):
    root = Path(__file__).resolve().parents[1]
    api_source = (root / "vibe/api.py").read_text(encoding="utf-8")
    anchor = "def avault_system_unseal(key: str, envelope: dict[str, Any], *, home: Path | None = None) -> bytes:\n"
    assert anchor in api_source
    mutated_api = api_source.replace(
        anchor,
        anchor + "    from vibe import some_unpreloaded_module  # synthetic guard probe\n",
        1,
    )

    verification_source = (root / "core/avault_verification.py").read_text(encoding="utf-8")
    ver_anchor = "def prepare_verified_avault_launch(\n"
    assert ver_anchor in verification_source
    head, tail = verification_source.split(ver_anchor, 1)
    # Inject a real unpreloaded repository module inside prepare_verified_avault_launch.
    body_marker = "    resolved_target = target or avault_platform_target()[0]\n"
    assert body_marker in tail
    mutated_verification = head + ver_anchor + tail.replace(
        body_marker,
        "    from vibe import board_cache  # synthetic guard probe\n" + body_marker,
        1,
    )

    agent_source = (root / "vibe/avault_agent.py").read_text(encoding="utf-8")
    agent_anchor = "    def _wait_for_socket_locked(self) -> None:\n"
    assert agent_anchor in agent_source
    # Inject a PEP 562 lazy export on a preloaded package (core.handlers.model_hub.__getattr__).
    mutated_agent = agent_source.replace(
        agent_anchor,
        agent_anchor + "        from core.handlers.model_hub import ModelHubService  # synthetic PEP 562 probe\n",
        1,
    )

    v2_config_source = (root / "config/v2_config.py").read_text(encoding="utf-8")
    source_cfg_anchor = "class ModelHubSourceConfig(ModelHubSnapshotNode):\n"
    assert source_cfg_anchor in v2_config_source
    cfg_head, cfg_tail = v2_config_source.split(source_cfg_anchor, 1)
    post_init_marker = "    def __post_init__(self) -> None:\n"
    assert post_init_marker in cfg_tail
    mutated_v2_config = cfg_head + source_cfg_anchor + cfg_tail.replace(
        post_init_marker,
        post_init_marker + "        from vibe import board_cache  # synthetic __post_init__ probe\n",
        1,
    )

    violations = _find_unpreloaded_worker_imports(
        tmp_path,
        ref_backed=True,
        targets=_REF_BACKED_WORKER_TARGETS,
        source_overrides={
            "vibe/api.py": mutated_api,
            "core/avault_verification.py": mutated_verification,
            "vibe/avault_agent.py": mutated_agent,
            "config/v2_config.py": mutated_v2_config,
        },
    )
    assert any(
        "vibe/api.py:avault_system_unseal" in item and "vibe.some_unpreloaded_module" in item
        for item in violations
    ), violations
    assert any(
        "core/avault_verification.py:prepare_verified_avault_launch" in item and "vibe.board_cache" in item
        for item in violations
    ), violations
    assert any(
        "vibe/avault_agent.py:AvaultAgentManager._wait_for_socket_locked" in item
        and "core.handlers.model_hub.ModelHubService" in item
        for item in violations
    ), violations
    assert any(
        "config/v2_config.py:ModelHubSourceConfig.__post_init__" in item and "vibe.board_cache" in item
        for item in violations
    ), violations


def test_ui_route_registration_keeps_claim_transport_and_agent_stack_cold(tmp_path):
    _child(tmp_path, """
        from vibe import assistant_settings, ui_assistant_routes, ui_device_channel_routes
        from vibe.personal_claim_client import ClaimError

        assert ClaimError('invalid_backend').code == 'invalid_backend'
        # The route modules alone need no database. The server still loads Show storage.
        storage = {'sqlalchemy', 'storage.db', 'storage.compatibility', 'storage.migrations'}
        assert not (loaded := storage.intersection(sys.modules)), loaded

        from vibe.ui_server import app
        posts = {route.path for route in app.routes if 'POST' in (getattr(route, 'methods', None) or ())}
        assert '/api/settings/assistants/trial' in posts
        assert '/api/device/v1/requests/claim' in posts
        deferred = {
            'vibe.remote_access', 'vibe.api', 'httpx', 'requests', 'markdown_it',
            'modules.agents.base', 'modules.agents.acp.trial', 'storage.device_channel_registry',
        }
        assert not (loaded := deferred.intersection(sys.modules)), loaded
    """)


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


def test_cold_migration_honors_direct_alembic_patch(tmp_path):
    _child(tmp_path, """
        from functools import wraps
        from pathlib import Path
        from alembic import command
        from storage import migrations

        @wraps(command.upgrade)
        def intercepted(cfg, revision):
            raise RuntimeError('intercepted cold upgrade')

        command.upgrade = intercepted
        try:
            migrations.run_migrations(Path('fresh.sqlite'))
        except RuntimeError as exc:
            assert str(exc) == 'intercepted cold upgrade', exc
        else:
            raise AssertionError('bypassed patched command.upgrade')
    """)


def test_locked_head_does_not_retry_or_load_alembic(tmp_path, sqlite_db_factory):
    db = sqlite_db_factory(tmp_path / 'locked.sqlite')
    _child(tmp_path, """
        import sqlite3
        from pathlib import Path
        from unittest.mock import patch
        from storage import migrations

        path = Path(sys.argv[2])
        connect = sqlite3.connect
        with connect(path) as owner:
            assert owner.execute('PRAGMA journal_mode=DELETE').fetchone() == ('delete',)
            owner.execute('BEGIN EXCLUSIVE')
            with patch.object(sqlite3, 'connect', side_effect=lambda *a, **kw: connect(*a, timeout=0.01, **kw)) as calls:
                try:
                    migrations.run_migrations(path)
                except sqlite3.OperationalError as exc:
                    assert str(exc) == 'database is locked', exc
                else:
                    raise AssertionError('admitted exclusively locked database')
                assert calls.call_count == 1, calls.call_count
                assert 'alembic' not in sys.modules
    """, str(db))


def test_registry_repair_reports_schema_check(tmp_path, sqlite_db_factory):
    db = sqlite_db_factory(tmp_path / 'current.sqlite')
    _child(tmp_path, """
        from pathlib import Path
        from storage.importer import repair_sqlite_state
        path = Path(sys.argv[2])
        report = repair_sqlite_state(db_path=path, state_dir=path.parent, include_counts=False)
        assert report.schema_check == 'installed_head'
        assert 'alembic' not in sys.modules
        import alembic
        report = repair_sqlite_state(db_path=path, state_dir=path.parent, include_counts=False)
        assert report.schema_check == 'alembic'
    """, str(db))


def test_current_registry_keeps_alembic_cold_but_rechecks_schema(tmp_path, sqlite_db_factory):
    # Pytest already loaded Alembic to build this DB. A fresh process must
    # prove the installed graph, not just accept a familiar-looking stamp.
    db = sqlite_db_factory(tmp_path / 'current.sqlite')
    _child(tmp_path, """
        import sqlite3
        from pathlib import Path
        from storage import migrations
        from storage.db import create_sqlite_engine
        path = Path(sys.argv[2])
        assert 'alembic' not in sys.modules
        decision = migrations.run_migrations(path)
        assert decision.compatibility_epoch == 4 and decision.backup_revisions is None
        inspection = migrations.preflight_database(path, read_only=True, application_open=False, _background_open=True)
        assert not inspection.background_ready
        engine = create_sqlite_engine(path)
        with engine.connect() as db:
            assert db.exec_driver_sql('select version_num from alembic_version').scalar_one() in decision.stored_revisions
        engine.dispose()
        assert 'alembic' not in sys.modules
        with sqlite3.connect(path) as db:
            db.execute('DROP INDEX ix_messages_turn_id')
        try:
            migrations.run_migrations(path)
        except migrations.IncompatibleDatabaseRevisionError as exc:
            assert 'ix_messages_turn_id' in str(exc)
        else:
            raise AssertionError('admitted incomplete schema at head')
        assert 'alembic' in sys.modules
    """, str(db))


@pytest.mark.parametrize(('enabled', 'expected'), [
    ((), []),
    (('wechat',), ['cryptography.hazmat.primitives.ciphers']),
    (('slack', 'discord'), ['slack_sdk.web.async_client', 'discord']),
])
def test_service_preloads_only_frameworks_while_device_staging(monkeypatch, enabled, expected):
    import importlib
    from vibe import device_cutover_handoff as handoff

    staging = threading.Event()
    preloaded = threading.Event()
    events = []
    original = builtins.__import__

    def stage(**kwargs):
        events.append('device')
        staging.set()
        assert preloaded.wait(5)
        events.append('staged')
        return SimpleNamespace(state='ready')

    def load(name, *args, **kwargs):
        if threading.current_thread() is threading.main_thread() and name == 'uvicorn':
            assert staging.wait(5)
            events.append('framework')
            if not enabled:
                preloaded.set()
        return original(name, *args, **kwargs)

    imported = importlib.import_module
    requested = []

    def sdk(name, *args, **kwargs):
        if name in ('slack_sdk.web.async_client', 'discord', 'cryptography.hazmat.primitives.ciphers'):
            requested.append((name, threading.current_thread(), staging.is_set()))
            if name == 'slack_sdk.web.async_client':
                raise ImportError('optional package unavailable')
            preloaded.set()
            return None
        return imported(name, *args, **kwargs)

    monkeypatch.setattr(importlib, 'import_module', sdk)
    monkeypatch.setattr(main, 'acquire_service_instance_lock', lambda: None)
    monkeypatch.setattr(main, 'prepare_sqlite_state', lambda config: events.append('sqlite'))
    monkeypatch.setattr(handoff, 'prepare_device_storage', stage)
    monkeypatch.setattr(builtins, '__import__', load)
    with main._shipping_preparation() as prepare:
        prepare(SimpleNamespace(enabled_platforms=lambda: enabled))
        assert prepare.device_storage.state == 'ready'
        assert events[:3] == ['sqlite', 'device', 'framework']
        assert 'staged' in events
        assert requested == [(name, threading.main_thread(), True) for name in expected]
