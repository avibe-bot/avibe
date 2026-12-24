# Native device transport (#5199)

## Change contract

Every remote path to an instance — iroh direct, iroh relay, and the Cloudflare
tunnel — is equally secure for native device requests and Health data, exactly
as it is for Web, chat and other remote traffic. The native device channel
follows the same routing policy as the page: the choice between direct, relay
and tunnel is only about connection experience, and when direct and relay are
unavailable, device requests and Health data fall back to the tunnel like any
other remote traffic. There is no iroh-only route for the device channel, no
native route admission gate, and no `secure_connection_required` refusal.

The earlier "iroh-only native device requests" plan (2026-12-18) introduced a
device-specific secure transport, an ingress gate
(`REQUIRE_DIRECT_INGRESS_FOR_NATIVE_DEVICE_CHANNEL`), and runtime recording of
`secure_issued_at` on each credential digest. That plan was withdrawn on
2026-12-23 (#5199): Avibe treats iroh direct/relay and the Cloudflare tunnel as
equally secure, and the switch is for connection experience, not a security
layering. The code owner and the owner both agreed.

What was retained:

- The `secure_issued_at` column and its additive migration
  (`storage/alembic/versions/20261219_0124_device_secure_issuance.py`) stay, so
  already-upgraded registries keep the same schema. Nothing reads or writes the
  column at runtime, and no new migration is added.

What was removed:

- The native device route admission gate and its release switch.
- The runtime read/write of `secure_issued_at` during credential installation.
- The iOS iroh-only device route, its "waiting for a secure connection" state,
  and the secure-transport rotation of pre-upgrade credentials.

## Verification

- Device requests and Health data fall back to the Cloudflare tunnel when no
  direct or relay path is available, like the page.
- The migration head and its manifest stay unchanged, and no runtime path reads
  or writes `secure_issued_at`.
