"""Instance release switch. Changed only by coordinated native channel cutover."""

from contextlib import contextmanager

SHIPS_V1 = True

# Legacy browser tickets and WebSocket are not exposed by the owner setting.
SHIPS_BROWSER_CONNECTION = False

# Existing isolated fixtures may opt in without publishing an owner decision.
SHIPS_BROWSER_ACCOUNT_CHANNEL = False
# Product release gate for first enable. It never bypasses the owner's decision.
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


def _read_live_decision(generation, *, db=None):
    from vibe.browser_channel_setting import read_choice

    choice = read_choice(db=db)
    return choice.transition if choice.enabled and choice.transition.id == generation else None


def browser_account_channel_state(*, generation: str | bool | None, db=None) -> bool | None:
    """Compare one admitted generation with one durable read."""
    if generation is None or generation is False:
        return generation
    if generation != browser_account_loaded_generation():
        return False
    if generation is True:  # Isolated, forced-on fixtures only.
        return True
    from vibe.browser_channel_setting import STORAGE_ERRORS

    try:
        return _read_live_decision(generation, db=db) is not None
    except STORAGE_ERRORS:
        return None


def browser_account_channel_available(*, generation: str | bool | None, db=None) -> bool:
    return browser_account_channel_state(generation=generation, db=db) is True


def require_browser_account_channel(*, generation: str | bool | None, db=None) -> None:
    if not browser_account_channel_available(generation=generation, db=db):
        _unavailable()


def _unavailable():
    from core.mobile_health_contract import MobileError

    raise MobileError("authorization_unavailable", 503)


def capture_browser_decision(*, generation: str | bool | None, db=None):
    """Bind delayed work to the supplied generation, including its scope."""
    if not generation or generation != browser_account_loaded_generation():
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
    if live:
        current = capture_browser_decision(generation=decision.id, db=db)
    else:
        from storage import browser_channel_lifecycle as lifecycle

        if decision.id != browser_account_loaded_generation():
            _unavailable()
        current = lifecycle.read(db)
    if current != decision:
        _unavailable()


@contextmanager
def browser_operation_writer(*, decision, scope, account=True):
    """The one writer entry for browser operations, apart from offline settlement."""
    from storage.device_channel_registry import settings_writer

    with settings_writer() as db:
        if account:
            check_browser_writer(db, decision, scope=scope)
        yield db


def browser_account_channel_enabled() -> bool:
    """Whether to wire the routes; authorization always uses the live fence."""
    return bool(browser_account_loaded_generation())


def browser_channel_enabled() -> bool:
    return SHIPS_BROWSER_CONNECTION or browser_account_channel_enabled()
