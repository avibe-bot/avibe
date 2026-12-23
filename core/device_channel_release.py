"""Instance release switch. Changed only by coordinated native channel cutover."""

SHIPS_V1 = True

# Legacy browser tickets and WebSocket are not exposed by the owner setting.
SHIPS_BROWSER_CONNECTION = False

# Default for the encrypted account channel; existing isolated fixtures can
# opt in without changing the persisted setting.
SHIPS_BROWSER_ACCOUNT_CHANNEL = False
_browser_account_opt_in = False


def configured_browser_account_channel() -> bool:
    """Read the saved opt-in without repairing or creating configuration."""
    from config.v2_config import V2Config

    try:
        config = V2Config.load(recover=False)
        return not config.load_warnings and config.runtime.browser_account_channel_enabled is True
    except (OSError, ValueError, RuntimeError):
        return False


def configure_browser_channel_at_startup() -> None:
    """Pin the choice for this process before its routes and listeners start."""
    global _browser_account_opt_in
    _browser_account_opt_in = configured_browser_account_channel()


def browser_account_channel_enabled() -> bool:
    return SHIPS_BROWSER_ACCOUNT_CHANNEL or _browser_account_opt_in


def browser_channel_enabled() -> bool:
    return SHIPS_BROWSER_CONNECTION or browser_account_channel_enabled()
