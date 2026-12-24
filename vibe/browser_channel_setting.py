"""The direct owner's browser access decision and its live readback."""

from dataclasses import dataclass
from sqlite3 import Error as SQLiteError

from sqlalchemy.exc import SQLAlchemyError

from config.v2_config import V2Config, config_file_lock
from core.mobile_health_contract import MobileError
from storage import browser_channel_lifecycle as lifecycle, device_channel_registry as registry
from storage.db import get_cached_sqlite_engine
from vibe.binding_admission import OperationBusy

STORAGE_ERRORS = (OSError, ValueError, RuntimeError, SQLiteError, SQLAlchemyError, MobileError, OperationBusy)


class ConfigRepairRequired(ValueError):
    pass


class ReleaseNotReady(ValueError):
    pass


class OwnerRequired(PermissionError):
    pass


@dataclass(frozen=True)
class SavedChoice:
    enabled: bool
    transition: lifecycle.Transition | None = None


def release_ready() -> bool:
    """Require authoritative confirmation for both Store and account service."""
    return False


def _trusted_config():
    try:
        config = V2Config.load(recover=False)
    except (OSError, ValueError, RuntimeError):
        raise ConfigRepairRequired from None
    if config.load_warnings:
        raise ConfigRepairRequired
    return config


def _scope(config):
    from core.handlers.devices import _scope as paired_scope

    try:
        return paired_scope(config)
    except (MobileError, OSError, ValueError, RuntimeError):
        raise ConfigRepairRequired from None


def _view(db, config, decision):
    # A never-enabled instance needs no pairing to display its default off.
    if decision is None:
        return None
    if lifecycle.is_retired(db, decision.scope):
        if decision.phase != "off":
            raise ConfigRepairRequired
        return None
    scope = _scope(config)
    if lifecycle.is_retired(db, scope):
        raise ConfigRepairRequired
    if decision.scope != scope:
        raise ConfigRepairRequired
    return decision


def read_choice(*, db=None) -> SavedChoice:
    if db is None:
        with get_cached_sqlite_engine(read_only=True, binding_read=True).connect() as conn:
            return read_choice(db=conn)
    config = _trusted_config()
    visible = _view(db, config, lifecycle.read(db))
    return SavedChoice(bool(visible and visible.phase == "on"), visible)


def save_choice(enabled: bool, authority, *, expected_binding: str | None = None) -> SavedChoice:
    from vibe.binding_admission import admitted
    from vibe.remote_access import device_binding

    if not authority.can_change_owner_machine_settings:
        raise OwnerRequired
    with admitted("publication"), config_file_lock():
        config = _trusted_config()
        if authority.is_remote and (not expected_binding or expected_binding != device_binding(config)):
            raise OwnerRequired
        with registry.settings_writer() as db:
            previous = lifecycle.read(db)
            visible = _view(db, config, previous)
            if bool(visible and visible.phase == "on") == enabled:
                return SavedChoice(enabled, visible)
            if enabled and not release_ready():
                raise ReleaseNotReady
            scope = _scope(config)
            if lifecycle.is_retired(db, scope):
                raise ConfigRepairRequired
            decision = lifecycle.save(db, visible, scope, enabled=enabled)
        return SavedChoice(enabled, decision)
