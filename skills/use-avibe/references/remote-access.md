# Avibe Cloud Remote Access

### Remote access (Avibe Cloud)

These endpoints drive the managed `avibe.bot` tunnel that exposes the local Web UI to other devices. They are paired with the `remote_access.vibe_cloud` block under `/api/config`.

- `GET /api/remote-access/status`
  - returns `enabled`, `paired`, `public_url`, `running` (tunnel up), `pid`, `pid_state`, plus `binary_found` / `binary_path` / `binary_version` for the resolved `cloudflared` executable. Use `running: true` to assert the tunnel is up.
- `POST /api/remote-access/vibe-cloud/pair`
  - only for a key the user already has; never ask for one. To bind a computer, see [Bind Avibe Cloud remote access](#bind-avibe-cloud-remote-access)
  - payload: `{"pairing_key": "vrp_..."}`
  - exchanges the one-time key for an OIDC client, tunnel token, and persists the full `remote_access.vibe_cloud` block; on success Avibe launches the cloudflared tunnel
- `POST /api/remote-access/start`
  - payload: `{}`
  - starts the cloudflared tunnel using the persisted binding config
- `POST /api/remote-access/stop`
  - payload: `{}`
  - stops the cloudflared tunnel; configuration is preserved so `start` can resume later
- `POST /api/remote-access/optimize-route`
  - payload: `{}`
  - starts one guarded make-before-break route evaluation; it does not override a pinned protocol
- `GET /api/remote-access/network-interfaces`
  - returns currently assigned, up, non-loopback local source addresses that may be selected for cloudflared
- `POST /api/remote-access/settings`
  - payload: `{"transport_protocol":"auto|quic|http2","auto_recovery":true,"optimization_profile":"stable|balanced|low_latency","edge_ip_version":"4|auto|6","edge_bind_address":""}`
  - applies policy-only changes immediately; Connector-affecting changes start and verify a replacement before draining the previous Connector, and keep the previous persisted settings when the replacement cannot become ready
- `POST /api/remote-access/diagnostics`
  - payload: `{}`
  - returns bounded DNS, TCP/HTTP2, and observed-active-QUIC reachability without exposing probe targets or local interface addresses
- `GET /auth/callback`
  - OIDC redirect target used by avibe.bot during sign-in. Browser-driven; do not call directly from automation.
- `GET /api/session`
  - always returns `200` with an auth-state payload, never `401`. Three shapes: `{"remote": false}` when remote access is not configured for this request, `{"remote": true, "authenticated": false}` when remote access is on but the caller has no valid session cookie, and `{"remote": true, "authenticated": true, "email": "..."}` when signed in. Check `authenticated` to gate behavior; do not poll for HTTP status codes.
- `POST /auth/logout`
  - clears the avibe.bot session cookie on this device. Does not stop the tunnel.

The session cookie is bound to the tunnel session and expires after roughly 24 hours; the server slides the TTL when activity reaches the half-life. Do not invent custom auth headers — rely on the existing cookie issued by `/auth/callback`.

Treat `tunnel_token`, `instance_secret`, `session_secret`, and `client_id` from `remote_access.vibe_cloud` as opaque secrets.

### Bind Avibe Cloud remote access

Goal: connect the local Web UI to `avibe.bot` so it is reachable from another device. There is no key to copy.

- On a computer with a screen, the user opens Avibe there, goes to Devices and turns on remote access.
- On a server, the user runs `vibe remote login` by hand in a terminal there (an SSH session works). It prints a link; they open it on any device, sign in and choose a name, then confirm the account and the address in the terminal.

You cannot do either for them: whoever is confirmed becomes the owner of this Avibe and can open everything in it. Verify afterwards:

```bash
vibe remote status --json         # paired: true, public_url, running: true
vibe remote stop                  # stop tunnel; keep config
vibe remote start                 # bring tunnel back up
```

Then have the user open `public_url` and sign in with the same avibe.bot account.

Treat a pairing key, the tunnel token, instance secret, and session secret as opaque. Never echo them in chat replies.

### Binding a computer again

When `vibe remote status` prints a `Binding:` line (or `binding_state` in `--json`), or `vibe remote start` says avibe.bot is refusing this computer's binding, the binding needs the user at that computer. You cannot do it for them: `vibe remote rebind` asks its questions at a terminal and refuses an Agent, a Task, a script or a pipe.

Tell the user to run `vibe remote rebind` by hand in a terminal on that computer (an SSH session works), and that it explains both ways before it changes anything: binding the same Avibe again in a browser at the computer's own address, or binding it as a new computer. Do not edit `remote_access` config or files under `state/` to work around a refused binding, and do not pair over it with a key.

### A new device that waits to be confirmed

With "New devices need my confirmation" on (Settings > Devices, off by default), a device that signs in for the first time waits on a page until the user confirms it: on a device already confirmed, on the computer that runs Avibe (open Avibe there), or with `vibe remote allow` in its terminal. `vibe remote status` says how many wait. You cannot answer or turn the switch for them; tell them where to.
