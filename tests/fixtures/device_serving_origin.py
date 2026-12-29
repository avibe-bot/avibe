"""In-process HTTP+control IPC fixture: real staged generation, no readiness override."""
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace

import httpx
import psutil
import pytest
import uvicorn

from config import paths
from config.v2_config import V2Config
from core import control_ipc, internal_server
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.fixtures.device_test_helpers import (
    CHILD_READY_TIMEOUT_SECONDS,
    WORKER_REAP_TIMEOUT_SECONDS,
    measure_device_boundary,
    start_until_ready,
)
from tests.test_internal_server import _build_controller_double
from vibe import device_cutover_handoff as handoff, local_origin, runtime, ui_server


@contextmanager
def joined_origin_scans(monkeypatch):
    """Finish initial discovery and any scans it starts under this test's PID guard."""
    threads = []

    def tracked(**kwargs):
        worker = threading.Thread(**kwargs)
        threads.append(worker)
        return worker

    with monkeypatch.context() as patch:
        patch.setattr(local_origin, 'threading', SimpleNamespace(
            Thread=tracked, Lock=threading.Lock, get_ident=threading.get_ident,
        ))
        try:
            yield
        finally:
            for worker in threads:
                worker.join(WORKER_REAP_TIMEOUT_SECONDS)
                assert not worker.is_alive(), 'origin scan did not finish'


@contextmanager
def _listening(app, sock):
    config = uvicorn.Config(app, log_config=None, access_log=False, lifespan='off', proxy_headers=False)
    server = ui_server._create_ui_server(config) if app is ui_server.app else uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + CHILD_READY_TIMEOUT_SECONDS
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, 'fixture listener did not start'
            time.sleep(.01)
        yield
    finally:
        server.should_exit = True
        thread.join(WORKER_REAP_TIMEOUT_SECONDS)
        assert not thread.is_alive(), 'fixture listener did not stop'


@pytest.fixture
def serving_device_origin(monkeypatch, fresh_paired_home):
    """Serve the actual app on its configured origin, with health from installed startup."""
    config = V2Config.default()
    config.save()
    with serving_paired_origin(monkeypatch, config) as (origin, _):
        yield origin


@contextmanager
def paired_http_client(monkeypatch, config):
    """Serve the caller's existing paired registry; never replace its enrollment."""
    with serving_paired_origin(monkeypatch, config) as (origin, _):
        with httpx.Client(base_url=origin, trust_env=False, timeout=40) as client:
            yield client


@contextmanager
def serving_paired_origin(monkeypatch, config):
    """Restart the already paired test home without replacing its config or data."""
    import main as service
    registry = paths.get_sqlite_state_path()
    private_path = registry.parent / 'mobile' / 'mobile.sqlite3'
    with ExitStack() as stack:
        def release():
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
        stack.callback(release)

        def _run_attempt(attempt: int):
            release()
            with monkeypatch.context() as census, measure_device_boundary(label=f'serving_paired_origin[{attempt}]') as timing:
                census.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
                with service._shipping_preparation() as prepare:
                    prepare(config)
            return prepare, timing

        def _check_waiting(prepare, _timing, _attempt):
            assert runtime.current_process_owns_service_instance()
            assert not getattr(prepare, 'device_staged_generation', None)
            release()

        prepare, _ = start_until_ready(
            _run_attempt,
            label='serving_paired_origin',
            registry=registry,
            private_path=private_path,
            on_budget_exhausted=_check_waiting,
        )
        # Existing paired-origin tests must still fail if preparation did not stage.
        assert prepare.device_staged_generation
        with serving_prepared_origin(monkeypatch, prepare) as result:
            yield result


@contextmanager
def serving_prepared_origin(monkeypatch, prepare):
    """Serve exactly the service preparation that the launcher completed, including deferral."""
    with ExitStack() as stack:
        controller = _build_controller_double()
        controller.device_storage = getattr(prepare, 'device_storage', None)
        controller.device_staged_generation = getattr(prepare, 'device_staged_generation', None)
        if os.name != 'nt':
            # Isolate IPC and keep the pathname below sockaddr_un's limit.
            short = stack.enter_context(tempfile.TemporaryDirectory(prefix='devipc-'))
            monkeypatch.setenv('VIBE_INTERNAL_DISPATCH_SOCKET', str(Path(short) / 's'))
        host = control_ipc.select_control_ipc_host()
        bound = host.bind()
        stack.callback(host.cleanup, bound)
        host.publish(bound)
        ipc = internal_server.create_app(controller, instance_id=host.instance_id, bearer_token=host.bearer_token)
        stack.enter_context(_listening(ipc, bound.listener))
        sock = ui_server._bind_ui_socket('127.0.0.1', 0)
        stack.callback(sock.close)
        port = sock.getsockname()[1]
        monkeypatch.setenv('VIBE_UI_PORT', str(port))
        stack.enter_context(ui_server.serving_device_listener())
        # This in-process fixture has one listener and no external connector.
        census = stack.enter_context(monkeypatch.context())
        census.setattr(local_origin, 'psutil', SimpleNamespace(
            pids=lambda: [os.getpid()], Process=psutil.Process, NoSuchProcess=psutil.NoSuchProcess,
            AccessDenied=psutil.AccessDenied,
        ))
        stack.enter_context(joined_origin_scans(monkeypatch))
        stack.enter_context(_listening(ui_server.app, sock))
        yield f'http://127.0.0.1:{port}', controller
