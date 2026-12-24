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
_LOADED = object()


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


def browser_account_channel_state(*, db=None) -> bool | None:
    """Check the live durable decision against the locally loaded generation."""
    if SHIPS_BROWSER_ACCOUNT_CHANNEL:
        return True
    if not _browser_account_generation:
        return False if _browser_account_generation is False else None
    from vibe.browser_channel_setting import STORAGE_ERRORS, read_choice

    try:
        choice = read_choice(db=db)
        return bool(choice.enabled and choice.transition.id == _browser_account_generation)
    except STORAGE_ERRORS:
        return None


def browser_account_channel_available(*, db=None) -> bool:
    return browser_account_channel_state(db=db) is True


def require_browser_account_channel(*, db=None, generation=None) -> None:
    if (generation is not None and generation != browser_account_loaded_generation()
            or not browser_account_channel_available(db=db)):
        _unavailable()


def _unavailable():
    from core.mobile_health_contract import MobileError

    raise MobileError("authorization_unavailable", 503)


def capture_browser_decision():
    """Bind delayed work to the actual loaded decision, including its scope."""
    if SHIPS_BROWSER_ACCOUNT_CHANNEL:
        return None
    from vibe.browser_channel_setting import STORAGE_ERRORS, read_choice

    try:
        choice = read_choice()
        if choice.enabled and choice.transition.id == _browser_account_generation:
            return choice.transition
    except STORAGE_ERRORS:
        pass
    _unavailable()


def check_browser_writer(db, decision, *, scope=None, live=True):
    """Check captured authority inside the writer that will apply the effect."""
    if not SHIPS_BROWSER_ACCOUNT_CHANNEL:
        from storage import browser_channel_lifecycle as lifecycle

        if (decision is None or decision.phase != "on" or decision.id != _browser_account_generation
                or (scope is not None and scope != decision.scope) or lifecycle.read(db) != decision):
            _unavailable()
    if live:
        require_browser_account_channel(db=db)


@contextmanager
def browser_operation_writer(*, account=True, captured=_LOADED, scope=None):
    """The one writer entry for browser operations, apart from offline settlement."""
    from storage.device_channel_registry import settings_writer

    with settings_writer() as db:
        if account:
            if captured is _LOADED:
                require_browser_account_channel(db=db)
            else:
                check_browser_writer(db, captured, scope=scope)
        yield db


def browser_account_channel_enabled() -> bool:
    """Whether to wire the routes; authorization always uses the live fence."""
    return bool(browser_account_loaded_generation())


def browser_channel_enabled() -> bool:
    return SHIPS_BROWSER_CONNECTION or browser_account_channel_enabled()
