"""The direct owner's browser access decision and its live readback."""

from dataclasses import dataclass
from sqlite3 import Error as SQLiteError

from sqlalchemy.exc import SQLAlchemyError

from config.v2_config import V2Config, config_file_lock
from core import device_channel_release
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


class PairingUnavailable(ValueError):
    pass


class DecisionChanged(ValueError):
    pass


@dataclass(frozen=True)
class SavedChoice:
    enabled: bool
    transition: lifecycle.Transition | None = None
    can_enable: bool = False
    blocked: str | None = None
    closed: bool = False


def release_ready() -> bool:
    """The release that ships both Store and account service can expose first enable."""
    return device_channel_release.SHIPS_BROWSER_EXTENSION_READY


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
    except MobileError:
        code = "paused" if config.remote_access.vibe_cloud.instance_id else "unpaired"
        raise PairingUnavailable(code) from None
    except (OSError, ValueError, RuntimeError):
        raise ConfigRepairRequired from None


def _visible_decision(db):
    decision = lifecycle.read(db)
    if decision is not None and lifecycle.is_retired(db, decision.scope):
        return None
    return decision


def _verified_scope(db, config, decision):
    scope = _scope(config)
    if lifecycle.is_retired(db, scope):
        raise PairingUnavailable("paused")
    if decision is not None and decision.phase == "on" and decision.scope != scope:
        raise PairingUnavailable("pairing_changed")
    return scope


def read_choice(*, db=None) -> SavedChoice:
    if db is None:
        with get_cached_sqlite_engine(read_only=True, binding_read=True).connect() as conn:
            return read_choice(db=conn)
    decision = _visible_decision(db)
    enabled = decision is not None and decision.phase == "on"
    if enabled:
        _verified_scope(db, _trusted_config(), decision)
    return SavedChoice(enabled, decision)


def read_settings() -> SavedChoice:
    """Show a saved choice even when its current pairing cannot admit work."""
    with get_cached_sqlite_engine(read_only=True, binding_read=True).connect() as db:
        decision = _visible_decision(db)
        enabled = decision is not None and decision.phase == "on"
        if not enabled and not release_ready():
            return SavedChoice(False, decision)
        try:
            _verified_scope(db, _trusted_config(), decision)
        except PairingUnavailable as error:
            return SavedChoice(enabled, decision, blocked=str(error) if enabled else None)
        except ConfigRepairRequired:
            return SavedChoice(enabled, decision, blocked="config" if enabled else None)
        return SavedChoice(enabled, decision, can_enable=release_ready())


def chat_access_refusal(instance_id: str | None, binding: str | None) -> str | None:
    """Separate committed Off and never-enabled from a temporarily unavailable channel."""
    try:
        with get_cached_sqlite_engine(read_only=True, binding_read=True).connect() as db:
            decision = lifecycle.read(db)
            if decision is None:
                return "not_found"
            if decision.phase != "off":
                return None
            config = _trusted_config()
            # The Controller only gives a local owner a Personal projection.
            if instance_id is None:
                if config.remote_access.vibe_cloud.instance_kind != "personal":
                    return None
            elif (instance_id, binding) != decision.scope[:2]:
                return None
            if _verified_scope(db, config, None) == decision.scope:
                return "browser_access_disabled"
    except STORAGE_ERRORS:
        pass
    return None


def _turn_off(db, previous, expected_decision, *, remote_scope=None):
    if previous is None or previous.phase == "off":
        return SavedChoice(False, previous)
    if remote_scope is not None and previous.scope != remote_scope:
        raise OwnerRequired
    if previous.id != expected_decision:
        raise DecisionChanged
    decision = lifecycle.save(db, previous, previous.scope, enabled=False)
    return SavedChoice(False, decision, closed=True)


def save_choice(enabled: bool, authority, *, expected_binding: str | None = None,
                expected_decision: str | None = None) -> SavedChoice:
    from vibe.binding_admission import admitted
    from vibe.remote_access import device_binding

    if not authority.can_change_owner_machine_settings:
        raise OwnerRequired
    if not enabled and not authority.is_remote:
        # The saved decision is enough authority to close only its own grants.
        # Never consult a damaged config or publish a replacement pairing here.
        with registry.settings_writer() as db:
            return _turn_off(db, lifecycle.read(db), expected_decision)
    with admitted("publication"), config_file_lock():
        config = _trusted_config()
        if authority.is_remote and (not expected_binding or expected_binding != device_binding(config)):
            raise OwnerRequired
        with registry.settings_writer() as db:
            previous = _visible_decision(db)
            scope = _verified_scope(db, config, previous if enabled else None)
            if not enabled:
                return _turn_off(db, previous, expected_decision, remote_scope=scope)
            if previous is not None and previous.phase == "on":
                return SavedChoice(True, previous, can_enable=release_ready())
            if not release_ready():
                raise ReleaseNotReady
            decision = lifecycle.save(db, previous, scope, enabled=True)
        return SavedChoice(True, decision, can_enable=True)
