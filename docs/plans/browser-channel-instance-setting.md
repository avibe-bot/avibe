# Browser extension instance setting

The owner can opt into account-linked browser connections from Settings → Service. The save sets `runtime.browser_account_channel_enabled`; `GET /api/settings/browser-extension` returns the persisted choice. Restart Avibe with the existing Run Control action to apply it. Older or unreadable config has no opt-in. This does not turn on the separate Wi-Fi listener setting, activate a legacy WebSocket route, or relax pairing, registration, key custody, or extension checks.

A direct local owner or the account that owns the remote instance can change the setting through `PUT /api/settings/browser-extension` with the standard CSRF check. A delegated organization role cannot make this choice. The generic configuration interface preserves the choice and cannot change it.

Validation covers the owner boundary and the persisted default, plus the account route and Controller's internal routing on opt-in. The Service design frames document where to save and how to apply it. Production account service, extension distribution, and physical browser acceptance remain separate.
