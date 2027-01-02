"""Contract tests for POSIX UDS and Windows loopback Controller IPC."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import threading
from contextlib import suppress
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from config import paths
from core import control_ipc, internal_server, private_fs, session_turns
from vibe import internal_client, model_hub_client


def _descriptor(
    *,
    port: int = 45678,
    instance_id: str = "a" * 32,
    bearer_token: str = "A" * 43,
) -> control_ipc.ControlIpcDescriptor:
    return control_ipc.ControlIpcDescriptor(
        schema_version=1,
        transport="tcp",
        host="127.0.0.1",
        port=port,
        instance_id=instance_id,
        bearer_token=bearer_token,
    )


def _controller_double() -> MagicMock:
    controller = MagicMock()
    controller._t = lambda key, **_kwargs: key
    controller._delivery_recovery_complete = None
    return controller


async def _wait_until_ready(
    task: asyncio.Task,
    descriptor_path: Path,
) -> control_ipc.ControlIpcDescriptor:
    for _ in range(300):
        if task.done():
            await task
        if descriptor_path.exists() and await internal_client.health():
            return control_ipc.load_descriptor(descriptor_path)
        await asyncio.sleep(0.01)
    raise AssertionError("control IPC server did not become ready")


async def _stop_server(task: asyncio.Task) -> None:
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


def test_endpoint_selection_keeps_posix_uds_and_uses_windows_descriptor(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.delenv("VIBE_INTERNAL_DISPATCH_SOCKET", raising=False)

    posix = control_ipc.resolve_client_endpoint(platform_name="posix")
    assert posix.transport == "unix"
    assert posix.socket_path == (tmp_path / "state" / "dispatch.sock").resolve()
    assert posix.descriptor is None

    descriptor_path = control_ipc.default_descriptor_path()
    expected = _descriptor()
    control_ipc.write_descriptor_atomic(descriptor_path, expected)
    windows = control_ipc.resolve_client_endpoint(platform_name="nt")
    assert windows.transport == "tcp"
    assert windows.socket_path is None
    assert windows.descriptor == expected
    assert windows.base_url == "http://127.0.0.1:45678"
    assert windows.headers == {"Authorization": f"Bearer {expected.bearer_token}"}


@pytest.mark.parametrize(
    ("update", "message"),
    [
        ({"schema_version": 2}, "schema"),
        ({"transport": "unix"}, "transport"),
        ({"host": "0.0.0.0"}, "loopback"),
        ({"host": "localhost"}, "loopback"),
        ({"port": 0}, "port"),
        ({"port": True}, "port"),
        ({"instance_id": "short"}, "instance"),
        ({"bearer_token": "guessable"}, "credential"),
        ({"extra": "field"}, "fields"),
    ],
)
def test_descriptor_validation_rejects_malformed_or_unsupported_data(update, message):
    payload = _descriptor().to_dict()
    payload.update(update)
    with pytest.raises(control_ipc.ControlIpcDescriptorError, match=message):
        control_ipc.validate_descriptor(payload)


def test_descriptor_reader_rejects_malformed_json_without_echoing_contents(tmp_path):
    target = tmp_path / "control-ipc.json"
    marker = "must-not-appear-in-error"
    target.write_text(f'{{"bearer_token":"{marker}"', encoding="utf-8")

    with pytest.raises(control_ipc.ControlIpcDescriptorError) as exc:
        control_ipc.load_descriptor(target)

    assert marker not in str(exc.value)


def test_descriptor_atomic_replace_preserves_previous_endpoint_on_failure(monkeypatch, tmp_path):
    target = tmp_path / "runtime" / "control-ipc.json"
    first = _descriptor(instance_id="1" * 32, bearer_token="B" * 43)
    second = _descriptor(instance_id="2" * 32, bearer_token="C" * 43)
    control_ipc.write_descriptor_atomic(target, first)

    def _fail_replace(_source, _target):
        raise PermissionError("replace blocked")

    monkeypatch.setattr(control_ipc.os, "replace", _fail_replace)
    with pytest.raises(PermissionError, match="replace blocked"):
        control_ipc.write_descriptor_atomic(target, second)

    assert control_ipc.load_descriptor(target) == first
    assert not list(target.parent.glob(f".{target.name}.*.tmp"))
    if os.name != "nt":
        assert target.stat().st_mode & 0o077 == 0


def test_new_windows_hosts_rotate_instance_and_bearer_credentials(tmp_path):
    first = control_ipc.WindowsLoopbackHost(tmp_path / "control-ipc.json")
    second = control_ipc.WindowsLoopbackHost(tmp_path / "control-ipc.json")

    assert first.instance_id != second.instance_id
    assert first.bearer_token != second.bearer_token


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows ACLs")
def test_windows_control_ipc_artifacts_have_exact_private_security(monkeypatch, tmp_path):
    target = tmp_path / "runtime" / "control-ipc.json"
    descriptor = _descriptor()
    security = private_fs.windows_security()
    original_replace = control_ipc.os.replace
    temporary_checked = False

    def _validate_temporary_before_replace(source, destination):
        nonlocal temporary_checked
        security.validate_path(Path(source))
        temporary_checked = True
        original_replace(source, destination)

    monkeypatch.setattr(control_ipc.os, "replace", _validate_temporary_before_replace)

    control_ipc.write_descriptor_atomic(target, descriptor)

    assert temporary_checked
    security.validate_path(target.parent)
    security.validate_path(target.with_name(f"{target.name}.lock"))
    security.validate_path(target)
    assert control_ipc.load_descriptor(target) == descriptor
    assert not list(target.parent.glob(f".{target.name}.*.tmp"))


def _restore_windows_inheritance(root: Path) -> None:
    """Undo a protected DACL so pytest can still delete *root* afterwards.

    Teardown only, and deliberately not ``check=True``: a cleanup failure must
    never replace the assertion failure the test exists to report.
    """

    for arguments in (["/inheritance:e"], ["/reset", "/T", "/C", "/Q"]):
        subprocess.run(["icacls", str(root), *arguments], capture_output=True, text=True)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows ACLs")
def test_windows_control_ipc_hardening_keeps_existing_runtime_siblings_readable(monkeypatch, tmp_path):
    """Hardening the descriptor must not orphan files the runtime already owns.

    ``SetNamedSecurityInfoW`` with ``PROTECTED_DACL`` propagates: when the DACL
    it applies carries no inheritable ACE, the inherited ACEs are stripped from
    every child that already exists. Children created purely by inheritance hold
    no explicit ACE of their own, so they are left unreadable to the very
    process that made them. This is what killed the gh-v3.1.1rc9 Windows leg --
    the service lock, both captured stdio logs and the model-hub tree all became
    ``[Errno 13]`` about twenty milliseconds after the Controller started.

    The assertion is deliberately about a file that exists *before* the securing
    call. A file created after it stays readable even with the defect present,
    so testing that direction would pass on broken code.
    """

    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path)
    runtime = paths.get_runtime_dir()
    runtime.mkdir(parents=True)

    lock = runtime / "service.lock"
    lock.write_text("4321\n", encoding="utf-8")
    service_log = runtime / "service_stderr.log"
    service_log.write_text("started\n", encoding="utf-8")
    hub = runtime / "model-hub"
    hub.mkdir()
    (hub / "manifest.json").write_text("{}", encoding="utf-8")

    descriptor = _descriptor()
    try:
        control_ipc.write_descriptor_atomic(paths.get_runtime_control_ipc_endpoint_path(), descriptor)

        # vibe/runtime.py opens the service lock exactly this way on every lease
        # poll, and rc9 died on this call.
        with lock.open("a+", encoding="utf-8") as handle:
            handle.seek(0)
            assert handle.read() == "4321\n"
        # The probe's own diagnostics: losing these is what made rc9 tell us
        # less than rc8 did.
        assert service_log.read_text(encoding="utf-8") == "started\n"
        # rc9 failed here twice, on scandir and again on the chmod that
        # TemporaryDirectory cleanup falls back to.
        assert sorted(entry.name for entry in os.scandir(hub)) == ["manifest.json"]
        assert control_ipc.load_descriptor(paths.get_runtime_control_ipc_endpoint_path()) == descriptor
    finally:
        _restore_windows_inheritance(tmp_path)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows ACLs")
def test_windows_control_ipc_hardening_survives_a_second_service_start(monkeypatch, tmp_path):
    """Cover the create path and the repair path in the order a service hits them.

    The first write reaches ``CreateDirectoryW``; the second reaches
    ``secure_existing_owned_path``. Between them the launcher writes the files a
    running service produces, so a second start must not strand them.
    """

    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path)
    endpoint = paths.get_runtime_control_ipc_endpoint_path()
    first = _descriptor(instance_id="1" * 32, bearer_token="B" * 43)
    successor = _descriptor(instance_id="2" * 32, bearer_token="C" * 43)

    try:
        control_ipc.write_descriptor_atomic(endpoint, first)

        lock = paths.get_runtime_dir() / "service.lock"
        lock.write_text("8765\n", encoding="utf-8")

        control_ipc.write_descriptor_atomic(endpoint, successor)

        with lock.open("a+", encoding="utf-8") as handle:
            handle.seek(0)
            assert handle.read() == "8765\n"
        assert control_ipc.load_descriptor(endpoint) == successor
    finally:
        _restore_windows_inheritance(tmp_path)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows ACLs")
def test_windows_descriptor_reader_rejects_widened_dacl_and_writer_repairs_it(tmp_path):
    target = tmp_path / "runtime" / "control-ipc.json"
    first = _descriptor(instance_id="1" * 32, bearer_token="B" * 43)
    successor = _descriptor(instance_id="2" * 32, bearer_token="C" * 43)
    control_ipc.write_descriptor_atomic(target, first)

    subprocess.run(
        ["icacls", str(target), "/grant", "*S-1-1-0:R"],
        check=True,
        capture_output=True,
        text=True,
    )

    with pytest.raises(control_ipc.ControlIpcDescriptorError):
        control_ipc.load_descriptor(target)

    control_ipc.write_descriptor_atomic(target, successor)
    assert control_ipc.load_descriptor(target) == successor
    private_fs.windows_security().validate_path(target)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows ACLs")
def test_windows_descriptor_reader_rejects_widened_lock_and_writer_repairs_it(tmp_path):
    target = tmp_path / "runtime" / "control-ipc.json"
    descriptor = _descriptor()
    control_ipc.write_descriptor_atomic(target, descriptor)
    lock_path = target.with_name(f"{target.name}.lock")

    subprocess.run(
        ["icacls", str(lock_path), "/grant", "*S-1-1-0:R"],
        check=True,
        capture_output=True,
        text=True,
    )

    with pytest.raises(control_ipc.ControlIpcDescriptorError):
        control_ipc.load_descriptor(target)

    control_ipc.write_descriptor_atomic(target, descriptor)
    assert control_ipc.load_descriptor(target) == descriptor
    private_fs.windows_security().validate_path(lock_path)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows ACLs")
def test_windows_descriptor_reader_rejects_widened_runtime_directory(tmp_path):
    target = tmp_path / "runtime" / "control-ipc.json"
    descriptor = _descriptor()
    control_ipc.write_descriptor_atomic(target, descriptor)

    subprocess.run(
        ["icacls", str(target.parent), "/grant", "*S-1-1-0:R"],
        check=True,
        capture_output=True,
        text=True,
    )

    with pytest.raises(control_ipc.ControlIpcDescriptorError):
        control_ipc.load_descriptor(target)

    control_ipc.write_descriptor_atomic(target, descriptor)
    assert control_ipc.load_descriptor(target) == descriptor
    private_fs.windows_security().validate_path(target.parent)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows ACLs")
def test_windows_descriptor_rejects_non_owner_and_security_api_failure(
    monkeypatch,
    tmp_path,
):
    target = tmp_path / "runtime" / "control-ipc.json"
    descriptor = _descriptor()
    control_ipc.write_descriptor_atomic(target, descriptor)
    security = private_fs.windows_security()

    fd = os.open(target, os.O_RDONLY)
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(security.advapi32, "EqualSid", lambda *_args: False)
            with pytest.raises(
                control_ipc.ControlIpcSecurityError,
                match="owner or DACL",
            ):
                security.validate_file_descriptor(fd, target)
    finally:
        os.close(fd)

    with monkeypatch.context() as scoped:
        scoped.setattr(security.advapi32, "GetSecurityInfo", lambda *_args: 5)
        with pytest.raises(control_ipc.ControlIpcDescriptorError):
            control_ipc.load_descriptor(target)


def test_descriptor_read_blocks_successor_publication_until_file_is_closed(monkeypatch, tmp_path):
    target = tmp_path / "runtime" / "control-ipc.json"
    first = _descriptor(instance_id="1" * 32, bearer_token="B" * 43)
    successor = _descriptor(instance_id="2" * 32, bearer_token="C" * 43)
    control_ipc.write_descriptor_atomic(target, first)

    reader_open = threading.Event()
    release_reader = threading.Event()
    replace_started = threading.Event()
    original_fdopen = control_ipc.os.fdopen
    original_replace = control_ipc.os.replace

    def _paused_fdopen(fd, mode, *args, **kwargs):
        stream = original_fdopen(fd, mode, *args, **kwargs)
        if mode == "r":
            reader_open.set()
            assert release_reader.wait(timeout=5)
        return stream

    def _observed_replace(source, destination):
        replace_started.set()
        return original_replace(source, destination)

    monkeypatch.setattr(control_ipc.os, "fdopen", _paused_fdopen)
    monkeypatch.setattr(control_ipc.os, "replace", _observed_replace)

    read_result: list[control_ipc.ControlIpcDescriptor] = []
    reader = threading.Thread(target=lambda: read_result.append(control_ipc.load_descriptor(target)))
    publisher = threading.Thread(target=lambda: control_ipc.write_descriptor_atomic(target, successor))
    reader.start()
    assert reader_open.wait(timeout=5)
    publisher.start()
    assert not replace_started.wait(timeout=0.1)

    release_reader.set()
    reader.join(timeout=5)
    publisher.join(timeout=5)

    assert not reader.is_alive()
    assert not publisher.is_alive()
    assert read_result == [first]
    assert replace_started.is_set()
    assert control_ipc.load_descriptor(target) == successor


def test_shutdown_cleanup_does_not_remove_successor_descriptor(tmp_path):
    target = tmp_path / "runtime" / "control-ipc.json"
    first = control_ipc.WindowsLoopbackHost(
        target,
        instance_id="1" * 32,
        bearer_token="B" * 43,
    )
    successor = control_ipc.WindowsLoopbackHost(
        target,
        instance_id="2" * 32,
        bearer_token="C" * 43,
    )
    first_bound = first.bind()
    successor_bound = successor.bind()
    try:
        assert not target.exists()
        first.publish(first_bound)
        successor.publish(successor_bound)

        first.cleanup(first_bound)
        assert control_ipc.load_descriptor(target) == successor_bound.descriptor
    finally:
        first_bound.listener.close()
        successor.cleanup(successor_bound)

    assert not target.exists()


def test_ephemeral_bind_retries_address_in_use_with_fresh_socket(tmp_path):
    attempts: list[object] = []

    class OccupiedSocket:
        def setsockopt(self, *_args):
            return None

        def bind(self, _address):
            raise OSError(errno.EADDRINUSE, "occupied")

        def close(self):
            return None

    def _socket_factory(family, kind):
        attempts.append(object())
        if len(attempts) == 1:
            return OccupiedSocket()
        return socket.socket(family, kind)

    host = control_ipc.WindowsLoopbackHost(
        tmp_path / "control-ipc.json",
        socket_factory=_socket_factory,
    )
    bound = host.bind()
    try:
        assert len(attempts) == 2
        assert bound.descriptor is not None
        assert bound.descriptor.host == "127.0.0.1"
        assert bound.descriptor.port > 0
    finally:
        host.cleanup(bound)


def test_windows_client_rejects_stale_instance_header(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(internal_client, "_platform_name", lambda: "nt")
    descriptor = _descriptor(instance_id="1" * 32)
    control_ipc.write_descriptor_atomic(control_ipc.default_descriptor_path(), descriptor)

    app = internal_server.create_app(
        _controller_double(),
        instance_id="2" * 32,
        bearer_token=descriptor.bearer_token,
    )
    transport = httpx.ASGITransport(app=app)
    monkeypatch.setattr(internal_client.httpx, "AsyncHTTPTransport", lambda **_kwargs: transport)

    with pytest.raises(internal_client.InternalServerUnavailable, match="stale instance"):
        asyncio.run(internal_client.turn_state("ses_stale"))


def test_model_hub_client_uses_windows_endpoint_auth_and_instance_validation(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(internal_client, "_platform_name", lambda: "nt")
    descriptor = _descriptor(instance_id="1" * 32, bearer_token="B" * 43)
    control_ipc.write_descriptor_atomic(control_ipc.default_descriptor_path(), descriptor)
    requests: list[tuple[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append((payload["operation"], request.headers["authorization"]))
        response_instance = "2" * 32 if payload["operation"] == "stale" else descriptor.instance_id
        return httpx.Response(
            200,
            json={"ok": True, "result": payload["operation"]},
            headers={control_ipc.CONTROL_IPC_INSTANCE_HEADER: response_instance},
        )

    transport = httpx.MockTransport(_handler)
    monkeypatch.setattr(internal_client.httpx, "HTTPTransport", lambda **_kwargs: transport)
    monkeypatch.setattr(internal_client.httpx, "AsyncHTTPTransport", lambda **_kwargs: transport)

    assert model_hub_client._rpc_sync("sync") == "sync"
    assert asyncio.run(model_hub_client._rpc("async")) == "async"
    with pytest.raises(model_hub_client.ModelHubError) as exc_info:
        model_hub_client._rpc_sync("stale")

    assert exc_info.value.code == "engine_down"
    assert requests == [
        ("sync", f"Bearer {descriptor.bearer_token}"),
        ("async", f"Bearer {descriptor.bearer_token}"),
        ("stale", f"Bearer {descriptor.bearer_token}"),
    ]


def test_archive_client_uses_windows_endpoint_auth_and_instance_validation(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(internal_client, "_platform_name", lambda: "nt")
    descriptor = _descriptor(instance_id="3" * 32, bearer_token="C" * 43)
    control_ipc.write_descriptor_atomic(control_ipc.default_descriptor_path(), descriptor)
    requests: list[tuple[str, str, dict]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append((request.url.path, request.headers["authorization"], payload))
        response_instance = "4" * 32 if payload["session_id"] == "ses_stale" else descriptor.instance_id
        return httpx.Response(
            200,
            json={"ok": True},
            headers={control_ipc.CONTROL_IPC_INSTANCE_HEADER: response_instance},
        )

    transport = httpx.MockTransport(_handler)
    monkeypatch.setattr(internal_client.httpx, "AsyncHTTPTransport", lambda **_kwargs: transport)

    assert asyncio.run(internal_client.archive_session("ses_ok")) == {
        "status_code": 200,
        "body": {"ok": True},
    }
    with pytest.raises(internal_client.InternalServerUnavailable, match="stale instance"):
        asyncio.run(internal_client.archive_session("ses_stale"))
    assert requests == [
        ("/internal/sessions/archive", f"Bearer {descriptor.bearer_token}", {"session_id": "ses_ok"}),
        ("/internal/sessions/archive", f"Bearer {descriptor.bearer_token}", {"session_id": "ses_stale"}),
    ]


def test_windows_unhandled_500_response_carries_instance_header():
    descriptor = _descriptor(instance_id="1" * 32, bearer_token="B" * 43)
    app = internal_server.create_app(
        _controller_double(),
        instance_id=descriptor.instance_id,
        bearer_token=descriptor.bearer_token,
    )

    @app.get("/internal/test-unhandled-error")
    async def _unhandled_error():
        raise RuntimeError("test failure")

    async def _run():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"Authorization": f"Bearer {descriptor.bearer_token}"},
        ) as client:
            return await client.get("/internal/test-unhandled-error")

    response = asyncio.run(_run())

    assert response.status_code == 500
    assert response.text == "Internal Server Error"
    assert response.headers[control_ipc.CONTROL_IPC_INSTANCE_HEADER] == descriptor.instance_id
    internal_client._validate_response(
        response,
        control_ipc.ControlIpcClientEndpoint(
            transport="tcp",
            descriptor=descriptor,
        ),
    )


@pytest.mark.skipif(os.name != "posix", reason="Unix socket")
@pytest.mark.asyncio
async def test_unix_descriptor_lifetime_and_replacement():
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "s"
        first = control_ipc.PosixUnixSocketHost(path)
        previous = await first.start()
        file = first.descriptor_path
        assert stat.S_IMODE(file.stat().st_mode) == 0o600
        assert stat.S_IMODE(file.parent.stat().st_mode) == 0o700
        before = internal_client.resolve_control_endpoint(path)
        other = control_ipc.PosixUnixSocketHost(path)
        # The service lease hands over before the old listener finishes cleanup.
        bound = await other.start()
        try:
            first.cleanup(previous)
            after = internal_client.resolve_control_endpoint(path)
            assert after.descriptor is not None and after.descriptor != before.descriptor
            assert after.descriptor.instance_id == other.instance_id
            file.parent.chmod(0o755)
            assert internal_client.resolve_control_endpoint(path).descriptor is None
            assert stat.S_IMODE(file.parent.stat().st_mode) == 0o755
            file.parent.chmod(0o700)
            file.chmod(0o644)
            assert internal_client.resolve_control_endpoint(path).descriptor is None
            file.chmod(0o600)
            file.write_text("not JSON")
            assert internal_client.resolve_control_endpoint(path).descriptor is None
            file.unlink()
            file.symlink_to(Path(root) / "absent")
            assert internal_client.resolve_control_endpoint(path).descriptor is None
        finally:
            other.cleanup(bound)


@pytest.mark.skipif(os.name != "posix", reason="Unix socket")
@pytest.mark.parametrize(
    "case", ["setgid", "restored", "readonly", "held", "socket", "full", "lock_error", "foreign", "wide"]
)
@pytest.mark.asyncio
async def test_unix_discovery_does_not_prevent_start(case, monkeypatch, caplog, tmp_path):
    import fcntl

    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "s"
        directory = Path(f"{path}.ipc")
        monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(path))
        controller = _controller_double()
        controller._internal_server_listening = asyncio.Event()
        if case in {"setgid", "restored", "held"}:
            directory.mkdir(mode=0o700)
            directory.chmod({"setgid": 0o2700, "restored": 0o755, "held": 0o700}[case])
        if case == "readonly":
            # The socket can be created, but this filesystem refuses subdirectories.
            mkdir = Path.mkdir

            def restricted(target, *args, **kwargs):
                if target == directory:
                    raise PermissionError(errno.EACCES, "private-path")
                return mkdir(target, *args, **kwargs)

            monkeypatch.setattr(Path, "mkdir", restricted)
        if case in {"foreign", "wide", "full"}:
            from tests.test_cli_fast_dispatch import _seed_state

            monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
            monkeypatch.delenv("TZ", raising=False)
            monkeypatch.delenv("AVIBE_CLI_NO_FAST_PATH", raising=False)
            _seed_state(tmp_path)
            directory.mkdir(mode=0o700)
        if case == "foreign":
            original = os.fstat
            identity = directory.stat()

            def foreign(fd):
                info = original(fd)
                if os.path.samestat(identity, info):
                    fields = list(info)
                    fields[stat.ST_UID] = os.getuid() + 1
                    return os.stat_result(fields)
                return info

            monkeypatch.setattr(os, "fstat", foreign)
        if case == "wide":
            directory.chmod(0o755)
            fchmod = os.fchmod
            monkeypatch.setattr(
                os, "fchmod", lambda fd, mode: None if stat.S_ISDIR(os.fstat(fd).st_mode) else fchmod(fd, mode)
            )
        if case == "full":
            (directory / "endpoint.json").write_text("not JSON")
            (directory / "endpoint.json").chmod(0o600)
            monkeypatch.setattr(
                control_ipc, "write_atomic", MagicMock(side_effect=OSError(errno.ENOSPC, "private-path"))
            )
        if case == "lock_error":
            monkeypatch.setattr(fcntl, "flock", MagicMock(side_effect=OSError(errno.EBADF, "private-path")))
        if case == "socket":
            with socket.socket(socket.AF_UNIX) as previous:
                previous.bind(str(path))
            monkeypatch.setattr(socket.socket, "connect_ex", lambda *args: errno.EINVAL)
        if case == "held":
            lock = (directory / "endpoint.lock").open("wb")
            fcntl.flock(lock, fcntl.LOCK_EX)
        task = asyncio.create_task(internal_server.serve(controller))
        try:
            if case == "held":
                try:
                    await asyncio.sleep(1)
                    assert not controller._internal_server_listening.is_set()
                finally:
                    lock.close()
            await asyncio.wait_for(controller._internal_server_listening.wait(), 5)
            if task.done():
                await task
            degraded = case in {"readonly", "full", "lock_error", "wide", "foreign"}
            if case in {"foreign", "wide", "full"}:
                from vibe import _fast_cli

                assert await asyncio.to_thread(_fast_cli._try_fast_dispatch, ["who", "--json"]) == 0
                if node := shutil.which("node"):
                    await _show_caller(node, tmp_path)
                if case == "wide":
                    assert stat.S_IMODE(directory.stat().st_mode) == 0o755
                if case == "full":
                    assert (directory / "endpoint.json").read_text() == "not JSON"
            if case == "restored":
                assert stat.S_IMODE(directory.stat().st_mode) == 0o700
            assert (internal_client.resolve_control_endpoint(path).descriptor is None) == degraded
            assert await internal_client.health(path)
            if not degraded:
                assert not directory.stat().st_mode & 0o077
            assert caplog.text.count("Controller IPC discovery unavailable") == int(degraded)
            assert "private-path" not in caplog.text
        finally:
            await _stop_server(task)
        assert not path.exists()


async def _show_caller(node, tmp_path):
    from core.show_vault import ShowVaultSnapshot

    snapshot = ShowVaultSnapshot(tmp_path)
    try:
        snapshot.refresh()
        # Ask the controller to validate the method, without making an upstream request.
        script = """
            const { vaultFetch } = await import(process.env.AVIBE_SHOW_SERVER_MODULE);
            const { payload } = await vaultFetch({ method: 42, url: 'https://example.invalid' });
            if (payload.code !== 'invalid_control_request' || payload.error !== 'Invalid Vault fetch arguments') {
              process.exit(1);
            }
        """
        child = await asyncio.create_subprocess_exec(
            node, "--input-type=module", "-e", script, env=snapshot.environment()
        )
        assert await asyncio.wait_for(child.wait(), 10) == 0
    finally:
        snapshot.close()


@pytest.mark.skipif(os.name != "posix", reason="Unix socket")
@pytest.mark.asyncio
async def test_unix_earlier_listener_after_unclean_exit():
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "s"
        host = control_ipc.PosixUnixSocketHost(path)
        previous = await host.start()
        previous.listener.close()
        path.unlink()
        received = []

        async def earlier(reader, writer):
            request = await reader.readuntil(b"\r\n\r\n")
            received.append(b"authorization:" in request.lower())
            body = b'{"ok":true,"service":"vibe-remote-internal","version":1}'
            writer.write(f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
            await writer.drain()
            writer.close()

        async with await asyncio.start_unix_server(earlier, path) as server:
            path.chmod(0o600)
            assert server.is_serving() and host.descriptor_path.exists()
            assert await internal_client.health(path)
            assert received == [False]
            host.cleanup(previous)
            assert path.is_socket() and not host.descriptor_path.exists()


@pytest.mark.skipif(os.name != "posix", reason="Unix socket")
@pytest.mark.parametrize(
    "pid,name,uid_offset,version,accepted",
    [
        (123, "Python", 0, 0, True),
        (123, ".node-wrapped", 0, 0, True),
        (123, "curl", 0, 0, False),
        (123, "node", 1, 0, False),
        (123, "node", 0, 1, False),
        (0, None, 0, 0, True),
        (123, None, 0, 0, True),
    ],
)
def test_earlier_macos_callers(monkeypatch, pid, name, uid_offset, version, accepted):
    sock = MagicMock(family=socket.AF_UNIX)
    sock.getsockopt.side_effect = [struct.pack("II", version, os.geteuid() + uid_offset), struct.pack("i", pid)]
    monkeypatch.setattr(control_ipc.sys, "platform", "darwin")

    def lookup(process, buffer, size):
        assert process == pid and size == len(buffer)
        if not name:
            return 0
        buffer.value = f"/bin/{name}".encode()
        return len(buffer.value)

    monkeypatch.setattr(control_ipc, "_proc_pidpath", lambda: lookup)
    assert control_ipc.earlier_unix_caller(sock) is accepted


@pytest.mark.asyncio
async def test_control_auth_wraps_browser_channel_refusals(monkeypatch):
    from core import device_channel_release
    from core.mobile_health_contract import MobileError
    from storage.browser_channel_lifecycle import ControllerLifetime

    controller = _controller_double()
    controller.browser_controller = ControllerLifetime(MagicMock(id="generation"), 1, "test")
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", False)
    closed = MagicMock(side_effect=MobileError("authorization_unavailable", 503))
    monkeypatch.setattr(device_channel_release, "require_browser_account_channel", closed)
    app = internal_server.create_app(controller, instance_id="test", bearer_token="synthetic")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        path = "/internal/browser-channel/ticket"
        assert (await client.post(path, headers={"Authorization": "Bearer wrong"})).status_code == 401
        closed.assert_not_called()
        reply = await client.post(path, headers={"Authorization": "Bearer synthetic"})
        assert reply.status_code == 503 and reply.json() == {"code": "authorization_unavailable"}
        assert reply.headers[control_ipc.CONTROL_IPC_INSTANCE_HEADER] == "test"
        closed.assert_called_once()


@pytest.mark.asyncio
async def test_refused_callers_are_counted_in_one_line_an_hour_without_their_token(caplog):
    app = internal_server.create_app(_controller_double(), instance_id="test", bearer_token="synthetic")
    loop, timers = asyncio.get_running_loop(), []
    with patch.object(loop, "call_later", lambda delay, run: timers.append((delay, run)) or MagicMock()):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            for headers in ({"Authorization": "Bearer guessed-secret"}, {}, {}):
                assert (await client.get("/internal/health", headers=headers)).status_code == 401
            assert (await client.get("/internal/health", headers={"Authorization": "Bearer synthetic"})).status_code == 200

    def lines():
        return [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]

    first = "Internal API: refused 1 call(s), the last one GET '/internal/health' with a wrong token"
    assert lines() == [first] and [delay for delay, _ in timers] == [3600]
    with patch.object(loop, "call_later", lambda delay, run: timers.append((delay, run)) or MagicMock()):
        timers[0][1]()
        assert lines() == [first, "Internal API: refused 2 call(s), the last one GET '/internal/health' with no token"]
        timers[1][1]()  # A quiet hour writes nothing and ends it.
    assert len(lines()) == len(timers) == 2 and "guessed-secret" not in caplog.text


@pytest.mark.skipif(os.name != "posix", reason="Unix socket")
@pytest.mark.parametrize(
    "name,owner,accepted",
    [
        ("Python", True, True),
        (".python3.12-wrapped", True, True),
        ("python3.13", True, True),
        ("node", True, True),
        ("curl", True, False),
        (None, True, True),
        (None, False, False),
        ("python", False, False),
    ],
)
def test_earlier_unix_callers(monkeypatch, name, owner, accepted):
    sock = MagicMock(family=socket.AF_UNIX)
    sock.getsockopt.return_value = struct.pack("iII", 123, os.getuid() + int(not owner), 0)
    monkeypatch.setattr(control_ipc.sys, "platform", "linux")
    monkeypatch.setattr(socket, "SO_PEERCRED", 17, raising=False)
    executable = MagicMock(return_value=f"/bin/{name}", side_effect=None if name else PermissionError())
    monkeypatch.setattr(os, "readlink", executable)
    assert control_ipc.earlier_unix_caller(sock) is accepted


@pytest.mark.skipif(os.name != "posix", reason="Unix socket")
@pytest.mark.asyncio
async def test_unix_same_check_as_on_windows(monkeypatch):
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "s"
        monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(path))
        controller = _controller_double()
        classify = MagicMock(wraps=control_ipc.earlier_unix_caller)
        monkeypatch.setattr(control_ipc, "earlier_unix_caller", classify)
        controller._internal_server_listening = asyncio.Event()
        task = asyncio.create_task(internal_server.serve(controller))
        try:
            await asyncio.wait_for(controller._internal_server_listening.wait(), 5)
            if task.done():
                await task
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(path)), base_url="http://localhost"
            ) as client:
                for value in ("Bearer wrong", "", "Basic other", "Bearer"):
                    assert (await client.get("/internal/health", headers={"Authorization": value})).status_code == 401
                classify.assert_not_called()
                for _ in range(2):
                    assert (await client.get("/internal/health")).status_code == 200  # earlier Python caller
                classify.assert_called_once()
                endpoint = internal_client.resolve_control_endpoint()
                assert endpoint.descriptor is not None
                reply = await client.get("/internal/health", headers=endpoint.headers)
                assert reply.status_code == 200
                assert reply.headers["X-Avibe-Control-Instance"] == endpoint.descriptor.instance_id
                duplicate = list(endpoint.headers.items()) + [("Authorization", "Bearer wrong")]
                assert (await client.get("/internal/health", headers=duplicate)).status_code == 401
            if curl := shutil.which("curl"):
                process = await asyncio.create_subprocess_exec(
                    curl,
                    "-q",
                    "--noproxy",
                    "*",
                    "--unix-socket",
                    str(path),
                    "--max-time",
                    "5",
                    "-so",
                    os.devnull,
                    "-w",
                    "%{http_code}",
                    "http://localhost/internal/health",
                    stdout=asyncio.subprocess.PIPE,
                )
                assert (await process.communicate())[0] == b"401"
            monkeypatch.setattr(control_ipc, "earlier_unix_caller", lambda sock: False)
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(path)), base_url="http://localhost"
            ) as client:
                assert (await client.get("/internal/health")).status_code == 401
            assert await internal_client.health()
            assert await asyncio.to_thread(internal_client.health_sync)
            stream = internal_client.stream_events()
            try:
                assert await anext(stream) == ("connected", {})
            finally:
                await stream.aclose()
        finally:
            await _stop_server(task)
        assert not path.exists()
        assert not Path(f"{path}.ipc/endpoint.json").exists()


@pytest.mark.asyncio
async def test_windows_source_session_accepts_only_authenticated_lifecycle_requests(monkeypatch):
    # Even a legacy local caller without current credentials must not obtain a
    # receiver, start a helper, reset another session or relay a command.
    from types import SimpleNamespace
    from vibe import api

    monkeypatch.setattr(internal_server, "os", SimpleNamespace(**{**vars(os), "name": "nt"}))
    controller = _controller_double()
    descriptor = _descriptor()
    app = internal_server.create_app(controller, instance_id=descriptor.instance_id, bearer_token=descriptor.bearer_token)
    endpoint = control_ipc.ControlIpcClientEndpoint(transport="tcp", descriptor=descriptor)
    route = "/internal/vault/source-session"
    reset = {"type": "source.reset"}
    monkeypatch.setattr(api, "_vault_engine", lambda: pytest.fail("reset must not open a closing home"))
    with patch.object(controller.windows_source_sessions, "retire") as retire:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=endpoint.base_url) as client:
            for headers in ({}, {"Authorization": "Bearer wrong"}):
                assert (await client.post(route, headers=headers, json=reset)).status_code == 401
            retire.assert_not_called()
            response = await client.post(route, headers=endpoint.headers, json=reset)
            assert response.headers[control_ipc.CONTROL_IPC_INSTANCE_HEADER] == descriptor.instance_id
            assert response.json() == {"ok": True, "result": {}}
            retire.assert_called_once_with()
            monkeypatch.setattr(api, "_vault_engine", lambda: object())
            refused = await client.post(route, headers=endpoint.headers, json={
                "type": "deliver.run", "source_id": "a" * 32, "command": ["never"],
            })
            assert refused.json() == {"ok": False, "code": "wrong_kind"}
            large = await client.post(route, headers=endpoint.headers, content=b" " * ((1 << 20) + 1))
            assert large.json() == {"ok": False, "code": "too_large"}


def test_windows_activation_stays_installed_when_controller_does_not_answer(monkeypatch, tmp_path, caplog):
    from types import SimpleNamespace
    from core import avault_verification as av
    from storage.vault_service import SourceError
    from vibe import api, runtime

    # Startup discovers a verified pin on disk while the controller holds the
    # lock. Selection succeeds before it is possible to confirm retirement.
    path = tmp_path / "avault.exe"
    selected = []
    monkeypatch.setattr(api, "os", SimpleNamespace(**{**vars(os), "name": "nt"}))
    monkeypatch.setattr(api, "_avault_status_uncached", lambda: {
        "installed": True, "status": "ready", "path": os.path.realpath(path), "version": api.AVAULT_VERSION,
    })
    monkeypatch.setattr(api, "_managed_avault_is_unverified", lambda: False)
    monkeypatch.setattr(api, "_avault_managed_bin_path", lambda: path)
    monkeypatch.setattr(api, "_configured_avault_cli_path", lambda: "avault")
    verified = SimpleNamespace(version=api.AVAULT_VERSION, resolved_path=str(path))
    monkeypatch.setattr(av, "verify_avault_binary_uncached", lambda p: verified)
    monkeypatch.setattr(api, "_persist_avault_cli_path", selected.append)
    monkeypatch.setattr(api, "_reset_avault_agent_after_binary_change", lambda **kw: None)
    monkeypatch.setattr(api, "_check_avault_keychain_authorization_after_upgrade", lambda: None)
    monkeypatch.setattr(runtime, "offline_maintenance_holds_service_lock", lambda: False)
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda: (False, None))
    monkeypatch.setattr(internal_client, "_platform_name", lambda: "nt")
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    control_ipc.write_descriptor_atomic(control_ipc.default_descriptor_path(), _descriptor())
    deadlines = []

    def stalled(request):
        assert selected == [str(path)] and json.loads(request.content) == {"type": "source.reset"}
        deadlines.append(request.extensions["timeout"])
        raise httpx.ReadTimeout("unresponsive controller")

    monkeypatch.setattr(internal_client, "_sync_transport", lambda endpoint: httpx.MockTransport(stalled))
    result = api.refresh_avault_if_stale()
    assert result["ok"] and result["installed"] and result["changed"] and result["path"] == str(path)
    assert len(deadlines) == 1 and all(0 < seconds <= 2 for seconds in deadlines[0].values())
    assert "could not confirm Windows helper retirement" in caplog.text
    # The same service can wait ten seconds for a helper to exit. A home
    # reset must allow that response, and still refuse without confirmation.
    with pytest.raises(SourceError) as err:
        internal_client.retire_windows_sources()
    assert err.value.code == "agent_required"
    assert len(deadlines) == 2 and deadlines[1]["read"] == 12
    assert deadlines[1]["connect"] == 2


def test_windows_source_session_rejects_stale_instance_without_replay(monkeypatch, tmp_path):
    from storage.vault_service import SourceError
    from vibe import runtime

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(internal_client, "_platform_name", lambda: "nt")
    descriptor = _descriptor()
    control_ipc.write_descriptor_atomic(control_ipc.default_descriptor_path(), descriptor)
    calls = []

    def stale(request):
        assert request.headers["Authorization"] == "Bearer " + descriptor.bearer_token
        calls.append(request.url.path)
        return httpx.Response(200, headers={control_ipc.CONTROL_IPC_INSTANCE_HEADER: "b" * 32}, json={"ok": True, "result": {}})

    monkeypatch.setattr(internal_client, "_sync_transport", lambda endpoint: httpx.MockTransport(stale))
    # After a crash the descriptor may still exist, but the service lock is
    # available. Neither block offline repair nor post to a recycled port.
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda: (True, None))
    internal_client.retire_windows_sources()
    assert not calls
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda: (False, None))
    with pytest.raises(SourceError) as err:
        internal_client.retire_windows_sources()
    assert err.value.code == "agent_required" and calls == ["/internal/vault/source-session"]


def test_real_windows_loopback_auth_and_non_ascii_event_sse(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(internal_client, "_platform_name", lambda: "nt")
    monkeypatch.setattr(
        session_turns.SessionTurnManager,
        "recover_persisted_agent_run_queue",
        lambda _self: asyncio.sleep(0, result=[]),
    )
    async def _run():
        descriptor_path = control_ipc.default_descriptor_path()
        task = asyncio.create_task(
            internal_server.serve(
                _controller_double(),
                platform_name="nt",
                descriptor_path=descriptor_path,
            )
        )
        try:
            descriptor = await _wait_until_ready(task, descriptor_path)
            async with httpx.AsyncClient(base_url=f"http://{descriptor.host}:{descriptor.port}") as client:
                missing = await client.get("/internal/health")
                incorrect = await client.get(
                    "/internal/health",
                    headers={"Authorization": "Bearer definitely-wrong"},
                )
            assert missing.status_code == 401
            assert incorrect.status_code == 401
            assert descriptor.bearer_token not in missing.text
            assert descriptor.bearer_token not in incorrect.text

            stream = internal_client.stream_events()
            try:
                assert await anext(stream) == ("connected", {})
                next_event = asyncio.create_task(anext(stream))
                published = await internal_client.publish_event(
                    "queue.updated",
                    {"text": "请处理 café 文件：你好，Windows ✓"},
                )
                assert published == {"ok": True}
                assert await asyncio.wait_for(next_event, timeout=2.0) == (
                    "queue.updated",
                    {"text": "请处理 café 文件：你好，Windows ✓"},
                )
            finally:
                await stream.aclose()
        finally:
            await _stop_server(task)
        assert not descriptor_path.exists()

    asyncio.run(_run())


def test_sse_reconnect_loads_successor_descriptor(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(internal_client, "_platform_name", lambda: "nt")
    monkeypatch.setattr(
        session_turns.SessionTurnManager,
        "recover_persisted_agent_run_queue",
        lambda _self: asyncio.sleep(0, result=[]),
    )

    async def _first_event():
        stream = internal_client.stream_events()
        try:
            return await anext(stream)
        finally:
            await stream.aclose()

    async def _run():
        descriptor_path = control_ipc.default_descriptor_path()
        first_task = asyncio.create_task(
            internal_server.serve(
                _controller_double(),
                platform_name="nt",
                descriptor_path=descriptor_path,
            )
        )
        first = await _wait_until_ready(first_task, descriptor_path)
        assert await _first_event() == ("connected", {})

        successor_task = asyncio.create_task(
            internal_server.serve(
                _controller_double(),
                platform_name="nt",
                descriptor_path=descriptor_path,
            )
        )
        try:
            successor = await _wait_until_ready(successor_task, descriptor_path)
            assert successor.instance_id != first.instance_id
            assert successor.bearer_token != first.bearer_token
            assert await _first_event() == ("connected", {})
        finally:
            await _stop_server(successor_task)
            await _stop_server(first_task)

    asyncio.run(_run())
