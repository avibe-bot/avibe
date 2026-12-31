"""Instance release switch. Changed only by coordinated native channel cutover."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from storage.browser_channel_lifecycle import ControllerLifetime

SHIPS_V1 = True

# Legacy browser tickets and WebSocket are not exposed by the owner setting.
# They do not ask whether a new device is confirmed (storage/device_guard.py): before this goes on they must.
SHIPS_BROWSER_CONNECTION = False

# Existing isolated fixtures may opt in without publishing an owner decision.
SHIPS_BROWSER_ACCOUNT_CHANNEL = False
# Product release gate for first enable. It never bypasses the owner's decision.
# Before it goes on: the package in the Chrome Web Store contains avibe#7445 (an older one calls waiting for the owner's yes a failed
# identity check), and a real Chrome has walked with that package.
SHIPS_BROWSER_EXTENSION_READY = False
_browser_account_generation: str | bool | None = None


def saved_browser_account_channel() -> bool | None:
    from vibe.browser_channel_setting import STORAGE_ERRORS, read_choice

    try:
        return read_choice().enabled
    except STORAGE_ERRORS:
        return None


def configured_browser_account_channel() -> bool:
    return saved_browser_account_channel() is True


def configure_browser_channel_at_startup() -> None:
    """Load this process's generation independently of its peer's startup."""
    from vibe.browser_channel_setting import STORAGE_ERRORS, read_choice

    global _browser_account_generation
    try:
        choice = read_choice()
        _browser_account_generation = choice.transition.id if choice.enabled else False
    except STORAGE_ERRORS:
        _browser_account_generation = None


def browser_account_loaded_generation() -> str | bool | None:
    return True if SHIPS_BROWSER_ACCOUNT_CHANNEL else _browser_account_generation


def decision_id(generation):
    return getattr(generation, "id", generation)


def controller_number(generation) -> int | None:
    return getattr(generation, "number", None)


def controller_incarnation(generation) -> str | None:
    return getattr(generation, "incarnation", None)


def _read_live_decision(generation, *, db=None):
    from vibe.browser_channel_setting import read_choice

    if db is None and controller_number(generation) is not None:
        from storage.db import get_cached_sqlite_engine

        with get_cached_sqlite_engine(read_only=True, binding_read=True).connect() as conn:
            conn.exec_driver_sql("BEGIN")
            return _read_live_decision(generation, db=conn)
    choice = read_choice(db=db)
    if not choice.enabled or choice.transition.id != decision_id(generation):
        return None
    if controller_number(generation) is None:
        return choice.transition
    from storage import browser_channel_lifecycle as lifecycle

    return generation if lifecycle.current_controller(db, choice.transition) == generation else None


def browser_account_channel_state(*, generation: str | bool | ControllerLifetime | None, db=None) -> bool | None:
    """Compare one admitted generation with one durable read."""
    if generation is None or generation is False:
        return generation
    if decision_id(generation) != browser_account_loaded_generation():
        return False
    if generation is True:  # Isolated, forced-on fixtures only.
        return True
    from vibe.browser_channel_setting import STORAGE_ERRORS

    try:
        return _read_live_decision(generation, db=db) is not None
    except STORAGE_ERRORS:
        return None


def browser_account_channel_available(*, generation: str | bool | ControllerLifetime | None, db=None) -> bool:
    return browser_account_channel_state(generation=generation, db=db) is True


def require_browser_account_channel(*, generation: str | bool | ControllerLifetime | None, db=None) -> None:
    if not browser_account_channel_available(generation=generation, db=db):
        _unavailable()


def _unavailable():
    from core.mobile_health_contract import MobileError

    raise MobileError("authorization_unavailable", 503)


def capture_browser_decision(*, generation: str | bool | ControllerLifetime | None, db=None):
    """Bind delayed work to the supplied generation, including its scope."""
    if not generation or decision_id(generation) != browser_account_loaded_generation():
        _unavailable()
    if generation is True:
        return None
    from vibe.browser_channel_setting import STORAGE_ERRORS

    try:
        if decision := _read_live_decision(generation, db=db):
            return decision
    except STORAGE_ERRORS:
        pass
    _unavailable()


def check_browser_writer(db, decision, *, scope, live=True):
    """Check captured authority inside the writer that will apply the effect."""
    if decision is None and SHIPS_BROWSER_ACCOUNT_CHANNEL:
        return
    if decision is None or decision.phase != "on" or scope != decision.scope:
        _unavailable()
    lifetime = controller_number(decision) is not None
    if live:
        current = capture_browser_decision(generation=decision if lifetime else decision.id, db=db)
    else:
        from storage import browser_channel_lifecycle as lifecycle

        if decision.id != browser_account_loaded_generation():
            _unavailable()
        current = lifecycle.read(db)
        if lifetime:
            current = (lifecycle.current_controller(db, current)
                       if current == decision.decision else None)
    if current != decision:
        _unavailable()


@contextmanager
def browser_operation_writer(*, decision, scope, account=True, guard=None):
    """The one writer entry for browser operations, apart from offline settlement.

    An account admission guard replaces the generic decision check so it can
    classify rollover first, with the config and SQLite locks both held.
    """
    from contextlib import nullcontext
    from config.v2_config import config_file_locked
    from storage.device_channel_registry import settings_writer
    from vibe.system_secrets import remote_config_lock

    with (
        remote_config_lock(release_config=guard is None) if account and not config_file_locked() else nullcontext()
    ), settings_writer() as db:
        if guard is not None:
            guard(db)
        elif account:
            check_browser_writer(db, decision, scope=scope)
        yield db


def start_browser_controller() -> ControllerLifetime | None:
    """Allocate the Controller stamp once, before its browser IPC is opened."""
    generation = browser_account_loaded_generation()
    if not isinstance(generation, str):
        return None
    from storage import browser_channel_lifecycle as lifecycle, browser_publication
    from vibe.system_secrets import remote_config_lock as config_file_lock
    from storage.device_channel_registry import settings_writer

    with browser_publication.registration_lock(), config_file_lock():
        with settings_writer() as db:
            decision = capture_browser_decision(generation=generation, db=db)
            lifetime, reservation = lifecycle.start_controller(db, decision)
        if reservation is not None:
            browser_publication.finalize(reservation)
        return lifetime


def stop_browser_controller(lifetime: ControllerLifetime) -> None:
    from storage import browser_channel_lifecycle as lifecycle
    from storage.device_channel_registry import settings_writer

    with settings_writer() as db:
        lifecycle.stop_controller(db, lifetime)


def select_browser_controller(generation: str | bool | None) -> ControllerLifetime | bool:
    """Bind a fresh request to the one Controller that can admit it."""
    from storage import browser_channel_lifecycle as lifecycle
    from storage.db import get_cached_sqlite_engine
    from vibe.browser_channel_setting import STORAGE_ERRORS

    if generation is True and SHIPS_BROWSER_ACCOUNT_CHANNEL:
        return True
    if not isinstance(generation, str):
        _unavailable()
    try:
        with get_cached_sqlite_engine(read_only=True, binding_read=True).connect() as db:
            db.exec_driver_sql("BEGIN")
            decision = capture_browser_decision(generation=generation, db=db)
            if current := lifecycle.current_controller(db, decision):
                return current
    except STORAGE_ERRORS:
        pass
    _unavailable()


def browser_account_channel_enabled() -> bool:
    """Whether to wire the routes; authorization always uses the live fence."""
    return bool(browser_account_loaded_generation())


def browser_channel_enabled() -> bool:
    return SHIPS_BROWSER_CONNECTION or browser_account_channel_enabled()
