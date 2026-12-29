"""Cross-platform transport contract for the Controller's internal HTTP API."""

from __future__ import annotations

import asyncio
import errno
import hmac
import json
import logging
import os
import secrets
import socket
import stat
import struct
import sys
from abc import ABC, abstractmethod
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Callable, Iterator, Optional

from config import paths
from config.atomic_io import write_atomic
from core import unix_control
from core.private_fs import PrivatePathError, windows_security

CONTROL_IPC_SCHEMA_VERSION = 1
CONTROL_IPC_INSTANCE_HEADER = unix_control.INSTANCE_HEADER
MAX_DESCRIPTOR_BYTES = unix_control.MAX_BYTES
_SOCKET_MODE = 0o600
_SOCKET_UMASK_MODE = 0o700
_UNSUPPORTED_SOCKET_CHMOD_ERRNOS = frozenset(
    value
    for value in (
        errno.EINVAL,
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
    )
    if value is not None
)
_DESCRIPTOR_FIELDS = frozenset(
    {
        "schema_version",
        "transport",
        "host",
        "port",
        "instance_id",
        "bearer_token",
    }
)


class ControlIpcDescriptorError(ValueError):
    """Raised when endpoint discovery fails."""


# Raised when a Windows control IPC path is not private to its owner. The
# owner and DACL checks live in the shared owner-private helper.
ControlIpcSecurityError = PrivatePathError


@dataclass(frozen=True)
class ControlIpcDescriptor:
    schema_version: int
    transport: str
    host: str
    port: int
    instance_id: str
    bearer_token: str = field(repr=False)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "transport": self.transport,
            "host": self.host,
            "port": self.port,
            "instance_id": self.instance_id,
            "bearer_token": self.bearer_token,
        }


@dataclass(frozen=True)
class UnixControlDescriptor:
    instance_id: str
    bearer_token: str = field(repr=False)


@dataclass(frozen=True)
class BoundControlIpc:
    listener: socket.socket
    transport: str
    socket_path: Optional[Path] = None
    descriptor: Optional[ControlIpcDescriptor] = None
    socket_generation: tuple[int, int, int] | None = None


@dataclass(frozen=True)
class ControlIpcClientEndpoint:
    transport: str
    socket_path: Optional[Path] = None
    descriptor: ControlIpcDescriptor | UnixControlDescriptor | None = None

    @property
    def base_url(self) -> str:
        if not isinstance(self.descriptor, ControlIpcDescriptor):
            return "http://localhost"
        return f"http://{self.descriptor.host}:{self.descriptor.port}"

    @property
    def headers(self) -> dict[str, str]:
        if self.descriptor is None:
            return {}
        return {"Authorization": f"Bearer {self.descriptor.bearer_token}"}


def default_unix_socket_path() -> Path:
    override = os.environ.get("VIBE_INTERNAL_DISPATCH_SOCKET")
    if override:
        return Path(override).expanduser()
    return paths.get_state_dir() / "dispatch.sock"


def default_descriptor_path() -> Path:
    return paths.get_runtime_control_ipc_endpoint_path()


class ControlIpcHost(ABC):
    """Own one pre-bound listener and its discoverable endpoint lifecycle."""

    instance_id: Optional[str] = None
    bearer_token: Optional[str] = None

    @abstractmethod
    def bind(self) -> BoundControlIpc:
        raise NotImplementedError

    @abstractmethod
    def publish(self, bound: BoundControlIpc) -> None:
        raise NotImplementedError

    @abstractmethod
    def cleanup(self, bound: BoundControlIpc) -> None:
        raise NotImplementedError


class PosixUnixSocketHost(ControlIpcHost):
    def __init__(self, socket_path: Optional[Path] = None):
        path = (socket_path or default_unix_socket_path()).expanduser()
        # Resolve linked homes, not the directory entry we are about to replace.
        self.socket_path = path.parent.resolve() / path.name
        self.descriptor_path = Path(f"{self.socket_path}.ipc") / "endpoint.json"
        self.instance_id = secrets.token_hex(16)
        self.bearer_token = secrets.token_urlsafe(32)

    @contextmanager
    def _writer(self) -> Iterator[None]:
        import fcntl

        self.descriptor_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = unix_control.open_directory(str(self.socket_path), repair=True)
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open("endpoint.lock", flags, 0o600, dir_fd=directory)
        finally:
            os.close(directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise PermissionError("invalid control IPC lock")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    async def start(self) -> BoundControlIpc:
        """The service lease owns the socket. Wait only for a short handover."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2
        with ExitStack() as stack:
            while True:
                try:
                    stack.enter_context(self._writer())
                except BlockingIOError:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(0.05, remaining))
                    continue
                except OSError:
                    break
                bound = self.bind()
                try:
                    self.publish(bound)
                except OSError:
                    _warn_discovery_unavailable()
                return bound
        _warn_discovery_unavailable()
        return self.bind()

    def bind(self) -> BoundControlIpc:
        target = self.socket_path
        target.parent.mkdir(parents=True, exist_ok=True)
        _remove_stale_owned_socket(target)

        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        previous_umask = os.umask(0o077)
        bound = False
        try:
            listener.bind(str(target))
            bound = True
            listener.listen(2048)
            listener.setblocking(False)
            try:
                os.chmod(target, _SOCKET_MODE)
            except OSError as error:
                if error.errno not in _UNSUPPORTED_SOCKET_CHMOD_ERRNOS:
                    raise
                _verify_owned_socket(target, allow_umask_mode=True)
            else:
                _verify_owned_socket(target)
            return BoundControlIpc(
                listener=listener,
                transport="unix",
                socket_path=target,
                socket_generation=unix_control.generation(target.lstat()),
            )
        except Exception:
            listener.close()
            if bound:
                _remove_socket_after_bind_failure(target)
            raise
        finally:
            os.umask(previous_umask)

    def publish(self, bound: BoundControlIpc) -> None:
        if bound.transport != "unix" or bound.socket_path != self.socket_path:
            raise ValueError("bound endpoint does not belong to this Unix socket host")
        if unix_control.generation(self.socket_path.lstat()) != bound.socket_generation:
            raise OSError("control IPC socket changed before publication")
        self.descriptor_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(unix_control.open_directory(str(self.socket_path), repair=True))
        write_atomic(
            self.descriptor_path,
            json.dumps(
                {
                    "schema_version": CONTROL_IPC_SCHEMA_VERSION,
                    "transport": "unix",
                    "socket": bound.socket_generation,
                    "instance_id": self.instance_id,
                    "bearer_token": self.bearer_token,
                }
            ),
        )

    def cleanup(self, bound: BoundControlIpc) -> None:
        try:
            with ExitStack() as stack:
                target = self.socket_path
                if bound.socket_path != target:
                    return
                try:
                    stack.enter_context(self._writer())
                except BlockingIOError:
                    return  # Another generation owns the handover.
                except OSError:
                    locked = False
                else:
                    locked = True
                try:
                    if unix_control.generation(target.lstat()) == bound.socket_generation:
                        target.unlink()
                except FileNotFoundError:
                    pass
                if not locked:
                    return
                data = unix_control.read_descriptor(str(target))
                if (
                    data
                    and data["instance_id"] == self.instance_id
                    and hmac.compare_digest(data["bearer_token"], self.bearer_token)
                ):
                    self.descriptor_path.unlink()
        except (OSError, ValueError):
            pass
        finally:
            bound.listener.close()


def _warn_discovery_unavailable() -> None:
    logging.getLogger(__name__).warning("Controller IPC discovery unavailable; accepting callers of earlier versions")


def _remove_stale_owned_socket(target: Path) -> None:
    try:
        metadata = target.lstat()
    except FileNotFoundError:
        return
    if metadata.st_uid != os.getuid() or not (stat.S_ISSOCK(metadata.st_mode) or stat.S_ISREG(metadata.st_mode)):
        raise OSError("control IPC socket owner mismatch")
    target.unlink()


def _remove_socket_after_bind_failure(target: Path) -> None:
    try:
        metadata = target.lstat()
        if stat.S_ISSOCK(metadata.st_mode) and (
            not hasattr(os, "getuid") or metadata.st_uid == os.getuid()
        ):
            target.unlink()
    except (FileNotFoundError, OSError):
        return


def _verify_owned_socket(target: Path, *, allow_umask_mode: bool = False) -> None:
    metadata = target.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISSOCK(metadata.st_mode):
        raise OSError("control IPC socket is unsafe")
    if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
        raise OSError("control IPC socket owner mismatch")
    allowed_modes = (
        {_SOCKET_MODE, _SOCKET_UMASK_MODE}
        if allow_umask_mode
        else {_SOCKET_MODE}
    )
    if stat.S_IMODE(metadata.st_mode) not in allowed_modes:
        raise OSError("control IPC socket mode mismatch")


@cache
def _proc_pidpath():
    import ctypes

    lookup = ctypes.CDLL(None).proc_pidpath
    lookup.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    lookup.restype = ctypes.c_int
    return lookup


@dataclass(frozen=True)
class UnixPeerIdentity:
    pid: int
    uid: int
    executable: str


def _unix_peer_credentials(sock: socket.socket | None) -> tuple[int, int]:
    if sock is None or sock.family != socket.AF_UNIX:
        raise OSError("Unix peer identity unavailable")
    try:
        if sys.platform == "darwin":
            # SOL_LOCAL, LOCAL_PEERCRED: xucred starts with version and uid.
            version, uid = struct.unpack_from("II", sock.getsockopt(0, 1, 76))
            if version != 0:
                raise OSError("Unix peer identity unavailable")
            try:
                pid, = struct.unpack("i", sock.getsockopt(0, 2, 4))
            except (OSError, struct.error):
                # Legacy admission accepted a verified UID without a readable
                # PID; strict unix_peer_identity rejects the zero below.
                pid = 0
        elif sys.platform.startswith("linux"):
            pid, uid, _ = struct.unpack("iII", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        else:
            raise OSError("Unix peer identity unavailable")
    except struct.error:
        raise OSError("Unix peer identity unavailable") from None
    if uid != os.geteuid():
        raise OSError("Unix peer owner mismatch")
    return pid, uid


def _unix_peer_executable(pid: int) -> str:
    if pid <= 0:
        raise OSError("Unix peer process unavailable")
    try:
        if sys.platform == "darwin":
            import ctypes

            path = ctypes.create_string_buffer(4096)
            if _proc_pidpath()(pid, path, len(path)) <= 0:
                raise OSError("Unix peer executable unavailable")
            executable = os.fsdecode(path.value)
        else:
            executable = os.readlink(f"/proc/{pid}/exe")
    except AttributeError:
        raise OSError("Unix peer executable unavailable") from None
    if not executable:
        raise OSError("Unix peer executable unavailable")
    return executable


def unix_peer_identity(sock: socket.socket | None) -> UnixPeerIdentity:
    """Strict identity for new authority gates; no legacy permissive fallback."""
    pid, uid = _unix_peer_credentials(sock)
    return UnixPeerIdentity(pid, uid, _unix_peer_executable(pid))


def earlier_unix_caller(sock: socket.socket | None) -> bool:
    """Keep earlier-version compatibility separate from strict peer authority."""
    try:
        pid, _ = _unix_peer_credentials(sock)
    except OSError:
        return False
    try:
        executable = _unix_peer_executable(pid)
    except OSError:
        return True
    return os.path.basename(executable).removeprefix(".").lower().startswith(("python", "node"))


class WindowsLoopbackHost(ControlIpcHost):
    def __init__(
        self,
        descriptor_path: Optional[Path] = None,
        *,
        socket_factory: Callable[[int, int], socket.socket] = socket.socket,
        max_bind_attempts: int = 3,
        instance_id: Optional[str] = None,
        bearer_token: Optional[str] = None,
    ):
        self.descriptor_path = _absolute_path(descriptor_path or default_descriptor_path())
        self.socket_factory = socket_factory
        self.max_bind_attempts = max(1, max_bind_attempts)
        self.instance_id = instance_id or secrets.token_hex(16)
        self.bearer_token = bearer_token or secrets.token_urlsafe(32)
        _validate_instance_id(self.instance_id)
        _validate_bearer_token(self.bearer_token)

    def bind(self) -> BoundControlIpc:
        for attempt in range(1, self.max_bind_attempts + 1):
            listener = self.socket_factory(socket.AF_INET, socket.SOCK_STREAM)
            try:
                exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
                if exclusive is not None:
                    listener.setsockopt(socket.SOL_SOCKET, exclusive, 1)
                listener.bind(("127.0.0.1", 0))
                listener.listen(2048)
                listener.setblocking(False)
                host, port = listener.getsockname()[:2]
                descriptor = ControlIpcDescriptor(
                    schema_version=CONTROL_IPC_SCHEMA_VERSION,
                    transport="tcp",
                    host=str(host),
                    port=int(port),
                    instance_id=self.instance_id,
                    bearer_token=self.bearer_token,
                )
                validate_descriptor(descriptor.to_dict())
                return BoundControlIpc(
                    listener=listener,
                    transport="tcp",
                    descriptor=descriptor,
                )
            except OSError as exc:
                listener.close()
                if exc.errno == errno.EADDRINUSE and attempt < self.max_bind_attempts:
                    continue
                raise
            except Exception:
                listener.close()
                raise
        raise AssertionError("unreachable")

    def publish(self, bound: BoundControlIpc) -> None:
        descriptor = bound.descriptor
        if (
            bound.transport != "tcp"
            or descriptor is None
            or descriptor.instance_id != self.instance_id
            or not hmac.compare_digest(descriptor.bearer_token, self.bearer_token)
        ):
            raise ValueError("bound endpoint does not belong to this Windows host")
        write_descriptor_atomic(self.descriptor_path, descriptor)

    def cleanup(self, bound: BoundControlIpc) -> None:
        try:
            bound.listener.close()
        except OSError:
            pass
        remove_descriptor_if_owned(
            self.descriptor_path,
            instance_id=self.instance_id,
            bearer_token=self.bearer_token,
        )


def select_control_ipc_host(
    *,
    platform_name: Optional[str] = None,
    socket_path: Optional[Path] = None,
    descriptor_path: Optional[Path] = None,
) -> ControlIpcHost:
    platform_name = platform_name or os.name
    if platform_name == "nt":
        if socket_path is not None:
            raise ValueError("Windows control IPC does not accept a Unix socket path")
        return WindowsLoopbackHost(descriptor_path)
    return PosixUnixSocketHost(socket_path)


def resolve_client_endpoint(
    *,
    platform_name: Optional[str] = None,
    socket_path: Optional[Path] = None,
    descriptor_path: Optional[Path] = None,
) -> ControlIpcClientEndpoint:
    platform_name = platform_name or os.name
    if socket_path is not None or platform_name != "nt":
        target = _absolute_path(socket_path or default_unix_socket_path())
        try:
            pair = unix_control.credentials(str(target)) if os.name == "posix" else None
        except (OSError, ValueError) as exc:
            raise ControlIpcDescriptorError("control IPC descriptor unavailable") from exc
        return ControlIpcClientEndpoint(transport="unix", socket_path=target,
                                        descriptor=UnixControlDescriptor(*pair) if pair else None)
    descriptor = load_descriptor(descriptor_path or default_descriptor_path())
    return ControlIpcClientEndpoint(transport="tcp", descriptor=descriptor)


def validate_descriptor(payload: object) -> ControlIpcDescriptor:
    if not isinstance(payload, dict):
        raise ControlIpcDescriptorError("control IPC descriptor must be a JSON object")
    if frozenset(payload) != _DESCRIPTOR_FIELDS:
        raise ControlIpcDescriptorError("control IPC descriptor fields are invalid")

    schema_version = payload.get("schema_version")
    if type(schema_version) is not int or schema_version != CONTROL_IPC_SCHEMA_VERSION:
        raise ControlIpcDescriptorError("control IPC descriptor schema is unsupported")
    if payload.get("transport") != "tcp":
        raise ControlIpcDescriptorError("control IPC descriptor transport is unsupported")
    if payload.get("host") != "127.0.0.1":
        raise ControlIpcDescriptorError("control IPC descriptor host is not loopback")

    port = payload.get("port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ControlIpcDescriptorError("control IPC descriptor port is invalid")

    instance_id = payload.get("instance_id")
    bearer_token = payload.get("bearer_token")
    _validate_instance_id(instance_id)
    _validate_bearer_token(bearer_token)
    return ControlIpcDescriptor(
        schema_version=schema_version,
        transport="tcp",
        host="127.0.0.1",
        port=port,
        instance_id=instance_id,
        bearer_token=bearer_token,
    )


def load_descriptor(descriptor_path: Path) -> ControlIpcDescriptor:
    target = _absolute_path(descriptor_path)
    try:
        with _descriptor_lock(target, prepare_directory=False):
            return _load_descriptor_unlocked(target)
    except ControlIpcDescriptorError:
        raise
    except OSError as exc:
        raise ControlIpcDescriptorError(f"control IPC descriptor is unavailable at {target}") from exc


def _load_descriptor_unlocked(target: Path) -> ControlIpcDescriptor:
    if target.is_symlink():
        raise ControlIpcDescriptorError(f"control IPC descriptor is a symlink at {target}")

    flags = os.O_RDONLY
    flags |= getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise ControlIpcDescriptorError(f"control IPC descriptor is unavailable at {target}") from exc

    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise ControlIpcDescriptorError(f"control IPC descriptor is not a regular file at {target}")
        if os.name == "nt":
            windows_security().validate_file_descriptor(fd, target)
        if metadata.st_size <= 0 or metadata.st_size > MAX_DESCRIPTOR_BYTES:
            raise ControlIpcDescriptorError(f"control IPC descriptor size is invalid at {target}")
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            raw = stream.read(MAX_DESCRIPTOR_BYTES + 1)
    except (OSError, UnicodeError) as exc:
        raise ControlIpcDescriptorError(f"control IPC descriptor is unreadable at {target}") from exc
    finally:
        if fd >= 0:
            os.close(fd)

    if len(raw.encode("utf-8")) > MAX_DESCRIPTOR_BYTES:
        raise ControlIpcDescriptorError(f"control IPC descriptor size is invalid at {target}")
    try:
        payload = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ControlIpcDescriptorError(f"control IPC descriptor JSON is invalid at {target}") from exc
    return validate_descriptor(payload)


def write_descriptor_atomic(
    descriptor_path: Path,
    descriptor: ControlIpcDescriptor,
) -> None:
    descriptor = validate_descriptor(descriptor.to_dict())
    target = _absolute_path(descriptor_path)
    _ensure_private_directory(target.parent, allow_repair=True)
    payload = (
        json.dumps(
            descriptor.to_dict(),
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n"
    )
    with _descriptor_lock(target, prepare_directory=True):
        if os.name != "nt":
            write_atomic(target, payload)
            return
        fd, temporary = windows_security().create_private_temporary_file(target)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                fd = -1
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            if target.exists():
                if target.is_symlink():
                    raise ControlIpcSecurityError(f"control IPC descriptor security is invalid at {target}")
                windows_security().secure_existing_owned_path(target)
            os.replace(temporary, target)
            windows_security().validate_path(target)
        finally:
            if fd >= 0:
                os.close(fd)
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def remove_descriptor_if_owned(
    descriptor_path: Path,
    *,
    instance_id: str,
    bearer_token: str,
) -> bool:
    target = _absolute_path(descriptor_path)
    try:
        with _descriptor_lock(target, prepare_directory=False):
            try:
                descriptor = _load_descriptor_unlocked(target)
            except ControlIpcDescriptorError:
                return False
            if descriptor.instance_id != instance_id or not hmac.compare_digest(
                descriptor.bearer_token,
                bearer_token,
            ):
                return False
            try:
                target.unlink()
            except FileNotFoundError:
                return False
            return True
    except OSError:
        return False


def response_instance_matches(
    descriptor: ControlIpcDescriptor | UnixControlDescriptor,
    response_instance_id: Optional[str],
) -> bool:
    return bool(response_instance_id) and hmac.compare_digest(
        descriptor.instance_id,
        response_instance_id,
    )


def _validate_instance_id(value: object) -> None:
    if not isinstance(value, str) or unix_control.INSTANCE_ID.fullmatch(value) is None:
        raise ControlIpcDescriptorError("control IPC descriptor instance is invalid")


def _validate_bearer_token(value: object) -> None:
    if not isinstance(value, str) or unix_control.BEARER_TOKEN.fullmatch(value) is None:
        raise ControlIpcDescriptorError("control IPC descriptor credential is invalid")


def _ensure_private_directory(directory: Path, *, allow_repair: bool = False) -> None:
    if os.name == "nt":
        windows_security().ensure_private_directory(directory, allow_repair=allow_repair)
        return
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass


def _absolute_path(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path.expanduser())))


@contextmanager
def _descriptor_lock(
    descriptor_path: Path,
    *,
    prepare_directory: bool,
) -> Iterator[None]:
    lock_path = descriptor_path.with_name(f"{descriptor_path.name}.lock")
    _ensure_private_directory(lock_path.parent, allow_repair=prepare_directory)
    if os.name == "nt":
        fd = windows_security().open_private_lock_file(
            lock_path,
            allow_repair=prepare_directory,
        )
    else:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name != "nt":
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
            os.fsync(fd)
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            os.lseek(fd, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
