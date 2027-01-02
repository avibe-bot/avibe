#!/usr/bin/env python3
from __future__ import annotations

import os
import time

# The wheel installs this same entry as vibe/service_main.py. Take private
# descriptors out of the inheritable launch environment before any heavy imports.
from vibe.service_prewarm import take_barrier, wait_for_release

_prewarm = take_barrier() if __name__ == "__main__" and os.name == "posix" else None
if _prewarm is not None:
    _import_started_at = time.monotonic()

import gc
import signal
import sys
import logging
from contextlib import contextmanager, nullcontext
from typing import Any

from core import device_channel_release
from core.warm_gc_baseline import SERVICE_GC_THRESHOLD, observe_service_startup, set_service_threshold
from config.home_record import note_service_home
from config.paths import ensure_data_dirs, get_logs_dir
from vibe.logging_config import (
    APPLICATION_LOG_BACKUP_COUNT,
    APPLICATION_LOG_FORMAT,
    APPLICATION_LOG_MAX_BYTES,
    RedactingFormatter,
)
from vibe.service_logging import (
    ServiceFileHandler,
    ServiceStreamHandler,
    configure_service_logging,
    shutdown_service_logging,
)
from vibe.shutdown_diagnostics import ShutdownDiagnostics
from vibe.macos_session_diagnostics import start_macos_session_diagnostics
from vibe.process_limits import raise_open_file_limit
from vibe.runtime import (
    SERVICE_START_FAILURE_DATABASE_DISK_FULL,
    SERVICE_START_FAILURE_NATIVE_LEASE_UNSAFE,
    ServiceAlreadyRunningError,
    acquire_service_instance_lock,
    clear_service_start_failure,
    consume_shutdown_intent,
    record_service_start_failure,
    release_service_instance_lock,
    service_instance_lock_attached_to_process,
    service_start_failure,
    shutdown_intent_required,
)


def _build_logging_handlers(logs_dir: str) -> list[logging.Handler]:
    handlers: list[logging.Handler] = [
        ServiceFileHandler(
            f"{logs_dir}/vibe_remote.log",
            maxBytes=APPLICATION_LOG_MAX_BYTES,
            backupCount=APPLICATION_LOG_BACKUP_COUNT,
        )
    ]
    try:
        if os.environ.get("VIBE_DISABLE_STDOUT_LOGGING", "").lower() not in {"1", "true", "yes"}:
            handlers.insert(0, ServiceStreamHandler(sys.stdout))
    except BaseException:
        for handler in handlers:
            handler.close()
        raise
    return handlers


def setup_logging(level: str = "INFO") -> None:
    """Keep destination I/O on the service logging listener, not the controller."""
    log_level = getattr(logging, level.upper())
    ensure_data_dirs()
    logs_dir = str(get_logs_dir())
    configure_service_logging(
        lambda: _build_logging_handlers(logs_dir), log_level, RedactingFormatter(APPLICATION_LOG_FORMAT),
    )


def load_config() -> Any:
    from config.v2_config import V2Config

    # main() acquires the instance lock first: a newly installed CLI or a
    # rejected second service must not migrate an older live reader's config.
    return V2Config.load(persist_migrations=True)


def prepare_sqlite_state(config: Any):
    """Repair and validate backups once before the service starts.

    Ordinary CLI/store opens probe first. This startup owner must validate its
    own backup attempt even when a CLI/UI process already upgraded the schema,
    so service readiness can still start the existing 72-hour expiry clock.
    """
    from storage.importer import repair_sqlite_state
    from vibe.runtime import remember_direct_backup_edge, service_database_preparation

    platform = config.platform  # Configuration failure is not a storage refusal.
    with service_database_preparation():
        report = repair_sqlite_state(primary_platform=platform, include_counts=False)
        if edge := getattr(report, 'direct_backup_edge', None):
            remember_direct_backup_edge(report.db_path, edge)
        return report


def _relocate_home_stores(config: Any) -> None:
    try:
        from storage.home_relocation import relocate_home_stores
        relocate_home_stores(config)
    except Exception as exc:
        logging.getLogger(__name__).warning('Home store relocation deferred (%s)', type(exc).__name__)


def _preload_transport_libraries(config: Any, staging: Any) -> None:
    """Use remaining child wait time for libraries, never for clients or credentials."""
    from importlib import import_module

    enabled = getattr(config, 'enabled_platforms', lambda: ())()
    for platform, library in (
        ('wechat', 'cryptography.hazmat.primitives.ciphers'),
        ('slack', 'slack_sdk.web.async_client'),
        ('discord', 'discord'),
    ):
        if staging.done():
            break
        if platform in enabled:
            try:
                import_module(library)
            except Exception:
                # Only the resolved runtime roster decides which SDKs are required.
                logging.getLogger(__name__).debug('Transport preload deferred: %s', platform, exc_info=True)


@contextmanager
def _shipping_preparation():
    from config.paths import get_sqlite_state_path
    from storage.registry_binding import ordinary_missing_registry
    from vibe.device_cutover_handoff import prepare_device_storage, previous_service

    try:
        previous = previous_service()
    except Exception:
        previous = ()
    acquire_service_instance_lock()
    registry = get_sqlite_state_path()
    missing = not registry.exists()
    # Establish/import the ordinary registry first. No private storage is ever
    # opened by its repair, backup validation or later revision selection.
    with ordinary_missing_registry(registry) if missing else nullcontext():
        def prepare(config):
            report = prepare_sqlite_state(config)
            # Device staging must finish before controller construction or credential resolution.
            # Warm only independent third-party libraries on the main thread while
            # the bounded child is running. No app, routes, listener or server
            # task here; Controller.run still owns scheduling and failure policy.
            from concurrent.futures import ThreadPoolExecutor
            from contextvars import copy_context

            with ThreadPoolExecutor(max_workers=1, thread_name_prefix='device-preparation') as worker:
                pending = worker.submit(copy_context().run, prepare_device_storage,
                                        previous=previous, missing_main=missing)
                try:
                    import fastapi  # noqa: F401
                    import uvicorn  # noqa: F401
                except Exception:
                    logging.getLogger(__name__).debug('ASGI preload deferred', exc_info=True)
                _preload_transport_libraries(config, pending)
                join_started = time.monotonic()
                state = pending.result()
                logging.getLogger(__name__).info(
                    'Startup phase=staging_join duration_ms=%d', round((time.monotonic() - join_started) * 1000),
                )
            prepare.device_storage = state
            if state.state == 'ready':
                from uuid import uuid4
                prepare.device_staged_generation = uuid4().hex
            return report
        yield prepare


def _record_database_disk_full(exc: BaseException, logger: logging.Logger) -> None:
    """Leave the user-facing reason behind when database startup could not finish."""

    try:
        from storage.interrupted_first_start import InterruptedFirstStartError
        from storage.migration_space import InsufficientMigrationSpaceError
        from storage.migrations import DatabaseDiskFullError

        if isinstance(exc, InsufficientMigrationSpaceError):
            record_service_start_failure(exc.startup_refusal["kind"], startup_refusal=exc.startup_refusal)
        elif isinstance(exc, InterruptedFirstStartError):
            record_service_start_failure(exc.code, path=str(exc.path))
        elif isinstance(exc, DatabaseDiskFullError):
            record_service_start_failure(
                SERVICE_START_FAILURE_DATABASE_DISK_FULL,
                rollback_confirmed=exc.rollback_confirmed is True,
            )
        else:
            return
        failure = service_start_failure(os.getpid())
        if failure:
            logger.error(failure["detail"])
    except Exception:
        logger.warning("Could not record the database startup failure", exc_info=True)


def _log_shutdown_signal(logger: logging.Logger, signum: int) -> None:
    try:
        logger.info(
            "Received signal %s pid=%s ppid=%s pgid=%s sid=%s",
            signum,
            os.getpid(),
            os.getppid(),
            os.getpgid(0),
            os.getsid(0),
        )
    except Exception:
        logger.info("Received signal %s", signum)


def _log_shutdown_intent(logger: logging.Logger, signum: int) -> dict | None:
    if signum != signal.SIGTERM or not shutdown_intent_required():
        return None
    intent = consume_shutdown_intent(os.getpid(), signum)
    if intent is None:
        logger.warning(
            "No managed shutdown intent found for SIGTERM pid=%s; honoring signal",
            os.getpid(),
        )
        return None
    logger.info("Accepted managed shutdown intent: %s", intent)
    return intent


def _should_reap_desktop_runtime_ui(shutdown_intent: dict | None) -> bool:
    return shutdown_intent is None


def _stop_macos_session_diagnostics(monitor: Any, diagnostics: ShutdownDiagnostics) -> None:
    if monitor is None:
        return
    diagnostics.phase("macos_monitor_stop_start")
    try:
        monitor.stop()
    except Exception:
        logging.getLogger(__name__).debug("macOS session diagnostics cleanup failed")
    finally:
        diagnostics.phase("macos_monitor_stop_return")


def _stop_owned_desktop_runtime_ui(logger: logging.Logger) -> None:
    """Reap the UI that belongs to this desktop Runtime before service exit."""

    try:
        from vibe import runtime
        from vibe.desktop_runtime import desktop_caller_provenance

        runtime_ids = desktop_caller_provenance()
        if not runtime_ids:
            return
        if not runtime.stop_ui(stop_remote_access=False, runtime_ids=runtime_ids):
            logger.warning("Desktop Runtime UI did not stop during service shutdown")
    except Exception:
        logger.warning("Failed to stop the desktop Runtime UI during service shutdown", exc_info=True)


def _request_controller_loop_stop(controller: Any) -> bool:
    """Ask a running controller loop to exit so its finally block can clean up."""

    loop = getattr(controller, "_loop", None)
    if loop is None or loop.is_closed() or not loop.is_running():
        return False
    loop.call_soon_threadsafe(loop.stop)
    return True


_DEFAULT_CPYTHON_GC_THRESHOLD = (700, 10, 10)
_DEFAULT_CPYTHON_GC_THRESHOLDS = frozenset(
    {
        _DEFAULT_CPYTHON_GC_THRESHOLD,
        (2000, 10, 10),
        (2000, 10, 0),
    }
)


def configure_service_gc() -> bool:
    """Raise CPython's cyclic-GC thresholds for the long-lived service process.

    Reference counting still frees acyclic objects immediately; raising stock
    CPython default thresholds (``(700, 10, 10)`` on 3.10–3.12, ``(2000, 10, 10)``
    or ``(2000, 10, 0)`` on 3.13–3.15+) cuts redundant full Gen-2 stop-the-world
    walks of the warm heap under active multi-Agent load while keeping Gen-2
    frequent enough for the watchdog's warm freeze/census triggers and leaving
    already-customized thresholds, free-threaded builds, and non-default
    collectors untouched.
    """
    if sys.implementation.name != "cpython" or not gc.isenabled():
        return False
    from sysconfig import get_config_var

    if get_config_var("Py_GIL_DISABLED"):
        return False
    current = gc.get_threshold()
    if current not in _DEFAULT_CPYTHON_GC_THRESHOLDS:
        return False
    target = (
        (SERVICE_GC_THRESHOLD[0], SERVICE_GC_THRESHOLD[1], 0)
        if current[2] == 0
        else SERVICE_GC_THRESHOLD
    )
    set_service_threshold(target)
    return True


def _load_controller(config: Any, logger: logging.Logger):
    """Overlap one fresh runtime config read with the main-thread import."""
    from concurrent.futures import ThreadPoolExecutor

    # Import on one thread: the API and controller enter native_sessions in
    # opposite module-lock order. Even a plain desktop config resolves CLIs.
    from config import credential_fields, platform_registry, v2_compat  # noqa: F401
    from vibe import cli_paths, desktop_runtime, upgrade  # noqa: F401
    from vibe.system_secrets import controller_config, controller_secret_fields

    if controller_secret_fields(config):
        # Preload code, not state: verification, rotation checks and unseal
        # still run once against fresh inputs. Both agent and CLI paths can
        # reload V2Config, including its optional Model Hub sections.
        import ctypes  # noqa: F401
        import psutil  # noqa: F401
        from packaging import version  # noqa: F401
        from core import avault_verification  # noqa: F401
        from core.handlers.model_hub import capability_evidence, identifiers  # noqa: F401
        from storage import lock, migrations  # noqa: F401
        from vibe import api, avault_agent, backend_model_catalog  # noqa: F401
        from vibe.model_hub_runtime import api_key_vendors, fetch_catalog  # noqa: F401
        if os.name == "nt":
            from ctypes import wintypes  # noqa: F401
            from core.agent_core.tools import windows_files  # noqa: F401

    def resolve():
        started = time.monotonic()
        runtime = controller_config(config)
        logger.info("Startup phase=controller_config duration_ms=%d", round((time.monotonic() - started) * 1000))
        return runtime

    # Join even on import failure, before the service lock or logging can go away.
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="controller-config") as worker:
        pending = worker.submit(resolve)
        started = time.monotonic()
        from core.controller import Controller

        logger.info("Startup phase=import_controller duration_ms=%d", round((time.monotonic() - started) * 1000))

        # Storage has finished. Use any remaining config wait for adapter
        # code, still on this thread: an SDK alone need not load its adapter's
        # dependencies. Only IMFactory sees the resolved roster and constructs
        # clients. A paused transport's import failure must not veto startup.
        from importlib import import_module

        for platform in getattr(config, 'enabled_platforms', lambda: ())():
            if pending.done():
                break
            if platform_registry.is_workbench_platform(platform):
                continue
            try:
                descriptor = platform_registry.get_platform_descriptor(platform)
                started = time.monotonic()
                import_module(descriptor.client_module)
            except Exception:
                logger.debug('Adapter preload deferred', exc_info=True)
            else:
                logger.info('Startup phase=import_transport.%s duration_ms=%d', descriptor.id,
                            round((time.monotonic() - started) * 1000))
        return Controller, pending.result()


def main():
    """Main entry point"""
    # A previous embedded invocation may have retained this process's service
    # lock after an unsafe shutdown. A second invocation cannot borrow it.
    if service_instance_lock_attached_to_process():
        logging.error("Failed to start: this process still owns a prior service lifetime")
        sys.exit(2)
    process_started_at = time.monotonic()
    observe_service_startup()
    configure_service_gc()
    if _prewarm is not None:
        raise_open_file_limit()
        parked = wait_for_release(*_prewarm)
        released = time.monotonic()
        prewarm_ms = round((parked - _import_started_at) * 1000)
        wait_ms = round((released - parked) * 1000)
        process_started_at = released
    lock_acquired = False
    macos_session_diagnostics = None
    controller = None
    browser_controller = None
    shutdown_intent = None
    shutdown_diagnostics = ShutdownDiagnostics(get_logs_dir())
    try:
        # Before anything opens files, and inherited by every Agent and worker.
        if _prewarm is None:
            raise_open_file_limit()
        if device_channel_release.SHIPS_V1:
            storage_start = _shipping_preparation()
        else:
            acquire_service_instance_lock()
            storage_start = nullcontext(prepare_sqlite_state)
        # Final release is a no-op if the shipping acquisition was refused.
        lock_acquired = True
        with storage_start as prepare:
            note_service_home()
            clear_service_start_failure()
            config = load_config()
            setup_logging(config.runtime.log_level)
            logger = logging.getLogger(__name__)
            if _prewarm is not None:
                logger.info("Startup phase=prewarm_released prewarm_ms=%d wait_ms=%d", prewarm_ms, wait_ms)

            from core.managed_skills import (
                BUILTIN_SKILLS_ROOT_ENV,
                BUILTIN_SKILLS_SNAPSHOT_ENV,
                prepare_builtin_skills,
            )

            try:
                prepare_builtin_skills()
            except Exception:
                os.environ.pop(BUILTIN_SKILLS_SNAPSHOT_ENV, None)
                os.environ[BUILTIN_SKILLS_ROOT_ENV] = ""
                logger.warning("Avibe built-in Skills are unavailable", exc_info=True)

            logger.info("Starting vibe-remote service...")
            logger.info(f"Working directory: {config.runtime.default_cwd}")
            logger.info(
                "Shutdown intent diagnostics enabled=%s env=%s",
                shutdown_intent_required(),
                os.environ.get("VIBE_REQUIRE_SHUTDOWN_INTENT"),
            )
            macos_session_diagnostics = start_macos_session_diagnostics(logger)
            if sys.platform != "darwin":
                from core.process_diagnostics import log_process_snapshot

                log_process_snapshot(logger, "service-start")
            sqlite_started_at = time.monotonic()
            try:
                report = prepare(config)
                # The controller never attests proxy policy from its own launch environment.
            except Exception as exc:
                _record_database_disk_full(exc, logger)
                raise
            device_channel_release.configure_browser_channel_at_startup()
            if isinstance(device_channel_release.browser_account_loaded_generation(), str):
                from vibe.browser_channel_setting import STORAGE_ERRORS

                try:
                    browser_controller = device_channel_release.start_browser_controller()
                except STORAGE_ERRORS:
                    logger.warning("Browser Controller startup unavailable", exc_info=True)
            _relocate_home_stores(config)
        logger.info(
            "SQLite state ready: imported=%s db_path=%s backup_path=%s schema_check=%s",
            report.imported,
            report.db_path,
            report.backup_path,
            getattr(report, "schema_check", "unknown"),
        )
        logger.info(
            "Startup phase=sqlite_state duration_ms=%d elapsed_ms=%d",
            round((time.monotonic() - sqlite_started_at) * 1000),
            round((time.monotonic() - process_started_at) * 1000),
        )

        # Even with code prewarmed, resolve credentials and construct the
        # controller only after storage preparation.
        controller_started_at = time.monotonic()
        Controller, app_config = _load_controller(config, logger)
        from core.backend_restart import NativeLeasePathError

        try:
            controller = Controller(app_config)
        except NativeLeasePathError as exc:
            record_service_start_failure(SERVICE_START_FAILURE_NATIVE_LEASE_UNSAFE, path=str(exc.path))
            raise
        controller.browser_controller = browser_controller
        controller.device_storage = getattr(prepare, 'device_storage', None)
        controller.device_staged_generation = getattr(prepare, 'device_staged_generation', None)
        controller._startup_started_at = process_started_at
        logger.info(
            "Startup phase=controller_init duration_ms=%d elapsed_ms=%d",
            round((time.monotonic() - controller_started_at) * 1000),
            round((time.monotonic() - process_started_at) * 1000),
        )

        shutdown_initiated = False

        def _handle_shutdown(signum, frame):
            nonlocal shutdown_initiated, shutdown_intent
            if shutdown_initiated or controller is None:
                return
            shutdown_initiated = True
            shutdown_diagnostics.start()
            try:
                logger.info("Shutdown diagnostic destination: %s", shutdown_diagnostics.path)
                _log_shutdown_signal(logger, signum)
                shutdown_intent = _log_shutdown_intent(logger, signum)
                logger.info("Shutting down after signal %s", signum)
            except Exception:
                pass
            controller.request_shutdown(f"signal {signum}")

        signal.signal(signal.SIGTERM, _handle_shutdown)
        signal.signal(signal.SIGINT, _handle_shutdown)

        # Readiness is published from inside `controller.run()`, by the code that
        # reaches it. Announcing it from here was announcing something this
        # function has not observed: `run()` still has to build the event loop,
        # start the checkpoint service, schedule the internal server and get the
        # IM runtime onto its thread, and it catches its own failures and returns,
        # so the process exits through the ordinary path. A watcher that saw
        # `running` in that window read a release dying in its own startup as an
        # upgrade that worked.
        try:
            browser_listener = nullcontext()
            if browser_controller is not None:
                from vibe.browser_loopback import serving_browser_loopback

                browser_listener = serving_browser_loopback(controller=browser_controller)
            with browser_listener as stop_browser_listener:
                controller.stop_browser_listener = stop_browser_listener
                controller.run()
        finally:
            shutdown_diagnostics.phase("controller_run_return")
            if _should_reap_desktop_runtime_ui(shutdown_intent):
                _stop_owned_desktop_runtime_ui(logger)
            _stop_macos_session_diagnostics(macos_session_diagnostics, shutdown_diagnostics)
        
    except ServiceAlreadyRunningError as e:
        logging.error("Failed to start: %s", e)
        sys.exit(2)
    except Exception as e:
        logging.error(f"Failed to start: {e}")
        sys.exit(1)
    finally:
        try:
            if browser_controller is not None:
                try:
                    device_channel_release.stop_browser_controller(browser_controller)
                except Exception:
                    logging.getLogger(__name__).warning("Browser Controller stop could not be recorded", exc_info=True)
            _stop_macos_session_diagnostics(macos_session_diagnostics, shutdown_diagnostics)
        finally:
            try:
                # Controller.run() has finished its census/watchdog cleanup.
                # Finish rotating/writing before another service can own the log.
                shutdown_diagnostics.phase("logging_drain_start")
                shutdown_service_logging()
                shutdown_diagnostics.phase("logging_drain_return")
            finally:
                try:
                    lock_safe = bool(
                        controller is None
                        or getattr(controller, "service_lock_safe_to_release", True)
                    )
                    if lock_acquired and lock_safe:
                        if device_channel_release.SHIPS_V1:
                            release_service_instance_lock(verify_owner=True)
                        else:
                            release_service_instance_lock()
                        # The installed signal handlers also retain this cell.
                        # Never dismantle a controller whose cleanup was tainted.
                        if controller is not None:
                            shutdown_initiated = True
                            if hasattr(controller, "release_shutdown_references"):
                                controller.release_shutdown_references()
                            controller = None
                finally:
                    # This is main's exit boundary, not process-exit evidence:
                    # Python may still be joining workers. Keep diagnostics armed.
                    shutdown_diagnostics.phase("main_return")


if __name__ == "__main__":
    main()
