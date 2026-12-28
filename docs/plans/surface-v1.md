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
kind, display name, and Bot. The Owner sends the resulting code back to the
Surface by a private channel. The code and matching digest together redeem
only the bound operation, once, within 120 seconds. Successful redeem stores
only the digest. The bearer first travels in the connection Authorization
header. Persist the candidate bearer before redeem so a lost acknowledgement
can be checked by connecting with that candidate.

Run the management commands in the local Owner's terminal. Each command uses
the existing private Controller control channel and prints a JSON object.

| Owner command | Success |
| --- | --- |
| `vibe surface invite --kind phone --name NAME --credential-digest DIGEST [--bot BOT]` | `{code, expires_at}` |
| `vibe surface rotate SURFACE_ID --credential-digest DIGEST` | `{code, expires_at}` |
| `vibe surface revoke SURFACE_ID` | `{surface_id, revoked_at}` |

The only native enrollment HTTP operation is `POST /api/surfaces/v1/redeem`
with `{code, credential_digest}`. On success it returns `{surface_id, kind,
display_name, target, manifest}`. Expiry and revocation timestamps are Unix
seconds. The registration kinds are `phone`, `voice_box`, `mobile`, `headset`,
and `web`. They are labels for this transport and do not imply hardware or
browser integration. Display names are 1–120 Unicode characters and do not
establish identity. The body is a strict JSON object up to 4096 bytes, with no
unknown or duplicate fields. URLs are canonical and carry no query. The
redeem response has `Cache-Control: no-store`.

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

Use `WS /api/surfaces/v1/conversations` on a literal loopback peer and loopback
Host (including `localhost`). Off the host, use `WSS` via an existing declared
HTTPS proxy origin with a trusted proxy peer and a single private client
address verified and overwritten by that proxy. Both redeem and connect
require this route or direct loopback. Managed ingress and tunnel requests,
browser Origin or Cookie headers, WebSocket subprotocols, and query strings
are refused. The native bearer is `Authorization: Bearer <credential>`.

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
routing values. Keep them out of labels and speech. The redeem response only
contains the routing target. The display name is server-supplied presentation
data and may not be sent in `surface.open`.

```json
{"type":"surface.ready","surface_id":"sf_0123456789abcdef0123456789abcdef","connection_id":"sc_0123456789abcdef0123456789abcdef","target":{"bot":"main","conversation":{"kind":"main"},"display_name":"Vibey"},"manifest":{"protocol":"avibe-surface-v1","capabilities":["heartbeat","close"]},"context_policy":"full_partner_context_v1","limits":{"max_frame_bytes":4096,"heartbeat_timeout_seconds":45,"heartbeat_min_interval_ms":250,"max_connections_per_surface":1}}
```

The client sends `{"type":"heartbeat"}` and receives the same shape. Send at
least once every 45 seconds and leave at least 250 ms between sends. A client
can send `{"type":"close"}` for a normal WebSocket close (1000). The server
allows one active connection per Surface across both routes and at most 32
Surface connections per instance. Only authenticated links reserve those
slots. Each listener has a separate budget for unverified attempts shared by
redeem and connect. The public listener releases a connect attempt when the
Controller accepts the authenticated socket; the Controller releases its own
attempt after invitation or credential validation. Saturated admission or a
full queue of verified operations returns `429 surface_busy`. Owner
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
unchanged executable Session state. A real phone, LAN TLS installation, and
remote account admission are outside this validation run.
