from __future__ import annotations

import errno
import json
import logging
import os
import signal
import socket
import stat
import subprocess
import threading
import time
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar

import psutil

from config import paths
from config.atomic_io import write_atomic
from config.json_time import utc_now_iso as _utc_now
from core.os_errors import local_os_errno
from core.process_isolation import (
    KILL_SIGNAL,
    PROCESS_IDENTITY_ENV,
    PersistedProcessIdentity,
    capture_spawned_process_identity,
    fingerprint_process_marker,
    is_valid_worker_fingerprint,
    isolated_subprocess_kwargs,
    new_process_identity_marker,
    process_identity_from_payload,
    reap_marked_processes,
    reap_orphaned_process_tree,
    serialize_process_identity,
    signal_process_tree,
)
from vibe.model_hub_runtime.client import EngineClient, EngineClientError, EngineConnection
from vibe.shutdown_diagnostics import register_shutdown_hook
from vibe.model_hub_runtime.config import (
    expected_model_names,
    image_model_ids,
    image_prefix,
    registered_model_ids,
    render_engine_config,
    write_engine_config,
)
from vibe.model_hub_runtime.environment import engine_subprocess_environment
from vibe.model_hub_runtime.installer import EngineRuntimeManager
from config.paths import get_state_dir
from vibe.model_hub_runtime.native_responses_projection import NativeRoute, eligible_source
from vibe.model_hub_runtime.state import (
    EngineCredentialHelperUnavailableError,
    EngineStateError,
    EngineStateStore,
    SourceRecord,
)


logger = logging.getLogger(__name__)
_T = TypeVar("_T")


# False takes long conversations back to ordinary HTTP for everybody, in this one place.
SEND_ONLY_WHAT_IS_NEW = True

MODEL_HUB_STARTUP_TIMEOUT_SECONDS = 30.0
MODEL_HUB_CONFIG_RELOAD_TIMEOUT_SECONDS = 5.0
# Soft Go runtime heap limit for the managed cli-proxy-api daemon so idle
# buffers return to the OS instead of growing unboundedly across multi-hour
# sessions. Operators may override or disable ("off") via GOMEMLIMIT.
MODEL_HUB_DEFAULT_GOMEMLIMIT = "1GiB"
# How long a passed full health check vouches for a running engine. Within it a
# call checks only that the process is alive. The full check (two management
# round trips, tens of milliseconds, which a request holds the adapter's routing
# lock across) runs at start and once this expires. A failed one is not
# remembered: every call checks again, and a request restarts the engine, unless
# the engine refused Avibe's credentials (``EngineConfigLostError``).
MODEL_HUB_HEALTH_TTL_SECONDS = 30.0
# What an engine-local endpoint answers when its config is not Avibe's: a
# credential it does not hold (401, 403), or management routes it no longer
# serves because its config has no management secret at all (404).
_CONFIG_DISOWNED_STATUSES = frozenset({401, 403, 404})
_STARTUP_POLL_INTERVAL_SECONDS = 0.05
# Durable identity of the engine this state root last spawned. A service that
# dies without running ``atexit`` (SIGKILL, crash, forced restart) leaves its
# isolated engine group running; the next start reaps it by identity. The marker
# is recorded before the spawn, so an engine is findable before its pid is known.
_ENGINE_PROCESS_RECORD = "engine-process.json"


def _possible_engine(process: psutil.Process) -> bool:
    """Negative OS evidence only. An image/name never authorizes a signal."""
    try:
        if hasattr(os, 'getuid'):
            uid = process.uids()
            if os.getuid() not in (uid.real, uid.effective, uid.saved):
                return False
        elif process.username() != psutil.Process(os.getpid()).username():
            return False
    except (psutil.NoSuchProcess, ProcessLookupError):
        return False
    except (psutil.Error, OSError):
        pass
    try:
        native = process._proc  # native image, not an argv[0] fallback
        try:
            image = native.exe()
        except (PermissionError, psutil.AccessDenied):
            image = None
        name = os.path.basename(image.removesuffix(' (deleted)')) if image else native.name()
    except (psutil.NoSuchProcess, ProcessLookupError):
        return False
    except (AttributeError, psutil.Error, OSError, NotImplementedError):
        return True
    return not name or name.casefold() in {'cli-proxy-api', 'cli-proxy-api.exe'}


@dataclass(frozen=True)
class _EngineRecord:
    worker_fingerprint: str
    identity: PersistedProcessIdentity | None = None


@dataclass(frozen=True)
class RegistryBindings:
    """Address book for one applied configuration, not the next one staged on disk."""

    connection: EngineConnection
    sources: tuple[tuple[str, str], ...]

    @classmethod
    def from_sources(cls, connection: EngineConnection, sources: list[SourceRecord]) -> RegistryBindings:
        return cls(connection, tuple((s.source_id, s.prefix) for s in sources if s.protocol != "search"))

    def read(self, timeout: float) -> dict[str, frozenset[str]] | None:
        by_prefix = {prefix: source_id for source_id, prefix in self.sources}
        models: dict[str, set[str]] = {source_id: set() for source_id, _ in self.sources}
        if len(by_prefix) != len(self.sources) or len(models) != len(self.sources) or "" in by_prefix:
            return None  # No unique attribution.
        for routed_id in EngineClient(self.connection).list_model_ids(timeout=timeout):
            prefix, sep, model = routed_id.partition("/")
            if sep and prefix in by_prefix:
                # A nested known address is not a usable raw model name. Do
                # not leak it or silently claim the singly-addressed route.
                if not model or model.partition("/")[0] in by_prefix:
                    return None
                models[by_prefix[prefix]].add(model)
        return {source_id: frozenset(ids) for source_id, ids in models.items()}


class EngineUnavailableError(RuntimeError):
    """The Hub path is unavailable; callers may use explicitly configured Direct mode."""

    def __init__(
        self,
        error_key: str,
        *,
        reason: str | None = None,
        os_errno: int | None = None,
        download_failure_cause: str | None = None,
    ) -> None:
        super().__init__(error_key)
        self.error_key = error_key
        self.reason = reason
        self.os_errno = os_errno
        self.download_failure_cause = download_failure_cause
        self.direct_mode_available = True


class EngineConfigLostError(EngineUnavailableError):
    """The running engine no longer runs the config Avibe launched it with.

    Its port, gateway key and management secret come only from the config Avibe
    rendered, so one of its own endpoints refusing them, or the still-running
    process refusing connections on that port, proves it lost that config. That
    is a broken invariant, not a transient failure: the owner of admissions
    restores it by admitting no new work, letting the streams the engine still
    serves end, and then calling ``restart_lost_engine``.
    """

    def __init__(self) -> None:
        super().__init__("models.engine.health_failed", reason="engine_config_lost")


def _lists_a_model(listing: dict[str, Any]) -> bool:
    """Whether a grant's listing holds a model the discovery reader (``adapter._discovered_models``) reads as one."""

    models = listing.get("models")
    return isinstance(models, list) and any(
        isinstance(value := (item.get("id") or item.get("alias") or item.get("name")) if isinstance(item, dict) else item, str)
        and bool(value)
        for item in models
    )


class EngineSupervisor:
    """Start-on-demand supervisor for one loopback-only Model Hub engine."""

    def __init__(
        self,
        *,
        installer: EngineRuntimeManager | Any | None = None,
        state_store: EngineStateStore | None = None,
        startup_timeout: float = MODEL_HUB_STARTUP_TIMEOUT_SECONDS,
        process_factory: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
        port_allocator: Callable[[], int] | None = None,
    ) -> None:
        self.installer = installer or EngineRuntimeManager()
        self.state_store = state_store or EngineStateStore(paths.get_runtime_dir() / "model-hub" / "state")
        self.startup_timeout = startup_timeout
        self._process_factory = process_factory
        self._port_allocator = port_allocator or _allocate_loopback_port
        self._lock = threading.RLock()
        self._route_is_read = False  # Whoever holds the lock just now only looks a request's route up.
        self._process: subprocess.Popen[bytes] | None = None
        self._connection: EngineConnection | None = None
        self._last_check: str | None = None
        self._start_attempted = False
        self._health_failure_signature: tuple[str, str, int | None] | None = None
        self._health_os_errno: int | None = None
        # Monotonic time of the last full health check the running engine passed.
        self._verified_at: float | None = None
        self._record_os_errno: int | None = None
        self._config_generation = 0
        self._registry_bindings: RegistryBindings | None = None
        self._native_launch = ""
        self._config_loss_reported = False
        # Whether this engine process has answered a health check: before its
        # first answer a refused connection is a start still binding its port.
        self._engine_answered = False
        self.lifecycle = None
        self._generation = None
        self._instance = None
        self._published_release: str | None = None
        if isinstance(self.installer, EngineRuntimeManager) and self.installer.lifecycle_enabled:
            from vibe.model_hub_runtime.lifecycle import EngineLifecycle

            EngineLifecycle(self.installer, self)

    def ensure_running(self) -> EngineConnection:
        # The owner acquires the mutation fence BEFORE this supervisor lock.
        # No recovery, download or cross-process lock wait happens under it.
        if self.lifecycle is not None and not self.lifecycle.starting:
            try:
                return self.lifecycle.ensure_running()
            except (EngineUnavailableError, EngineCredentialHelperUnavailableError):
                raise
            except Exception as exc:
                raise EngineUnavailableError("models.engine.install_failed", reason=str(exc)) from exc
        with self._lock:
            if self._is_running_locked():
                if self._healthy_locked():
                    assert self._connection is not None
                    return self._connection
                lost = self._health_shows_config_lost_locked()
                if lost is not None:
                    # Stopping it here would cut the streams it still serves.
                    raise lost
            self._stop_locked()
            return self._start_locked()

    def recheck_engine(self) -> None:
        """Make the next call check the running engine instead of trusting its last passed check."""
        with self._lock:
            self._verified_at = None

    def restart_lost_engine(self) -> None:
        """Restart an engine that lost its configuration, from the config Avibe renders.

        The caller has drained it: no new work is admitted and its streams have
        ended. The engine is checked again first, so a second caller that waited
        out the same drain finds it answering and leaves it. A restart whose
        engine still refuses the credentials fails its start like any other, and
        is not retried here.
        """
        if self.lifecycle is not None and not self.lifecycle.starting:
            return self.lifecycle.restart_running(only_lost=True)
        with self._lock:
            if not self._is_running_locked() or self._connection is None:
                return
            if self._check_health_locked(EngineClient(self._connection, timeout=1.0)):
                self._verified_at = time.monotonic()
                return
            self._stop_locked()
            self._start_locked()

    def _disowns_config_locked(self, http_status: int | None, os_errno: int | None) -> bool:
        """Whether one answer of the running engine proves it no longer runs Avibe's config.

        It answers Avibe's own credentials or management route as one it does not
        hold, or the process is alive yet refuses connections on the port Avibe
        gave it, after it once answered there: before that it is still starting.
        A timeout or a server error proves neither.
        """

        if http_status in _CONFIG_DISOWNED_STATUSES:
            return True
        return (
            http_status is None and os_errno == errno.ECONNREFUSED
            and self._engine_answered and self._is_running_locked()
        )

    def _health_shows_config_lost_locked(self) -> EngineConfigLostError | None:
        """The loss the last failed health check proved, if it proved one."""

        failure = self._health_failure_signature
        if failure is None or not self._disowns_config_locked(failure[2], self._health_os_errno):
            return None
        return self._config_lost_locked(failure[0], failure[2], self._health_os_errno)

    def _require_launch_config_locked(self) -> None:
        """Check the engine and raise if it no longer runs Avibe's config; a check that proves nothing passes."""

        assert self._connection is not None
        if self._check_health_locked(EngineClient(self._connection, timeout=1.0)):
            return
        lost = self._health_shows_config_lost_locked()
        if lost is not None:
            raise lost

    def _config_lost_locked(
        self, endpoint: str, http_status: int | None, os_errno: int | None = None,
    ) -> EngineConfigLostError:
        # Nothing it answered vouches for it any more, so the next call checks it.
        self._registry_bindings = None
        self._verified_at = None
        if not self._config_loss_reported:
            self._config_loss_reported = True
            assert self._connection is not None
            logger.warning(
                "Model Hub engine lost its configuration endpoint=%s http_status=%s os_errno=%s port=%s",
                endpoint, http_status, os_errno, self._connection.base_url.rsplit(":", 1)[1],
            )
        return EngineConfigLostError()

    def stop(self) -> None:
        """Shutdown stop: an unconfirmed survivor stays recorded for the next start."""
        with self._lock:
            if not self._stop_locked():
                logger.warning("Model Hub engine exit unconfirmed at shutdown; left recorded")

    def disable(self) -> None:
        """Stop the managed engine and restore explicit lazy-start idleness."""
        with self._lock:
            self._require_stopped_locked()
            self._start_attempted = False

    def restart_if_running(self) -> None:
        if self.lifecycle is not None and not self.lifecycle.starting:
            return self.lifecycle.restart_running()
        with self._lock:
            if not self._is_running_locked():
                # Not running here, but a previous service may have left an engine
                # serving the old config: a refresh must not succeed beside it.
                self._require_no_untracked_engine_locked()
                return
            self._stop_locked()
            self._start_locked()

    def with_engine_excluded(self, operation: Callable[[EngineClient | None], _T]) -> _T:
        """Run ``operation`` while no engine can start, and return its result.

        For removing material an engine may hold (an OAuth grant). ``operation``
        gets the running engine's client, or ``None`` once no engine a previous
        service left running remains (raising if that cannot be confirmed). The
        lifecycle lock is held throughout, so no request can start an engine that
        loads the material between this check and its removal.
        """
        with self._lock:
            if self._is_running_locked() and self._connection is not None:
                return operation(EngineClient(self._connection))
            self._require_no_untracked_engine_locked()
            return operation(None)

    def _require_no_untracked_engine_locked(self) -> None:
        if not self._reap_recorded_engines_locked():
            raise EngineUnavailableError(
                "models.engine.stop_unconfirmed", reason="previous_engine_alive",
                os_errno=self._record_os_errno,
            )

    def reload_config_if_running(self, previous_sources: list[SourceRecord] | None = None) -> None:
        """Hot-apply the current source projection to a live engine.

        CPA reloads its config file on change, so a Source or model-list save
        never restarts the process and never waits for in-flight streams. The
        management PUT is used because CPA does not observe an atomic rename of
        the watched file. A stopped engine renders the projection at next start.
        """
        with self._lock:
            if not self._is_running_locked() or self._connection is None:
                # A previous service may have left an engine serving the old
                # projection: a save must not succeed beside it.
                self._require_no_untracked_engine_locked()
                return
            self._reload_locked(previous_sources)

    def _reload_locked(self, previous_sources: list[SourceRecord] | None) -> None:
        assert self._connection is not None
        connection = self._connection
        sources = self.state_store.list_sources()
        generation = self._next_generation_locked()
        left_out: set[str] = set()
        text = self._render_config_locked(int(connection.base_url.rsplit(":", 1)[1]), sources, generation, left_out)
        sources = [source for source in sources if source.credential_ref not in left_out]
        client = EngineClient(connection, timeout=MODEL_HUB_CONFIG_RELOAD_TIMEOUT_SECONDS)
        try:
            client.put_config_yaml(text)
        except EngineClientError as exc:
            if self._disowns_config_locked(exc.status_code, local_os_errno(exc)):
                raise self._config_lost_locked(
                    "/v0/management/config.yaml", exc.status_code, local_os_errno(exc),
                ) from exc
            if exc.status_code is not None:
                raise EngineUnavailableError("models.engine.health_failed") from exc
            if not self._is_running_locked():
                # An exited engine holds no stream; a start renders the
                # current projection.
                self._stop_locked()
                # A config save is not fresh-start authorization. The next
                # demand passes through the owner outside this lock; it keeps
                # the committed generation rather than resolving a candidate.
                if self.lifecycle is None:
                    self._start_locked()
                return
            # A lost acknowledgment may still have applied, and a stalled
            # management path does not prove live streams dead. The
            # generation check decides; the process is never killed here.
        else:
            # The engine's watcher reads the file it just wrote, and has applied
            # a torn read of it as its defaults while answering this very PUT
            # (#2686). Checking now finds that instead of waiting the reload out.
            self._require_launch_config_locked()
        expected = expected_model_names(sources, self.state_store, generation)
        stale = self._previous_model_names(previous_sources or (), generation, left_out) - set(expected)
        self._await_models_locked(client, expected, stale)
        self._registry_bindings = RegistryBindings.from_sources(connection, sources)
        self.state_store.unreadable = frozenset(left_out)
        self._last_check = _utc_now()

    def mark_unreadable_while_stopped(self, refs: frozenset[str]) -> bool:
        """Shorten the left-out set unless an engine runs without them; the next start renders every credential."""
        with self._lock:
            if self._is_running_locked():
                return False
            self.state_store.unreadable = refs
            return True

    def _previous_model_names(
        self, previous_sources: Iterable[SourceRecord], generation: str, left_out: set[str],
    ) -> frozenset[str]:
        """The routed names the previous projection registered, so the reload can await their removal.

        Replacing a Source's key is how the user recovers a credential document
        that no longer parses, so the reload must not depend on reading it.
        Such a Source's names come from its projection record instead, the
        names the rendered YAML registered for it, so a reload that removes it
        still waits for them to leave, whether or not the engine acknowledged
        the write. A replacement keeps the prefix and model ids, so those names
        stay expected and are never awaited as stale. A Source the render left out is
        awaited the same way; a grant never is, since the engine lists its models from
        its own file. Every other reader still refuses the document.
        """

        names: set[str] = set()
        for source in previous_sources:
            unreadable = source.credential_ref in left_out
            try:
                names.update(expected_model_names(() if unreadable else (source,), self.state_store, generation))
            except EngineStateError as exc:
                logger.warning(
                    "Model Hub reload cannot read the previous credential of source=%s error=%s; "
                    "its removal is awaited by the names its projection routes",
                    source.source_id,
                    type(exc.__cause__).__name__ if exc.__cause__ is not None else "NonObjectDocument",
                )
                unreadable = True
            if unreadable and not source.allowed_origins:
                names.update(f"{source.prefix}/{model}" for model in registered_model_ids(source))
                names.update(f"{image_prefix(source)}/{model}" for model in image_model_ids(source))
        return frozenset(names)

    def _await_models_locked(
        self,
        client: EngineClient,
        expected: dict[str, str],
        stale: frozenset[str],
    ) -> None:
        # CPA applies the written file asynchronously (debounced watcher). Its
        # model listing carrying this generation's display names is the first
        # observable point at which the new projection admits, including a
        # save that leaves every routed ID unchanged. A save that removes
        # models waits for them to leave. With no API-key model before or
        # after, the projection routes nothing either way, so there is nothing
        # to confirm; CPA validated these exact bytes before acknowledging the
        # PUT, and its watcher reloads the same file.
        deadline = time.monotonic() + MODEL_HUB_CONFIG_RELOAD_TIMEOUT_SECONDS
        while True:
            os_errno = None
            try:
                listed = client.list_model_names(timeout=1.0)
            except EngineClientError as exc:
                if self._disowns_config_locked(exc.status_code, local_os_errno(exc)):
                    # The applied file was not the one written: waiting cannot help.
                    raise self._config_lost_locked("/v1/models", exc.status_code, local_os_errno(exc)) from exc
                listed = None
                os_errno = local_os_errno(exc)
            if (
                listed is not None
                and all(listed.get(model) == name for model, name in expected.items())
                and not stale & listed.keys()
            ):
                return
            if time.monotonic() >= deadline:
                # An engine on its defaults may still list models to anyone; its
                # management route shows what its listing cannot.
                self._require_launch_config_locked()
                raise EngineUnavailableError("models.engine.health_failed", os_errno=os_errno)
            time.sleep(_STARTUP_POLL_INTERVAL_SECONDS)

    def registry_bindings(self) -> RegistryBindings | None:
        """A busy lifecycle is unknown. Never hold this lock over listing I/O."""
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if self.lifecycle is not None and (not self.lifecycle.recovered or not self.lifecycle._ready):
                return None
            return self._registry_bindings if self._is_running_locked() else None
        finally:
            self._lock.release()

    def _next_generation_locked(self) -> str:
        self._registry_bindings = None
        self._config_generation += 1
        return str(self._config_generation)

    def _render_config_locked(self, port: int, sources: list[SourceRecord], generation: str, left_out: set[str]) -> str:
        if self._instance is None:
            raise EngineUnavailableError("models.engine.start_failed", reason="engine_running_identity_unknown")
        managed, _binary, instance_dir, runtime_secrets = self._instance
        return render_engine_config(
            instance_dir / "config.yaml",
            host="127.0.0.1",
            port=port,
            auth_dir=self.state_store.auth_dir,
            runtime_secrets=runtime_secrets,
            sources=sources,
            state_store=self.state_store,
            generation=generation,
            engine_version=managed.get("version"),
            native_responses=self.native_responses_enabled,
            antigravity_content_profile=antigravity_content_profile_enabled(),
            left_out=left_out,
        )

    @property
    def native_responses_enabled(self) -> bool:
        if not SEND_ONLY_WHAT_IS_NEW:
            return False
        # Require the actual managed engine generation. No version or manifest grants support.
        # An older one may serve; what this road asks of an engine is this Avibe's own.
        generation = self._generation
        if generation is None or not generation.manifest_sha256:
            return False
        return self.lifecycle is None or not self.lifecycle.is_older(generation.asset_release_tag)

    def native_route_current(self, route: NativeRoute) -> bool | None:
        """Non-waiting generation fence for the event-loop handoff after an off-thread snapshot.

        Lifecycle work owns this lock while replacing the launch/config: ``None``, which is no answer.
        Another request that looks its own route up holds it too, and nothing changes under it. Never
        wait on it here.
        """
        def current():
            return (self._connection is route.connection and self._is_running_locked()
                    and self._generation is not None and self._generation.runtime_version == route.engine_version
                    and route.launch == f"{self._native_launch}:{self._config_generation}")

        if not self._lock.acquire(blocking=False):
            return current() if self._route_is_read else None
        try:
            return current()
        finally:
            self._lock.release()

    def native_route(self, source_id: str, model: str) -> NativeRoute | None:
        """Snapshot only: do not start or probe an old/stopped engine to discover capability.

        Never call it from lifecycle work. That holds this re-entrant lock too, and ``native_route_current``
        would take its half-done change for the engine that serves.
        """
        with self._lock:
            self._route_is_read = True
            try:
                return self._native_route_locked(source_id, model)
            finally:
                self._route_is_read = False

    def _native_route_locked(self, source_id: str, model: str) -> NativeRoute | None:
        if not self.native_responses_enabled or not self._native_launch or not self._is_running_locked() or self._connection is None:
            return None
        source = self.state_store.get_source(source_id)
        if source is None or not eligible_source(source):
            return None
        if (model not in (*source.model_ids, *source.route_model_ids)
                or self.state_store.credential_metadata(source.credential_ref).get("kind") != "api_key"):
            return None
        version = self._generation.runtime_version if self._generation is not None else None
        if not isinstance(version, str) or not version.strip() or version != version.strip():
            return None  # No disk/version guess for a managed launch we cannot name.
        return NativeRoute(source.source_id, source.credential_ref, source.prefix, model,
                           f"{self._native_launch}:{self._config_generation}", version, self._connection)

    def _prepare_instance_locked(self):
        if self.lifecycle is not None:
            self._generation, managed = self.lifecycle.startable()
        else:
            managed = self.installer.status()
        # Status owns one coherent inspection snapshot, including its failure.
        # A second resolve could fail for a different reason or replace errno.
        binary = Path(managed["path"]) if managed.get("path") else None
        if binary is None:
            reason = str(managed.get("reason") or "engine_not_installed")
            raise EngineUnavailableError(
                "models.engine.install_failed",
                reason=reason,
                os_errno=managed.get("os_errno"),
                download_failure_cause=managed.get("download_failure_cause"),
            )
        install_id = Path(str(managed.get("install_dir") or binary.parent)).name
        instance_dir, runtime_secrets = self.state_store.prepare_instance(install_id)
        return managed, binary, instance_dir, runtime_secrets

    def note_installation_settled(self) -> None:
        """Expose a newly verified binary as lazy-started, not previously down."""
        with self._lock:
            if not self._is_running_locked():
                self._start_attempted = False

    def invalidate_configs(self) -> None:
        """Remove secret-bearing configs without restarting a live engine.

        A revoked credential is already unbound, so a live engine drops it by
        hot-reloading the current projection, which also rewrites its config
        without the secret; streams keep running. An unverifiable reload
        raises instead of restarting, so the caller keeps the revocation
        pending and retries it rather than truncating active streams.
        """
        with self._lock:
            if self._is_running_locked() and self._connection is not None:
                if self._instance is None:
                    raise EngineUnavailableError("models.engine.start_failed", reason="engine_running_identity_unknown")
                _managed, _binary, instance_dir, _secrets = self._instance
                self.state_store.clear_runtime_configs(keep=instance_dir)
                self._reload_locked(None)
                return
            # With no local handle this still reaps a recorded engine a previous
            # service left running with the credential being revoked, and
            # revocation must not proceed while that engine may still hold it.
            self._require_stopped_locked()

    def status(self) -> dict[str, Any]:
        with self._lock:
            lifecycle_status = self.lifecycle.status() if self.lifecycle is not None else None
            # A live lifecycle-owned process was verified synchronously before
            # spawn. Report that exact launch, not a later disk inspection:
            # provenance publication can briefly obstruct reads on Windows,
            # and changed files cannot relabel the process already running.
            # The owner exposes running only after recovery/commit settlement;
            # stop/exit drops this snapshot and fresh starts still re-verify.
            launched = (
                self._instance[0]
                if lifecycle_status and lifecycle_status.get("running") is not None and self._instance is not None
                else None
            )
            managed = launched if launched is not None else self.installer.status()
            installed = bool(managed.get("installed"))
            install_state_reader = getattr(self.installer, "install_state", None)
            install_state = install_state_reader() if callable(install_state_reader) else None
            listening = None
            if self._is_running_locked() and self._connection is not None:
                parsed_port = int(self._connection.base_url.rsplit(":", 1)[1])
                listening = {"host": "127.0.0.1", "port": parsed_port}
                health = "ok" if self._healthy_locked() else "degraded"
            elif install_state and install_state.get("state") == "installing":
                health = "installing"
            elif (
                not installed
                and install_state
                and install_state.get("state") == "not_installed"
            ):
                health = "not_installed"
            elif installed:
                health = "down" if self._start_attempted else "not_started"
            else:
                # A missing or unverifiable binary remains installable even
                # after an earlier start attempt exposed its absence.
                health = "not_installed"
            host_platform_reader = getattr(self.installer, "host_platform", None)
            host_platform = (
                host_platform_reader()
                if callable(host_platform_reader)
                else str(managed.get("platform") or "")
            )
            if lifecycle_status and (not self.lifecycle._ready or not self.lifecycle.recovered):
                listening = None  # never publish a provisional listener
                if health not in {"installing", "not_installed"}:
                    health = "down"
            download_progress_reader = getattr(self.installer, "download_progress", None)
            download_progress = (
                download_progress_reader()
                if not installed and callable(download_progress_reader)
                else None
            )
            error_reason: str | None = None
            download_failure_cause: str | None = None
            if health == "not_installed":
                candidate_reason = (
                    install_state.get("reason")
                    if install_state and isinstance(install_state.get("reason"), str)
                    else managed.get("reason")
                )
                if isinstance(candidate_reason, str) and candidate_reason:
                    error_reason = candidate_reason
                candidate_cause = managed.get("download_failure_cause")
                if isinstance(candidate_cause, str) and candidate_cause in {"offline", "disk_full", "other"}:
                    download_failure_cause = candidate_cause
            return {
                "host_platform": host_platform,
                "manifest": deepcopy(launched["contract_manifest"]) if launched is not None else self.installer.contract_manifest(),
                "engine_lifecycle": lifecycle_status,
                "committed_release": ((lifecycle_status or managed.get("engine_lifecycle") or {}).get("committed") or {}).get("asset_release_tag"),
                "running_release": (
                    self.lifecycle.running_release if self.lifecycle and self.lifecycle._ready and self.lifecycle.recovered and self._is_running_locked()
                    else self._published_release if self.lifecycle is None and self._is_running_locked() else None
                ),
                "status": {
                    "installed_version": (
                        managed.get("version")
                        if installed and health != "installing"
                        else None
                    ),
                    "verified": installed and health != "installing",
                    "listening": listening,
                    "health": health,
                    "last_check": self._last_check,
                    "error_key": (
                        install_state.get("error_key")
                        if health == "not_installed" and install_state
                        else None
                    ),
                    "error_reason": error_reason,
                    "download_failure_cause": download_failure_cause,
                    "download_progress": download_progress,
                },
            }

    def client(self) -> EngineClient:
        return EngineClient(self.ensure_running())

    def client_if_running(self) -> EngineClient | None:
        """Return a client for the current process without starting or repairing it."""
        with self._lock:
            if self.lifecycle is not None and (not self.lifecycle.recovered or not self.lifecycle._ready):
                return None
            if not self._is_running_locked() or self._connection is None:
                return None
            return EngineClient(self._connection)

    def _start_locked(self) -> EngineConnection:
        return self._start_once_locked(allow_kv_retry=True)

    def _start_once_locked(self, *, allow_kv_retry: bool) -> EngineConnection:
        self._start_attempted = True
        # A survivor shares the watched OAuth auth dir, whose grants the engine
        # rotates in place; a second engine beside it is never safe. Each later
        # start retries the reap, so this clears once the survivor is confirmed gone.
        if not self._reap_recorded_engines_locked():
            raise EngineUnavailableError(
                "models.engine.start_failed", reason="previous_engine_alive",
                os_errno=self._record_os_errno,
            )
        managed, binary, instance_dir, runtime_secrets = self._prepare_instance_locked()
        self.state_store.quarantine_corrupt_kv_store()
        self._instance = (managed, binary, instance_dir, runtime_secrets)
        port = self._port_allocator()
        config_path = instance_dir / "config.yaml"
        connection = EngineConnection(
            base_url=f"http://127.0.0.1:{port}",
            management_key=runtime_secrets.management_key,
            gateway_token=runtime_secrets.gateway_token,
        )
        marker = new_process_identity_marker()
        environment = engine_subprocess_environment()
        environment[PROCESS_IDENTITY_ENV] = marker
        gomemlimit = (
            (environment.get("GOMEMLIMIT") or "").strip()
            or (os.environ.get("GOMEMLIMIT") or "").strip()
            or MODEL_HUB_DEFAULT_GOMEMLIMIT
        )
        environment["GOMEMLIMIT"] = gomemlimit
        launch = _EngineRecord(fingerprint_process_marker(marker))
        if self.lifecycle is not None:
            self.lifecycle.before_launch(launch.worker_fingerprint)
        if not self._store_engine_records_locked([launch]):
            # A launch no record names would become a permanent orphan if this
            # service died, so it never runs untracked.
            raise EngineUnavailableError(
                "models.engine.start_failed", reason="engine_untracked",
                os_errno=self._record_os_errno,
            )
        try:
            sources = self.state_store.list_sources()
            left_out: set[str] = set()
            write_engine_config(
                config_path, host="127.0.0.1", port=port, auth_dir=self.state_store.auth_dir,
                runtime_secrets=runtime_secrets, sources=sources, state_store=self.state_store,
                generation=self._next_generation_locked(), engine_version=managed.get("version"),
                native_responses=self.native_responses_enabled,
                antigravity_content_profile=antigravity_content_profile_enabled(), left_out=left_out,
            )
            sources = [source for source in sources if source.credential_ref not in left_out]
        except BaseException:
            self._store_engine_records_locked([])
            raise
        try:
            process = self._process_factory(
                [str(binary), "-config", str(config_path)],
                cwd=instance_dir,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                umask=0o077,
                **isolated_subprocess_kwargs(console=False),
            )
        except (OSError, ValueError) as exc:
            # No process was created, so nothing can carry this marker: retire the
            # launch record directly instead of scanning for a tree that never was.
            config_path.unlink(missing_ok=True)
            if not self._store_engine_records_locked([]):
                raise EngineUnavailableError(
                    "models.engine.start_failed", reason="engine_untracked",
                    os_errno=self._record_os_errno,
                ) from exc
            raise EngineUnavailableError("models.engine.start_failed") from exc
        self._process = process
        self._connection = connection
        self._native_launch = launch.worker_fingerprint
        if not self._record_engine_locked(process, marker):
            # The marker-only launch record still names the tree, so the stop below
            # confirms every process it forked is gone before the record retires.
            os_errno = self._record_os_errno
            self._stop_locked()
            raise EngineUnavailableError(
                "models.engine.start_failed", reason="engine_untracked", os_errno=os_errno,
            )
        started_at = time.monotonic()
        deadline = started_at + self.startup_timeout
        exit_code: int | None = None
        while True:
            exit_code = process.poll()
            if exit_code is not None:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            client = EngineClient(connection, timeout=min(1.0, remaining / 2))
            if self._check_health_locked(client):
                try:
                    self.state_store.audit_auth_permissions()
                except Exception as exc:
                    self._stop_locked()
                    raise EngineUnavailableError("models.engine.unsafe_permissions") from exc
                # It has answered: a refusal from here on, the grant wait's included, is a lost listener (#2826).
                self._engine_answered = True
                if not self._oauth_grants_listed_locked(connection) or process.poll() is not None:
                    time.sleep(min(_STARTUP_POLL_INTERVAL_SECONDS, max(0.0, deadline - time.monotonic())))
                    continue
                ready_at = time.monotonic()
                connection = replace(connection, ready_at=ready_at)
                self._connection = connection
                self._last_check = _utc_now()
                self._verified_at = ready_at
                logger.info(
                    "Model Hub engine startup outcome=ready managed_version=%s "
                    "elapsed_seconds=%.3f child_output_retained=false",
                    managed.get("version"),
                    ready_at - started_at,
                )
                if self.lifecycle is None and isinstance(self.installer, EngineRuntimeManager):
                    manifest = self.installer._load_manifest(allow_network=False)
                    tag = manifest.payload.get("asset_release_tag") if manifest else None
                    self._published_release = tag if isinstance(tag, str) else None
                self._registry_bindings = RegistryBindings.from_sources(connection, sources)
                self.state_store.unreadable = frozenset(left_out)
                return connection
            time.sleep(min(_STARTUP_POLL_INTERVAL_SECONDS, max(0.0, deadline - time.monotonic())))
        os_errno = self._health_os_errno if exit_code is None else None
        answered = self._engine_answered
        stopped = self._stop_locked()
        logger.warning(
            "Model Hub engine startup outcome=%s managed_version=%s exit_code=%s "
            "elapsed_seconds=%.3f readiness_budget_seconds=%.3f "
            "child_output_retained=false",
            "process_exit" if exit_code is not None else "timeout",
            managed.get("version"),
            exit_code,
            time.monotonic() - started_at,
            self.startup_timeout,
        )
        # Go runtime panics (including bbolt's FastCheck panic on torn interior pages)
        # exit with code 2; ordinary config/port/auth errors exit 1 and signals are negative.
        if allow_kv_retry and exit_code == 2 and not answered and stopped:
            quarantined = self.state_store.quarantine_corrupt_kv_store(force=True)
            if quarantined is not None:
                logger.warning(
                    "Model Hub engine panicked before readiness (exit_code=%s); "
                    "quarantined kv.db to %s and retrying startup once",
                    exit_code,
                    quarantined.name,
                )
                return self._start_once_locked(allow_kv_retry=False)
        raise EngineUnavailableError("models.engine.health_failed", os_errno=os_errno)

    def _oauth_grants_listed_locked(self, connection: EngineConnection) -> bool:
        """Wait, bounded, until a started engine lists a model for each OAuth grant it loaded.

        CPA answers before its watcher has registered the auth directory's
        grants, and until then lists each with no model and routes none of its
        models: a refresh or turn in that window finds a grant that offers
        nothing (#2756). API-key Sources are registered before it answers.

        The wait has exactly two outcomes:

        * Not ready (False): the engine refused a listing as a credential or
          route it does not hold, or stopped listening after it answered its
          health check (``_disowns_config_locked``). The caller also
          treats an engine that exited as not ready. Either way the start fails
          like any start that never becomes ready.
        * Ready (True): every loaded grant lists a model the discovery reader
          can read, or the reload bound expired, after one log line naming why.
          Grants left unlisted, and listings that failed any other way or
          answered malformed, are a degraded listing, not a failed engine.

        The bound is that watcher's reload bound. It always runs in full after
        the health check, and covers every request in the wait.
        """

        client = EngineClient(connection)
        deadline = time.monotonic() + MODEL_HUB_CONFIG_RELOAD_TIMEOUT_SECONDS
        failure: str | None = None

        def listing(path: str, query: dict[str, str] | None = None) -> dict[str, Any] | None:
            nonlocal failure
            try:
                return client.management_request(
                    "GET", path, query=query, timeout=min(1.0, max(0.01, deadline - time.monotonic())),
                )
            except EngineClientError as exc:
                if self._disowns_config_locked(exc.status_code, local_os_errno(exc)):
                    raise
                # The request the deadline cut short times out whatever the engine does: an answer says more.
                if failure is None or exc.error_type != "TimeoutError":
                    failure = str(exc.status_code or exc.error_type)
                return None

        pending: list[str] | None = None
        try:
            while deadline - time.monotonic() > 0:
                if pending is None and (inventory := listing("/auth-files")) is not None:
                    files = inventory.get("files")
                    if isinstance(files, list):
                        pending = sorted(
                            item["name"] for item in files
                            if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]
                            and item.get("disabled") is not True
                        )
                    else:
                        failure = "malformed_inventory"
                listed = set()
                for name in pending or ():
                    if deadline - time.monotonic() <= 0:
                        break
                    models = listing("/auth-files/models", {"name": name})
                    if models is not None and _lists_a_model(models):
                        listed.add(name)
                    elif models is not None and models.get("models") != []:
                        # An empty list is a grant with no model yet; anything else is not a listing.
                        failure = "malformed_listing"
                if pending is not None:
                    pending = [name for name in pending if name not in listed]
                    if not pending:
                        return True
                time.sleep(min(_STARTUP_POLL_INTERVAL_SECONDS, max(0.0, deadline - time.monotonic())))
        except EngineClientError:
            return False
        logger.warning(
            "Model Hub engine startup: OAuth grant listing degraded after %.1fs: "
            "inventory_read=%s grants_without_models=%d failure=%s",
            MODEL_HUB_CONFIG_RELOAD_TIMEOUT_SECONDS, pending is not None, len(pending or ()), failure,
        )
        return True

    def _healthy_locked(self) -> bool:
        if not self._is_running_locked() or self._connection is None:
            return False
        verified_at = self._verified_at
        if verified_at is not None and time.monotonic() - verified_at < MODEL_HUB_HEALTH_TTL_SECONDS:
            return True
        healthy = self._check_health_locked(EngineClient(self._connection, timeout=1.0))
        self._verified_at = time.monotonic() if healthy else None
        return healthy

    def _check_health_locked(self, client: EngineClient) -> bool:
        healthy = client.health()
        self._last_check = _utc_now()
        failure = client.health_failure
        self._health_os_errno = failure.os_errno if failure is not None else None
        if failure is not None:
            signature = (failure.path, failure.reason, failure.http_status)
            if signature != self._health_failure_signature:
                logger.warning(
                    "Model Hub engine health outcome=failed endpoint=%s reason=%s "
                    "http_status=%s elapsed_seconds=%.3f",
                    failure.path, failure.reason, failure.http_status, failure.elapsed_seconds,
                )
            self._health_failure_signature = signature
        elif healthy:
            if self._health_failure_signature is not None:
                logger.info("Model Hub engine health outcome=recovered")
            self._health_failure_signature = None
        return healthy

    def _is_running_locked(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _require_stopped_locked(self) -> None:
        if not self._stop_locked():
            raise EngineUnavailableError(
                "models.engine.stop_unconfirmed", reason="previous_engine_alive",
                os_errno=self._record_os_errno,
            )

    def _stop_locked(self) -> bool:
        """Stop the engine; return whether no engine it may have started remains."""

        process = self._process
        self._process = None
        self._registry_bindings = None
        self._connection = None
        self._native_launch = ""
        self._generation = None
        self._instance = None
        self._published_release = None
        if self.lifecycle is not None:
            self.lifecycle.running_release = None
        self._verified_at = None
        self._health_failure_signature = None
        self._health_os_errno = None
        self._config_loss_reported = False
        self._engine_answered = False
        if process is not None and process.poll() is None:
            signal_process_tree(process, signal.SIGTERM, logger, "Model Hub engine")
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                signal_process_tree(process, KILL_SIGNAL, logger, "Model Hub engine")
                process.wait(timeout=3)
        # Also reached with no local handle (a restarted service): the record may
        # still name an engine the previous service left running.
        return self._reap_recorded_engines_locked()

    def live_connection(self) -> EngineConnection | None:
        """Read/health-check the live process, never restart it."""
        with self._lock:
            if self._is_running_locked() and self._healthy_locked():
                return self._connection
            lost = self._health_shows_config_lost_locked()
            if lost is not None:
                raise lost
            return None

    def is_running(self) -> bool:
        with self._lock:
            return self._is_running_locked()

    def running_generation(self):
        with self._lock:
            return self._generation.document() if self._is_running_locked() and self._generation is not None else None

    def stop_for_activation(self) -> None:
        with self._lock:
            self._require_stopped_locked()

    def restored_processes(self, witness: str | None, *, retire: bool) -> None:
        """Foreign witnesses permit a liveness check, never a signal. Only the
        committed repair may retire B's copy of the record, preserving its bytes."""
        from core.process_isolation import inspect_process_identity, probe_process_liveness, processes_carrying_marker
        from vibe.model_hub_runtime.journal import JournalError, flush_directory

        with self._lock:
            path = self._engine_record_path
            for local in (self.state_store.root, path):
                try:
                    info = local.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise JournalError('engine_managed_path_unsafe')
            records = self._load_engine_records_locked()
            if records is None:
                raise JournalError('previous_engine_alive')
            markers = {r.worker_fingerprint for r in records}
            if witness:
                markers.add(witness)
            for record in records:
                if record.identity:
                    live = inspect_process_identity(record.identity.pid)
                    if ((live is None and probe_process_liveness(record.identity.pid) != 'gone') or
                            (live is not None and not live.marker_readable)):
                        try:
                            if _possible_engine(psutil.Process(record.identity.pid)):
                                raise JournalError('previous_engine_alive')
                        except (psutil.NoSuchProcess, ProcessLookupError):
                            pass
                        except (psutil.Error, OSError) as exc:
                            raise JournalError('previous_engine_alive') from exc
            try:
                alive = any(processes_carrying_marker(fp, unreadable_may_match=_possible_engine) for fp in markers)
            except (psutil.Error, OSError) as exc:
                raise JournalError('previous_engine_alive') from exc
            if alive:
                raise JournalError('previous_engine_alive')
            if retire and records:
                path.rename(path.with_name(f'{path.name}.restored-{time.time_ns()}'))
                flush_directory(path.parent)

    def recover_processes(self, witness: str | None) -> None:
        with self._lock:
            if witness is not None:
                outcome = reap_marked_processes(logger, "Model Hub engine", worker_fingerprint=witness)
                if outcome == "unconfirmed":
                    raise EngineUnavailableError("models.engine.stop_unconfirmed", reason="previous_engine_alive")
                if outcome == "reaped":
                    logger.warning("Reaped a Model Hub engine left running by an earlier service")
                if self._load_engine_records_locked() is None:
                    # Preserve damaged ownership evidence only after the durable
                    # witness's marker sweep has conclusively resolved it.
                    record = self._engine_record_path
                    if record.exists():
                        record.replace(record.with_name(f"{record.name}.damaged-{time.time_ns()}"))
            self._require_stopped_locked()

    @property
    def _engine_record_path(self) -> Path:
        return self.state_store.root / _ENGINE_PROCESS_RECORD

    def _load_engine_records_locked(self) -> list[_EngineRecord] | None:
        """Return the recorded engines, or ``None`` if the record is unreadable."""

        self._record_os_errno = None
        try:
            text: str | None = self._engine_record_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except UnicodeDecodeError:
            # Corrupt contents, like malformed JSON: nothing in it can be trusted.
            text = None
        except OSError as exc:
            self._record_os_errno = local_os_errno(exc)
            logger.warning("Model Hub engine process record could not be read", exc_info=True)
            return None
        try:
            payload = json.loads(text) if text is not None else None
        except ValueError:
            payload = None
        entries = payload.get("engines") if isinstance(payload, dict) else None
        if not isinstance(entries, list) or not entries:
            return None
        records: list[_EngineRecord] = []
        for entry in entries:
            fingerprint = entry.get("worker_fingerprint") if isinstance(entry, dict) else None
            if not is_valid_worker_fingerprint(fingerprint):
                return None
            pid = entry.get("pid")
            identity = process_identity_from_payload(entry, pid) if isinstance(pid, int) else None
            records.append(_EngineRecord(fingerprint, identity))
        return records

    def _store_engine_records_locked(self, records: list[_EngineRecord]) -> bool:
        path = self._engine_record_path
        self._record_os_errno = None
        try:
            if not records:
                path.unlink(missing_ok=True)
                return True
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_atomic(
                path,
                json.dumps(
                    {
                        "engines": [_serialize_engine_record(record) for record in records]
                    },
                    sort_keys=True,
                )
                + "\n",
            )
        except OSError as exc:
            self._record_os_errno = local_os_errno(exc)
            logger.warning("Model Hub engine process record could not be written", exc_info=True)
            return False
        return True

    def _record_engine_locked(self, process: Any, marker: str) -> bool:
        """Complete the launch record with the engine's pid; return whether it is tracked."""

        self._record_os_errno = None
        pid = getattr(process, "pid", None)

        def capture_error(error: BaseException) -> None:
            self._record_os_errno = local_os_errno(error)

        identity = (
            capture_spawned_process_identity(pid, marker, on_error=capture_error)
            if isinstance(pid, int) else None
        )
        if identity is None:
            return False
        return self._store_engine_records_locked([_EngineRecord(identity.worker_fingerprint, identity)])

    def _reap_recorded_engines_locked(self) -> bool:
        """Stop every recorded engine tree; return whether all are confirmed gone.

        A record with a pid is reaped by identity and group; every record is also
        swept by its marker, which finds a launch whose pid was never recorded and
        members that left the group, and whose answer decides the record. An
        unreadable record is left untouched and counts as unconfirmed; unconfirmed
        records stay for the next attempt.
        """

        if self.lifecycle is not None and not self.lifecycle.recovered and self._engine_record_path.exists():
            from vibe.model_hub_runtime.home_repair import SETTLING
            from vibe.model_hub_runtime.journal import JournalError

            try:
                state = self.lifecycle.journal.load()
            except JournalError:
                return False
            if state and state['blocked'] == SETTLING:
                return False
        records = self._load_engine_records_locked()
        if records is None:
            return False
        survivors: list[_EngineRecord] = []
        survivor_os_errno = None
        for record in records:
            outcomes = []
            reap_os_errno = None

            def capture_reap_error(error: BaseException) -> None:
                nonlocal reap_os_errno
                reap_os_errno = local_os_errno(error)

            if record.identity is not None:
                outcomes.append(
                    reap_orphaned_process_tree(logger, "Model Hub engine", expected_identity=record.identity)
                )
            outcomes.append(
                reap_marked_processes(
                    logger,
                    "Model Hub engine",
                    worker_fingerprint=record.worker_fingerprint,
                    on_error=capture_reap_error,
                )
            )
            # The marker sweep is the authority: it sees every process of the tree,
            # including members that left the group, so its conclusive answer
            # retires the record even when the narrower pid/group path could not.
            if outcomes[-1] == "unconfirmed":
                survivors.append(record)
                survivor_os_errno = survivor_os_errno or reap_os_errno
            elif "reaped" in outcomes:
                logger.warning("Reaped a Model Hub engine left running by an earlier service")
        if survivors:
            logger.warning(
                "Could not confirm %d earlier Model Hub engine(s) exited; keeping them tracked",
                len(survivors),
            )
        stored = self._store_engine_records_locked(survivors)
        # A successful record rewrite must not erase why a tree remains
        # unconfirmed. The authoritative marker sweep, not a recovered failure
        # in the narrower pid/group probe, owns that diagnostic.
        if survivors and self._record_os_errno is None:
            self._record_os_errno = survivor_os_errno
        if not stored or survivors:
            return False
        # No tree (including one inherited from a crashed service) can reload
        # these files. A later launch renders its own port and fresh secrets.
        self.state_store.clear_runtime_configs()
        return True

def _serialize_engine_record(record: _EngineRecord) -> dict[str, Any]:
    if record.identity is not None:
        return serialize_process_identity(record.identity)
    return {"worker_fingerprint": record.worker_fingerprint}


def antigravity_content_profile_enabled() -> bool:
    """The AGY content profile is on by default for Antigravity.

    Leaving it off would send Avibe users through the Hub client identity, which
    is the shape this profile exists to avoid; a user-facing choice would make
    the unsafe state one click away. The marker below is an emergency kill switch
    for debugging or rollback, not an ordinary setting. A running engine picks
    the value up on its next render/restart.
    """
    try:
        return not stat.S_ISREG(
            (get_state_dir() / "disable-antigravity-content-profile").lstat().st_mode
        )
    except (OSError, RuntimeError):
        return True


def _allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


_supervisor: EngineSupervisor | None = None


def get_engine_supervisor() -> EngineSupervisor:
    global _supervisor
    if _supervisor is None:
        _supervisor = EngineSupervisor()
    return _supervisor


def set_engine_supervisor_for_tests(supervisor: EngineSupervisor | None) -> None:
    global _supervisor
    if _supervisor is not None and _supervisor is not supervisor:
        _supervisor.stop()
    _supervisor = supervisor


def stop_engine_supervisor() -> None:
    global _supervisor
    if _supervisor is not None:
        _supervisor.stop()
        _supervisor = None


register_shutdown_hook("vibe.model_hub_runtime.stop_engine_supervisor", stop_engine_supervisor)
