# Remote direct paths: the iOS App side

Status: **Design, rewritten on 2026-11-12 for a persistent local proxy.** The owner chose this architecture after the WebKit measurement in section 2. It replaces the earlier design, in which the App switched WebKit between the tunnel and the direct path by changing the data store's proxy configuration. #3532 (Web UI) is merged against this design; #3537 (Swift) implements it, inactive without a transport, and is in review. The iOS owner's review is requested after the fact, as before; the open items in section 13 stay his. This work does not raise the App's minimum iOS version (17.0), adds no capability or entitlement, and does not touch signing, TestFlight, or the notification service extension.

Statements about behaviour below are of three kinds, and say which: **measured** (with where), **candidate** (the design's choice, gated by a named qualification cell in section 11), or **rule** (what the code must do).

Parent plans: [`remote-direct-phase1.md`](remote-direct-phase1.md) (rows A1 to A5, I4), [`remote-direct-ingress.md`](remote-direct-ingress.md) (stream framing), [`remote-direct-rendezvous.md`](remote-direct-rendezvous.md) (what a client must do). Bridge contract: [`ios-app.md`](ios-app.md) section 4.

## 1. What the App does

The App keeps loading `https://<slug>-app.avibe.bot`, on the same account data store, with the same cookies, cache, and passkeys. WebKit's connections for the instance's exact host go to one loopback listener inside the App, by an HTTP CONNECT proxy route that WebKit holds for the data store. The App never terminates or reads TLS: it relays opaque bytes, and WebKit validates the certificate for the instance's hostname as it does today. Where WebKit's TLS session ends depends on the backend. For each new CONNECT the listener chooses one:

- **direct**: a stream over the App's direct transport to the instance's strict ingress. WebKit's TLS session ends at that ingress, on the instance's machine, with the instance's own certificate for the hostname.
- **public**: the App's own TCP connection to a public address of the same exact host on port 443. WebKit's TLS session ends at the ordinary public endpoint for that hostname. In Avibe's deployment that is the Cloudflare edge, and the edge's onward tunnel to the instance is a separate hop.

Both paths therefore share the hostname WebKit validates and the instance's own remote authentication for requests that reach it. They do not share the TLS endpoint or the certificate material.

```text
WKWebView on the account data store (runtime, child windows, hidden transports)
  -> route (never cleared or moved; changed only to add a host): CONNECT proxy 127.0.0.1:P, one P per process, matchDomains [exact instance hosts]
  -> App listener on 127.0.0.1:P   CONNECT <allowed host>:443 only
       -> direct backend           transport stream; canonical CONNECT head; the instance's status; then bytes
       -> public backend           TCP to <same host>:443; then bytes
  WebKit's TLS for <host> ends at the strict ingress (direct) or at the public endpoint (public); the App sees only ciphertext
```

When the direct path is lost, the listener closes the connections it carried on that path. WebKit then opens new connections, and the listener sends them to the public backend. Leaving home Wi-Fi therefore recovers over Cloudflare without killing or relaunching the App. That is the owner's required outcome; section 11 lists what must still be measured before it is a fact on devices.

What the App never does: change or remove a route to switch paths; move, migrate, or replay a connection; accept a CONNECT for any authority but an allowed instance host on port 443; read, parse, or terminate TLS. Section 6 states what the last rule costs on the public backend.

## 2. What is measured, and what follows from it

Measured on the iOS 26.5 simulator (build 23F77) in Actions run 43050816127, with a TLS fixture, GET requests only (`packaging/webkit-proxy-change/` at `384a152e`, on the branch `experiment/webkit-proxy-change`). Every matrix case uses a new named data store created in a running process.

| Observation | Cases |
| --- | --- |
| A route written to a new store before its first load is used by the page and by `fetch`, over HTTP/1.1 and HTTP/2. | `cold-before-webview`, `cold-before-first` |
| A route written while the store already has a live or pooled connection to that host is not used: reload, WebView recreation on the same store, and new requests stay on the old connection. With a slow request keeping the old HTTP/1.1 connection busy, the extra socket WebKit opened also ignored the new route. | lifecycle `reload`, `recreate`; `idle`; `inflight-install` |
| Emptying the route did not stop proxying while the old proxy connection lived, and after a NetworkProcess restart the emptied route came back. | `remove-open`, `restart-empty` |
| After the store's only connection to that host was closed, the next connection followed a changed route: from a proxy to none, and (HTTP/1.1 only) from none to an absent or refusing proxy, where the fetch then failed. Neither is a change between two proxy ports, and neither shows that closing the App's own sockets empties WebKit's pool. | `remove-close`; `failover-absent-false`, `failover-refuse-false` |
| With a constant route, closing the proxy's old CONNECT moved later fetches, a rebuilt `EventSource`, and a new WebSocket to the proxy's new backend. A CONNECT that was not closed kept its backend for the requests pooled on it. | `constant-proxy`, `constant-proxy-surviving` |
| `allowFailover = true`: with nothing listening, or a refusing proxy, the next HTTP/1.1 fetch went directly to the origin. With a stalling proxy, it failed within the bound either way. | `failover-absent-*`, `failover-refuse-*`, `failover-stall-*` |
| App relaunch with a different route written before the first load switched to it. | lifecycle `relaunch` |
| **A route added after the store's first load of the host, over HTTP/2** (run 45959358109, `experiment/webkit-late-route` at `b2412921`, same simulator). Once the far end ended the old connection, by destroying the socket or by closing the HTTP/2 session (GOAWAY), WebKit's next connection went through the route 35 to 60 ms later: fetches, a new `EventSource`, a new WebSocket, and an `EventSource` that was open on the old connection reconnected through it by itself. | `late-close-h2`, `late-goaway-h2`, `late-close-live-h2` |
| The same, with one request answered `421` instead of the connection ended: no move. The page received the `421`; WebKit made one attempt and went on using the old connection for fetches and for a new `EventSource`. | `late-421-h2`, `late-421-live-h2` |
| In both `421` cells a new WebSocket went through the late route while the old connection was still alive. A WebSocket cannot share the HTTP/2 connection, so it is a new connection. | the same |
| Unmeasured: the HTTP/1.1 form of the late route to a working proxy (its two warm-up requests used two connections, which the fixture's precondition refuses). | `late-close-h1` |

What follows from the late-route rows: a host that loaded without a route can still be given one. It is not used while the store's connection to the host lives, and the App has no way to end a connection WebKit made for itself; it is used from the next new connection, whatever ends the old one (the far end, a network change, a stay in the background). A `421` is not a way to end it.

What follows: **changing the route is not a way to switch paths**, and clearing it is unsafe. A constant route to a listener that switches backends is the way, measured on this simulator, to move new connections. Nothing here is measured on iOS 17, on a device, with real Cloudflare, during suspension, across a radio change, or for non-idempotent requests.

## 3. Components

| Component | Owns | Plan row |
| --- | --- | --- |
| `DirectTransporting` | The iroh endpoint, the rendezvous fetch, probing, and loss detection (section 12). Reports path state; opens direct streams. | A2 |
| Listener | The one loopback socket, the CONNECT checks, the backend choice for each CONNECT, the relays, and their path generations. | A3 |
| Public backend | Native TCP to the instance's public origin, the exact host on port 443, bounded and cancellable. | A3 |
| Path controller | Tags, the preference, path generations, invalidation, and the bridge state. | A3 |
| Route owner | The only code that writes `proxyConfigurations`. It writes; it never clears. | A3 |
| Store lifecycle | `AccountWebsiteDataStore.rotate()` tells the controller first, as today. | A3 |
| Bridge | `direct.status()` and `direct.transportChanged`. | A4 |
| Web UI | Reconnects the SSE stream and reattachable terminals once for each new closure the shell reports. | I4 |

**Without a registered transport, nothing of this runs**: no path controller and no listener are created, no route is written, the `direct` capability is absent and `direct.status()` is unsupported, no event fires, and a runtime opens as before (rule). The first build that registers a transport is the owner's to approve.

## 4. The listener and its port

- **One listener per App process** (rule), bound to `127.0.0.1`. It is not bound until a transport is registered and a route is about to be written.
- **One port per process.** The listener's port P is chosen by the system at the first bind and kept for the life of the process (section 9). Every route points at P. No route is ever moved to another port: moving it was measured not to recover WebKit's existing connections (cell Q4, section 2).
- **Exclusive binding** (rule). P is bound without `SO_REUSEPORT`, so no other socket can share it while the listener holds it.
- **The ownership check** (rule). After every bind, the App connects to P and sends a random nonce made for this launch; only the listener's own accept loop echoes it. This is a liveness and correlation check, to catch a listener that is not serving or a port that is not ours. It is not cryptographic authentication, and a hostile local process is not assumed unable to interfere with it. A failed check before any route exists is an initial bind failure; after one, it is a failed attempt, and the port is bound and checked again (section 9). The check connects with `preferNoProxies`, so a system proxy cannot carry it somewhere else. It is made after the App's own exclusive bind, so only this listener accepts on the port then: a check that goes unanswered is this listener slow to answer or its spare connection taken (a failed attempt, step `ownership`), never a stranger, who shows as the bind failing in use. On a re-bind the check's window is what is left of the attempt's bound after the bind, and no second deadline runs beside it, so the record says which part failed.
- **The allowlist** is the set of exact hosts written to any route in this process, on port 443 only (rule). It is bounded at 16 hosts. Past that bound no host is added to any route, and new hosts use WebKit's normal path. Being on the allowlist only lets a host be relayed. Whether the direct backend may carry it is decided per CONNECT by the live selection (section 6), and that decision shrinks immediately when the selection or account ends. **One host is carried without a route of its own (2026-11-28): the control plane's own host, and only while it is exactly the parent domain of a routed host** (a routed host without its first label, as `avibe.bot` is of an instance under it). WebKit sends a route's proxy that parent though `matchDomains` lists only the child (measured, iOS 26.5 simulator, branch `experiment/webkit-rc6-gate`, runs 46145770889 and 46147194369: a sibling never came, the parent always did, and `excludedDomains` with the parent took the routed host off the route too). Refusing it was hidden by fail-over; under 「仅直连和中继」 the route has none and the page's requests to the control plane (voice) failed. It is carried to that host itself on port 443 by the public opener under its address policy, under every choice, never by the direct backend, in no count of the instance's connections, and under the same selection and account fence as any plan. "Routed" is read from the current account store's route as it stands: when the last host under it is taken off that route (section 2, `remove-close`), or the account's store is replaced, a new CONNECT for the parent is refused and a plan made before is no longer current. Being a parent is spelling, not ownership: the parent of an instance on any other domain is refused as before.

| Request from WebKit | Answer |
| --- | --- |
| `CONNECT <allowed host>:443 HTTP/1.1` | A backend is chosen (section 6) |
| Any other authority: another host, a subdomain, another port, no port, userinfo, an IP literal | `403` |
| Any method but `CONNECT` | `405`. The one exception is the ownership check, answered only when it carries this launch's nonce. |
| Not HTTP/1.1, a body, a repeated `Host`, a disagreeing `Host`, a malformed head, a head over 4 KiB | `400` |
| Head not complete within 5 seconds | Closed |
| More than 64 connections at once | The extra connection is closed at once, with no answer |

`matchDomains` is a suffix match, so `x.<host>` reaches the listener too; the `403` row is why the listener checks the authority itself.

A relay copies both directions with backpressure (64 KiB chunks, the next read only after the previous write), passes a half-close on, and gives the other direction 30 seconds after one side finishes. A relay has no idle timeout: a healthy SSE stream is quiet between heartbeats, and a terminal can be idle for hours.

**What a CONNECT does not tell the listener.** A CONNECT names a host. It does not say which data store, WebView, app, or process sent it, nor which account's lease it belongs to. The listener therefore cannot authenticate its caller, and nothing here claims it can. The bytes after the CONNECT are opaque to it, so it also cannot check which name the caller's TLS session or HTTP requests actually carry.

- **Any process on the phone** can connect to `127.0.0.1:P` and is served like WebKit. It can take the 64 connection slots, which push WebKit's new connections to failure or failover.
- **While direct is authorized for a host,** any caller's CONNECT for that host is indistinguishable from WebKit's. It rides this App's admitted direct peer and counts against that peer's limits at the instance. The strict ingress then requires that host in TLS SNI and HTTP `Host`, and the instance's remote authentication decides every request.
- **On the public backend,** the caller's bytes go to the public endpoint for the allowed host. Section 6 describes what that exposes.
- **Older data stores of this App are no different.** What the design enforces is narrower than caller identity, and section 7 states it: ended tags and late reports never authorize direct, relays close at the boundaries listed there, and a host that is not the current selection's gets only the public backend. When the same host becomes current again, a CONNECT for it from an old store, or from another process, cannot be told apart and may use direct. Remote authentication is still required for every request that reaches the instance.

These are exposures of the design. Section 11 tests what the App enforces; it does not test store or caller attribution, which a CONNECT cannot carry.

## 5. Routes: writing them, and when

The **route owner** is the only writer of `proxyConfigurations` (rule). A route is one `ProxyConfiguration(httpCONNECTProxy: 127.0.0.1:P)`, with `matchDomains` set to exact instance hosts (no wildcard, no suffix of a shared zone) and `allowFailover` as in section 8.

Rules:

- **A route points at P.** It changes only when a host is added. It is never moved to another port (section 9).
- **A store's host list only grows while the store lives** (candidate; whether adding a host takes effect is cells Q2 and Q3). No host is removed and no route is cleared: clearing is unreliable (section 2). A host the user no longer uses is relayed only to its public origin (section 6), never on the direct backend. The host list lives and dies with the store and the process, and is bounded by the allowlist.
- **A host is added before the first load of that host in that store.** The listener is bound and checked first. The App's own load waits for both, with a bound (section 9: 2 s for an ordinary host, 10 s for a 「仅直连和中继」 host); past it, the load goes ahead without a route, on WebKit's normal path.
- **A host whose load went ahead while the first bind was still under way gets its route when that bind is confirmed** (since 2026-11-27; before, it was shut out for the life of the process and nothing was recorded). The listener is kept past the wait. When it is confirmed and the host's runtime is still the one on show, the route is written and the transport selected, as for any host; the miss goes on record as `late` with how long the bind took (section 9). The page does not move at once: WebKit uses the route from its next new connection to the host (section 2), so a page that stays open in front with its event stream alive stays on the public path until that connection ends. **Its documents are told `direct` only once one of the host's connections has reached the listener**: until then nothing of theirs passes through it, and a hand-over could move nothing. A new WebSocket is such a connection while the event stream may still be on the old one; the page's hand-over then makes its bounded attempts (none after three that moved nothing). Not in this rule, and shut out as before: a host that loaded while the listener was failed, closed for the background or being bound again; one whose runtime was left, or whose listener failed or was retired by the background, before the bind was confirmed. One host waits at a time: a second one that loads meanwhile takes its place, and the first gets none.
- **A failed or ignored write that adds a host leaves that host on WebKit's normal path.** That path is the instance's public origin. Every route points at the same P, so such a write, applied to some connections and not others, sends each connection either to the listener or to the normal path, never to a third place.

| When | What is written | Status |
| --- | --- | --- |
| Cold launch, signed in, with a stored instance selection | The account store's route with that host, before the store's first load of anything | Candidate, cell Q1. Measured analogue: a new named store, created in a running process and routed before its first load (section 2). |
| Sign-in, sign-out, account switch (the store rotates) | Nothing on the new store until an instance is selected | Rule |
| The first instance selected on a store that has already loaded the control plane | The host is added before the runtime's first load | Candidate, **open cell Q2** |
| Instance switch to a host this store has not loaded | The host is added (union) before its first load | Candidate, **open cell Q3** |
| Instance switch to a host already in the route | Nothing | As the cold case |

The measured analogue is in a running process, so nothing here is limited to a process cold start. Q2 and Q3 decide whether a store that is already in use can take a new host.

**Whether WebKit uses a route is not observed in the field.** No new CONNECT can mean any of several things:

- the request was served from cache;
- a service worker answered it (`cache: "no-store"` does not get past a controlling service worker);
- the load failed;
- it reused a tunnel already open;
- WebKit did not apply the route.

The App cannot attribute a CONNECT to a data store either. So the shipping contract treats bypass by WebKit as **unobserved**. Diagnostics may count CONNECTs per host, but nothing disables direct, or changes any other decision, because a CONNECT was absent.

A probe that could show a bypass would need a request from the same data store, outside any service worker's control, correlated with the network. Designing and qualifying such a probe is a possible future candidate, outside this contract.

If Q2 or Q3 turn out negative on a runtime, sign-in and newly used instances stay on the normal path for the rest of the process on that runtime. The measurement, not a field signal, is what makes that shortfall known. Any workaround (a second store, a broader match) is outside this contract and needs a design review.

## 6. Choosing a backend for each CONNECT

**The direct backend is authorized per CONNECT, from live state only.** It may be chosen only while all of these hold:

- the CONNECT host is the **current** selection's host;
- the selection's store has a route listing that host;
- every tag (section 7) is current, including the account lease;
- the transport has reported the path `usable` for those tags, and nothing has suspended that since.

Otherwise the CONNECT goes to the public backend. Every condition is re-read when a CONNECT arrives. When a selection or an account lease ends, direct stops being chosen in the same main-actor turn, and a report or tag from it can never authorize direct again. A host that is not the current selection's gets only the public backend, which adds no credential and restores no authority. When the same host is selected again, direct is authorized for it again, for any caller (section 4).

**Before any byte is forwarded, a failure is not yet a failure of the tunnel.**

1. **Early bytes are held.** Bytes WebKit sends after its CONNECT head (it may send its ClientHello before the answer) are held in a buffer of at most 16 KiB. Nothing is forwarded to any backend until one has been selected. A CONNECT whose early bytes exceed the buffer is closed. The bound counts every byte delivered before the commit point (a backend chosen, the `200` not yet written), however it was read; a byte delivered after it is the tunnel's.
2. **Direct first, when it is authorized.** The listener opens a direct stream and writes the canonical head from the ingress contract, `CONNECT <host>:443 HTTP/1.1` with `Host: <host>:443` (not WebKit's bytes). It then reads the instance's status: 4 KiB at most, within a bound.
3. **A hedge.** If the direct answer has not arrived after a hedge delay, the listener also starts the public dial. The first ready backend is selected: a direct `200`, or an established public connection. The other is cancelled and closed. A candidate whose selection or path generation goes stale before it is selected is cancelled, and counts as not ready.
4. **Fallback.** A direct stream that cannot open, a refusal, or a missed bound leaves the CONNECT to the public backend, and the transport is told (`pathDidFail`).
5. **No backend ready** within its bound: WebKit gets `502`, or the instance's refusal status.

**Stickiness** (decision, 2026-11-20, after the owner's trial). While the App's own direct connection runs straight to an IPv4 or IPv6 address (not through the relay), a CONNECT's direct candidate runs alone: the public dial starts only when the direct attempt fails or after **1.5 s** (`stickySeconds`), instead of after the hedge delay. So once a page is on a direct path, its new connections stay there instead of racing the public origin from 0.5 s on. The bound keeps a dead path cheap: a sticky direct attempt, opened and answered, has 1.5 s in all. One that gets no answer in that time is a **miss**: the public dial starts at once and plans hedge again until a direct candidate wins a hedged race, but the path is *not* reported as failed. The miss is decided by the bound, not by which candidate's result comes in first: the public dial starts at that same bound and may be ready before the direct attempt has ended, and the miss is recorded all the same. A miss starts no probe and closes nothing, so what the path still carries is left to the transport's own loss detection (section 7). A direct candidate that fails outright (the stream does not open, the instance refuses, the stream errors) is a failure of the path as before: the public dial starts at once, stickiness is dropped, and the transport is told (`pathDidFail`, which probes the path). Stickiness also ends when the App's path changes away from a direct address, when the path is being verified or is lost, at a background, and at a selection or account change. Through the relay, plans always hedge.

**The race record.** For each CONNECT the App keeps, for diagnosis, how long the direct candidate and the public origin each took to be ready (or `failed`, `timeout` for a sticky miss, `cancelled`, or `none` when not part of the race), which won, the App's path then, and whether the plan was sticky: the last five, in `direct.status()` as `connections`, and one log line each. Timings and families only.

**The account of path use** (decision, 2026-11-26). Off the LAN the App's direct links came up, by relay and sometimes punched, and the pages hardly used them; the race record above is the last five connections of one page's App, read only when someone asks. So the App also keeps a count per minute and per direct path present in it, and sends each finished minute to the instance with the next rendezvous request the instance answers (`path_use`, [remote-direct-rendezvous.md](remote-direct-rendezvous.md) section 2; the instance logs one line per entry). What the iPhone puts in an entry, and what it cannot:

- **The unit is a connection the page opened through the App's listener.** Each is counted once, when the listener grants its relay or gives it up after a race (it refuses it, or, for a 「仅直连和中继」 connection, closes it unanswered when its bound runs out or its plans stop being strict), and not when a race ends: a race that is won and then planned again, because the path changed before the grant, is not a connection. A connection whose page went away first, or whose listener stopped serving, is not counted. It is counted under the path its plan was made on, as that path was named at that moment (`relay`; `lan` or `punched` by the class of the selected address; `none` without a direct candidate, or with one while the App does not know the kind of its path yet). An address path whose class the App has not read yet is sent as `punched`, never as `lan`.
- **Each instance gets its own counts only.** They are kept apart in memory by the account's data store and the instance's host, and a request carries the counts of the instance it goes to. An account change drops everything not yet sent. Neither the store nor the host is sent.
- `raced`, `direct_won`, `tunnel_won`: both legs were allowed to run. The direct leg starts at once and the tunnel's from the hedge delay (0.5 s) on, so a direct leg that is ready before the hedge is `raced` and `direct_won` although the tunnel was never dialled. Not raced: `sticky` (the direct leg alone first), `strict` (「仅直连和中继」), `no_direct` (a direct session for the host, with no usable path at that moment), and `tunnel_only`. On the iPhone `tunnel_only` means the App holds no direct session for that host at all: the choice 「仅 Cloudflare 隧道」, no permission, or an instance that is not the selected one. The App does not tell these three apart here, and such counts reach the instance only if a direct session for that host starts while they are kept.
- `direct_ms`, `tunnel_ms`: the median time to ready of the connections that leg carried, over at most the minute's first 32.
- `handover_asked`, `handover_done`, `handover_refused`, `handover_rule`: the hand-overs the page asked the App for. The App refuses for two reasons (`not_usable`, `other_documents`). The page decides before it asks whether to ask at all (a relay path, the spacing, its caps): those refusals never reach the App and are not in the count.
- Beside the minutes, the App sends one record for each hand-over it answered (`handovers` on the same request, 2026-11-27; docs/plans/remote-direct-rendezvous.md section 2), because a minute's counts cannot say what one hand-over did. `handover_done` counts hand-overs the App **took**, and one that was taken may have closed nothing. A record has the time since it was asked (`age_s`), how long the App took to answer (`ms`), whether and why it was refused (`refused`), the kind of document that refused it (`other`: a voice take, a window a page opened, a runtime's own page, a WebView with no address yet, or unknown), the tunnel connections it **closed** and the busy ones it **kept**, and the direct path present when it was asked. At most eight for an instance, the newest, sent oldest ask first until a request is answered; kept in memory only, dropped after a day and on an account change. The log line is `direct rendezvous handover age_s=… ms=… refused=… other=… closed=… kept=… path=…`.
- `retired`, `retired_rule`: the times committed direct connections were closed because their path was gone, by the transport's own cause for the loss (2026-11-29; until then every loss was `path_monitor`): `idle` (the connection timed out with nothing from the instance), `connection_ended` (it ended some other way with no close from the instance), `timeout` (a probe got no answer on a connection still open), `network_change` (the probe a change of network started failed), `revocation` and `closed_by_peer` (the instance closed it: the admission ended, or another reason of its own), `not_ready` (the newest rendezvous answer offers no direct path), `lease` (the connection ended after the App's lease on it had run out, however it ended), `superseded` (a newer answer replaced the endpoint), `other` (the App closed it itself), and `background`. The cause follows the contract's order (docs/plans/remote-direct-probation.md section 2): the App's own lease first, then a close the instance sent, then the network change whose probe found the loss, and only then the connection's own end. A close the instance sent is never reported as a dead path, also when a probe is what noticed it. The path they are counted under is read when the close is decided: the name the last plan with a direct candidate gave it, or, when the path's kind differs from that plan's, the kind alone. A path that went away with nothing open on it is not counted.
- Only a finished minute is sent, at most ten entries a request, oldest first. Up to thirty are kept while no request is answered, the oldest dropped, and none older than a day. So the last minutes before the App is closed, or before direct stops being renewed, may never be sent.
- The listener runs in the foreground only, and a page that stays on a connection it made before its route existed never reaches the listener. Neither is in these counts; the instance's own count of requests by arrival path is the number that sees them.

Fixed words, counts and milliseconds only: no address, host, identifier or wall time.

**What the page shows** (decision, Product 2026-11-19, English 2026-11-20). The page names the path in use with four names: Cloudflare 隧道, 中继, 打洞直连, and 局域网直连 (in English: Cloudflare tunnel, Relay, Direct (hole punching), and Direct (local network)). Whether the page is on the direct ingress comes from the instance, for two connections (revised 2026-11-27, since the live stream became a connection of its own, a WebSocket: its word no longer speaks for the page's requests): the stream says so in its handshake (`via` on `/api/events`), and a request's answer says how that request arrived (`X-Avibe-Via: direct` or `other`, on the answer to a request whose remote session the instance accepted, where that answer says `no-store`; the same observation it counts for `direct path_use ingress`). The page's session check is such an answer, and every connect of the stream begins with one, so the requests' word is fresh whenever the stream's is; other `no-store` answers refresh it in between, an API answer that declares nothing about caching does not. The page is on the direct ingress only when its stream and its latest answered request both say `direct`; as soon as either says `other` it is not; while either has not said, nothing is shown, because unknown is never shown as direct. "Latest" is by when the requests began, so a slow answer on an old connection does not overrule a newer one, and an answer that says nothing (an asset, a public route) leaves the last word standing: the label does not flicker between requests. Which kind of path comes from the App (`direct.status()`): the relay, or an IPv4 or IPv6 address. A relayed path is never called direct. In the App, Settings › Remote access says 「本设备：…」: the Cloudflare tunnel (with 「中继可用，但更慢」 while the relay is up and the page is still on Cloudflare), the relay, or LAN or hole-punched direct with the family. It adds the path's round-trip time when the App has measured one. The App tells LAN from hole-punched only by the class of the selected path's remote address: private, shared address space (100.64/10, which Tailscale uses), unique-local, or link-local is LAN, anything else is hole-punched. A class and a number leave the App (`path_scope`, `rtt_ms`), never the address. A private address reached over a VPN, or two devices behind one carrier's NAT, therefore read as LAN, and a public IPv6 address reached with no punching reads as hole-punched; an App that does not report the class says plain 「直连」. Only an App that keeps its path current (`direct` version 3) names a path; in any App the page's own line 「本页当前连接：…」 is not shown, since only the App can tell the relay from an address. The tag beside the instance name says 「直连」 only on an IPv4 or IPv6 path and 「中继」 through the relay; in a browser it shows nothing. Both follow the stream and the requests together: when the stream has taken the path and the requests have not (the stream reconnected by itself; a relay-only network, where nothing moves the requests; a request connection the App cannot close), the device line says the Cloudflare tunnel and the tag shows nothing. During a hand-over the line says the tunnel until the stream is closed and the first request after it has answered, shows nothing until the new stream's handshake, then names the path. While the page is on the direct ingress, Cloudflare's quality and network path are shown as the fallback route (「备用路径：Cloudflare 隧道」), folded. The race line is unchanged.

**The bounds.** The hedge delay, the sticky bound, the public connect bound, and the direct open and answer bounds are proposals, set from Q7 measurements. #3537's current values (2 s to open, 3 s for the answer) are a starting point, not a published guarantee.

**After the first forwarded byte or the `200`, the tunnel belongs to its backend.** Selection happens before either. If that backend then fails, the relay is closed and WebKit sees a closed connection. The listener never redials, never moves a tunnel to another backend, and never replays a byte. A healthy relay is never closed to change backends, including when direct comes back: only new connections prefer it.

**The public backend** is a native TCP connection (`NWConnection`) to a public address of the allowed host on port 443. That is the same public endpoint WebKit would reach without the route: in Avibe's deployment the Cloudflare edge, which carries the connection on to the instance over its tunnel as a separate hop. The backend does not assume Cloudflare.

- **Target:** exactly the CONNECT's host, port 443. For the direct backend that host must be an allowlisted instance host taken from the control plane's instance list: not the control plane's host, not any other host, and not an IP literal. The public backend alone also carries the control plane's host where section 4 allows it.
- **Resolution:** the system resolver. Every resolved address is checked, and the socket connects only to an address that is not loopback, unspecified, link-local, multicast, or private. A local-network path is the direct backend's job, not this one's. **Fake-IP VPNs** (decision, Product 2026-12-01): 198.18.0.0/15 is allowed as an IPv4 or IPv4-mapped address; behind the NAT64 prefix it stays refused, and so does every IPv6 range but global unicast. A VPN app in fake-IP mode (the default in Clash, Surge and Shadowrocket) answers every lookup from that range and carries the connection itself; refused, no instance could be reached under such a VPN, while Safari reached it. What it means, and no more: on a network that routes that range and resolves the instance's own name into it, the App opens a TCP connection to port 443 there and relays the TLS of WebKit's session for that name, with no Avibe credential. The same holds for the control plane's host, which the listener also carries when it is the parent domain of a routed instance host. A host without that name's certificate fails the handshake and the page's load fails. For the instance, a connection that cannot be made is given up and the host leaves the listener by itself (`listenerCannotCarry`); one that connects and then fails the handshake counts as carried, so only the failure screen's second 重试 takes the host to WebKit's own path. The control plane's connections are in no such count. No check for a VPN is made.
- **Proxy settings:** no App proxy configuration on its parameters, so it cannot be routed back to the App's own listener. What the system's proxy settings do to it, and what happens on networks that allow only an HTTP proxy or block raw TCP, is qualified (cell Q6), not assumed from a parameter's name.
- **Cancellation of a candidate:** a public dial that has not been selected is cancelled when the WebKit side closes, when the listener stops, when its selection or path generation is fenced, and when the network changes before it is established.
- **A committed public relay** follows its own lifecycle in section 7. A direct-path event never closes it.

It carries WebKit's TLS bytes unchanged.

**The exposure of an opaque relay to a shared public endpoint.** The socket is constrained: a vetted public address of an allowlisted host, on port 443, never an arbitrary address or port. What travels inside it is not. The listener cannot read the caller's TLS SNI or HTTP `Host`, so it cannot assert that the encrypted session names the allowed host.

A public endpoint can serve many hostnames on the same addresses; a Cloudflare edge serves many. A local process that connects to the listener could therefore present another hostname's TLS identity at that edge, and its requests would not reach this instance or its authentication.

- **WebKit always presents the allowed host,** so this concerns other local callers.
- **The direct backend is not affected:** the strict ingress refuses any SNI or `Host` but the instance's.
- **What this is not:** it is not a demonstrated arbitrary internet proxy, nor an authentication bypass for the instance, and it has not been probed against production.
- **Product decision, 2026-11-12:** this is accepted as a documented limitation of the public backend. It is not an Avibe authentication boundary: no proxy authentication, credential, outer TLS, or TLS parsing or termination is added for it. Normal remote authentication and the strict direct ingress stay required. The decision covers only this exposure: the listener still does not attest its caller or the data store, and the resource limits (section 4) and the stale-caller limits (section 7) stay as documented. It does not clear the first build that uses a transport, which remains the owner's to approve.
- **Rejected as fixes:** terminating or parsing TLS, adding credentials, or changing authentication, each of which would change the design.

**Probation before a path is used (2026-11-29; the rule and its cases are docs/plans/remote-direct-probation.md).** A usable path is authorized only once the rule has adopted its link.

- **A link** begins at the transport's `usable` report while none is up, goes on through a `verifying`, and ends at a loss, the background, or the end of the selection. The level is kept per account and instance in the App's preferences and outlives the launch.
- **While a link waits** (30 s or 600 s, by the level) the controller treats it as no path: plans give no direct candidate, the preference is the public origin, and `direct.status` names no path, so the page asks for no hand-over. A second `usable` report does not shorten the wait.
- **A waiting link carries nothing**, and keep-alives do not show that a path carries anything, so it is probed once a minute in the foreground: one stream and CONNECT, closed at once, never two at a time, in no count and renewing no lease. A probe that fails is a loss on probation.
- **A link that holds** ten minutes after its adoption clears the level, and the App stores that at the moment it is true (a timer), not at the next event: a launch soon after starts from the cleared level.
- **Only a death of the path raises the level:** `idle`, `connection_ended` and `timeout` above. A close the instance sent, a newer answer, a change of network, the background and the user's own choices do not.
- **With the tunnel ruled out in effect** (「仅直连和中继」, not one that waits for the next launch) there is nothing to wait on: a link is used at once and the level is still kept. When that choice changes on a live link, the link's turn ends as a choice and begins again under the new one: a link that was used at once then waits the level's time.
- **The report:** `path_guard` beside `path_use` on the rendezvous request, one row for a finished minute in which a link was made to wait, a waiting one was adopted, or a link ended while the level was above 0 (a first early death included), with the level, why it last rose, the kind of that link and how many links were made to wait (`DirectPathUse.GuardReport`). A minute in which nothing of the kind happened has no row, whatever the level.
- **Limits.** The wait is a timer in the App: one that fires late adopts late, never early. The App being killed ends a link without a word, so a path that dies only then is not counted. The monotonic clock the 600 s are measured on does not run while the device sleeps; the App is in the background then, where no link is up.

**Diagnostics** count `direct` and `public` relays, and CONNECTs per host. A connection WebKit makes around the listener is not seen, and is reported as unobserved, not as zero.

## 7. Tags, path generations, and invalidation

A **selection** is one opened runtime, between the App's `openRuntime` and `stopRuntime` (and the registration exit that returns to the picker). Its tags:

- the selection number;
- account and instance, and the account generation, from `MobileRuntimeContext`;
- the data-store identifier;
- the instance authority;
- the rendezvous generation.

A transport report counts only for the selection it was made for, and is dropped after that selection ends. Before direct is authorized, the controller checks the lease with `MobileSessionCoordinator.keepsSelectedRuntime`, as the App's open path does (the open, route preparation, the release of a held open, and WebView registration), and the page for the rendezvous request is handed out under the same check: all of them stand across a request that keeps the account, its store and the selection, such as the push update the App starts at every return. Until build 105 the direct path asked `isCurrentRuntime` and so waited for that request to the control plane: in the owner's log a path that was usable inside the first second of a return was preferred 0.15 to 0.7 s later (101.1: in none of 54 returns at the same moment), and the hold on return ran out meanwhile. A return's row says what was missing when a usable path was not preferred (`lack`). An operation that does not keep the selection (a sign-out, a reset, a second factor's check) still holds the direct path back, and an answer that changes the account or the list ends the selection as before. Within a selection, a rendezvous generation that a newer one replaced is never accepted again.

**Every relay records its backend, its selection, and the path generation it was opened on.** The path generation advances on each event below.

- **Advancing the generation does two things only.** It cancels uncommitted candidates of either backend (section 6), and it makes late reports, callbacks and candidates from an older selection or generation ineffective.
- **It closes no committed relay by itself.** A committed direct or public relay is closed only where the table below says Closed.
- **A relay's own end is separate.** A relay whose own connection ends, by EOF, failure or a half-close timeout, terminates as usual, whatever generation it was opened on. An old opening generation alone never marks a healthy relay as stale.

| Event | New CONNECTs | Committed direct relays | Committed public relays |
| --- | --- | --- | --- |
| The transport reports the path `lost` (its connection closed or failed) | Public | Closed | Kept |
| A network change callback | Public, until the transport validates the path again | Kept | Kept |
| Validation after a network change fails, or runs past its bound | Public | Closed | Kept |
| Validation succeeds on the same transport connection | Direct again | Kept: healthy, and never reported as moved | Kept |
| The rendezvous generation changes (a new instance endpoint key or addresses) | Public until `usable` on the new one | Closed | Kept |
| The selection ends (instance switch, picker, registration exit) | Public for that host | Closed | Kept |
| The App enters the background | Public | Closed, and the transport stops | Kept by the App (the system may end them) |
| An account transition (sign-in, sign-out, switch, store rotation) | Public | Closed | **Closed**: nothing of the old account is kept |
| A failure of the listener (section 9) | Public, until the same port is bound and checked again; nothing is rewritten | Kept (a failure closes no relay) | Kept |
| The listener stops for good (no transport any more, process exit) | Not accepted | Closed | Closed |
| The transport's connection changes its kind of path (through the relay, or straight to an IPv4 or IPv6 address) | Direct, as before; sticky on a direct address (section 6) | Kept: the streams continue on the same connection | Kept |
| A page asks to hand over (`direct.handover`, decision 2026-11-19), while the path is usable for its host and the caller is the sole live document of its data store with that host loaded | Direct | Kept | **Closed if quiet**: those for that host that carried no bytes either way for 1 s, waiting up to 3 s for that; busy ones kept |

**Which WebViews are another document of the instance** (2026-11-27, after the first field reading refused a hand-over with `other_documents`; 2026-11-30 for the App's hidden client). The App refuses a hand-over while another WebView of the same data store has the instance's host loaded, or has no address yet, because it cannot tell. Counted, each listed with what it is so that a refusal's record can name it: the runtime's own WebViews (the page, its child windows, an earlier runtime not yet freed). Not counted:
- the account transport's hidden WebView and the avibe.bot pages shown in a sheet. Their own navigation policy keeps them on avibe.bot, so they never hold a connection to an instance. Counted, the account's one refused every hand-over from its creation until the account was next asked something, while it had no address;
- the App's hidden instance client (a voice take, and one for each request of the Lock Screen Turn card). Since 2026-11-30 its WebView is on a store of its own (the App's own requests, below), so it is no document of the page's store and a hand-over cannot close its connection. The refusal word `voice` is no longer sent. A card request that gets no answer within 5 s of being made is still made once more (its connection can be lost some other way, and its requests are safe to repeat: two reads, a replace, a removal).

**A network callback alone is not proof of loss** (rule). It changes only what new connections prefer, until the transport validates the path.

**An update of the system's path that changes nothing is not a network change** (decision, 2026-11-20, after the owner's trial). The system reports its path again on its own, seconds apart on some networks; the instance saw one probe and one rendezvous request for each, and every one suspended a working path for the probe. The App now compares what it depends on and ignores an update that leaves it the same. Compared: whether there is a path; the path's interfaces by name and kind, in the system's order of preference; whether it carries IPv4, IPv6 and DNS; its gateways; and the addresses of those interfaces and of every tunnel interface (`utun`, `ipsec`, `ppp`, `tun`, `tap`) that has a routable address. So Wi-Fi to cellular and back, an address added to or removed from the same interface, and a VPN turned on or off are all still changes. Gateways and addresses are kept only as SHA-256 digests, in memory; no address is kept, logged, or sent. Not compared: whether the path is expensive or constrained, which does not change what the App's own connections can reach. A change this misses is still caught by the transport's own loss detection. `direct.status()` counts both kinds (`counts.path_updates`, `counts.path_updates_ignored`; docs/plans/ios-app.md).

**A committed public relay is closed only for these reasons:**

- its own connection fails, or reports itself not viable for longer than a bound set from measurement;
- a page's hand-over, only while quiet (the row above);
- an account transition;
- port recovery;
- the listener stopping for good.

A loss of the direct path or a selection change never closes it. So a healthy upload or terminal on the public backend survives an unrelated direct loss.

**What is never lost, and what a transport cannot promise** (decision, 2026-11-20).

1. **A request issued during a path change goes to whichever path is ready.** A change of the kind of path advances no generation and fences no plan, so a CONNECT planned across it is answered by the first ready candidate: the direct stream, or the public origin after the hedge (or after the sticky bound). It is never dropped for the change.
2. **Relay to a direct address is a migration inside one connection.** iroh keeps one QUIC connection to the instance's endpoint and moves it between paths (relay, IPv4, IPv6); the App reads the selected path and its changes from `Connection.paths()` / `watchPaths` of the pinned binding. Streams in flight continue; nothing is closed or reopened for it, on either side.
3. **Committed bytes are never replayed.** A relay is never redialled and nothing is sent twice (section 6). What bounds a failure: a *new* connection on a dead direct path falls back to the public origin within the sticky bound, 1.5 s, and that miss alone never ends the path or anything it carries. A request *already on* a direct stream whose path dies fails when the transport reports the path lost and the App closes that relay (a closure); that takes as long as the transport's own detection (the instance's 6 s idle timeout with 1.5 s keep-alives; cell Q7), not 1.5 s. The failure is visible to the sender as a failed request, and the sender retries with its own idempotency key if it has one. Product accepted that bound on 2026-11-20; no liveness probe is added. For diagnosis the App records each close of committed direct relays for a path that is gone (`losses` in `direct.status()`, the last five, and one log line), with its cause: `lost` (the transport reported the path lost), `generation_replaced` (a newer rendezvous answer), or `background`; and how many relays it closed, how long each had carried no byte, and the path they ran on. Only `lost` speaks about a cut request. The listener cannot see requests: after a `lost`, a short time since the last byte means bytes were still moving when the path went, so a request was probably cut. On a path that died silently the time since the last byte is at least the transport's detection time, whatever was waiting on it. The records are kept across a background and cleared when the selection or the account changes.
4. **The App's own requests.** Through the account's WebKit data store to the instance host, and so through the listener and either backend: the runtime page and its child windows, the rendezvous request, the session check and the cached-page capture (run in the runtime's WebView), and the share sheet's reads. On the data store but never routed, because the host is the control plane's: sign-in, account, and push management (`MobileAuthTransport`), and the account pages (`AvibePage`). **On a store of its own, with no route, and so never through the listener** (2026-11-30): the hidden instance client's WebView (`VoiceCaptureInstanceClient`: a voice take, the Lock Screen card's registration), by WebKit's ordinary path. On their own `URLSession`: the native device channel follows the page's route and failover, and the Health device client and its background uploader go by the tunnel. iroh direct, iroh relay, and the Cloudflare tunnel are equally secure, and the choice is only about connection experience; device requests and Health data fall back to the tunnel like any other remote traffic (#5199). The public backend itself is an `NWConnection` with no proxy.

**The hand-over** (decision, 2026-11-19, after the owner's trial; revised 2026-11-20, and 2026-11-27 for 3.2.9: a page follows a direct path that comes up, by itself and within seconds). With an App that reports its path (`direct` version 3) the page hands over only while the App's path is a direct address, never through the relay: a stream moved onto the relay loses the race to the public origin, and nothing moved it again when the direct address came. Each time the App arrives at a direct address (from the public path, from the relay, or from a path it could not name) the page is armed, and that hand-over waits only for a short spacing: 5 s since the last one. A repeat on the address it is already on waits 30 s, except after a hand-over that was half met (2026-11-27, after the first field reading, where five asks 30 s apart took a page over two minutes to move): one after which the App had closed some connections and kept busy ones, and the first in a row that the App refused because another document of the instance was open, are tried again after the short 5 s, since what was busy or open is usually quiet or gone by then. A second refusal in a row, a hand-over that moved nothing, and one the App could not make wait the 30 s. The bounds below are unchanged, so three refusals in a row still end it. A path that becomes usable does not move a page by itself: WebKit keeps reusing the pooled public connection the page loaded on (section 2), so a rebuilt stream stays on it. So the page asks. Once per usable stretch, within those spacings, the page checks that nothing of it uses the network: no same-origin `fetch` waiting for its answer or still delivering its body (bodies idle for 10 s no longer count), no WebSocket open, and no same-origin iframe (a Show Page runs its own requests). If that is not true it waits, for as long as the hand-over is still wanted (the App prefers direct, on a direct address, and the page has not come in directly by its stream and by its latest request), and looks again every quarter of a second, then every second after ten: the page moves when its last request ends, and nothing in flight is touched. (Until 2026-11-27 it gave up after 10 s and tried again 30 s later.) A page with an open terminal or an embedded same-origin page therefore does not move until that is closed. It also hands over when the page says it did not come in directly while the App prefers direct: a stream whose handshake says so (`via`), as after a first load, or a request whose answer says so (`X-Avibe-Via`), also between two streams and also when the stream itself came in directly. (Since 2026-11-27. Before, the stream's word alone ended the goal; with the stream on a connection of its own, a stream that reconnected by itself could take the path while the requests stayed on the tunnel, and nothing moved them.) Then it closes its live stream, holds its new same-origin requests, and calls `direct.handover()`; the held requests are sent once the App has answered (at most a few seconds). WebKit's cancel of that stream crosses the relay right after, so the App waits, at most 3 s, for that host's committed public relays to have carried nothing for 1 s, closes those that have, keeps busy ones, and answers `{closed, kept}`. The page then opens its stream again, over a new connection that takes the direct backend; it re-arms when the App skipped or kept something. **It comes back by itself** (decision, 2026-11-20): one public win gives WebKit an HTTP/2 connection it reuses for everything, so a page that fell back would otherwise stay there. An attempt held off by the spacing is made again when the spacing ends, at the earlier moment when two are waiting, but only while the instance itself says the page came in another way, by its stream (`via`) or by its latest request; a page that has not been told is left alone. With an App on a direct address, such a stream also arms the hand-over again. The bounds, so a page cannot flap: never two hand-overs closer than 5 s; never a repeat on the same address sooner than 30 s, except after a half-met one; none while the one before has no verdict yet (its stream has not opened again), unless the App has arrived at a direct address since; at most 6 hand-overs in all, whatever the App's path does, until 10 minutes have passed without one; and none after 3 in a row after which the page (its stream or its latest request) still came in another way. The stream's own reconnect begins with a request, so that request's word is known when the handshake gives the verdict. That count of three starts again when the App's kind of path changes (the relay, IPv4, IPv6), not when its preference only goes to the public path and comes back on the same kind; the total of six does not, because a path that flaps between two kinds arrives again each time. Worst case, a flapping path costs a page six rebuilt streams in ten minutes. A page that came in directly, by its stream and by its latest request, is never handed over. With an instance that does not say how requests arrive (one from before `X-Avibe-Via`), the stream's word alone decides, as it did. Limits: the App acts only for the sole live document of the store with that host loaded, and skips when another WebView of the store has it, or when it cannot tell; subresources the browser loads by itself (images, scripts, styles) are not counted by the page, and a relay carrying one of them is kept only while it moves bytes; a relay busy for another reason is kept, and the stream may then stay public until the next try. Nothing is replayed. The loss path is unchanged: a closure rebuilds the stream onto the public path.

Closing a relay closes WebKit's connection to the listener. Over HTTP/2 one connection carries many requests, so every request on a lost direct connection fails with it. That is the cost of a lost path, not of the closing. Nothing replays them.

**Why a page has not moved** (2026-11-28, after a return on which the page's requests stayed on the public path for minutes and the App's report said no hand-over was asked, with nothing to say why). The page tells the instance its present reason in one word, and the instance adds it to its own line a minute for the session (docs/plans/remote-direct-rendezvous.md section 2). The word is the first of these that applies. Most are gates of the hand-over itself; `not_ours` is what its last attempt found, and comes before the bounds and the spacing so that it names the cause while they hold:

| Word | The page |
| --- | --- |
| `not_ready` | has no first answer from the shell yet |
| `no_path` | is in a shell that does not prefer the direct path, or is not on a direct address |
| `on_path` | arrives directly, by its stream and by its latest request |
| `asked` | has asked the shell and waits for its answer |
| `quiet_frame`, `quiet_socket`, `quiet_request` | waits for a quiet page; what keeps it busy, the longest-lived first (a same-origin frame, a terminal, a request) |
| `verdict` | has not been told how it arrives: the last hand-over's stream, or a new page's first one, has not said yet |
| `not_ours` | still arrives another way after a hand-over that closed nothing and kept nothing: its connections are not ones the shell can close |
| `cap` | is held by the bounds on how many hand-overs |
| `spacing` | is too soon after the last hand-over |
| `idle` | arrives another way, wants a hand-over, is held by none of the above, and has no attempt under way. It should never last; it is named so that it shows if it does |

It rides one request and no other: the page's own read of `/api/session` (`X-Avibe-Page`, `ui/src/lib/apiFetch.ts`), which begins every connect of the event stream and follows every gap in it. With the word that read is made same-origin (`mode: 'same-origin'`), so the header cannot be carried to another origin: a redirect of that read to another origin, which never gave the page an answer it could use, is now an error. The instance therefore hears the word at every return, reconnect and hand-over, as the state the page stands in then, not every minute. It is sent when the word changes and otherwise at most once in ten seconds. After a return that held the page's requests (section 8), the first such read carries how long, once, as `<word>;hold=<ms>` (0 to 1000, where 1000 is the cap and may mean longer). A fixed word and one bounded number, nothing else; only a page that can hand over sends it.

**Detection is not a measured bound.** How fast "lost" arrives is the transport's (section 12). The 8 to 17 s measured with a desktop iroh client, against the instance's 6 s idle timeout and 1.5 s keep-alives, is not a device bound and not an end-to-end failover time (cell Q7).

## 8. Failover by WebKit (candidate safety net)

`allowFailover = true` is the candidate (it was `false` in the earlier design). It is a safety net under the native public backend, not a replacement for it and not a guarantee.

- **When it can engage.** The listener never refuses an allowed host while it can dial the public origin itself. So WebKit's own failover can engage only when the listener cannot be reached (for example while the port is closed for a re-bind), or when both backends failed.
- **What is measured:** only HTTP/1.1 fetch on the 26.5 simulator, with nothing listening or with a refusing proxy (section 2). A stalling proxy did not fail over within the window.
- **What is not measured** (cell Q6): navigation, HTTP/2, WebSocket, iOS 17, networks that allow only an HTTP proxy, and networks that block raw TCP.
- **Stickiness is measured, not assumed.** Q6 measures whether WebKit, after failing over, keeps bypassing the route, and for how long. In the field it is unobserved (section 5). A bypass by WebKit is outside the listener's sight and is never counted as a `public` relay.
- **Fallback position.** If Q6 shows failover is harmful or sticky, the value becomes `false`. A listener that cannot be reached then fails those loads until it is re-bound (section 9).
- **Measured, 2026-11-28: it is sticky over HTTP/2** (return cells, branch `experiment/webkit-return-closed`, run 46121879128, iOS 26.5 simulator; after the owner's phone kept a page's requests on the public path for four minutes following a return while the App's listener carried no public connection). With fail-over allowed, a fetch made while the port was closed was answered on a connection of WebKit's own, and once the port was open again every later request of the page stayed on that connection: at once, after one and five seconds, a new EventSource, the page loaded again, and after twenty idle seconds. Only a new WebSocket went through the port. Over HTTP/1.1 it was back through the port within five seconds. A page that asked nothing while the port was closed went through the port from its first request. With fail-over not allowed, requests made while the port was closed failed. Not measured: a phone, HTTP/3, how long beyond half a minute.
- **The hold on return** (decision, Product 2026-11-28; the fall-back above stays Product's if this is not enough). The gap is the return from the background: the port is closed there and bound again on the return (section 9), and a page sends requests the moment it is shown. So on a return the page holds its new requests until the App answers `direct.status()`, which the App holds until its port is open, and for one second at most (`ui/src/lib/native.ts`). With no answer in time the requests go as before; none fails for the hold. The phone App only: the desktop app's listener keeps its port. It holds the page's own `fetch` requests only. Not held: a WebSocket, which is a connection of its own and takes the route when it is opened; what the browser loads by itself (an image loaded in that second can still put the page on WebKit's own connection); and a request another WebView of the store makes in the gap. How long each hold was reaches the instance with the page's word (below, `;hold=<ms>`).
- **A hidden page does not answer its stream's end with a request** (measured 2026-11-28 on the built page of 02b7627e, branch `experiment/webkit-rc6-gate`, runs 46133326060 and 46136014402, iOS 26.5 simulator). The hold was not enough by itself: the page left the direct path at the background, before any return. The port closing ends the page's event stream, and the stream's error handler asked `/api/session` why at once, 40 to 220 ms after the port closed, in every cell. That one request went by a connection of WebKit's own, and after the return every request of the page stayed on it, held or not; only the new stream went through the port. Two things in the page sent a request the moment the stream ended: that question, and the chat page's read of the turn state. In a shell with a direct path neither is sent while the page is hidden; both ask one function, `nativeDirectPageHidden` (`ui/src/lib/native.ts`), and anything added later that reacts to the stream ending must ask it too. Nothing is lost: no stream opens while a page is hidden; the stream the return opens reads the session itself, under the hold, and a failure then is asked about as before; the chat page catches up when the stream is back. A stream that really died during a long time away is opened again on the return, as it always was. Not covered: a request some other code sends from a hidden page for a reason of its own (none was seen in the cells, which load the setup wizard and the home page, not a chat). Not shown by a simulator: whether a phone runs the page's script at all between the App closing its port and the page being suspended; the harness never suspends its page.
- **No fail-over while the App is in the background** (decision, Product 2026-11-29). The two rules above were not enough either: on 61.1 a return whose hold was answered in 24 ms still left the page on a connection the App could not close (alex, 10:47, `not_ours`, two hand-overs that closed nothing).
  - **Measured** (branch `experiment/webkit-rc6-gate`, iOS 26.5 simulator, rc7's page; runs 46218612201, 46220264320, 46221853394). A GET that is in flight when the App cuts its connections is sent again by WebKit itself, on a connection of its own, 36 to 90 ms later. The page is told nothing: its fetch stays pending and is answered by the repeat. A POST is not repeated. After the return every request of the page rides that connection (35 to 43 in 8 s, none through the port). With fail-over taken off the route just before the cut, nothing is repeated, the in-flight reads fail in the page, and after the return every request goes through the port (100 of 100 in the first minute on a chat page with its own reads in flight). A return that finds a listener answering 502 (as under a fake-IP VPN) still loads by WebKit's own path once fail-over is back.
  - **The rule.** When the App enters the background, an automatic host's route is written without fail-over first, before anything is cut, and the App waits a moment in place (`backgroundRouteSettleSeconds`, 50 ms) so that the route reaches WebKit's network process before the cut does. At the return the route gets fail-over back at once, whatever becomes of the listener. 「仅直连和中继」 is unchanged.
  - **The wait is a guess.** On the simulator the route took effect when the cut followed within a few milliseconds and did not need the main thread; no device has shown it.
  - **The account's own requests.** The account's requests to the control plane come from another WebView of the same store, go through the same route (WebKit sends a route's proxy the parent domain of a routed host), and in the background arrive only by fail-over. Each says so when it begins and again when it has ended (`DirectAppRequests.begin`), and the store's routes get fail-over back for the rest of that stay in the background, with the same short wait after that write. One that began in the foreground and is still under way when the App leaves keeps fail-over for that stay: its GET would otherwise fail where WebKit's repeat used to carry it. Measured 2026-11-30 (run 46285831037, cell `gate-home-parent-h2`): the connection such a request leaves is the parent domain's own, and the page's requests after the return did not ride it (43, 76 and 78 requests in 8, 22 and 60 s, all through the port), with both names on one address under one certificate over HTTP/2. Not measured: a server that announces the instance's name on that connection (an ORIGIN frame), and HTTP/3.
  - **The App's requests to the instance are off the page's pool** (2026-11-30). Before, a voice take and the Lock Screen card's registration came from a hidden WebView of the account's store, and the connection such a request left in that store's pool took the page's requests after the return (measured, run 46221853394: 39 to 45 requests in 8 s, all on it, also 40 s later; again as the control of runs 46285831037, 46289137700 and 46293034869: 43 of 43 and 76 of 76 each time). Now that WebView has a store of its own, in memory, with no route (`WKWebsiteDataStore.nonPersistent()`). Once its document has loaded (`/api/csrf-token`, which needs no session) and before any request, the store is given the instance's session cookie from the account's store (`InstanceSessionCopy`): the one cookie `__Host-vibe_remote_session`, for exactly the host, `Secure`, `HttpOnly`, path `/`, through WebKit's cookie store; and again for a request the instance answers 401 `remote_access_login_required`, which is then made once more (a kept take keeps its client, and the account may have signed in since). Measured in that order (run 46293034869, cell `gate-home-private-h2`): the document's request left without the cookie and the request after the copy carried it, both on a connection of the store's own; after the return the page made 39, 77 and 79 requests in 8, 22 and 60 s, all through the port; the same with the page in front. On a chat page with two of its own reads in flight at the leave (run 46289137700, `gate-home-chatprivate-h2`): 55, 86 and 100, all through the port.
  - **Why the document comes first** (measured, runs 46289137700 and 46293034869, stage `cookie-cold`). A process that has made no WebView yet, as the App is when it is launched in the background for an Action Button take, is answered at once with no cookies when it asks the account's persistent store, whatever the store holds (0 ms, 0 of 1, also right after a WebView was made and nothing loaded). At the moment a WebView on a store in memory finished a load over the network, the same read found the cookie (38 ms, 1 of 1). Copied before the load, a signed-in account would have read as signed out on every such take. Simulator only; and if a read still came back empty, the instance's 401 has the session copied again for that request.
  - **What the copy is, and is not.** It is the only native code of the App that is handed the session cookie. The cookie is not logged, not kept in a property, and not written to disk; the client's store ends with its WebView, and an account change waits for that WebView as before. Nothing is copied back: the instance renews a session by sliding, so the cookie a client was given stays valid until its own expiry and the page's next request gets its own renewal; sign-out revokes the session by its id, which every copy carries. A cookie store that does not answer within 3 s at the load fails the request as unreachable, never as signed out; at the second copy the instance's 401 stands, because it refused that request before doing anything with it.
  - **Its price.** These requests never use the App's direct path: they go by WebKit's ordinary path (the tunnel), in front and in the background, under 「仅直连和中继」 too (Product, 2026-11-28: the choice is for the page's traffic; said here and not on screen). They no longer pass the listener, so the load gate, the background's port check and `direct_fault` are gone for them, and a take no longer opens a strict host's route to fail-over or puts the choice off to the next launch.
  - **Limit: a read that was in flight at the background fails** instead of being answered late. The page is hidden then; what it shows for it is checked in the cells, not proved for every read.
## 9. Lifetime: launch, background, resume, and the listener's recovery

**Cold launch.** With a transport registered and a stored selection, the App first binds and checks the listener, then writes the route for that host. Only then does it let the store's first load (the bootstrap) begin. The wait has a bound: 2 s for an ordinary host (1 s until 2026-11-27), 10 s for a 「仅直连和中继」 host (`DirectPathTiming`). Past the bound the load goes ahead on WebKit's normal path; an ordinary host still gets its route when the bind is confirmed (the late route, section 5). On a bind or check failure no route is written in this launch, everything uses WebKit's normal path, and diagnostics record it.

**Background.** Two candidates, decided by device cell Q5:

- **B1: keep P bound while suspended.** Apple's archived TN2277 advises against it: a suspended App's listening socket can keep accepting in the kernel with nobody serving it, and its resources can be reclaimed.
- **B2: close the listening socket on background, and re-bind exactly P on `willEnterForeground`,** exclusively, with the ownership check. Closing the listening socket does not close accepted connections. This is the default candidate, following TN2277. Q5 is still a device gate before it is relied on.
  - While the port is closed, WebKit's connections to P are refused. With failover (section 8) they may take WebKit's normal path.
  - App-owned loads of a routed host (an open, the shell's Retry, the WebView's own first load or reload after its content process ended) are held while the listener is closed or being bound again, by a synchronous gate, not a timed wait. They are made once the return's first attempt has ended: with the listener serving, or, after a failed attempt, as the recovery below says.
  - WebKit's own resumed connections cannot be ordered.

Either way, the background closes every committed direct relay and stops the transport (section 7). If that closed any relay for a host, one closure for that host is held as pending and published after the listener is ready again on the foreground (section 10). The App keeps committed public relays, though the system may end them while the App is suspended.

**An initial bind failure leaves that host on WebKit's normal path** (decision, 2026-11-24, replacing "ends direct for the process"). If the first bind or its ownership check fails, no route is written: that host loads on the public origin with no interruption, and is excluded on that store, like a host whose listener was not ready in time. No route points at that listener, so it is stopped, and nothing is recovering. The failure is on record (below). The next host opened in the foreground makes a new listener.

**The listener recovers by itself** (decision, 2026-11-24, replacing the terminal listener fault of 2026-11-12; owner report "Connection lost, reopen the app", TestFlight 54). No failure of the listener is terminal. A failure is anything that leaves a bind neither serving nor closed on purpose: a bind error, a bind the system leaves `waiting`, an ownership check this listener did not answer, the attempt's bound (2 s), the foreground watchdog's deadline, or the listening socket failing while it serves. A deliberate close, a stale generation, and a replaced attempt are never failures.

- **Why the same port, and why that is enough.** A route cannot be moved or cleared reliably (section 2, cell Q4), so each store keeps sending its hosts to P. But if the App holds P again and the ownership check proves the listener there is ours, every route is correct again and nothing else has to change. So the recovery binds exactly P, exclusively, and checks it: attempt after attempt, with 0.25, 0.5, 1 and 2 s between them and then every 5 s, for as long as the App is in the foreground. Each attempt closes the socket first. Nothing is bound in the background; the return to the foreground starts a new stay with its own first attempt.
- **What is authorized meanwhile.** Nothing: uncommitted work is revoked in the step that records the failure, no plan offers the direct backend, no route is written, and `direct.status()` says `tunnel`. Relays granted before the failure follow section 7: a failure closes none, and is not a closure. A failure in the foreground keeps the selection, so the transport keeps its connection and direct is preferred again as soon as the listener serves.
- **Loads of a routed host, by what the port may be** (the load gate).
  - *During a return's first attempt* (2 s for the bind and its check; up to the watchdog's 5 s when the background's relay closes are still being issued): `held`, as on every return. In the foreground `held` is always bounded, so a caller may wait it out.
  - *After a failed attempt, the port closed or refusing* (every cause but the one below): `open`. WebKit fails over to its normal path by itself (section 8, measured for a closed and for a refusing port), and the port is bound again underneath.
  - *After a failed attempt, the port possibly someone else's* (the bind found it in use, `EADDRINUSE`, and nothing else: a check that fails after the App's own bind is the App's own listener, and that attempt's failure closes its socket): `fault`, the refusing value. Something accepts there, so WebKit does not fail over, and the host's traffic would go to that process: TLS stays end to end, but the host name and the timing would leak, and the stranger could stall or drop loads. No caller may time out of this value into a load (the voice take's client waits five seconds on `held` and then loads; on `fault` it loads nothing). It is not terminal: this is the one cause a new attempt cannot cure by itself, it is cured when the stranger lets the port go, and the attempts go on until then.
  - *What is known of the port stays known* until an attempt says otherwise: in the background, across a return (whose first attempt is then `fault`, not `held`), and after an attempt that only ran out of time, which found nothing.
  - *In the background* the values above are what the App last knew, and it learns nothing there: the listener is closed on purpose, no attempt runs, and the gate reads `held` however long the App has been away. Nothing of the App loads a routed host there since 2026-11-30 (the hidden instance client has a store of its own, with no route), so the port is no longer asked before such a load (`backgroundLoadCheck`, 2026-11-24 to 2026-11-30, is removed). What remains is the page itself: one already loaded makes its later connections to P whatever holds it.
- **The background's closure waits for a port that can be reached.** After a failed first attempt on a closed port the pending closure is published at once: a page that reconnects for it fails over. While the port may be someone else's it stays pending, because the page's reconnect would go to the port's holder and a terminal does not try twice; it is published, with the event, by the attempt that serves or finds the port closed.
- **What the shell is told.** `listenerRecovery` is set while a listener that a route points at does not serve in the foreground: when it began (the return, or the failure if the App was in front; a new stay restarts it), the last failure of this stay, and whether the port may be someone else's (the gate is then `fault`). Every change is announced. `retryListenerNow()` starts an attempt at once unless one is running. What the shell shows from these (the page kept, the existing "can't reach" row after 10 s, Retry) is the App side's.
- **The record.** Each failure is kept as its step (`bind`, `waiting`, `ownership`, `deadline`, `socket`; the instance also accepts `foreign`, which the App never sends), or, since 2026-11-27, as `late`, which is no failure: a first bind confirmed after a host's first load had gone ahead (section 5), with the bind's duration in milliseconds where a failure has its error number, the error number if there is one, and how many seconds the App had been away before that stay; no wall time, address, port or identifier. The last five that differ are in `direct.status()` as `listener_faults`, for a host that has a route. The same entries go to the instance once, as `listener_faults` on the next rendezvous request that is answered (remote-direct-rendezvous.md section 2), so its log has them without anyone asking. There each entry carries all three keys, as the instance requires: `code` 0 when there is no number, and 0 seconds when no background came before. That request is made only after the listener serves again, because nothing is selected while it does not.

**The foreground watchdog** (decision, 2026-11-13; a failure like any other since 2026-11-24). One stay in the foreground has one fixed deadline, 5 s on the continuous clock (a conservative proposal, not a measurement), from the start of the first bind or from a return with the listener closed. If the listener is then still neither serving nor failed, it has failed, for the deadline. Attempts inside the stay do not move the deadline; the background ends the stay and is never itself a failure. The deadline is applied by the listener's own authority whenever anything is decided, so nothing that comes after it (a confirmation, a load, a status read) can find the listener still on its first attempt, and a bind that finds the deadline come does not start. The attempts after a failure are bounded each by their own 2 s, not by this deadline. It is a backstop for a running process only: it cannot run while the App is suspended or killed.

**No marker, and no launch without a listener.** The terminal fault wrote a marker that made the next launch run without the path controller. With recovery nothing writes or reads it, and every launch with a transport uses its listener; such a launch removes a marker left by an earlier build, unread.

**Not measured.** The recovery is exercised on the simulator and on macOS with real loopback sockets: a stranger on the port, a serving socket failed as Network reports it, a failed attempt followed by a good one. A bind the system leaves `waiting` could not be produced on loopback: the tests tell the lifecycle what Network tells it for such a bind, while the real bind is under way. What iOS does to a suspended App's port on a device (the case behind the owner's report) is the field check of the next TestFlight build, read from `listener_faults`.

**NetworkProcess restart.** With a constant route and a live listener, a restarted NetworkProcess receives the same route again (WebKit [24046](https://github.com/WebKit/WebKit/pull/24046)). On releases without that fix, the route can be lost, and the store then uses WebKit's normal path. Restarting the NetworkProcess is a test instrument only, never a shipping mechanism.

## 10. Bridge

The contract is in [`ios-app.md`](ios-app.md) section 4. Two kinds of information cross it, and they are kept apart because they are used differently.

- **`preferred`** is the backend that the calling document's **new** connections will try first: `"direct"` or `"tunnel"`. It is never a claim about where an existing connection runs, and only the latest value matters.
- **`closure`** is a counter of closures, a non-negative integer kept per instance host. It starts at 0 and never decreases while the shell process lives.
  - **What counts.** It grows by one for each section 7 event in which the App closed at least one committed relay for that host: a transport `lost`, a failed validation, a rendezvous generation change, or the background. A failure of the listener (section 9) is not a closure.
  - **What does not need counting.** A selection end or an account transition destroys the documents that could act on it, and later documents take a new baseline.
  - **Background closures are published on return.** A closure caused by the background is held as pending. It is added to `closure` only on the return to the foreground, after the listener is ready again (re-bound and checked, section 9). So no document acts on it while new connections cannot reach the listener.
  - **Why it is separate.** Each increase asks the Web UI to act, so an increase must never be lost behind a later preference change.
- **`sequence`** grows with every change of either value in the shell process, and orders `preferred`.

`direct.status()` answers `{preferred, sequence, closure}` for the calling document's origin. `direct.transportChanged({preferred, sequence, closure})` carries the same three fields. It is emitted after the change, whenever `preferred` changes or `closure` grows, to the current runtime's instance-origin documents.

**Resume reconciliation, independent of events.** A suspended document may miss every event, including the state the shell emits once more after the foreground listener is ready. So reconciliation does not depend on any event:

- **Native side.** From the return to the foreground until the listener is ready again, and the pending background closure is published, the shell holds every `direct.status()` answer. If the return's first attempt fails instead, the held answers are given then, as `tunnel`, with the closure published unless the port may be someone else's (section 9); later answers are given at once. A status answer received after a resume therefore already reflects the published closure.
- **Web UI side.** Each document reads `direct.status()` once whenever it becomes visible again (`visibilitychange` to `visible`, and `pageshow` when restored from the back-forward cache). It applies the answer to its existing values: a higher `sequence` updates the preference, and a higher `closure` runs the reconnect action once. It never takes a new baseline on resume; the baseline is taken only once per document, before its first SSE stream or terminal.

This is one read per resume, not polling.

**What the Web UI keeps, per document:**

- **The latest preference.** Apply `preferred` from any status or event whose `sequence` is higher than the highest seen; ignore anything older.
- **The last handled closure.** Before it opens its SSE stream or a terminal, the document reads `direct.status()`, and that `closure` is its baseline. Earlier closures concern connections this document never had. Afterwards, any status or event whose `closure` is higher than the last handled value triggers the reconnect action once, and the new value becomes the last handled one. The comparison is with the closure, never with `sequence`. So a closure is acted on even if its event arrives after a newer preference, arrives twice, or is first seen through a status read.

**The reconnect action.** The closure count is aggregate. Neither the shell nor the Web UI can tell which of the Web UI's streams ran on the closed path: over HTTP/2 a stream does not know its connection, and the listener does not know the Web UI's streams. So the action reconnects, through their existing owners, only what can be reconnected without repeating an action, even if it was healthy on the public backend:

- **The SSE stream** reconnects and catches up.
- **Terminals whose server-side session persists** (tmux-backed) reattach to that session. The client-side view does not survive: scrollback, viewport, search, and selection reset. Input typed while the terminal reconnects is dropped, not buffered or replayed.

It does not touch anything that could lose server-side state or repeat an action: plain shells (whose process survival is not promised), uploads, and requests in flight. Those react only to their own connection's error. The action adds no retry of any request. A change of `preferred` alone triggers nothing. Old and new backends coexist.

### 10a. 「线路测速」: the measurement's own path (`DirectMeasure.swift`)

`direct.measure()` (`ios-app.md` section 4, capability `directMeasure`) is a
diagnosis and nothing else: one warm-up request and five timed HTTPS
`GET /health` round trips on one connection, for the path in use and for the
Cloudflare tunnel, both within 30 s, one measurement at a time in the App.
It makes no plan, takes part in no race, and changes no path, choice,
stickiness, closure or count, under 「仅直连和中继」 too.

- **The path in use** is measured through a loopback port of its own, open
  for that measurement only. The port serves `CONNECT <the instance's
  host>:443` and nothing else, over the App's admitted direct or relay link
  (`DirectPathController.measurementLink`) and over nothing else: it has no
  way to the public origin. An ephemeral URLSession of its own is routed to
  it with no failover and one connection per host; TLS is the system's, end
  to end to the instance, with the system's check of the instance's name.
  With no admitted link there is no such leg (`current: null`).
- **The port is bounded** apart from the App's listener, since anything on
  the device can reach it while a measurement runs. It holds at most four
  connections at once, whatever they have sent; one beyond that is closed
  unread, with no task of its own. It opens one stream over the link in its
  whole life, for the first request for its host that reaches it. The port
  cannot tell who asks: another process on the device that asks first gets
  that stream, to the instance's ingress, where the App's own listener
  would have taken it too (section 4), and the measurement's request is
  then refused and its leg fails. A second request is always refused and
  counted, which ends the leg. The link is asked whether it is still current
  before the stream is opened and again after the instance has answered,
  before the client is told `200` or any byte it sent early is sent on.
- **The tunnel** is measured by a second ephemeral URLSession with no route,
  to the instance's public address. The two sessions share nothing.
- **A timed sample counts** only if it ran on the connection the warm-up
  made (the task's metrics say the connection was used again, with one
  attempt), through the port (the metrics say a proxy, and the port has
  had exactly one request for its host), on the path the measurement began
  on. Anything else ends that leg as `failed` with what was timed before
  it. Measured on macOS: URLSession sends a request again on a new
  connection without an error when its connection is cut, which is why the
  metrics are read and not only the result.
- **The path the measurement began on** is asked before every request and
  after its body: the selection, lease, listener and path generation a
  plan's direct candidate needs, and the transport's mark of the path
  (`DirectPathMark`). The mark changes when the transport's connection
  does, and whenever an observation finds another path selected than the
  observation before: another relay, or another address of the same
  family, is another path.
  - An observation is always a read of the connection made at that moment:
    when the mark is read, and whenever the binding's watch of the
    connection's paths reports, on the binding's thread and not a turn of
    the main actor later. What a report carries is not compared: it is the
    state as the binding found it, and may arrive after the path has moved
    on. Reads are made one at a time, so the paths noted are in the order
    they were selected.
  - A report after which the selected path is the one it was changes
    nothing: while it runs through a relay the connection keeps opening
    and closing other paths, looking for a direct one, and that is not a
    change of the path being measured.
  - The leg's labels (kind, local or global, the relay's region) are read
    in the same observation as the mark it begins on, not from what the
    controller has been told: the transport may have found a move a turn
    before the controller hears of it. For the same reason the status's
    `sequence` is no part of this: it advances when that news arrives, and
    for closures and preferences, none of which is a change of the path.
  - There is no mark from the moment the rendezvous answer the path was
    admitted under has run out. That is read from the transport's clock at
    the observation, not taken from the timer that ends the path having
    run: streams opened before the deadline go on carrying until it has,
    and a request answered in between must not count. The read changes
    nothing; ending the path stays the timer's work.
  - Only counts and labels leave the transport; which path it is stays
    there.
  - What it does not see: a path that changed and changed back between two
    observations. The binding's watch reports once for changes that follow
    each other closely, so the read a report causes may find the path
    there was before. Changes reported one by one are each counted. The
    binding's per-event watch (`watchPathEvents`) would close this; it is
    not used yet.
- **Time** is the continuous clock's. A request is not begun at or after its
  bound or the measurement's, however late its task is first run, and a
  result that arrives at or after it is `timeout`, whichever of the request
  and the timer the scheduler ran first. The session's own request timeout is `timeout` as well; any other
  failure of the connection, the name or the certificate is `failed`.
- **Labels** are the link's own: `relay`, `ipv4` or `ipv6`; `local` or
  `global` from the selected path's remote address class; and for the relay
  its region, read from the selected path's own relay URL and only when
  that is the URL of one of the four public relays a dial may use (`use1`,
  `usw1`, `euc1`, `aps1`), letter case, the root dot and a written default
  port aside. Another port or path on such a host, and any other relay, has
  no region; none is taken from what was configured.
- **Not covered by a test in CI:** the whole path through URLSession (TLS to
  an instance through the port). The test target has no TLS server, and the
  system sends a request for a loopback address round any route.

## 11. Tests and qualification

**Automated, in `ios-shell` on the simulator, with stand-ins.** These are App-logic tests; they do not qualify WebKit:

- the listener table in section 4, against real loopback sockets;
- exclusive bind, the ownership check, and a stand-in that occupies P;
- the listener's recovery: every failure the same recoverable state with its cause, left only by the next bind; a stranger on the port (refused throughout, the same recovery across attempts, one record, the closure kept pending, served again when it lets go); a bind left waiting, as Network reports it (not held, the closure published, bound again); an attempt whose check is not answered on the App's own port (not a stranger: not held, recorded as `ownership`); an attempt that only ran out of time; the serving socket failing as Network reports it (not held, served again); `retryListenerNow()`; a failure whose completion arrives in the background; leaving and returning while recovering; a failure before any route (no listener kept, nothing recovering, the next open makes another);
- the failure record: what `direct.status()` and the rendezvous request carry, within the instance's limits, and each failure reported once;
- the foreground watchdog, through the lifecycle's own deadline: nothing while it is ahead, the failure once it has come, and the bind after it starting outside it; a late confirmation; attempts that do not move it; the background ending it; grants kept; and, in the controller, a first bind past a zero bound leaving no listener and no route while a listener that serves in time is never failed;
- bind exits and resources: the bind's answer and the phase as one decision in both orders; a cancelled bind never left binding or verifying; retirement of a listener no route points at, failed or not; a cancelled relay keeping its slot until its task ends;
- the grant: against a failure or close in both orders, a revoked candidate never granted or answered `200`, a granted relay kept and never planned again;
- the load gate: the open, Retry, and the WebView's automatic loads for no route, a serving listener, a held listener, and a listener that failed (refused, as `fault`, only while the port may be someone else's), with runtime replacement and sign-out;
- the background's load gate, with real loopback sockets: in front the synchronous gate; asked in the turn the App leaves, the answer waits for the listener's own socket and is then `held`; a stranger on the port is `fault` and records nothing; an unrouted host is not asked; the stranger gone is `held` again; the wait's bound, with no time given, is `fault`; asked with a return's attempt under way, the answer is `held` with the port closed. The answer's table (the port's answer by the stay it arrives in) is a pure function, tested case by case, and the probe and the listener's own answer are tested alone. Three rules are held by reading only, because their tests pass without them: waiting for a close under way inside the listener, waiting for an attempt under way (its test fails in about one run in twenty without the rule), and telling a later stay in the background from the one asked in (a return in the middle of the wait has no real-socket test);
- backend choice: the direct stand-in failing at open, refusing, or stalling before `200`; the hedge; early bytes held and never forwarded to the loser; the early-byte bound; a backend failing after `200` closes the relay with no redial;
- path generations: each row of section 7 closes exactly the relays it marks Closed and no others; advancing a generation cancels candidates without closing committed relays; a relay's own EOF or failure ends it whatever its generation; a late report for an older selection or generation changes nothing;
- authorization: an ended selection's tags and late reports never authorize direct; a host that is not the current selection's gets only the public backend; committed public relays close only for their own reasons (section 7); an account transition closes relays of both backends. Store or caller attribution is not tested; a CONNECT cannot carry it (section 4);
- the route owner: written once per host and never cleared, counted at WebKit's real setter, and nothing without a transport;
- the bridge: emission rules; `preferred` ordered by `sequence`; `closure` per host and monotonic; delivery only to current instance-origin documents. Web UI cases interleave a preference change, a closure, and a status read in every order. They also cover:

- duplicate and late events;
- a status read that shows a closure before its event arrives;
- a closure during page load, runtime creation, or a new child window, before and after the document's baseline read;
- background, then resume on the same port: the pending closure is published only after the listener is ready, and a document that was destroyed does nothing;
- the same with both closure emissions dropped (the one at publication and the re-emitted state). The document's own resume lifecycle, `visibilitychange` to `visible`, must issue the status read; the test does not call `direct.status()` itself. The read is held until readiness and then shows the higher `closure`. The document reconnects once, keeps its earlier baseline and watermark, and does not reconnect again when a dropped event is later delivered;
- a status read during the resume window is answered only after readiness, or after the recovery path has published its state;

**WebKit behaviour.** It is qualified by the measurement harness in `packaging/webkit-proxy-change/`, not by App tests. The cells this design needs:

| Cell | Question | Where |
| --- | --- | --- |
| Q1 | A new named store, routed before any load, after a relaunch with the App's real store: HTTP/1.1, HTTP/2, navigation, `fetch`, SSE, WebSocket | Simulator 17.0 and newest; device |
| Q2 | A store that has loaded the control plane: a route for the instance host added before its first load, used? | Simulator 17.0 and newest; device |
| Q3 | Within that store, a second host added (union) before its first load, with the first host's pool alive: used, and the first host unaffected? | Same |
| Q4 | A route changed from P to P2, on two live stores with distinct hosts: does every store and host route through P2? Three variants: cooperative closure of P, an independent process holding P that accepts and stalls new connections, and one holding P with a warm pool surviving on it. Probe order: `fetch`, unique navigation, `fetch`. Measured (section 2): the occupied variant with a warm pool was negative, so the App never moves a route (section 9). Kept as history; nothing depends on it now. | Same |
| Q5 | Suspension: B1 versus B2; does the kernel accept while suspended; is P free on resume; how often does re-binding P fail | Device |
| Q6 | `allowFailover`: absent, refusing, and stalling listener for navigation, HTTP/2, and WebSocket; stickiness; proxy-only and raw-TCP-blocked networks | Simulator, then device |
| Q7 | Loss detection and takeover by the public backend, end to end: Wi-Fi to cellular, cellular to Wi-Fi, blackhole, direct absent, refused, stalled. The 8–17 s detection measured with a desktop client against the instance's 6 s idle timeout and 1.5 s keep-alives is not a device bound. | Device |
| Q8 | No replay: authoritative per-request IDs counted at the instance for POST, upload, and terminal input across a path loss, a refusal, and a stall. The App's own no-redial rule does not prove that WebKit never retries. | Device |

**Device matrix (A5).** On an iPhone at the App's minimum, iOS 17.0 (or the lowest 17.x that can be held, recorded as such), and on one at the current release, against a real instance with a real certificate:

- TLS over HTTP/1.1 and HTTP/2, SSE, WebSocket;
- direct absent, refused, stalled, and blackholed;
- Wi-Fi to cellular and back;
- background and resume, with B1 and B2;
- a stale or occupied port, and a NetworkProcess restart (test instrument);
- no replay (Q8);
- cookies, passkeys, and remote authentication unchanged on every path;
- and the Phase 1 list (Local Network permission states, AP isolation, account and instance switch).

The first build that uses a transport goes to the owner first; enabling it for any instance is the owner's decision.

## 12. The direct transport (A1, A2)

What the transport owes the listener:

- `select(target, report:)`, `deselect()`, `pathDidFail(for:)`, and `openStream(for:)`, as in #3537;
- reports of `usable(generation)`, `verifying` (after a network change, before its probe), and `lost`.

Its rules:

- **The binary.** Link only the gated `IrohLib` artifact whose pin in `packaging/iroh-apple/release.json` is `published`, with a matching checksum. The pin is now published (tag `iroh-apple-v1.2.0-1`, iroh 1.4.1, deployment target 17.0); A1 stages the iOS-only `Iroh.xcframework` and matching generated wrapper, but the App still does not register a transport. The pin belongs to the gate lane.
- **Nothing exists before a `ready` rendezvous answer:** no endpoint, no UDP socket, and therefore no Local Network prompt. The endpoint uses the minimal preset: no relay, no discovery. Its key is the App's kept one for the account and instance, or one generated for the launch where none can be read (`remote-direct-ios-transport.md`).
- **Rendezvous.** Native code fetches it with a same-origin request on the account store (D3). The answer never crosses the bridge. The request is an ordinary instance request. It reaches the listener like any other, and goes to the public backend because direct is not authorized before the answer (rendezvous contract, section 5).
- **Probe.** Open a stream and complete a CONNECT within a short bound (1 second proposed). It is used for the first `usable`, after a network change (`verifying`), and after `pathDidFail`.
- **A link that connects and carries nothing (2026-11-29).** Behind a fake-IP VPN the relay connected in 2.5 s and one round trip on it took 0.6 s, so the dial's probe never finished in its second: the App closed the link and dialled again about every 3 s, ten times in 70 s (alex, 10:50), because a new selection, a return to the foreground and every update of the network restart the retry ladder. Now the transport counts dials that connected and whose probe then got no `200`, per instance and network, and nothing that restarts the ladder clears the count: from the third in a row the next dial waits 60 s, then 300 s each time. While it waits the rendezvous is not asked either. What clears it:
  - a dial whose probe passes;
  - **another network**, defined narrowly as another interface or other addresses: the set of interfaces that are up with their routable addresses (loopback and link-local left out), compared as a digest read from the system when it is needed (`DirectIrohNetworkIdentity`). Joining or leaving Wi-Fi, the cellular interface coming, going or getting another address, and a VPN turned on or off change it. What the system only reports about the same interfaces (their order, DNS, a gateway, expensive or constrained) does not, though it still restarts the ladder as before;
  - another instance being selected (the count is one instance's).
  - Limits: the probe's bound is unchanged, so such a link is still never used; a dial that does not connect at all is not counted and follows the ladder as before; an IPv6 temporary address that the system replaces reads as other addresses and ends a wait early; and the diagnostics that ride the rendezvous request wait with it.
- **Loss.** `lost` at once when the transport's connection closes or a stream cannot open. A dead connection closes through the instance's 6 s idle timeout with 1.5 s keep-alives; how fast that is on a device is cell Q7. The App adds no traffic counter of its own.
- **Cancellation.** `openStream` must honour cancellation promptly: the listener's open bound is cooperative. This is tested against the real transport, not only the stand-in.
- **Interoperability.** It is tested against the published instance sidecar before either side's iroh pin changes.

Open-source notices for iroh are shipped by the licenses work, a separate task, before any build that links it.

## 13. Open for the iOS owner

1. **D3, the rendezvous fetch.** A fixed script in the runtime primary's `WKContentWorld.defaultClient`, or a second hidden transport on the instance origin. We would start with the first.
2. **D4, Local Network permission,** and **D5, the minimum iOS version:** unchanged from the Phase 1 plan.
3. **The cold-launch wait** (sections 5 and 9). The store's first load waits, with a short bound, for the listener. Only builds with a registered transport do this.
4. **Admission while the coordinator is busy.** Closed in build 105 (section 7): a push-management request no longer holds the direct path back.
5. **A navigation in flight when the direct path is lost** ends as a failed load, and Retry loads over the public backend. Should the shell reload once by itself?

### 「仅直连和中继」 and Action Button takes

Until 2026-11-30 a voice take was sent from a hidden WebView on the account's store, so a take made in the background left public connections in the page's pool, and 「仅直连和中继」 then waited for the next launch. Since then the take's WebView has a store of its own (section 8, the App's requests to the instance): a take goes by the tunnel whatever the choice is, and leaves nothing in the page's store, so the choice stays in effect for the page. A take is therefore not covered by the choice; that is decided (Product, 2026-11-28) and is not said on screen.

## 14. Pull requests

| PR | Content | Status |
| --- | --- | --- |
| #3530 | This document, the bridge contract, and the Phase 1 and parent-plan rows that describe the App | Merged |
| #3537 | Swift: listener, backends, routes, controller, bridge. Inactive without a transport. | Draft; reworked against this contract |
| #3532 | Web UI: the closure watermark and the reconnect action (section 10) | Merged |
| Transport (A1, A2) | iroh, rendezvous, probe | After the iroh pin is `published` and the owner approves the first transport build |
| Device validation (A5) | Section 11 | The iOS owner or the owner |
