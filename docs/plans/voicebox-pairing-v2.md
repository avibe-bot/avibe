# Voice hardware code pairing (protocol v2)

Status: implementation contract for the approved first version ("scheme A", owner decision
2026-12-06: random hotspot password). Supersedes the window/bearer bootstrap for new pairings;
the legacy `pair`/`serve` CLI is unchanged. Firmware counterpart: `maxvint/vibey-firmware`
`main/boards/m5stack/avachan/local-voice.md`, section "Code pairing (v2)". Shared vectors:
`tests/fixtures/voicebox-pairing-v2.json`.

## Roles and journey

1. **Owner, Settings → Experimental → Voice hardware** (instance Owner only, server-enforced)
   turns on this computer's connection point: the host starts `serve-v2` on a chosen private IPv4
   of this machine. Nothing listens before that press.
2. Settings shows this instance's **descriptor** to copy:
   `https://<private-ipv4>:<port>/device/v2#<fingerprint>` where `fingerprint` is base64url
   (no padding, 43 characters) of SHA-256 over the DER SubjectPublicKeyInfo of this instance's
   TLS service key (`service-key.pem`/`service-cert.pem`, P-256, generated once per instance
   pairing directory, key file 0600).
3. **On the voice hardware**: its setup hotspot is WPA2 with a random password generated on each
   entry into setup and shown only on its screen. The phone joins, opens the device's own page,
   chooses the home Wi-Fi, and pastes the descriptor into the existing *Custom OTA URL* field.
   Avibe never receives Wi-Fi credentials.
4. The device adopts the descriptor (first trust, or an on-device confirmed change), creates and
   persists a P-256 key, a random 128-bit request ID and a counter **before** its first request,
   then polls `claim` over TLS pinned to the fingerprint. It shows the returned six digits on a
   dedicated panel.
5. The Owner types the six digits in Settings and chooses who answers. The host redeems them.
6. The device's next poll returns `bound`; it then authenticates each voice connection with its
   key. The first successful authentication records `confirmed_at` (evidence the device used its
   key here; not evidence of a voice exchange).

## Device-to-instance wire

All requests use TLS whose server leaf key must hash to the descriptor fingerprint. The device
verifies the pin during the handshake, before sending any application byte, ignores certificate
names and validity dates (the pin replaces them), never follows redirects, and never falls back to
`http`/`ws` or to any other origin.

Every base64url value must be in its single canonical form (unused trailing bits zero); a
second spelling of a key or signature is refused. Encodings: `public_key` = base64url of the 65-byte uncompressed SEC1 P-256 point; `signature` =
base64url of the 64-byte raw `r||s` (IEEE P1363) ECDSA-SHA256 signature; `counter` = decimal integer, `0 < counter < 2^53`,
strictly increasing per device key across every purpose (persist a reserved high-water mark).

Signed bytes, joined by `\n`, ASCII, no trailing newline:

```
avibe-device-v2
<purpose>
<fingerprint>
<fields...>
<counter>
```

| Purpose | Request | Fields |
| --- | --- | --- |
| `claim` | `POST /device/v2/claim`, JSON `{request_id, public_key, device_id, counter, signature}` | `request_id`, `public_key` |
| `ws` | `GET /device/v2/ws` with headers `Device-Key`, `Device-Counter`, `Device-Signature` | `public_key` |

`device_id` is the Wi-Fi MAC for display only; it is never an authenticator.

`claim` responses (`Cache-Control: no-store`):

| Status | Body | Meaning |
| --- | --- | --- |
| 200 | `{"state":"code","code":"012345","expires_in":300}` | Show these digits. Same code while it lives; a new one after expiry or lockout. |
| 200 | `{"state":"bound"}` | The Owner bound this key. Stop showing digits; connect `ws`. |
| 409 | `{"state":"occupied"}` | Another device is bound here. Never overwritten; Unpair first. |
| 401 | `{"state":"unauthorized"}` | Bad signature, replayed counter, or a request ID owned by another key. |
| 429 | `{"state":"busy"}` | Pending-request capacity (8; one per network peer) or per-peer rate limit. |
| 403 | `{"state":"closed"}` | Listener shutting down. |

The `ws` endpoint answers 401 for any unauthenticated, replayed or unbound key, 409 if a voice
connection is already active, and otherwise speaks the unchanged local voice protocol v1.

A device whose `ws` is refused asks `claim` with its key: `bound` means retry later; `code` means
it is not (or no longer) bound, so it shows the digits like a new device. The single invariant is
in [`voicebox-pairing-v2-binding-invariant.md`](voicebox-pairing-v2-binding-invariant.md): a
binding exists only for the key whose code the Owner redeemed; no other path creates one.

## Codes

Six ASCII digits, issued only by the running listener, kept in its memory; the state file holds
`HMAC-SHA256(pepper, request_id ":" code)` and an expiry (300 s). Live codes are unique within the
instance. A code dies when redeemed, when it expires, when the listener starts or stops (the
store drops every pending request and code at both boundaries, so a crashed listener's codes die
on the next start, and turning the connection point off and on clears squatted request slots;
the device files its request again on its next poll), or when five consecutive wrong redemptions
lock redemption for 60 s. Redemption also requires a running listener. Codes never appear in an API response, log, URL or persistent record.

## Owner side

Only after the host verified instance-Owner admission, it calls `avibe_device.v2_service`
(`API_VERSION = 2`): `status`, `start(bind, port)`, `stop`, `bind(code, bot)`, `target(bot)`
(stopped listener only), `unpair(binding_id)` (conditional on the binding the Owner saw) and
`reset` (only for an unavailable pair, listener stopped). A host
that cannot import it treats code pairing as unsupported. Redemption is atomic: one binding per
instance, never overwritten, the matching request's key becomes the binding, every other pending
request is dropped. Projections carry only `binding_id, device_id, bot, created_at, confirmed_at`,
the listener address and the descriptor.

## Failure and recovery

- Owner response lost: `status` shows the binding. Device response lost or both sides restart:
  the binding is the device's public key, so the device recovers by signing with the key it
  persisted before its first request; there is no secret to redeliver and no second binding.
- Another instance, wrong fingerprint or downgraded transport: the TLS pin fails on the device;
  a signature made for one fingerprint fails verification at any other instance.
- Unpair removes the binding and fences live voice connections. The old key can only ask for a
  new code, which binds nothing until the Owner types it.
- The state file is the authority over the identity it names. A missing, unreadable or mismatched
  pair fails closed (`state_unavailable`) until the Owner presses **Reset pairing**, which takes
  the listener lease and recreates both; every device then pairs again. A transient read error
  fails one operation only. Restoring a backup restores the pairing it recorded.
- Physical extraction of the device key from unencrypted flash is out of scope; Unpair is the
  remedy.

## Validation

`tests/test_device_pairing_v2.py`: synthetic devices, isolated state, loopback TLS listener (code
→ Owner redemption → `bound` → authenticated voice upgrade → `confirmed_at`), wrong pin, plain
HTTP, replay, cross-instance signature and code, takeover attempts, rotation and lockout,
concurrent redemption, lost responses with restarts, conditional Unpair, canonical encodings,
code invalidation at listener boundaries, identity recovery after a torn write, and secret-free
projections. Scenario catalog: AUTH-SETUP-937/938. Firmware evidence lives with the firmware change.
