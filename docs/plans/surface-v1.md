# Surface v1 identity and empty transport

This is the runtime contract for [#6725](https://github.com/avibe-bot/avibe/issues/6725).
A Surface is a device registry link owned by the instance Owner. It has one
registered Bot, defaulting to `main`. Opening a connection confirms that
binding and performs no Session work.

## Enrollment

The Surface generates a new random 32-byte value and encodes it as unpadded
base64url. Its `credential_digest` is the lowercase hex SHA-256 of the ASCII
encoding, using the device registry's digest convention. The Surface keeps
its bearer and gives the Owner only the digest. The Owner controls the link's
kind, display name, and Bot. Persist the candidate bearer before running the
Owner command so a lost acknowledgement can be checked by connecting with
that candidate. The bearer first travels in the loopback connection's
Authorization header.

Run the management commands in the local Owner's terminal. Each command uses
the existing private Controller control channel and prints a JSON object.

| Owner command | Success |
| --- | --- |
| `vibe surface invite --kind phone --name NAME --credential-digest DIGEST [--bot BOT]` | Activated `{surface_id, kind, display_name, target, manifest}` |
| `vibe surface rotate SURFACE_ID --credential-digest DIGEST` | Updated `{surface_id, kind, display_name, target, manifest}` |
| `vibe surface revoke SURFACE_ID` | `{surface_id, revoked_at}` |

`invite` and `rotate` issue and redeem the invitation internally over the
current authenticated control channel. The code can be used once, with the
matching digest, within 120 seconds. After redemption the command prints the
activated identity. It never prints the invitation code or the control
bearer. If the command stops between issue and redeem, the unused invitation
expires and no credential changes. After losing the response, check whether
the candidate can connect before trying again. An unredeemed candidate can be
retried after expiration, or replaced with a fresh digest.

There is no HTTP enrollment route on the Web listener. The Controller
retains the authenticated private `POST /internal/surfaces/v1/redeem` seam
for the CLI. It and the other private operations require a canonical path
without a query and strict JSON objects up to 4096 bytes.
Revocation timestamps are Unix seconds. Registration kinds are `phone`,
`voice_box`, `mobile`, `headset`, and `web`. They label local links and do not
imply hardware or browser integration. The Surface display name is 1–120
Unicode characters and does not establish identity.

Workbench pages, Members, Viewers, and remote account invocations, including
remote Owners, cannot issue invitations, rotate, or revoke. The private
control endpoints require the current control bearer even when an older
local process can call other control routes without one.
An invitation represents the local Owner's
authority. It carries no verified delegate account subject. The target is
fixed at issuance to the actual Bot identity and a different Bot that later
uses the same handle cannot claim the link. The local Owner subject is scoped
to this installation and is never a remote account subject.

Invalid, expired, consumed, or superseded invitations return `401
invalid_invitation`. The runtime caps pending invitations at 32. Bad or expired invitations fail in a read-only
lookup before access to the registry writer. A pending or previously used
credential digest cannot be reserved by another invitation. Rotation changes the credential generation
of the exact link and preserves `surface_id` and its Bot. Revocation is
idempotent for the exact current link. Both operations end that link's active
socket after the registry commit. The instance and its pairing epoch must
still match. A binding retirement invalidates the unpaired generation as
well, so a pair/reset round trip cannot re-enable a pre-pairing credential.

## Connection

Connect from the same machine to `WS /api/surfaces/v1/conversations`. Both the
actual socket peer and the Host must be loopback (Host may be `localhost`).
LAN, declared proxies, forwarded traffic, managed ingress, and tunnels are
outside this contract. Browser Origin or Cookie headers, WebSocket
subprotocols, and query strings are refused. The native adapter uses only
`Authorization: Bearer <credential>`; it needs no control credential or
invitation code. The Controller verifies the Surface credential before the
Web listener upgrades the connection.

Local plugins can also connect over the existing private Controller control
IPC, using `/internal/surfaces/v1/conversations`. The control transport keeps
its own Authorization proof and carries the Surface bearer in
`X-Avibe-Surface-Authorization: Bearer <credential>`. Both transports reach
the same connection owner, which enforces all link and protocol rules.

The first text message within five seconds must be exactly the shape below.
The target is a client assertion. The server compares it with the stored Bot
binding and derives all trusted authority from the link.

```json
{"type":"surface.open","protocol":"avibe-surface-v1","target":{"bot":"main","conversation":{"kind":"main"}}}
```

The server replies with the following shape. `surface_id` remains stable;
`connection_id` is opaque and fresh for each successful open. `manifest` is a
server-owned version and capability declaration stored with the link.
`target.display_name` is the current Bot profile name at open time and is the
value clients must show or speak. The default main Bot display name in this
native protocol is `Vibey`. A reconnect after a rename returns the new name
for the same link. `target.bot` and the conversation selector are protocol
routing values. Keep them out of labels and speech. The command's link
metadata contains only the routing target, with no Bot display name. The Bot
display name is server-supplied presentation data and may not be sent in
`surface.open`.

```json
{"type":"surface.ready","surface_id":"sf_0123456789abcdef0123456789abcdef","connection_id":"sc_0123456789abcdef0123456789abcdef","target":{"bot":"main","conversation":{"kind":"main"},"display_name":"Vibey"},"manifest":{"protocol":"avibe-surface-v1","capabilities":["heartbeat","close"]},"context_policy":"full_partner_context_v1","limits":{"max_frame_bytes":4096,"heartbeat_timeout_seconds":45,"heartbeat_min_interval_ms":250,"max_connections_per_surface":1}}
```

The client sends `{"type":"heartbeat"}` and receives the same shape. Send at
least once every 45 seconds and leave at least 250 ms between sends. A client
can send `{"type":"close"}` for a normal WebSocket close (1000). The server
allows one active connection per Surface across both routes and at most 32
Surface connections per instance. Only authenticated links reserve those
slots. A full queue of verified operations returns `429 surface_busy`. Owner
revocation waits for the registry lock even when the ordinary queue is full
and fences the exact link.
Only UTF-8 text JSON objects of up to 4096
bytes are accepted. Unknown or duplicate keys, unknown types, incompatible
versions, and unexpected frames close with 1008. Oversized messages close with
1009. A revoked, rotated, expired or stale binding closes with 1008. The close
reason is a fixed code, without caller data. The Controller checks the live
binding while idle as well as on activity. Connection admission with invalid
authority is refused before WebSocket upgrade.

## Reserved protocol space

Only the three client frame types above are accepted. The fixed context policy
identifies later partner execution and has no execution effect here. Topics,
`input.*`, reply following, audio, interrupts and remote account admission are
future work. The device registry provides an atomic internal claim keyed by
`(surface_id, request_id)`. `request_transaction(link)` verifies the current
link and owns the writer. Inside it, PR2 calls `claim_request` with the
resolved target and normalized typed input. An equal claim returns the
existing Delivery and Turn IDs when present, and changed input or target
returns `request_conflict`. The same transaction will attach the Delivery.
Claims survive reconnect and rotation, store only a semantic digest, and can
have no Turn yet. The empty wire protocol never creates claims.
`input.accepted` may precede assignment of a `turn_id`. Queued interrupt can
therefore address `request_id`. Later output also reserves an authoritative
revision, a sentence index and character-position playback progress. None of
these are accepted fields in the empty protocol. Durable final messages will
remain Web-visible, and live deltas and audio will be scoped to the originating
Surface. A mixed-source interrupt will have `output_only` scope.

## Compatibility and evidence

Add typed Surface tables to the device registry and use its serialized FULL
writer and pairing retirement boundary. Existing iPhone, browser, voice box
and account state keep their current schemas and interpretation. Upgrade and
explicit test downgrade preserve pre-existing device rows. Supported older
binaries continue to open a compatible additive schema without restamping.

Verify through both FastAPI applications and real private control IPC with a
hermetic SQLite registry. Cover the Owner/Member boundary, replay and expiry,
credential digests, exact-link fencing, strict framing, target binding, and
unchanged executable Session state. Verify that neither a LAN peer nor a
declared proxy can enter and that the Owner CLI activates the stored digest
before the adapter connects. A real Raspberry Pi remains an integration
check; LAN transport and remote account admission are out of scope.
