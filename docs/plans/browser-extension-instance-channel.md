# Browser extension instance channel

The instance redeems a browser link for a digest supplied by the browser. The browser proves possession over HTTPS to receive a one-use short-lived ticket. The WebSocket accepts the ticket alone and never accepts a Web session cookie or authorization header. The disabled release switch is `core.device_channel_release.SHIPS_BROWSER_CONNECTION`. The application channel has a separate frame boundary for the future authenticated encryption layer.

The controller owns connection presence, click settlement, and the B0 hold. The Web process forwards browser traffic over control IPC. A handover identifies the linked device, account, session and runtime chain. The extension receives an opaque target and the fixed expiry. Access through `accepted_link_account_context` and `get_active_session` determines whether the offer can include a chat title. The instance name is always available for display.

Implementation and evidence:

- Reuse typed link issuance and redemption. Prove storage contains only the secret digest and that iPhone redemption and routes retain their behavior.
- Exercise the upgrade and frames through FastAPI TestClient. The outer guard runs before host and credential checks. A one-use ticket cannot reopen a stream.
- Prove the browser's click and disconnect through the same controller service that owns its connection. Exercise request expiry, cancellation, target and account changes, two competing clicks, and the waiting timer with a controlled clock.
- Classify new storage as additive and check the predecessor schema. The extension, account service, user interface and device tests in Chrome are separate work.
