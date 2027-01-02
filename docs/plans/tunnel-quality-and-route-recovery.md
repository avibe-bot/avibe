# Tunnel Quality Monitoring and Route Recovery

## Summary

Avibe currently treats a live `cloudflared` process as a healthy remote-access
tunnel. That is necessary but insufficient: all four connector paths can remain
available while their Cloudflare edge route has become slow or lossy. In the
July 15 incident, the local UI answered in about 2 ms, but a connector that had
moved from Singapore to Los Angeles reported 172-418 ms QUIC RTT and remote
requests reached 0.9-3.0 seconds. A connector restart returned all four paths to
Singapore at 68-96 ms RTT.

This design adds one local aggregate, `TunnelQualitySnapshot`, and makes it the
single source for:

- the local Remote Access status UI;
- a new Remote Access group in Doctor;
- a one-minute quality update alongside the existing runtime heartbeat; and
- a guarded make-before-break route recovery loop.

The target behavior is autonomous but conservative. A healthy connector is
never rotated on a timer. Avibe starts a temporary second connector only after
sustained evidence of availability, latency, or packet-loss degradation. The
candidate is promoted only when its measured route is materially better.

Affected repositories:

- `avibe`: metrics collection, quality evaluation, Doctor, local UI, connector
  supervision, and runtime-status reporting.
- `avibe-bot-backend`: additive runtime-status contract, latest-snapshot
  persistence, and current health display.

The cross-repository payload contracts are frozen in
`docs/plans/contracts/tunnel-quality-runtime-status-v1.schema.json` and
`docs/plans/contracts/tunnel-quality-runtime-status-v2.schema.json`.

## V2 Amendment: Request-Path Quality and Protocol Recovery

The landed V1 implementation correctly detects connector availability, errors,
loss, and QUIC edge RTT. The August 3 incident exposed a missing layer: four
healthy QUIC connections reported about 73 ms edge RTT while persistent public
requests intermittently took 1.8 seconds and fresh connections reached 2.7
seconds. Switching the connector to HTTP/2 reduced the persistent-request worst
case to about 620 ms, even though connector-level metrics remained healthy.

This amendment is normative for V2 and overrides the V1 sections below where
they conflict. V1 remains documented because older Avibe and avibe.bot versions
continue to exchange that payload.

### Decisions

1. `cloudflared` protocol `auto` is a connectivity fallback, not a performance
   policy. It prefers QUIC and falls back to HTTP/2 only when QUIC cannot connect.
   That fallback needs eight consecutive edge-address failures per connection
   (`max-edge-addr-retries`) plus backoff, and a process that has ever connected
   over QUIC never falls back. It therefore covers networks that block UDP from
   the start, not a QUIC path that dies later.
   Avibe owns performance-driven protocol selection and runtime transport
   recovery.
2. The user-facing grade is request-path-first once enough request samples exist.
   Connector RTT remains visible diagnostic evidence, never a substitute for
   request latency.
3. Request-path measurements use an unauthenticated public `/health` request from
   the Avibe host with one persistent HTTP session. This includes a local
   client-to-Cloudflare leg, so absolute numbers are diagnostic; before/after
   measurements on the same host are the recovery decision signal.
4. A same-tunnel replica cannot be targeted through the public hostname.
   Protocol evaluation therefore happens after promotion and old-connector
   drain, with make-before-break rollback when the new path is not better.
5. `transport_protocol` is persisted as `auto`, `quic`, or `http2`. Pinned
   `quic`/`http2` modes permit route reselection but never change protocol.
   `auto` may remember the last verified protocol across service restarts for a
   bounded TTL (12 hours) so a transient HTTP/2 fallback does not pin `auto`
   indefinitely; an expired preference or a remembered explicit protocol that
   cannot establish four connections within eight seconds is cleared and
   replaced by Cloudflare `auto`. Availability recovery
   in `auto` mode also uses Cloudflare `auto` for partial availability. When the
   route is unavailable (zero ready connections, or a high-confidence request
   window with no successful probe) on QUIC, the candidate uses explicit HTTP/2;
   a dead HTTP/2 route already gets QUIC first through Cloudflare `auto`.
   Promoting a candidate for an unavailable route persists the protocol it
   verified as the remembered preference before the old connector drains.
6. No raw URL, response body, IP, connector identifier, or per-request sample is
   reported to avibe.bot. Only the bounded V2 aggregate is uploaded.

### Request-path sampling and grading

The quality monitor performs three sequential `/health` requests during each
15-second connector sample. Requests share a session so the metric models the
steady-state API path rather than repeated DNS/TLS setup. Each request has a
3.5-second timeout. The rolling window is 180 seconds and retains at most 48
samples. Public probes use Requests' normal host environment, including
`HTTPS_PROXY`, `NO_PROXY`, `REQUESTS_CA_BUNDLE`, and `CURL_CA_BUNDLE`, so the
monitor measures the same network policy that ordinary host traffic uses.

The V2 aggregate contains sample and success counts, P50/P95/P99/maximum,
failure rate, rates above 500/1000/2000 ms, confidence, and the protocol-local
healthy P95 baseline. Confidence is `low` below 12 samples, `medium` from 12 to
29, and `high` from 30 samples. A low-confidence request window is displayed but
does not replace the connector grade or trigger recovery.

| Request-path grade | Required properties |
| --- | --- |
| Good | P95 `< 350 ms`, P99 `< 750 ms`, and `< 2%` above 1 second |
| Fair | P95 `< 600 ms`, P99 `< 1200 ms`, and `< 5%` above 1 second |
| Poor | P95 `< 1000 ms`, P99 `< 2000 ms`, and `< 10%` above 1 second |
| Critical | Any remaining measured window, or failure rate `>= 10%` |

A high-confidence window with zero successful requests is an availability
episode, not tail latency, whatever connection count cloudflared reports; its
candidate is compared as though the active connector had no ready connections.
Otherwise, automatic tail-latency recovery requires high confidence and one of:

- request failure rate `>= 10%`;
- P95 `>= 750 ms`, or P95 at least twice the protocol-local baseline;
- at least 5 percent of requests above 1 second; or
- P99 `>= 1500 ms` with at least 3 percent of requests above 1 second.

The rolling high-confidence window is the persistence gate; a single short
measurement cannot trigger rotation. Healthy minute-level P95 aggregates feed a
24-hour p20 baseline independently for QUIC and HTTP/2.

### Protocol-aware recovery

Availability, connector error/loss, and QUIC RTT recovery continue to use the V1
same-protocol candidate comparison. A `tail_latency` episode uses a staged
request-path comparison:

1. Capture the active request-path aggregate before creating a candidate.
2. First start a new connector with the current explicit protocol to request a
   new edge route. This preserves the cheaper V1 route-reselection behavior.
3. Wait for four ready connections, atomically promote the candidate, and drain
   the old connector. Public probes are not evaluated while both replicas are
   eligible because Cloudflare cannot attribute them to one connector.
4. Reset only the rolling request window, then collect 20 persistent public
   probes over at least 30 seconds.
5. During the same evaluation window, collect both request-path probes and the
   promoted connector's availability and packet-loss metrics (live-traffic
   `cloudflared_tunnel_request_errors` is not attributed to transport because it
   also counts normal client-canceled streams such as media Range aborts).
   Accept only when those connector gates pass and either P95 improves by 20
   percent, P99 improves by 40 percent without P95 worsening by more than 25
   percent, the over-one-second rate is materially reduced, or a failure rate
   of at least 10 percent is reduced by at least half and five percentage
   points. Maximum latency is displayed but never decides a switch by itself.
6. When same-protocol reselection is not materially better and the mode is
   `auto`, repeat steps 2-5 with the opposite explicit protocol.
7. If neither candidate is materially better, start a replacement using the
   previous explicit protocol, promote it make-before-break, drain the rejected
   connector, and record `no_improvement`.
8. The bounded automatic retry schedule applies to protocol attempts. A
   successful `auto` attempt persists the verified protocol preference; pinned
   modes never rewrite it.

Promotion persists a local-only `pending_tail_rollback` transition before the
old connector is drained. The live recovery thread remains the sole owner of
that marker while it is evaluating; lifecycle reconciliation treats it as a
crash orphan only when no live recovery thread exists. The marker is cleared
only after the promoted route
passes both request-path and connector gates, or after the previous protocol is
restored. If Avibe restarts while the marker exists, the supervisor reuses a
still-ready draining connector when possible; otherwise it starts a replacement
with the previous explicit protocol and drains the unverified route. The monitor
also retries any retained drain on every lifecycle reconciliation cycle, so a
single failed stop cannot suppress public probes indefinitely. This transition
state stays in the local connector aggregate and is never reported to avibe.bot.

Recovery history adds previous/result protocol, P95, and P99. This makes a
decision explainable when connector RTT is absent under HTTP/2 or unchanged
under QUIC.

### V2 surfaces

Local Remote Access shows two independent lines:

```text
Connector: QUIC - 4/4 - RTT 79 ms
Remote requests: P95 1.1 s - P99 2.3 s - 6% above 1 s
```

The overall badge follows request-path grade at medium/high confidence, while
the connector line remains available for diagnosis. avibe.bot uses the same V2
request-path grade and P95 in its latest-status card. Unsupported future schema
versions remain ignorable, and the V2 parser continues accepting V1 during
rolling deployment.

### V2 acceptance scenarios

| ID | Scenario | Required evidence |
| --- | --- | --- |
| RA-TQ-010 | Request-path tails override a healthy connector RTT grade | evaluator contract test |
| RA-TQ-011 | HTTP/2 receives a request-path grade without QUIC RTT | evaluator contract test |
| RA-TQ-012 | Auto mode evaluates the opposite protocol and keeps a material improvement | supervisor scenario test |
| RA-TQ-013 | A non-improving protocol switch rolls back make-before-break | supervisor rollback test |
| RA-TQ-014 | Avibe and avibe.bot exchange and display the bounded V2 aggregate | cross-repo contract and UI tests |
| RA-TQ-015 | Sustained public request failures degrade the path and trigger recovery | evaluator contract test |
| RA-TQ-016 | A failed old-connector drain is retried without disabling probes forever | supervisor lifecycle test |
| RA-TQ-017 | Restart rolls back a promoted route that was never verified | crash-recovery scenario test |
| RA-TQ-018 | A faster tail candidate is rejected when connector error gates fail | supervisor candidate-policy test |
| RA-TQ-019 | A live tail recovery retains ownership of its pending rollback marker | supervisor ownership test |
| RA-TQ-020 | A candidate that materially eliminates request failures is accepted | candidate-policy contract test |
| RA-TQ-021 | A rollback replacement that loses readiness remains pending for reconciliation | supervisor rollback test |
| RA-TQ-022 | Public probes honor the host proxy and CA environment | network-policy test |
| RA-TQ-023 | Status cleanup preserves rollback after a promoted process exits | supervisor lifecycle test |
| RA-TQ-024 | Pinned transport rejects comparison evidence from another protocol | protocol-evidence contract test |

### Local network-path diagnostics

The local `GET /api/remote-access/status` response adds a `network_path`
object while a managed Connector is running. This object never enters the
avibe.bot runtime-status payload. It combines three bounded, independently
verified observations:

- cloudflared's loopback-only `/diag/tunnel` endpoint supplies the Anycast edge
  IP addresses for the active Connector's live connections;
- a fresh scrape of the active Connector's existing `edge_locations` metric
  supplies node identifiers such as `sin09`; persisted locations are not reused
  when that live scrape fails; and
- a remote request's `CF-Ray` suffix supplies the browser ingress colo. Avibe
  ignores `CF-Ray` unless the request matches the paired public hostname. This
  header is diagnostic-only input and never participates in access control or
  route recovery.

Colo codes are enriched from Cloudflare's public status component catalog. The
catalog is cached locally for seven days and refreshed in a background thread;
status reads never wait on that external request. Unknown codes remain visible
as raw codes instead of being assigned a guessed location.

Representative local-only shape:

```json
{
  "network_path": {
    "schema_version": 1,
    "provider": "Cloudflare",
    "asn": 13335,
    "sampled_at": "2026-08-04T04:00:00Z",
    "locations_pending": false,
    "client_access": "remote",
    "client_ingress": {
      "colo": "SIN",
      "location": "Singapore, Singapore",
      "country": "Singapore"
    },
    "connector": {
      "locations": [
        {
          "id": "sin09",
          "colo": "SIN",
          "location": "Singapore, Singapore",
          "country": "Singapore"
        }
      ],
      "edge_ips": ["198.41.192.47"]
    },
    "route": { "assessment": "same_metro" }
  }
}
```

The route assessment is deliberately conservative:

- `same_metro`: every observed Connector colo matches the browser ingress colo;
- `same_country`: every observed Connector colo resolves to the browser
  ingress country, but at least one metro differs;
- `cross_country`: at least one known active Connector colo is in another
  country, so a cross-country path is possible; and
- `unknown`: the browser ingress, Connector colos, or location mapping is not
  complete enough to decide.

This is a geographic diagnostic, not a traceroute. Cloudflare Anycast does not
expose the selected facility, internal router, transit carrier, or backbone
hops through the Tunnel APIs, and multiple live Connector edges mean Avibe
cannot identify which connection served one browser request. The UI therefore
says `potential cross-country route` rather than claiming a definite detour.
Geography alone never triggers route optimization; the measured request path
and availability gates remain authoritative.

| ID | Scenario | Required evidence |
| --- | --- | --- |
| RA-TQ-025 | Local status shows bounded active edge nodes, locations, network owner, and Anycast IPs without uploading them | parser, status, and privacy-boundary tests |
| RA-TQ-026 | Only paired-public-host `CF-Ray` metadata participates in a conservative geographic route assessment | request-boundary and assessment tests |

## Product Decisions

1. Tunnel RTT is a first-class health signal, but not a standalone truth.
   Availability, request errors, and packet loss remain co-equal inputs.
2. User-experience grading and automatic-recovery eligibility are separate.
   Absolute RTT says whether the connection feels fast; relative RTT versus the
   user's healthy baseline says whether a new route is likely to improve it.
3. Edge location is diagnostic only. Avibe never assumes that a city code is
   good or bad and never triggers recovery solely because a location changed.
4. The local runtime owns detection and recovery. avibe.bot displays the latest
   state but does not remotely command connector lifecycle changes.
5. Cloud reporting sends one bounded aggregate, not raw Prometheus samples,
   edge IPs, connector IDs, request URLs, or time-series telemetry. Raw edge
   details remain local-only diagnostics.
6. Normal operation uses one connector. A second connector exists only during
   evaluation and drain.
7. V1 does not expose threshold tuning. It provides one manual "Optimize route"
   action and a release-level auto-recovery rollout gate. This avoids freezing
   network heuristics into user configuration before field evidence exists.

## Cloudflare Capability Boundary

Cloudflare supports multiple `cloudflared` processes for the same tunnel as
replicas. Each process creates four new connections, keeps the same tunnel UUID,
hostname, routes, TLS identity, and Avibe session cookies, and receives its own
connector ID. Replica overlap is Cloudflare's supported pattern for availability
and updates without downtime.

Cloudflare does not provide connector-level latency steering or a public API to
move one healthy connection to a named city. Replicas can receive traffic as
soon as they connect, and Cloudflare does not guarantee which replica is chosen.
Avibe's candidate evaluation and promotion policy is therefore local
orchestration built on the supported replica model, not a Cloudflare latency
load balancer.

Cloudflare's OS service installer permits one installed service per host. Avibe
does not install cloudflared as an OS service; it owns background child
processes. The candidate must use that existing process supervisor and must not
attempt a second `cloudflared service install`.

Official references:

- [Tunnel metrics](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/monitor-tunnels/metrics/)
- [Tunnel availability and replicas](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/tunnel-availability/)
- [Deploy cloudflared replicas](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/tunnel-availability/deploy-replicas/)
- [Tunnel run parameters](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/run-parameters/)

## Terminology and Aggregate Root

`TunnelSupervisor` is the only owner of connector processes and quality state.
It replaces the current single-PID assumption with an explicit aggregate:

```text
TunnelSupervisor
  active connector       required during normal operation
  candidate connector    optional, only while evaluating
  draining connector     optional, retained until old-process exit is verified
  quality snapshot       current active-connector health
  healthy baseline       rolling route baseline
  recovery episode       state, attempts, backoff, last result
```

Each connector record owns its PID, start time, metrics address, log paths,
binary signature, and token fingerprint. Secrets remain environment-only and
must never enter the connector state file, logs, Doctor output, or cloud status.

The existing primary PID/status shape remains readable for compatibility, but
all new lifecycle operations go through `TunnelSupervisor`.

## Metrics Collection

### Source

Avibe starts every managed connector with an explicit loopback-only metrics
address:

```text
cloudflared tunnel --metrics 127.0.0.1:<allocated-port> --no-autoupdate run
```

The selected port is persisted with that connector. Avibe must not guess that
the endpoint is always `20241`, because cloudflared can select `20242-20245` or
a random port. Active and candidate connectors must use distinct ports and log
files. On upgrade, a running managed connector without both a persisted metrics
address and the `--metrics` argument is restarted once to enter this model.

Use a Prometheus text-format parser rather than regular expressions. Scrape
timeouts are 500 ms and failures never block API or Doctor requests.

### Sampling

- cloudflared updates its metrics every 5 seconds by default.
- Avibe samples every 15 seconds.
- Rate metrics use a 60-second rolling window.
- The UI reads the latest local snapshot; it does not scrape cloudflared.
- Store minute aggregates for 24 hours in bounded local runtime state. Do not
  persist per-15-second samples indefinitely.

### Inputs

The active connector quality evaluator consumes:

- `/ready` `readyConnections`, the edge-registered connection count that every
  `ha_connections` check below means. The `cloudflared_tunnel_ha_connections`
  gauge is only a fallback for a `/ready` body without that count: cloudflared
  raises it when a connection starts dialing, so it can read four while the
  edge has registered one;
- `cloudflared_tunnel_server_locations`;
- `cloudflared_tunnel_request_errors` counter delta;
- `quic_client_smoothed_rtt` per connection;
- `quic_client_latest_rtt` per connection;
- `quic_client_lost_packets` timeout counter delta, requiring positive deltas
  on at least two connections in the same rate window;
- `quic_client_closed_connections` counter delta; and
- `/ready` as a startup/readiness gate.

QUIC RTT is the connector-to-Cloudflare-edge round trip, not browser end-to-end
latency. The deep Doctor and a suspected-degradation confirmation probe may also
measure the public `/health` URL, but public probe latency is not part of the
cloud contract in V1 because the probe originates from the same host.

For HTTP/2 connectors, QUIC RTT is absent. `rtt_ms` is `null`; availability,
request errors, and a bounded public health probe determine quality. Missing RTT
is `unknown`, not automatically degraded.

## Healthy Baseline

Fixed RTT thresholds are not sufficient across countries and ISPs. Avibe keeps
a local baseline so recovery responds to route regression rather than normal
geographic distance.

- The baseline is the p20 of healthy one-minute median-RTT samples from the last
  24 hours.
- Only samples with four HA connections and no error/loss trigger enter the
  baseline window.
- At least 15 healthy minute samples are required before the baseline is valid.
- A connector change does not erase the baseline.
- Thirty continuous healthy minutes end a degradation episode and reset its
  retry backoff.

The p20 intentionally represents a repeatedly achievable good route. A rolling
average would drift upward during a prolonged bad route and eventually hide the
regression.

## Quality State and High RTT

The shared evaluator returns both:

- operational `state`: `healthy`, `degraded`, `recovering`, or `unknown`; and
- absolute latency `grade`: `good`, `fair`, `poor`, `critical`, or `unknown`.

Status, Doctor, cloud reporting, and recovery all consume this result; no
surface may maintain separate thresholds.

### User-experience grade

The grade uses median RTT across the four active paths plus the worst path. It
does not use an average, because one very slow path can still receive requests
while an average hides it.

| Grade | Active-path median RTT | Active-path maximum RTT | User meaning |
| --- | --- | --- | --- |
| Good | `< 120 ms` | `< 250 ms` | Responsive interactive use |
| Fair | `< 200 ms` | `< 400 ms` | Usable, with noticeable delay |
| Poor | `< 350 ms` | `< 700 ms` | Slow; Doctor warns after persistence window |
| Critical | `>= 350 ms` | `>= 700 ms` | Severely delayed |
| Unknown | RTT missing/incomplete | RTT missing/incomplete | Availability may still be healthy |

Rows are evaluated in order and both median and maximum must satisfy a row;
otherwise evaluation falls through to the next grade. Therefore "high RTT" for
user experience starts when median RTT reaches 200 ms or any active path reaches
400 ms.

Poor or critical latency must persist for 12 consecutive 15-second samples
(three minutes) before operational state becomes `degraded`. This is the
three-minute rule; a single spike changes the displayed number but not health.

### Non-latency degradation triggers

| Signal | Threshold | Required duration |
| --- | --- | --- |
| No ready connections | `ha_connections == 0` | 15 seconds |
| Partial availability | `ha_connections < 4` | 60 seconds |
| No successful request | High-confidence request window with zero successes | Rolling request window |
| Request errors | `>= 3/minute` | 2 consecutive windows |
| Timeout packet loss | `>= 10/minute` across at least 2 connections | 2 consecutive windows |
| Metrics unavailable | State becomes `unknown`; never rotate from this alone | 45 seconds |

Availability and request-error triggers do not wait for RTT.

### Automatic latency-recovery eligibility

Degraded display does not automatically mean repeated connector churn. A
latency candidate starts only when the route is both objectively slow and
materially worse than the user's known-good route:

| Baseline state | Candidate trigger, sustained for 3 minutes |
| --- | --- |
| No baseline yet | `median >= 250 ms` or `max >= 500 ms` |
| Baseline available | `median >= 350 ms`, or (`median >= 200 ms` and `median >= 2 x baseline`) |
| Baseline available | `max >= 700 ms`, or (`max >= 400 ms` and `max >= 3 x baseline`) |

The absolute critical clauses ensure a historically slow baseline cannot
disable recovery forever. The relative clauses prevent users whose normal
geography is 180-220 ms from starting a new connector every few minutes merely
because their normal route is not globally fast.

Example: with an 85 ms baseline, high recovery-eligible median RTT begins at
200 ms and high worst-path RTT begins at 400 ms. The July 15 connector had about
259 ms median and 418 ms maximum, so it would have triggered after three
minutes. With a 150 ms baseline, the corresponding relative median threshold is
300 ms, while the absolute critical threshold remains 350 ms.

### Recovery hysteresis

A degraded state returns to healthy only after five continuous minutes with:

- four HA connections;
- no request-error or packet-loss trigger; and
- median RTT below `max(160 ms, 1.5 x baseline)` when a baseline exists.

This prevents flapping around a threshold.

## Optimizer retry repair change contract

Acceptance (2026-11-03):

- Manual evaluation ignores automatic performance cooldown and obsolete bypass
  flags. The existing lifecycle/candidate lane remains exclusive; repeated clicks
  neither create work nor extend deadlines. Only a ten-second completion debounce
  applies. Manual evaluation measures the active path before replacing it.
- Consecutive unsuccessful performance attempts retry after 60, 120, then 300
  seconds (cap). Improvement resets the streak; no rolling attempt gate applies.
- Unavailable routes bypass performance debt and retry after 15, 30, then 60
  seconds (cap). Exited-connector restart keeps its separate 120-second cap.
  Explicit stop/disable intent and existing process restart ownership are unchanged.
- Observed connector identity, effective protocol, or applied bind/IP-family
  changes invalidate old evidence and external replacements reset retry debt.
  Optimizer-owned promotion/rollback does not erase its own failure schedule.
  No external-IP polling, latency, or colo heuristic is added; an invisible
  gateway change remains manually retryable.
- Released histories load without the persistent one-time bypass lockout. Old
  deadlines are rebased against the recorded last attempt and the new bounded
  policy; restarting does not repeatedly postpone a due attempt.
- Local status distinguishes evaluation, lifecycle contention, evidence
  unavailability, manual debounce, and automatic waiting. Automatic waiting
  does not disable manual evaluation. Existing bilingual components/copy are
  reused, with a repository-native frame for the changed waiting state.

Owning validation: extend the existing recovery/evaluator tests and tunnel
scenario catalog for repeated manual retries, legacy histories, schedule
expiry/cap/reset, context/rollback, and lane/lifecycle/stop safety; focused pytest,
changed-file Ruff, UI tests/build and design-frame rendering. Live route quality
and public-cloud behavior remain environment-dependent checks, not unit-test
claims. Authentication, pairing, promotion thresholds, protocol pins, and
make-before-break/drain/rollback contracts do not change.

## Candidate Attempt Schedule

There is no periodic candidate while healthy.

When a degradation trigger matures, the first candidate starts immediately. If
the candidate fails to start or offers no material improvement while the active
route remains degraded, retry using episode-local backoff:

```text
attempt 1: immediately
attempt 2: 1 minute later
attempt 3: 2 minutes later
later attempts: every 5 minutes while continuously degraded
```

Additional rules:

- Never run more than one evaluation or candidate; lifecycle changes keep the
  same cross-process lock and shared candidate lane.
- Manual Optimize Route ignores the automatic deadline. Only a ten-second
  debounce after completion applies, and denied clicks never move that deadline.
  It scrapes current connector evidence and, for an available route, measures a
  fresh high-confidence request/connector baseline (30 bounded public probes)
  in the reserved worker before replacement. The configured optimization profile
  still selects request-tail eligibility; automatic confidence gates are unchanged.
  Promotion still follows availability, errors/loss, latency, or request tails.
- The wire-compatible `attempt_count_window` now counts consecutive unsuccessful
  attempts in the current performance/availability episode. Improvement resets
  it immediately. Thirty healthy minutes also clear the episode.
- A known external connector identity, effective protocol, or applied bind/IP
  family change resets evidence and retry debt. Optimizer-owned promotions and
  rollback reset evidence but retain the completion's unsuccessful streak. The
  final context is recorded at completion even if the monitor missed intermediate
  transitions. Missing protocol evidence, latency, and colo changes do not count.
- Context remains local history, never hosted runtime-status fields. There is
  no external-IP poller; invisible gateway changes can always be retried manually.
- Service restart preserves current deadlines. Histories without the current
  retry-policy marker ignore obsolete bypass flags and attempt lists, count only
  the last known unsuccessful result, and bound the old deadline by last attempt
  plus the new first delay. Already-expired deadlines stay due, not postponed on
  every restart. History remains schema version 2, so older releases can still
  load it while ignoring the additive policy/context fields. Interrupted
  candidates remain owned by startup reconciliation.
- An unavailable route bypasses performance cooldown. Subsequent outage failures
  retry after 15, 30, then 60 seconds (cap), in the existing recovery state, not
  a separate scheduler. A route is
  unavailable when the connector reports zero ready connections or its
  high-confidence request window has no successful probe. Exited connectors
  continue to use the existing requested-connector restart owner and its
  120-second cap; stop or disable always wins, and performance cooldown never
  blocks that restart.
- A successful accepted public-health probe or runtime-status response clears
  availability cooldown and its failure streak. These existing in-process
  signals do not clear performance debt or interrupt evaluation/draining.
- Monitor public-health windows run off-loop with a 10.5-second monotonic budget
  covering DNS and all three requests. Unfinished attempts fail at the deadline;
  completed results retain the existing 2xx success criteria. The monitor polls
  without waiting. An OS resolver that outlives the budget retains the single
  worker slot until it exits, preventing worker accumulation; late or
  connector/protocol/hostname-stale evidence is discarded. The persistent probe
  session, health target and candidate evaluation policy are unchanged.
- Automatic optimization of a live connector requires an independent `/health`
  control at the configured origin (same loopback address family and effective
  UI port as pairing; no proxies, redirects or netrc; public Host and HTTPS
  scheme forwarded to the same application middleware). A known ingress-origin
  mismatch invalidates the control. Each public window has a 10.5-second
  monotonic budget. On a suspected degradation, the independent control worker
  samples through its end (200 ms between checks, 11.25 s total including
  resolution). A missed, stale, mismatched, failed, or slow (any
  attempt ≥250 ms) control clears recovery evidence, not public quality
  reporting. Both public outage and tail-latency decisions use only the
  origin-fast windows. On the public leg, admission measures only the time from
  a witnessed completed HTTPS GET write to response headers (or a timeout waiting
  for those headers). DNS, proxy/TLS setup, missing attempts and unwitnessed
  response phases are diagnostic only. The last two batches must still be bad
  after discounting the worst origin time and the longest unsampled interval.
  Missing metrics alone do not prove that a connector needs replacing; confirmed
  registration loss can be retried with a fast origin if a public resolver stalls.
  `QualityEvaluator.automatic_decision` owns the admission evidence:

  | Live replacement trigger | Required evidence (in addition to a fresh fast origin) |
  | --- | --- |
  | Availability | Explicit `/ready` registration count, or sustained matched transport failures. A missing gauge, HTTP rejection, TLS/proxy error or old count is not an outage. |
  | Errors / loss | Connector packet loss across connections. The aggregate request-error counter remains diagnostic; it can include earlier origin failures. |
  | Latency | Connector RTT policy, or sustained matched public tail regression after accounting for origin delay. |
  | Automatic trial / alternate | One candidate from that admission; promotion must pass candidate comparison and readiness. Restore an unverified route rather than initiating a second optimization. |

  Pin rescue separately times continuous confirmed registration loss, even while
  the candidate lane is occupied; trial of a live connector also needs a fresh
  fast origin. Journal recovery and a pending rollback finish an already-owned
  change. User settings/manual trials are explicit intent, not inferences from
  HTTP health. Dead-process supervision is independent of all HTTP evidence.
- After any evaluation finishes, even an emergency or a cleared cooldown
  waits at least one sample interval before another automatic evaluation.
  A matched automatic tail decision admits one trial (alternate transport in
  auto mode), plus restoration if needed; manual optimization keeps its full
  trial sequence. A dead, explicitly requested connector needs no HTTP evidence.
- Recovery start/completion logs identify manual versus automatic intent,
  trigger, result and cooldown deadline. Startup reconciliation uses `unknown`
  intent rather than guessing from a persisted trigger. Probe logs include
  budgeted duration, result and success count; cooldown-clear logs name the
  signal and previous deadline. No new persisted or hosted fields are added.

### Local retry presentation

The existing Optimize Route action remains available during automatic waiting.
Its completion debounce ends after ten seconds without needing a page refresh.
The configured-status row names the automatic retry time and explicitly states
that manual evaluation is available; due times mean eligibility, not an
unconditional scheduled reconnection. Auto-disabled instances show no automatic
retry promise. Local API refusals distinguish `route_optimization_evaluating`,
`remote_access_busy`, `route_optimization_debounce` (with `retry_at` and
`retry_after_seconds`), `route_optimization_evidence_unavailable`, and
`route_optimization_auto_wait`. An accepted evaluation is not a promise that a
candidate is already running or that the path will improve.

## Make-Before-Break Recovery

### Candidate evaluation

1. Start a second connector with the same tunnel token, origin, and remote
   configuration, but distinct PID, metrics port, and logs.
2. Wait up to 30 seconds for `/ready` and four HA connections before starting
   the evaluation window.
3. Collect candidate samples for 45 seconds, requiring at least four valid samples.
4. Reject the candidate if it has fewer than four connections, any request
   errors, unstable metrics, or a worse maximum RTT than the active connector.
5. For a latency episode, promote only when candidate median RTT is both:
   - at least 25 percent lower; and
   - at least 30 ms lower.
6. For an availability episode, first apply the existing candidate health
   rule. If a stable candidate qualifies and the original has all four lines
   back, use the rest of the existing evaluation to compare their edge RTTs.
   Each sample comes from that process's own verified loopback listener; a
   public request cannot identify a connector while both serve the hostname.
   Compare only the same program and credential generation. Require at least
   three consecutive paired samples and a final check, four ready lines on
   each side, stable edges and no rise in closed connections, request errors
   or loss. QUIC receive counters must move on every slot across the window so
   a stale RTT gauge cannot qualify an HTTP/2 line. Keep the original only if
   its median is at least 30 ms **and** 25% lower and its worst line is no
   slower. The two floors reject modest or noisy differences without preferring
   a city. Missing or ambiguous evidence and ties use the existing candidate
   rule. Log only the connector role, event, and per-slot edge code and RTT.
7. For an error/loss episode, promote when the candidate strictly improves
   request errors or packet loss without worsening either signal. RTT
   improvement is not required for this trigger.

Edge location is recorded but is never a promotion criterion.

The candidate becomes a live Cloudflare replica as soon as it connects, so it
may receive new requests during evaluation. This is why candidates are started
only after sustained degradation and rejected quickly when unhealthy.

### Promotion and drain

For automatic `latency` and `tail_latency` only, defer admission and each
new trial leg (including rollback) unless a fresh read of the active process's
own loopback `cloudflared_tunnel_concurrent_requests_per_tunnel` gauge is zero.
A missing or ambiguous reading is busy. A quiet upgraded connection is still
open. Either replica can serve traffic during comparison. Keep the retiring
one registered in `draining` with `speed_drain` until **its** gauge is zero;
there is no age limit. Ask once, record `signalled`, and observe exit. No
further speed trial or sole-route measurement while both are alive. A tail
rollback marked `speed_trial` follows the same rule and never adopts a
signalled replica. Old records lacking these marks keep their prior semantics.

Manual optimization, errors, loss of service, secret renewal and startup
cleanup can preempt that wait. Stop, disable, withdrawal and reset retain
normal shutdown of all slots. No setting changes. A revert retains a readable
drain record; ordinary reconciliation then retires it without the idle check.

If availability recovery keeps the original, its active record, credential
hash and remembered transport stay in place. Retire only the candidate using
the same 35-second drain allowance. No third connector is tried for that
outage; the next genuine failure runs the normal recovery. This adds no timer:
readiness, sampling and drain retain their existing 30/45/35-second budgets
(110 seconds nominal, plus bounded I/O and lock waits; a failed drain keeps
the loser tracked for reconciliation rather than starting another).

1. Atomically mark the candidate as active in local connector state.
2. Emit `tunnel_recovery_started` and an immediate cloud status update.
3. Send `SIGTERM` to the old connector. Do not call the current generic
   eight-second `stop_pid` path.
4. For immediate promotion allow up to 35 seconds before escalating. Only
   automatic speed retirement leaves the grace entirely to cloudflared.
5. New connectors request 180 seconds of grace, the stock maximum. A request
   racing the last idle read and termination can outlast that grace; Windows
   terminates immediately. Reused connectors keep their original launch flags.
6. Emit `tunnel_recovered`, update the quality snapshot, and clear retry debt.

During the overlap, the expected cost is four additional outbound connections,
one extra metrics endpoint, and one extra process. The observed macOS connector
used about 46 MB RSS and negligible idle CPU, so a candidate should budget about
50 MB of temporary memory. It normally exists for less than two minutes.

### Candidate rejection

If the candidate is not better, gracefully stop only the candidate, retain the
active connector, record `no_improvement`, and schedule the next backoff. A
failed attempt must never make an already-available tunnel unavailable.

### Crash recovery

Connector state writes are atomic. On startup:

- validate every recorded PID by executable identity and token fingerprint;
- reconcile the candidate PID file even when a crash precedes its aggregate
  state write;
- discard dead/stale records without signalling unrelated processes;
- if active and candidate both remain, retain the active connector and stop the
  orphan candidate;
- if only the candidate remains and is ready, promote it;
- retry cleanup of a recorded draining connector. If its identity is unreadable,
  a process or system boot clearly newer than the record proves it stale; clear
  it without sending a signal. Otherwise, keep it tracked while an active
  connector may still exist. After ten minutes of an unreadable drain and a
  confirmed absent active connector, release the record without signalling so
  the regular restart can run. A drain that is still identifiable as ours is
  never released this way;
- retain a failed candidate's state and PID marker while ownership is unresolved;
  startup retries an unreadable orphan using the same birth and ten-minute
  rules as for draining records. If only the PID file survives, its write time
  stands in for the record's start time. Do not touch a settings-owned
  candidate or send a signal based on these rules;
- reset persisted `evaluating` or `draining` recovery state to a failed
  cooldown when no matching candidate or draining connector survives startup;
  and
- never clear shared logs or state belonging to the surviving connector.

### Exited-connector restart

A connector can exit on its own: after a reboot, when the network is not up yet
at UI start, cloudflared exits within about a second. `start()` records a
connector request (`remote-access-connector-requested` in the runtime
directory) and an explicit `stop()` withdraws it before stopping the process.
Stopping the service, quitting Desktop, or stopping for a data-preserving
uninstall does not withdraw it. On first startup after upgrading from a version
that withdrew requests at service shutdown, Avibe adopts the saved enabled
setting once, without adding an access-switch event. This can also reopen a
tunnel stopped explicitly under the old version; the two old states were
identical. After that, startup restores only a requested connector. An explicit
Stop before first startup also consumes the upgrade default. The one-time
marker lives under `state/`; request adoption and withdrawal are serialized
with connector lifecycle operations. The monitor
restarts a requested connector that is no longer running:

- only while remote access is enabled with a tunnel token, and never while
  recovery owns the connector lane: the restart checks
  `_connector_lane_reserved_locked()` under the recovery lock before it takes
  the connector lock, the same order settings and recovery use;
- one backoff delay after the exit is first seen, starting at one sample
  interval and doubling after each attempt up to two minutes; and
- the delay resets once a connector reports a ready connection.

The UI server, its monitor and recovery threads, and the `vibe remote` CLI all
read and rewrite the connector's pid, state, and request files. One
cross-process lifecycle lock, `runtime/remote-access-connector.lock`
(`storage.lock.MigrationFileLock`, never unlinked), serializes every
read-validate-mutate section: a start's status check, spawn, and publish; a
stop's withdrawal, kill, and record removal; the restart's request check,
spawn, and publish; status()'s removal of an exited connector's records; and
recovery's candidate spawn, promote, and drain record transitions. The lock
order is the lifecycle lock, then the recovery lock, then the connector lock.
User starts and stops wait up to 20 seconds, longer than a start's own
worst-case hold, and then report `remote_access_busy`; the monitor, the
restart, reconciliation, and status() only try the lock and skip when it is
busy, because a later tick repeats them, and a startup orphan-candidate
reconciliation that found it busy is retried on later ticks. Record cleanups
that nothing repeats (a discarded candidate, a drained connector, a cleared
tail rollback) wait up to 60 seconds, three times the longest hold, and
otherwise log an error and leave the records for reconciliation. Waits such as candidate warm-up and installing the
cloudflared pin run outside it, and the OS releases it when its holder
dies. A request path that is not a regular file is no request.

So only an explicit `stop()` withdraws the request, and no stop or start in
any process interleaves with a restart. A tick that attempted a restart skips
quality evaluation, because its samples describe the exited connector.

## Doctor Integration

Doctor gains a `Remote Access` group. It is read-only and never starts a
candidate as a side effect.

Doctor reads the latest bounded snapshot without blocking on a metrics scrape:

- `pass`: enabled, process identity valid, four ready connections, quality
  healthy; include protocol, RTT min/median/max, and edge locations.
- `warn`: quality degraded, recovering, unknown, metrics unavailable, or one to
  three ready connections. Include the next automatic attempt time when known.
- `fail`: managed remote access is enabled but the connector is absent, has zero
  ready connections, or cannot reach the local origin.
- disabled remote access is an informational pass, not a warning.

Representative structured Doctor item:

```json
{
  "status": "warn",
  "code": "remote_access.tunnel_latency_degraded",
  "message": "Remote access latency is degraded (median 259 ms, max 418 ms).",
  "action": "Automatic route optimization will retry in 2 minutes.",
  "details": {
    "grade": "poor",
    "protocol": "quic",
    "ha_connections": 4,
    "rtt_ms": { "min": 172, "median": 259, "max": 418 },
    "baseline_median_rtt_ms": 85,
    "edge_locations": ["lax01", "lax07", "lax10"]
  }
}
```

V1 deliberately does not add public `/health` probes to Doctor. Those probes
originate from the same machine and do not represent a remote user's full path;
they can be added later as a separately labelled diagnostic.

RTT degradation alone is a Doctor warning, not a failure, because traffic can
still flow. It becomes a failure only through the existing availability or
origin-reachability conditions.

All new Doctor messages require English and Chinese i18n entries in the Web UI.

## Local Web Receiving and Experience

`GET /remote-access/status` adds the current `tunnel_quality` object. Replace the
current untyped `any` response in the React API context with the shared V1 shape
and explicit legacy/unknown fallbacks.

The current Remote Access page fetches once on mount and then relies on a manual
Refresh button. Quality and recovery need live delivery:

- publish the complete aggregate as `remote_access.quality.changed` through the
  existing local SSE broker, including recovery changes;
- update the page in place without a full page reload;
- retain a 30-second visible-tab fallback poll and refresh immediately on focus;
- stop fallback polling while the page is hidden.

Do not add a second global realtime subsystem for this feature.

The existing page already has a three-column operational strip. Extend that
strip rather than adding nested cards:

| Operational state | Primary label | Supporting text | Action |
| --- | --- | --- | --- |
| Healthy + good | Connection healthy | `84 ms - 4/4 paths - checked 8s ago` | None |
| Healthy + fair | Connection normal | `168 ms - usable, slightly delayed` | Details |
| Degraded + poor/critical | Connection slow | `259 ms - automatic optimization in 2 min` | Optimize now |
| Recovering | Optimizing connection | `Current access stays available while a better route is checked` | No duplicate action |
| Unknown RTT | Connected | `Quality metrics are temporarily unavailable` | Run diagnostics |
| Unavailable | Remote access unavailable | Existing start/repair guidance | Start or repair |

Display median RTT as the primary number. Put min/max, baseline, protocol, edge
locations, recent errors, and a 24-hour minute-level sparkline behind a details
disclosure. Edge codes should be translated to a location label when known and
fall back to the raw code only in advanced details.

After a successful promotion, show one non-blocking message such as
`Connection improved from 259 ms to 84 ms`. Preserve the current page, form, and
navigation state across the expected SSE reconnect; do not redirect or reload
the application shell.

Keep raw infrastructure out of the primary status. The owner-visible local
Remote Access page may expose active Cloudflare node IDs and Anycast edge IPs
behind technical details; remote callers remain session-authenticated. Never
expose tunnel tokens, internal log paths, or the user's client IP.

## avibe.bot Runtime-Status Contract

The current endpoint remains additive and backward compatible:

```http
POST /api/v1/instances/{instance_id}/runtime-status
```

Avibe adds an optional `tunnel_quality` property. Its supported exact shapes
are `contracts/tunnel-quality-runtime-status-v1.schema.json` and
`contracts/tunnel-quality-runtime-status-v2.schema.json`. V1 remains valid
during rolling deployment. Example V1 payload:

```json
{
  "event": "heartbeat",
  "local_version": "3.0.6",
  "ui_healthy": true,
  "tunnel_running": true,
  "cloudflared_found": true,
  "tunnel_quality": {
    "schema_version": 1,
    "state": "healthy",
    "grade": "good",
    "sampled_at": "2026-07-15T03:22:00Z",
    "protocol": "quic",
    "connector_count": 1,
    "ha_connections": 4,
    "rtt_ms": { "min": 68, "median": 84, "max": 96 },
    "baseline_median_rtt_ms": 85,
    "edge_locations": ["sin06", "sin12", "sin20"],
    "window_seconds": 60,
    "request_errors_per_minute": 0,
    "packet_loss_per_minute": 0,
    "recovery": {
      "state": "idle",
      "last_attempt_at": "2026-07-15T03:21:07Z",
      "last_trigger": "latency",
      "last_result": "improved",
      "previous_median_rtt_ms": 259,
      "result_median_rtt_ms": 84,
      "next_attempt_at": null,
      "attempt_count_window": 0
    }
  }
}
```

Reporting cadence:

- retain the existing five-minute core heartbeat and add one bounded quality
  update per minute;
- send immediately on quality state transitions and recovery outcomes;
- never upload the 15-second sample stream.

All runtime-status sends go through one serialized, coalescing reporter. A
scheduled heartbeat must not race a newer recovery event and overwrite it with
an older snapshot.

The backend validates each supported nested object, stores it as an additive
JSONB column on the existing latest-status row, and returns it in serialized
instance status. It does not create a time-series table.

### avibe.bot receiving behavior

Runtime liveness must not depend on quality-schema compatibility. The endpoint
parses the required core heartbeat first, then handles `tunnel_quality`
independently:

- missing quality means an older Avibe and remains valid;
- a supported, valid V1 or V2 object is stored;
- malformed or oversized quality is discarded while the core heartbeat still
  returns `200` and updates last-seen state;
- an unsupported future `schema_version` is ignored, not rejected; and
- a supported sample more than five minutes ahead of backend time is discarded as
  unreasonable clock skew;
- validation failures are rate-limited in local logs without echoing payloads.

V2 validation also preserves the producer's correlated semantics rather than
accepting each field independently. A non-null request path contains at least
one probe attempt; zero attempts are represented by `request_path: null`.
Failure and slow-request rates must be four-decimal rounded ratios of integer
counts in that sample window, and the slow counts must agree with every reported
nearest-rank percentile and maximum. Confidence is derived from `sample_count`;
low confidence is `insufficient`; a successful medium-confidence path is
`healthy`; and high-confidence `healthy`/`degraded` status is derived from the
documented recovery thresholds. At medium/high confidence, `grade` is derived
from the request-path grading table. A high-confidence degraded or unavailable
path requires the aggregate state to be `degraded` or `recovering`.

The backend rejects an older quality sample when its `sampled_at` predates the
stored sample, while still accepting the core heartbeat. The comparison and
coalesce happen atomically in the database conflict update so overlapping
heartbeats cannot let an older or missing quality payload overwrite the newest
valid snapshot. This is defense in depth behind the sender's serialized
reporter.

Quality freshness is evaluated independently. A fresh heartbeat with a quality
sample older than 150 seconds displays `quality unknown`, not an old RTT as if it
were current.

### avibe.bot user experience

The current console refreshes runtime status every two minutes. Change it to a
30-second refresh while visible, refresh immediately on focus, and pause while
hidden. Keep the server component model in V1; Supabase Realtime or another push
channel is unnecessary for one current-status row.

The bot card keeps its existing status pill and footer hierarchy, but gives
quality a distinct user-facing state instead of collapsing everything into
`NEEDS ATTENTION`:

| Quality | Pill | Footer |
| --- | --- | --- |
| Good | Online | `Remote access online - 84 ms - reported just now` |
| Fair | Online | `Remote access online - 168 ms - responses may feel slightly delayed` |
| Poor/critical | Connection slow | `259 ms - local Avibe will optimize the connection automatically` |
| Recovering | Optimizing | `Remote access remains available while Avibe checks a better route` |
| Recently improved | Online | `Connection improved from 259 ms to 84 ms` |
| Unknown | Online | `Remote access online - connection quality unavailable` |

The primary card does not show `SIN`, `LAX`, QUIC, packet loss, or connector
terminology. Those values may appear in an owner-only details view later.

The avibe.bot card health precedence becomes:

1. runtime status stale/offline;
2. local UI unhealthy;
3. tunnel stopped;
4. origin mismatch;
5. tunnel quality degraded or recovering;
6. last runtime error;
7. online.

The user-facing degraded state says that the remote connection is slow and may
be optimizing. Raw infrastructure terminology remains in an advanced detail,
not the primary status label.

Deployment order is backend first, then Avibe. The backend change is additive;
old Avibe versions omit `tunnel_quality`, and a newer Avibe talking to an older
backend still receives `200` because the existing endpoint ignores unknown
properties.

## Security and Privacy

- Bind metrics endpoints to `127.0.0.1` only.
- Never report edge IP addresses, connector IDs, tunnel token fingerprints,
  request paths, host network addresses, or public probe response bodies to
  avibe.bot. The local status API may return the active Cloudflare edge IPs and
  node IDs for owner-visible diagnostics only; remote requests remain subject
  to the existing session authentication boundary.
- Do not enable debug cloudflared logging; it can include request headers.
- Keep the existing instance-secret authentication for runtime status.
- The control plane stores only the latest bounded aggregate.
- Candidate processes receive the tunnel token through their environment, never
  command-line arguments or state files.

## Rollout

V1 ships observation, manual optimization, and guarded automatic recovery as one
cohesive state machine. Automatic recovery is enabled for managed Vibe Cloud
tunnels, can be disabled release-wide with `AVIBE_TUNNEL_AUTO_RECOVERY=0`, and
does not expose per-user threshold knobs.

### V2 Owner Controls

The Remote Access page adds a bounded owner-facing control surface without
exposing raw recovery thresholds:

- transport protocol: `auto`, `quic`, or `http2`;
- automatic route optimization: enabled or disabled;
- optimization policy: `stable`, `balanced`, or `low_latency`;
- Cloudflare edge address family: `4`, `auto`, or `6`; existing configs keep
  cloudflared's IPv4 default and `auto` is an explicit owner choice;
- outbound source address: system-selected or one currently assigned local
  unicast address; and
- on-demand connectivity diagnostics for DNS, the TCP/HTTP2 path, and the
  currently observed QUIC path.

`balanced` preserves the V1 trigger behavior. `stable` requires stronger
latency evidence before automatic recovery, while `low_latency` may evaluate a
candidate before the diagnostic grade becomes degraded. Availability, request
failure, candidate acceptance, cooldown, and rollback safety gates remain
shared across policies. The policy changes when Avibe evaluates a route, not
how it measures or labels the route.

Connector-affecting changes use the existing make-before-break lifecycle. Avibe
starts a candidate with the requested protocol, address family, and source
address, waits for four ready HA connections, persists the controls, promotes
the candidate, and only then drains the prior Connector. Candidate readiness or
persistence failures keep both the previous Connector and previous persisted
controls. Policy-only changes do not restart cloudflared.

The interface endpoint returns only currently assigned, up, non-loopback,
non-link-local unicast addresses. A stale or mismatched source address is
rejected before a candidate starts. Diagnostics call TCP reachability proven
only after a port 7844 connection succeeds; they call QUIC available only when
the active Connector currently demonstrates QUIC. An unobserved UDP path stays
`unknown`, never inferred as available or unavailable.

## Scenario Catalog

| ID | Scenario | Required evidence |
| --- | --- | --- |
| RA-TQ-001 | Metrics produce a bounded quality aggregate | parser/evaluator tests |
| RA-TQ-002 | High RTT persists for three minutes before recovery | deterministic threshold tests |
| RA-TQ-003 | Missing metrics become unknown without route churn | evaluator resilience test |
| RA-TQ-004 | Better candidate replaces active before drain | supervisor integration test |
| RA-TQ-005 | Non-improving candidate leaves active untouched | supervisor rollback test |
| RA-TQ-006 | Local Web remains usable on desktop and mobile | browser/runtime proof |
| RA-TQ-007 | Doctor and avibe.bot consume the V1 aggregate | payload and backend contract tests |
| RA-TQ-008 | Restart removes an orphan candidate when active survives | crash-recovery test |
| RA-TQ-009 | Restart promotes a ready candidate when active is gone | crash-recovery test |
| RA-TQ-027 | Optimization policies change recovery sensitivity without changing measurements | evaluator policy test |
| RA-TQ-028 | Live control changes replace a ready Connector before drain and roll back failed candidates | supervisor scenario tests |
| RA-TQ-042 | An availability handoff retains a clearly faster recovered original, otherwise follows existing selection | paired metrics timeline and connector lifecycle tests |
| RA-TQ-043 | Only idle routes enter automatic speed trials; either replica can retain a live request until idle | admission, stream, rollback and preemption tests |
| RA-TQ-029 | Edge IP and source-address controls accept only live assigned addresses | config and network-policy tests |
| RA-TQ-030 | Connectivity diagnostics distinguish proven from unobserved paths | diagnostics contract test |
| RA-TQ-031 | Tunnel controls remain usable on desktop and mobile | browser/runtime proof |
| RA-TQ-033 | An unavailable route recovers over the other transport despite cooldown | supervisor scenario tests |
| RA-TQ-034 | A requested connector that exits on its own restarts with backoff; a stopped or disabled one stays down | supervisor scenario tests |

## Implementation Boundaries

1. Freeze and validate the JSON Schema before either repository changes its
   runtime payload.
2. Add a cohesive metrics parser, snapshot type, baseline, and evaluator in
   Avibe. Status, Doctor, reporting, and recovery consume this shared layer.
3. Extend avibe.bot's Zod input, domain type, Drizzle schema/migration, stores,
   serializer, tests, and bilingual current-status UI.
4. Replace the single-connector lifecycle with `TunnelSupervisor`; preserve the
   old status/CLI surface and migrate existing PID state in place.
5. Add local UI and manual optimization, then complete local Incus scenarios
   before enabling automatic recovery.

No lane may independently rename fields, alter enum values, or reinterpret
`ha_connections` as a total across active and candidate connectors. Contract
changes must update the schema first.

## Acceptance Criteria

- Healthy operation never starts a second connector on a timer.
- The July 15 latency shape reaches degraded within three minutes and attempts
  one candidate immediately.
- Absolute grade reports poor at 200 ms median or 400 ms worst-path RTT, while
  automatic recovery additionally applies the documented baseline/cold-start
  thresholds.
- A better candidate is promoted without changing hostname, DNS, OAuth state, or
  the local Avibe session secret.
- During overlap, exactly two known connector processes exist and each owns
  separate metrics/log state.
- Promotion drains the old connector before escalation; no break-before-make
  tunnel outage occurs.
- Failed/no-improvement candidates leave the active connector untouched and
  follow the documented backoff.
- Doctor and local status use the same quality classification.
- avibe.bot receives current aggregate quality on heartbeat and transitions,
  stores only the latest snapshot, and remains compatible with old clients.
- Invalid or future quality data cannot make an otherwise valid runtime
  heartbeat stale or offline.
- Local Web receives quality transitions through the existing event stream with
  bounded polling fallback; avibe.bot reflects them within 30 seconds while the
  console is visible.
- No secret or sensitive request data appears in local snapshots, logs, Doctor,
  status APIs, or cloud payloads.
- RA-TQ-001 through RA-TQ-030, RA-TQ-033, and RA-TQ-034 pass in their required evidence
  layers; RA-TQ-031 receives browser proof at desktop and mobile widths.
