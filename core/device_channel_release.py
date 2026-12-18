"""Instance release switch. Changed only by coordinated native channel cutover."""

SHIPS_V1 = True

# Enable only after the coordinated native app upgrade and credential migration.
REQUIRE_DIRECT_INGRESS_FOR_NATIVE_DEVICE_CHANNEL = False

# The browser connection stays off until the extension channel is ready.
SHIPS_BROWSER_CONNECTION = False

# Enable the account-linked encrypted channel only after coordinated cutover.
SHIPS_BROWSER_ACCOUNT_CHANNEL = False


def browser_channel_enabled() -> bool:
    return SHIPS_BROWSER_CONNECTION or SHIPS_BROWSER_ACCOUNT_CHANNEL
