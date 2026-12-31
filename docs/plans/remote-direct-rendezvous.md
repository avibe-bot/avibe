# Remote direct paths: rendezvous contract

Status: **Phase 0 contract and endpoint.** The route and its state exist; no transport publishes an endpoint yet, so every instance answers `unavailable` and clients stay on Cloudflare. Phase 1 adds the transport. Parent plan: [`remote-direct-paths.md`](remote-direct-paths.md), decisions 3 and 8 and section 4.

## 1. Purpose

Before the iOS App can dial an instance directly, it must learn the instance's transport endpoint ID and the addresses it can be reached on, from a source it already trusts. That source is the instance itself, over the existing authenticated origin `https://<instance>-app.avibe.bot` through Cloudflare Tunnel. The instance generates an ephemeral endpoint key at each service start and publishes only the public half here. avibe.bot never stores an instance's LAN addresses.

The answer is public endpoint information for one signed-in session. It is not a credential. A client that connects with it still passes the strict ingress ([`remote-direct-ingress.md`](remote-direct-ingress.md)) and the ordinary remote authentication for every request.

## 2. Request

```http
POST /api/direct/rendezvous
Origin: https://<instance hostname>
Cookie: <remote session>; vibe_csrf_token=<token>
X-Vibe-CSRF-Token: <token>
Content-Type: application/json

{"version": 1, "client_endpoint_id": "<64 lowercase hex characters>"}
```

- `client_endpoint_id` is the App's own iroh endpoint ID (its Ed25519 public key in iroh's canonical lowercase hex). The App generates a fresh endpoint key per launch and sends only the ID.
- The caller must hold a current remote session for this instance. Any instance role may ask (Viewer and above): the direct path is transport, not a permission.
- It is a `POST` because it records the client's admission (section 4), so the usual Origin and CSRF checks apply.
- An optional `listener_faults` array reports up to five client listener faults. Each entry has exactly `step` (`bind`, `waiting`, `ownership`, `deadline`, `foreign`, `socket` for a listening socket that failed while serving, or `late`), `code` (a signed 32-bit integer error code), and `background_seconds` (an integer from 0 through 2147483647). `late` (since 2026-11-27) is not a failure: the listener's first bind was confirmed only after the page's first load had gone ahead without a route, so that page started on the tunnel. Its `code` is how long that bind took, in milliseconds, from 0 through 2147483647; a negative one makes the entry malformed. An instance from before `late` ignores a report that carries it. The shared request decoder applies the same body limits as before; a body it rejects never reaches this handler. After decoding, the instance ignores the entire field if any entry is malformed or the array exceeds five entries. Otherwise it logs one INFO line per entry with only those fields. These diagnostics do not affect the answer or admission and are not retained in rendezvous state.
- An optional `leg_faults` array reports up to five direct legs of a desktop client that did not end in a working stream, and its strict-mode reverts (decided 2026-11-26, after a desktop on a hotel network failed every direct connection with nothing on either side to say why). Each entry has exactly: `stage` (`rendezvous`, `dial` for the QUIC connection to the instance, `open` for a stream on it, `connect` for the CONNECT and its answer, `tls` for after the `200` and before the page's TLS got its first bytes back, `health` for a request on that TLS, `handover`, or `revert`); `code` (`timeout`, `refused`, `unreachable`, `denied`, `status` for an answer that was not `200`, `closed_by_page`, `closed_by_peer`, `lost_race` for a leg dropped because the tunnel's was committed first, `proxy_auth`, `expired`, `invalid_offer`, `no_permitted_path` for a connection none of whose paths the choice allows, `listener_closed`, `superseded` for a link withdrawn for a newer one or a changed selection, `not_ready`, `connection_ended`, `invalid_head`, `other`, or, for an answer in which the instance itself said it has nothing to dial, one of `not_ready_certificate`, `not_ready_owner_required`, `not_ready_not_running`, `not_ready_permission`, `not_ready_transport`, `not_ready_disabled`, `not_ready_no_address`, `not_ready_other`, by the family of the reason it gave; or, since 2026-11-27, what `no_permitted_path` used to cover, told apart: `path_unselected` for a connection with no selected path at all, and `path_refused_<class>` for a selected path whose address the offer does not permit, by the class of that address: `relay`, `private`, `cgnat` (100.64/10, which a tailnet uses), `ula`, `linklocal`, `loopback`, `public`, `global`, `nat64`, `mapped`, `other`. A class, never an address. A desktop from before the split still sends `no_permitted_path`; an instance from before it ignores a report that carries one of the new codes). The two lists are the desktop transport's own classification (`Stage` and `FaultCode` in `desktop/src-tauri/src/direct/transport.rs`), and change with it; `path` (`lan`, `punched`, `relay`, or `none`); `strict` (a Boolean: the leg ran with only the direct path and the relay allowed); `ms` (how long that stage ran, an integer from 0 through 2147483647); and `count` (how many equal entries in a row this one stands for, from 1 through 2147483647, so that one repeated failure does not fill the record). The words are fixed and carry no address, identifier or host name. The instance ignores the entire field if any entry is malformed or the array is empty or longer than five; otherwise it logs one INFO line per entry with only those fields. Like `listener_faults`, it does not affect the answer or admission and is not retained, and an instance from before this field ignores it. Delivery is best effort. The client sends each entry with the next request and keeps it until a request is answered with a `200`, for as long as it is retained: an entry can be lost (pushed out by newer ones before any request is answered, or the client stops), and can arrive more than once (each time the instance takes a request whose answer is then lost). A leg that fails while the tunnel is down as well is reported only if a later request gets through while it is still kept.
- An optional `path_use` array is a client's account of which leg carried its page's connections (decided 2026-11-26: off the LAN the direct links came up, by relay and sometimes punched, but the pages hardly used them, and nothing recorded why). At most ten entries, each for one minute and one direct path present in it. An entry has the following required keys, plus optional `app` (the sending client's own build, 1–32 printable ASCII characters including space, no trimming; omit if unknown). Tagged and untagged entries may be mixed. The instance appends `app=` only when present, percent-encoding punctuation and spaces outside `[A-Za-z0-9._~+-]` so the build stays one log field. Older receivers discard a batch with this new key. Required keys: `client` (`ios` or `desktop`); `age_min` (minutes before the report, 0 through 1440; no wall time); `path` (`none`, `lan`, `punched`, `relay`); the counts `direct` and `tunnel` (connections each leg carried), `raced`, `direct_won`, `tunnel_won`, and for connections that were not raced `no_direct` (no usable direct path), `sticky` (the direct leg tried alone), `strict` (only the direct path and the relay allowed), `tunnel_only` (the user's choice, or no permission); `direct_failed` and `direct_timed_out`; `direct_ms` and `tunnel_ms` (the winner's median time to ready; a loser is cancelled when the other wins, so a margin between the two is not known); `handover_asked`, `handover_done`, `handover_refused`, and `handover_rule` (the rule that refused most: `none`, `not_usable`, `other_documents`, `relay_path`, `spacing`, `cap`, `fruitless`); `retired` and `retired_rule` (why most links of the minute were withdrawn: `none`, `path_monitor`, `lease`, `revocation`, `strict_revert`, `idle`, `background`, `network_change`, or one of the `leg_faults` codes). Counts and milliseconds are integers from 0 through 2147483647. The instance ignores the entire field if any entry is malformed or the array is empty or longer than ten; otherwise it logs one INFO line per entry with only those fields. It does not affect the answer or admission and is not retained. **The unit is a connection the page opened through the client's own listener, not a request.** With HTTP/2 a page sends everything on one connection, and a page that stays on a connection it made before the direct route existed never reaches the listener: its client cannot count it.
- **What the Desktop sends** (2026-11-27). `leg_faults`, two kinds of entry. A refresh of the rendezvous that did not renew the link, with the stage and code at which it ended: `rendezvous` (the request failed, was refused, or its answer was unusable, the `not_ready_*` codes included; `timeout` whether the page's own four seconds or the Desktop's five ran out), `dial` (the connection to the instance), `open` and `connect` (the probe stream and its answer), or `handover` (the check right after the probe: `path_unselected`, `path_refused_<class>`, `listener_closed`). `ms` is how long that stage alone ran, read where it failed: the request for `rendezvous`, the connection attempt for `dial`, the stream for `open`, the time from the CONNECT's head to its answer for `connect`, and `0` for a check. An earlier stage's time and the clean-up after the failure are not in it. And each withdrawal of a published link: stage `handover`, the code that withdrew it, the kind of path the link was last on (also when new connections had already left that path), and how long it lived from its publication. The code is what the withdrawal was decided on: `superseded` only for a link replaced by a newer offer, a changed selection, or the end of the session; `denied` or `refused` for a refresh the instance refused; the answer's own code (`not_ready_*`, `invalid_offer`) for an answer that is no offer; and for a link that had nothing left, whether its own monitor finds that or a refresh that failed to renew it, the loss that was seen: `expired`, `connection_ended`, `path_unselected`, or `path_refused_<class>` when the connection's selected path moved to an address the offer does not permit. The path is the one the link was published on, then each permitted one its monitor saw, in order. `strict` says the session was in 「仅直连和中继」 at that moment. The Desktop sends no other stage and none of the other codes; the instance's list is wider than what one client uses. `path_use`: for each minute that is over and each kind of direct path new connections preferred in it, the authenticated CONNECTs of its windows by what became of them: `direct`, `tunnel`, and `direct_failed` for one answered `502` after a direct open was started for it (in 「仅直连和中继」, or beside the tunnel on a link that was up); `strict`, those decided in 「仅直连和中继」, carried or not; and `retired` with `retired_rule`, the links withdrawn in that minute and the code most of them had. A CONNECT that waited in 「仅直连和中继」 for a link that did not come is `strict` and no `direct_failed`: no open was started. Not in any count: a `502` for which only the tunnel was tried (no link was up), and one whose tunnel leg was ready and then closed by a cut-over. A connection whose direct leg failed while the tunnel carried it is counted under `tunnel` only, so the Desktop's `direct_failed` is lower than the direct legs that failed. The Desktop does not send the rest yet, and those keys are `0` or `none` in its entries: the race's counts and timings (`raced`, `direct_won`, `tunnel_won`, `direct_ms`, `tunnel_ms`), why a connection was not raced apart from `strict` (`no_direct`, `sticky`, `tunnel_only`), `direct_timed_out`, and the hand-overs. For a path that carries traffic the Desktop reports only its kind (`lan`, `punched`, `relay`); the class of its address is in the instance's own path line (`scope`). Both lists are taken for one request and kept again if the instance did not answer it with a `200`; delivery is best effort as above, with these bounds: the last five faults, and at most thirty minute entries no older than a day, are kept meanwhile. A window that is not routed through the listener is in neither list: the instance's own count below is what sees it.
- The instance’s `direct path connection=…` log adds `client=ios|desktop|browser|unknown` from the registered session kind on the matching current admission. A legacy report or missing, conflicting, retired or expired attribution is `unknown`. This is a presentation hint, not authority; the line carries no client build, endpoint key or session ID.
- `handovers` is an optional array of 1–8 completed iPhone hand-over observations, oldest ask first. Each entry has exactly seven fields: `age_s` (seconds from the ask to this report, 0–86400), `ms` (milliseconds from ask to answer), `refused` (`none`, `not_usable`, `other_documents`), `other` (`none` unless another document blocked the hand-over; otherwise `voice`, `child`, `runtime`, `unloaded` for a WebView without an address, or `unknown`), `closed` (tunnel connections actually closed), `kept` (busy connections left open), and `path` (`none`, `lan`, `punched`, `relay`). `ms`, `closed` and `kept` are integers from 0 through 2147483647; no Boolean is an integer on this wire. An accepted ask can close zero connections; the existing per-minute `path_use.handover_done` still counts accepted asks, not closures. After normal request decoding and authentication, the instance validates the entire field before logging one INFO line per entry in the supplied order. A malformed, empty or oversized batch produces no lines, and changes neither sibling diagnostics, admission nor the response. Nothing is retained in rendezvous state. Older instances ignore this top-level field; an entry is a best-effort client report, not proof of the caller's platform or a unique event.
- **The instance's own count** covers what the clients cannot. For each remote session and each minute with traffic, the instance counts the requests whose session it accepted, by how they arrived: through the direct ingress, or any other way. It logs one line once the minute is over: `direct path_use ingress session=<n> role=<owner|member> minutes_ago=<m> direct=<count> other=<count>`. `other` means "not through the direct ingress" and no more: the instance knows a direct-ingress request by its own listener, and for the rest it checks the host name the request carries, not where the request came from. In practice that is the tunnel, but the number is not a verified count of tunnel traffic. A request is counted where its session is accepted as current: at the gate every route that needs a session passes, and at `/api/session`, which reads the session itself. The same observation is told to the page on that request's answer, as the header `X-Avibe-Via: direct` or `other` (since 2026-11-27), when the answer itself says `no-store`: the page's live stream is a connection of its own, so only a request's own answer says how the page's requests arrive (`remote-direct-ios.md`, "What the page shows"). No answer without an accepted remote session carries it, and none that a cache may keep: the header is added only where the answer carries an actual `no-store` directive (a whole token of its `Cache-Control`, all lines read as one list; a value with any quoted string is not read at all, because the instance does not parse them as a cache does), so that the word can never be given again for a request the instance did not see (after the client changed paths, or by a shared cache to another client). An `/api/` HTTP answer with no route-specific policy now receives `Cache-Control: private, no-store`, so ordinary signed-in API answers carry the word too. Existing cache policies still win: cacheable avatars, static files and cacheable Show responses never report an arrival path. The page's session check, which begins every stream, is `no-store` and carries it. Not counted: individual WebSocket frames (the event WebSocket adapter counts one accepted stream open), requests the instance answers without reading a session (its page shell and assets, `/health`, `/api/csrf-token`), and the few other routes that pass no gate (`/auth/*`, `/api/cloud/token`, public Show pages). A session is named by a small number given in the order sessions were first seen since the process started; nothing of its identity is logged. The number is a pseudonym, not anonymity: lines with the same number are the same session for as long as the instance keeps its key (the 256 most recently seen), and a session dropped from that set is numbered anew. The line is written when a later request of any remote session, or the status heartbeat, finds the minute over, so the last minute before a silence appears up to five minutes late. At most 64 sessions get a line of their own in one minute; the rest share `session=0 role=several`.
- **Hourly changes of minute majority (instance).** For each session with an individually counted minute in a completed hour, `direct path_use hourly` logs its existing session number, `hours_ago`, and four disjoint counts: `to_direct`, `to_other`, `gap_to_direct`, and `gap_to_other`. Every nonempty minute with more direct than other arrivals votes direct, and vice versa. A tie supplies traffic but no vote. The first vote is a baseline. A change belongs to the later vote's hour; it counts in a `gap_` field instead if any two consecutive arrivals for that session between the votes were **more than 90 seconds** apart. An exact 90 seconds is not a gap. The clock is elapsed time including suspend, not wall time or log-write time. A delayed flush emits only completed active hours, including zero-change rows. Pooled minutes produce no hourly row and break the comparison for the affected sessions. A forgotten or restarted session history cannot contribute a change from its previous number. These are changes of the majority of observed requests, not counts of hand-overs, link failures, or evidence the app was in the background; `other` need not be a tunnel. No timestamps or new identifiers are logged.
- **Optional page hand-over report.** On an ordinary same-origin `/api/` HTTP request whose remote session is accepted, the instance reads a single request-only `X-Avibe-Page: <word>` or `X-Avibe-Page: <word>;hold=<ms>`. The allowed words are `no_path`, `on_path`, `not_ready`, `verdict`, `spacing`, `cap`, `quiet_request`, `quiet_socket`, `quiet_frame`, `not_ours`, `asked` and `idle` (eligible, but no attempt under way). The hold is canonical ASCII decimal from `0` to `1000`; `1000` means at least one second. Unknown words, repeated fields, extra parameters or malformed numbers discard the entire sample, not the request or its arrival count. The existing minute line appends `page_last`, `page_seen` (distinct words, sorted), `hold_count` and, only for a nonzero count, `hold_max_ms`. With no valid sample, or on the pooled overflow line, there is no suffix. The last word is the last valid observation counted by the instance; several pages can share a session. These samples do not establish event order, time spent in a state, unique holds or the actual transport. They are never echoed and change neither admission nor routing.
  Sender and receiver have different scopes: the page may attach the field only to its own `/api/session` read, using Fetch `mode: same-origin`; the receiver accepts it on ordinary authenticated API requests, never a WebSocket handshake. Piggyback a changed word (or refresh after ten seconds), and send the hold once after it ends even when no refresh is due. Never generate a request just for the report or attach it to a request that could forward it to another origin on redirect. Older pages send nothing; older instances ignore the field.
- The optional root lists `public_faults` and `route_fallbacks` are independent iPhone diagnostics. Each accepts 1–5 rows with an integer `count` from 1 through 2147483647 (not a Boolean). A `public_faults` row has exactly `cause` and `count`: the cause is `address_benchmark`, `address_private`, `address_other`, `dns_failed`, `connect_timeout`, `connect_refused`, or `connect_other`. A cause may appear only once per batch. A `route_fallbacks` row has exactly `reason` and `count`: `open_failed` or `open_timed_out` when the first load fails or times out after all listener connections failed without carrying traffic, or `retry` when the user retries a second time. Count the activation that excludes the host from the listener, not subsequent requests or successful loads. Neither list includes the host, address, ID, or time. The instance validates a whole list before logging one line per entry; a bad list does not suppress its sibling or affect the offer or admission. Older receivers ignore the new roots.
- An optional root `startup` array reports up to five restored-instance cold starts from the iOS app, oldest first. Send an entry only when both measurements exist. It has exactly `bind_ms` (first bind start to readiness confirmed, including the ownership check), `visible_ms` (application launch to the first uncovered cached or loaded live page), `late` (Boolean: bind confirmed after the open’s wait cap expired) and `visible` (`cached` or `live`, whichever appeared first). Both times are continuous-clock integer milliseconds in `0..2147483647`, inclusive. The instance validates the entire list before logging one line per entry; a malformed list changes neither the offer nor any other diagnostic list. No address, identifier, build or wall time is sent here.
- An optional `slow_store_removals_ms` array reports up to five durations, in milliseconds, of the iPhone App's WebKit store removals that took over a second (WebKit answers a removal only once the store's web process has exited). Each entry is an integer from 0 through 2147483647. The instance ignores the entire field if any entry is malformed or the array is empty or longer than five; otherwise it logs one INFO line per entry with only that number. Like `listener_faults`, it does not affect the answer or admission and is not retained. Only removals that finish while the App runs are reported, so the slowest (one killed with the App, or never answered) are missed: the numbers undercount the tail.
- The optional `returns` array reports completed iPhone foreground visits beside `path_use`. The instance checks only the last eight rows. Each requires `age_s` (background seconds, clamped to 0–86400), `bg` (off/kept/reopened), `reason` (bind/pref/negative/deadline/stale/none), `old_public` (−1/0/1), `backend` (public/direct/none), `result` (direct/other_only/idle/unknown), and integer milliseconds since return (`off_ms`, `bind_ms`, `on_ms`, `select_ms`, `usable_ms`, `pref_ms`, `release_ms`, `connect_ms`, `first_ms`, `end_ms`; −1 if unobserved, capped at 600000). `client` must be `ios` if present; `app` (1–32 ASCII digits or dots) logs as `unknown` if missing or invalid. Extra keys are ignored. Each valid row gets one local `direct return` line; invalid and excess rows share one `dropped` count capped at 99. Older instances ignore the field. It affects neither the offer nor sibling reports.
- The optional `turn_card` array reports dry-run Lock Screen card departure checks beside `returns`. The instance checks only the last eight rows. Each requires `age_s` (seconds since leave, clamped to 0–86400), `outcome` (`would_start`/`setting_off`/`system_off`/`not_active`/`not_running`/`other_instance`/`not_confirmed`/`no_turn`/`already_shown`/`no_push_registration`), `lookup` (`none`/`pending`/`ok`/`no_active_turn`/`refused`/`no_answer`/`bad_answer`), and integer milliseconds `lookup_ms` and `running_ms` (−1 if unknown, capped at 600000). `client` must be `ios` if present; `app` (1–32 ASCII digits or dots) logs as `unknown` if missing or invalid. Extra keys are ignored. Each valid row gets one local `turn card` line; invalid and excess rows share one `dropped` count capped at 99. Older instances ignore the field. It affects neither the offer nor sibling reports.

| Condition | Answer |
| --- | --- |
| No session, or an invalid one | `401 remote_access_login_required` (the existing gate) |
| Access revoked | `403 remote_access_revoked` (the existing gate) |
| A local or setup-host request with no remote session | `403 remote_session_required` |
| Missing or wrong Origin or CSRF token | `403` (the existing gate) |
| Wrong `version`, or `client_endpoint_id` not 64 lowercase hex characters | `400 invalid_request` |

## 3. Response

Always `200` with `Cache-Control: no-store` once the request is valid.

### Ready

```json
{
  "version": 1,
  "status": "ready",
  "instance_id": "inst_…",
  "hostname": "alex-app.avibe.bot",
  "generation": "5f1c9a0b2d3e4f60:3",
  "issued_at": 1800000000,
  "expires_at": 1800000300,
  "alpn": "avibe-direct/1",
  "endpoint": {
    "id": "<64 lowercase hex characters>",
    "addresses": [
      {"kind": "lan", "address": "192.168.1.20:51234"},
      {"kind": "ipv6", "address": "[240e:b86:551:7700::1]:51234"}
    ],
    "relay": null
  },
  "client": {"endpoint_id": "<the request's client_endpoint_id>", "admitted_until": 1800000300}
}
```

| Field | Meaning |
| --- | --- |
| `instance_id`, `hostname` | The instance that answered and the one hostname the direct path serves. |
| `generation` | Opaque. Compare consecutive ready answers across all clients: advance on a change to protocol version, ALPN, instance endpoint key, canonical offered addresses (including kinds), relay URL or policy. Ignore observations never offered, refusals and lease timestamps. Withdrawal, rekeying and policy changes invalidate the old generation even between offers. Never reuse a retired generation, including across service restarts. |
| `issued_at`, `expires_at` | Unix seconds. The answer is valid for 300 seconds. |
| `alpn` | The application protocol the client must offer when it dials. |
| `endpoint.id` | The instance's endpoint ID. The client dials this identity and no other. |
| `endpoint.addresses` | Socket addresses to try. `lan` is a private IPv4 or unique-local IPv6 address, reachable from the same network. `ipv6` is a global IPv6 address. Order carries no preference; iroh chooses the path. |
| `endpoint.relay` | `null` until Phase 2, then the relay URL and a short-lived capability. |
| `client` | The admission recorded for the caller's endpoint. |

Loopback, link-local, unspecified, multicast, shared (CGNAT), documentation, IPv4-mapped, and public IPv4 addresses are never listed: nothing in Phase 1 can make a path to them work. At most eight addresses are listed.

### Unavailable

```json
{
  "version": 1,
  "status": "unavailable",
  "reason": "not_running",
  "instance_id": "inst_…",
  "hostname": "alex-app.avibe.bot",
  "retry_after_seconds": 60
}
```

| `reason` | Meaning |
| --- | --- |
| `not_running` | No transport endpoint. Every instance answers this until Phase 1. |
| `no_reachable_address` | The endpoint exists but has no address a client may be told about. |
| `hostname_not_direct` | The session is on a custom hostname. The direct path serves only the managed hostname. |
| other values | Reserved for Phase 1 (for example a disabled setting or a missing certificate). A client treats every unknown reason the same way. |

The client keeps using Cloudflare and may ask again after `retry_after_seconds`.

## 4. Admission

A ready answer admits `client_endpoint_id` to the transport until `admitted_until`. Phase 1's transport closes a connection whose peer endpoint ID is not admitted, before reading any stream. So a device that has never signed in cannot reach even the ingress.

- Admission is bound to the session's subject, held in memory only, and bounded: eight client endpoints per subject, 256 in total, oldest dropped first.
- It ends at `admitted_until`, when the instance endpoint key changes, and when the service restarts. A client that keeps using the direct path asks again before expiry.
- Admission is not authorization. A user whose access is revoked may keep an admitted transport peer for up to 300 seconds, and every request inside it is still refused by the remote session check.
- Same-origin page content, such as a Show Page a signed-in user opens, can call the endpoint with that user's session. It learns what that user may learn and can admit an endpoint ID of its choosing; the admitted peer still meets the ingress and the session check.

## 5. What the client must do

1. Ask through Cloudflare first. The direct path does not exist until a ready answer arrives. Later refreshes may use either path; both reach the same instance behind the same public certificate.
2. Make the request from native code, as a same-origin request to the instance on the account's data store, and use only the answer that request returned. Do not accept an answer handed over by page content: Show Pages are same-origin with the Workbench and can reach the native bridge, so an Agent-authored page could supply a forged one.
3. Accept a ready answer only if `version` is one it supports, `instance_id` and `hostname` match the instance the user selected, `client.endpoint_id` is the one it sent, and the answer has not run out. The client measures that on a clock that never runs backwards, without comparing its wall clock with the instance's: the answer lasts `min(expires_at - issued_at, client.admitted_until - issued_at, 300)` seconds from the moment the client sent the request. The instance issued the answer after that moment, so the client's deadline is never later than the instance's own.
4. Probe only addresses it can check for itself: private IPv4 or unique-local IPv6 for `lan`, global unicast IPv6 for `ipv6`, at most eight per answer. The App holds the user's Local Network grant; an answer must not be able to point it at anything else.
5. Dial `endpoint.id` with `alpn` at those addresses, using no public or multicast discovery. Reject a peer with any other identity.
6. Tag every probe and transport decision with the account, instance, and `generation` it belongs to. Drop state tagged with a generation the latest answer no longer carries, and never let a late result for an old account, instance, or generation install a route.
7. Ask again before the answer runs out, on a network change, and when the direct path fails; fall back to Cloudflare at once in the meantime. Only a newly accepted answer extends the deadline of rule 3: a request that fails, an answer that arrives after its own span, and an answer for another selection extend nothing. Once the deadline has passed, open, dial, and probe nothing under that answer.
8. Ignore fields and address kinds it does not know.
9. Never treat the answer, an address in it, or a successful transport handshake as a login or as proof of anything about the user.

## 6. What the answer never contains

No endpoint private key, TLS private key, tunnel token, instance secret, session secret, cookie, or CSRF token. The transport hands the rendezvous an endpoint ID and bound socket addresses and nothing else, so there is no secret in reach to leak. Addresses are returned to signed-in users of this instance only and are not written to logs.

## 6a. The public road's word on the endpoint key

Decided 2026-12-31 (gate deputy and steward), for a client that remembers this instance's endpoint and dials it again without asking first (lasting admission). Such a client must know that the endpoint ID it remembers is still the one **the public name leads to**, and its signed rendezvous request cannot tell it: that request runs in the page's WebView and rides whatever the page rides, the remembered connection included, so a computer that no longer is this instance (sold, taken, replaced by a new binding) would confirm itself for ever. What a computer says about how a request reached it is that computer's own word.

```http
GET /api/direct/confirm?n=<64 lowercase hex>&p=<64 lowercase hex>
```

- `n` is 32 random bytes. `p` is `SHA-256("avibe-direct-confirm/1" || 0x00 || n || endpoint ID bytes)` of the endpoint ID the client remembers (`direct_rendezvous.confirm_proof`). The client asks natively, with no cookie, straight at the instance's public name and never through its own listener.
- No session is read, nothing is looked up in the database, nothing is logged. The comparison is constant-time.

| Answer | Meaning to the client |
| --- | --- |
| `200 {"current": true}` | The instance behind the public name publishes that endpoint ID now. Only this moves the client's own seven-day limit. |
| `200 {"current": false}` | It publishes another one. **The only no:** the client forgets what it remembers and closes the remembered connection. |
| `503` | It publishes nothing at this moment (starting, a permission being renewed, direct off, the key past its limit). Not now; never a no. |
| `404` | Asked on the direct ingress, or under a name that is not this instance's public one. An instance must never confirm itself to the connection that was dialled from memory. |
| `429` | Over the limit: each address has the small budget of the unauthenticated routes, and the process answers 600 a minute. |
| `400` | Not two fields of 64 lowercase hex characters. |

Everything but the two `200` answers is no answer to the client, and so is whatever stands in the instance's place: Cloudflare's own error page with the tunnel down, a portal's page, a redirect, a timeout. Nothing is moved and nothing is forgotten on those; what is remembered runs out by the client's own limit.

**What a stranger gets.** Nothing without the endpoint ID. With it, one bit that a dial already tells him. The question names no key, address or user.

**What it does not hold against.** The public name leads where the tunnel leads. Where a tunnel still ends at an old computer, that computer answers.

A ready rendezvous answer also carries `client.sign_in` for a registered session: 32 hex characters, a hash of the pairing binding and the session's ID (`direct_rendezvous.sign_in_tag`), never either of them. A client that remembers an endpoint forgets it when an answer carries another tag than the one it remembered under, and when a sign-in page comes up.

Tests, in `tests/test_direct_rendezvous.py`: `test_the_public_road_says_whether_a_remembered_endpoint_key_is_still_published`, `test_an_instance_that_publishes_nothing_says_not_now_and_never_no`, `test_the_direct_ingress_never_confirms_itself`, `test_a_malformed_question_is_no_answer`, `test_over_the_limit_the_question_is_refused_and_that_is_no_answer`, `test_a_ready_answer_names_the_sign_in_by_an_opaque_tag`.

## 7. Phase 1 and Phase 2

- **Phase 1** publishes the endpoint (`DirectRendezvous.publish`) when the transport starts and whenever its addresses change, withdraws it with a reason when the transport stops, and enforces admission (`is_admitted`).
- **Phase 2** fills `endpoint.relay` with the relay URL and a short-lived, instance-scoped capability, and may add address kinds. Both are additive under `version: 1`.

## 8. Tests

`tests/test_direct_rendezvous.py`:

| Invariant | Test |
| --- | --- |
| Only LAN and global IPv6 socket addresses become candidates | `test_only_lan_and_global_ipv6_socket_addresses_are_candidates` |
| The ready answer's exact shape; the client is admitted | `test_offer_describes_the_endpoint_and_admits_the_client`, `test_signed_in_viewer_gets_the_endpoint_and_is_admitted` |
| `generation` follows offered dial changes, not intermediate observations; replacing the endpoint or policy ends admissions | `test_generation_changes_exactly_when_the_endpoint_or_its_addresses_change`, `test_generation_ignores_unoffered_observations_between_lease_renewals`, `test_withdrawal_rekey_and_policy_switch_fence_admissions_even_between_offers` |
| Unavailable answers and their reasons | `test_without_a_dialable_endpoint_the_client_is_told_to_stay_on_the_tunnel`, `test_before_a_transport_exists_the_answer_is_unavailable`, `test_session_on_a_custom_hostname_stays_on_the_tunnel` |
| Admission expires and is bounded | `test_admission_expires_and_is_bounded_per_subject` |
| Anonymous and local callers learn nothing; CSRF is required; malformed requests are refused | `test_anonymous_and_local_callers_learn_nothing`, `test_request_without_the_csrf_token_is_refused`, `test_malformed_request_is_refused` |
| Any signed-in role may ask | `test_any_signed_in_remote_role_may_ask` and the route inventory in `tests/test_member_management_parity.py` |
