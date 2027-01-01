# Remote direct paths: the App's iroh transport (A2)

Status: **Core, seam, adapter, hosted interop consumer, and registration source are written; the registered transport is inactive until a runtime is ready, and device qualification remains outstanding.** This is row A2 of [`remote-direct-phase1.md`](remote-direct-phase1.md) and the transport side of [`remote-direct-ios.md`](remote-direct-ios.md) section 12. The core and its tests against stand-ins for the iroh binding came with #3659; the join to the proxy seam (section 8, item 2) came after #3537 merged. The published Apple artifact is pinned (#3662), and the binding-backed registration is now in `AvibeApp`; no production enablement or device action is implied.

This is not the whole of A2. Registration source is in this PR; everything that runs real iroh has now been qualified in the hosted merged-master run, while device behavior and enablement remain separate gates. A build that registers a transport is a separate gate with its own approval and evidence; this source change grants neither production enablement nor device qualification.

Statements below are **rule** (what the code does), **read** (taken from the pinned source, not run), or **proposal** (a bound to be set from measurement).

## 1. Pieces

| File | Holds |
| --- | --- |
| `DirectRendezvous.swift` | The answer model, its validation against the selected instance, and the address check. Pure. |
| `DirectRendezvousFetcher.swift` | The native same-origin request (decision D3): a fixed script in `WKContentWorld.defaultClient` of the runtime's WebView. |
| `DirectIrohEngine.swift` | `DirectIrohEngine` and its companions: the subset of the generated binding the transport uses, as protocols. Also `directIrohCall` and `directIrohDeadline`, the timing proposals, the timer seam, and the `NWPathMonitor` wrapper. |
| `DirectIrohByteStream.swift` | One stream over the binding: `read`, `write`, `closeWrite`, `cancel`. |
| `DirectIrohTransport.swift` | The transport: `select`, `deselect`, `pathDidFail`, `openStream`, the probe, and the reports. |

The persistent-proxy seam (`DirectTransporting`, `DirectByteStream`, `DirectTarget`, `DirectStreamTag`, `DirectPathReport`) came with #3537. The core was written before that merged, so it names its own small value types (`DirectIrohSelection`, `DirectIrohStreamTag`, `DirectIrohReport`) with the same content, and its methods have the seam's shapes. Section 8, item 2, has the conformances that join them.

## 2. What the generated binding does (read)

From `IrohLib.swift` of the gate artifact and the iroh-ffi source at the pinned commit (`packaging/iroh-apple/versions.env`: v1.2.0, `66a8d619`). These shape the design, and each is a difference from what `remote-direct-ios.md` section 12 assumed or left to verify.

1. **No call can be cancelled.** `uniffiRustCallAsync` polls the Rust future through `withUnsafeContinuation` and passes no cancellation on. A cancelled Swift task keeps waiting until the Rust future completes. This holds for `Endpoint.bind`, `connect`, `Connection.openBi`, `closed`, and every stream call.
2. **A stream half is a lock held across its own awaits.** `RecvStream.read` holds the half's mutex while it waits for bytes, and `stop` takes the same mutex; likewise `SendStream.writeAll` and `reset`. So `stop` cannot interrupt a read in progress, and `reset` cannot interrupt a write blocked on flow control.
3. **The only call that ends everything at once is closing.** `Connection.close` is synchronous and fails every stream call on that connection. `Endpoint.close` also ends a dial in progress. A pending `connect` has no other abort: `connectPending` hands back a handle, but its `connect()` takes the attempt out of the handle, so dropping the handle ends nothing.
4. **End of stream is an empty buffer.** `RecvStream.read(sizeLimit:)` returns empty `Data` when the peer finished, and never otherwise for a non-zero limit. It allocates `sizeLimit` bytes for each call.
5. **`finish` does not wait** for delivery, and a later `reset` drops what is not delivered yet. Dropping a send half finishes it implicitly.
6. **No keep-alive or idle-timeout setting** in `EndpointOptions`, and no dial timeout. The instance's sidecar carries the 6 s idle timeout and 1.5 s keep-alives, which QUIC applies to both peers.
7. **`EndpointOptions.preset` defaults to the n0 preset** (relays and discovery). The transport's engine must always pass `presetMinimal()` and must never construct `ServicesClient`. The relay mode is `RelayMode.disabled()`, except for a dial of an answer under the public-relay owner trial ([`remote-direct-relay.md`](remote-direct-relay.md)): that endpoint gets `RelayMode.custom` with the pinned iroh 1.4.1 production map (use1, usw1, euc1, aps1), and the instance's `EndpointAddr` carries the answer's relay URL and its checked addresses, nothing else. No address lookup, DNS/pkarr or publishing in either case. The App reads `endpoint.relay` only as `{"policy":"public-trial-v1","url":<one of the four>}`; anything else is no relay and leaves the addresses usable. A relay alone (`addresses: []`) is dialable; no relay and no address is not. A changed relay retires the path like a new generation, even if the instance kept the generation.
8. **`EndpointId.fromString` reads base32.** The contract's 64 hex characters go through `fromBytes`.
9. **The wrapper's type names are general** (`Endpoint`, `Connection`, `Side`, `Preset`, `Signature`, `LogLevel`). If A1 compiles `IrohLib.swift` into the App target they enter the App's namespace. A separate module for the wrapper would keep them out; that is A1's choice, and only the engine file depends on it.

## 3. Staying prompt on a binding that cannot be cancelled

- **`directIrohCall`** is the one place where a network action of the transport starts: every bind, connect, probe action, and stream open goes through it, and nothing else calls those. It runs the binding call in a task of its own, so the caller leaves as soon as the caller's task is cancelled; a value the call still produces goes to a `discard` closure: a late endpoint or connection is closed, a late stream is abandoned.
- **The start gate** (rule). That task does not run at once, and by the time it does its caller may be gone. So it starts the binding call only if, in that step:
  - `allowed` says so. The parameter has no default: each call names what gives it the right to act (section 4), read at that moment on whatever thread that is.
  - The caller has not left. This is decided under the call's own lock, as the last thing before the binding call, with no await in between. The cancellation handler is in place before the task is scheduled and stays until the wait ends, so a caller cancelled at any moment, before the task runs included, closes the gate first.
  
  One of two things is therefore true of every binding call: the caller left first and the call never started, or it started first and may end late with its value discarded. A caller leaves only by its wait ending, and every way an owner ends is that: a deadline cancels the task that waits; a withdrawal, a replacement, a lease running out, `deselect`, the background, and the transport's release cancel the dial's or the probe's task; a failure or a result ends the wait by itself. There is no list of exits to keep complete, and nothing to revoke for a dial or a probe.
  
  What counts as started: the gate passed. Another thread can end the owner in the instant after; that call is in the binding and is treated as one that ends late.
- **`directIrohDeadline`** is a structured deadline around operations that are prompt in that sense. The deadline and the operation can finish in the same instant; a value that loses to the deadline goes to the same `discard`, so it is returned or closed, never dropped.
- **Closing is the bound on what was left running** (rule). Every path that ends a session closes its connection and then its endpoint, which ends every binding call still pending on them. An abandoned dial ends when its endpoint closes. So no binding call outlives the session it belongs to.
- **`DirectIrohByteStream` owns each half's state, and every change of it happens under one lock** (rule). The sending half is open, writing, finishing, finished, or abandoned; the receiving half is open, reading, ended, or abandoned.
  - **A binding call that is started runs to its end and records its own outcome.** Starting it and recording that it runs are one step, so a half is never left in a state that no call will settle. The call's completion and `cancel()` take the same lock: one comes first and the other sees it.
  - **`cancel()` first:** the caller gets `cancelled` at once and never the call's result. A read does not report bytes, or a clean end, from a stream that was cancelled before the binding answered.
  - **A clean end first:** it stays. After the instance's end of stream the receiving half is `ended`: later reads answer from that record without asking the binding, and nothing stops the half. When `closeWrite` returns, the sending half is `finished` and is never reset.
  - **`closeWrite` hands the half over.** From the step that starts `finish`, `cancel()` does not reset the sending half: the bytes written before are still to be delivered. The call that started `finish` owns the half until it records `finished`, or, if `finish` fails, resets it. Nothing in the binding's contract says a failed `finish` closed the half, so a failure is never taken for a clean end.
  - **Abandoned exactly once.** A half that did not end cleanly is reset (sending) or stopped (receiving) once, by whichever of `cancel()`, a failed call, or the stream's release moved it to `abandoned`.
  - **Refused without reaching the binding:** a second read or write while one is in progress, `closeWrite` during a write or a second time while the first is in progress (`busy`); a write after `closeWrite` (`closed`). `closeWrite` after it returned does nothing.
  - **A caller that is already cancelled starts nothing,** and the stream is cancelled.
- **What `reset` and `stop` can do in the binding.** Because of item 2 above, each waits for that half's call in progress:
  - In the common case one half is free. The sidecar ends both directions when either is reset or stopped (`direct-transport/src/main.rs`, `forward_stream`), so the other half's pending call ends one round trip later.
  - On a dead network, the pending calls end when the connection closes: through the idle timeout, or at once when the transport ends the session.
  - If both halves are busy (a read waiting and a write blocked on flow control) on a live connection, the binding's calls stay until the instance makes progress. The App's side has already returned; one of the peer's 64 stream slots stays taken until then. Nothing in the stock binding can shorten this short of closing the connection, which would also close every healthy relay on it.
- **An abandoned call poisons its stream** (rule). When a caller's task is cancelled during a read or a write, bytes are unaccounted for, so the stream cancels itself and is never used again.
- **A prompt return in Swift is not a cancellation in the binding.** After any abandoned call, a Rust future, its Swift task, and for a stream a slot at the peer, stay until one of the events above. The stand-ins show only the App's side. Whether those leftovers end, and how many can pile up under repeated cancellation, is shown only against the real binding (section 8) and is a condition of qualifying the transport, not something this document settles.
- **An abandoned call poisons its stream** (rule). When a caller's task is cancelled during a read or a write, bytes are unaccounted for, so the stream cancels itself and is never used again.
- **A stream released without `cancel()`** has no call in progress, or it would still be held. Its halves that are still open are abandoned, never finished as if their bytes were complete.

## 4. Before any socket

Nothing exists until a rendezvous answer is `ready` and accepted (rule): no endpoint, no UDP socket, and so no Local Network prompt.

**One exception: the remembered endpoint** (since 2026-12-31; rendezvous contract, sections 4a and 6a; decided with the gate deputy and the steward). Where the last accepted answer said the kept key's admission is a lasting one, the App remembers that answer's endpoint (ID, addresses, relay, generation, the sign-in's tag) beside the key in the Keychain, and at every launch and return it dials that endpoint at once, **beside** the request, which goes on as before. Which leg a connection prefers is not touched: the transport only reports `usable` earlier.

- **When it is dialled.** Only with the kept key of this stay (a stay that began with the iPhone locked takes it at the next return); only once the public name has confirmed the endpoint; for seven days after its last yes, on the wall clock (it counts sleep and outlives a restart; a clock set back to before the yes makes the record too young to count, never younger); once for a stay on a network; and only if this installation has already sent packets to local addresses under an accepted answer (a mark in the App's own preferences). iOS asks its Local Network question once for an installation, at the first such packet, so a dial from memory is never what brings it up: at a cold start and on another Wi-Fi the question is behind him, and after a reinstall the mark is gone and the surviving record is erased unread. **Limit: that iOS asks only once was not seen on a real iPhone**, there being none but the owner's.
- **The rule** (gate deputy, steward, iOS lead and Product, 2027-01-01). **Nothing is carried on a path from memory before the instance has said yes for its endpoint in this stay.** Until then a dial from memory that connects and passes its probe is **held**: not reported, so nothing is routed to it, and no stream is opened on it, so not one byte of the page, a script, a credential or the bridge goes over it or comes back.
- **The instance's yes** comes one of two ways. By the public name's word (`DirectHomeConfirmer`): at every dial from memory, when an answer is remembered that is not yet confirmed, every five minutes while the path that is open in front stands under an answer that says lasting (a later answer that says ready but not lasting ends these questions for the stay, also on a path that was dialled from memory), and every 30 seconds while a path is held, the App asks `GET /api/direct/confirm` natively, without a cookie, with no proxy and no redirect, straight at the instance's public name. Or by a rendezvous answer that names the held endpoint: nothing went over the held path, so that answer came by the public origin; it lets the path carry as the answer's own and does not move the seven days.

  | What comes back to the question | It is | A path from memory |
  | --- | --- | --- |
  | `200 {"current": true}`, JSON, nothing else in it | **yes**: the seven days begin again | carries |
  | `200 {"current": false}`, the same | **no**: the endpoint is forgotten, also when the selection it was asked for has ended meanwhile | is closed; see below |
  | anything else: `404`, `429`, `403`, the instance's own `503`, the edge's own pages (also with the tunnel down), a `200` that is not exactly ours; or no answer at all | **neither** | a held one stays held; nothing is moved, forgotten, begun or ended |

  A question about an endpoint that is under way is not replaced by another about the same endpoint: its answer may be the no.
- **After a no.** The path is closed, held or carrying, and the rendezvous is asked afresh: a request that was under way is not waited for and its answer is not taken. If the path had carried anything, the page's stores are cleaned at once and the page opened again (next point), after the path is closed, so that the load can only go by the public name. **Seen by the user, and meant:** when the instance itself has a new endpoint key while a path from memory still carries, the no cleans and opens the page again once. A held connection that the instance has closed meanwhile (it closes one without a stream after five minutes) is not reported at the yes: it is dropped as a dial that found no path, and the answer's own dial follows.
- **The page's stores are clean under one sign-in** (`PageSignIns`, `AppModel.removeWhatHoldsCodeIfNotClean`; gate deputy and steward, 2027-01-01). This is older than the remembered endpoint and does not hang on it: a stay that has reached a computer directly stays on it until it ends, because its renewals ride the path, and a carrying path is asked about only every five minutes and only until the next question that is answered. If the public name comes to lead elsewhere meanwhile, what that stay left in the page's stores (the HTTP and fetch caches, the service workers, and the App's own stored copy of the page, which a cold start shows first) was served by a computer the name no longer leads to.
  - The App keeps, for each account and instance, the sign-in tag the **public name** last gave it (`client.sign_in`; rendezvous contract, section 6a). Only a rendezvous answer that came while no direct path stood may set or compare it: no session when its request was started, and no path installed until its answer was taken, read from the transport's state and never from the count of answers (`DirectIrohMemory.publicSignIn`). The request itself refuses a service worker and a cache (`DirectRendezvousFetcher`).
  - **The same tag: nothing happens.** The instance's daily change of its endpoint key is this case; it costs nothing. The first tag an installation sees is taken as it comes. An answer without a tag is no other tag.
  - **Not clean:** another tag at the public name; a sign-in that is asked for where a tag was held (once for one lapse: after it no tag is kept, so asked again it changes nothing); a no for an endpoint a path had carried to, whether or not a tag was held. It is written to the App's preferences at once.
  - **The cleaning is part of opening a page, and nothing of the page is watched.** Every open closes the view of before, and before its first load, if the instance is not clean, everything in the store that can hold code is removed (HTTP caches, fetch caches, service workers and their registrations, the App's stored copy of the page; local storage and databases stay, and so what he wrote: the Web UI keeps a message half written in local storage) (`AppModel.removeWhatHoldsCodeIfNotClean`). **Clean again only when WebKit has confirmed that removal, within two seconds, while no view of the instance was open**; then the tag that was waiting is kept. Where it does not confirm in time the page is opened all the same, the removal goes on, and the instance stays not clean: the next open does it again. While an instance is not clean its stored copy of the page is not shown. A page capture does not bring the stored copy back (`RuntimePageCacheAccess.epoch`).
  - **When an instance becomes not clean and its page is in front, the page is opened anew**, once for each cause in one life of the App, whatever WebKit then says (`PageSignIns.opensAnew`); also when it comes back to the front (from the background, from under the account's screen). So a cleaning that could not be done at once (the App ended or in the back, another instance or screen in front, a device that goes by the tunnel only) is done at that instance's next open, whoever asks for it. The opening waits while a voice take is under way on the page and for ten seconds after it has ended, and begins to wait again if he speaks again within them (`NativeHoldCapture.tookWithin`); the page has no signal for "written down". **Limit:** a take whose words need longer than that to be sent can be lost at such an opening.
  - **Seen by the user, and meant.** At a cleaning he sees the App's opening screen for the time of the removal instead of the page, and the page comes back where it was. At a sign-in that is asked for, a sign-in page that already stood in front loads once more; who types very fast begins again.
  - **Limits.** Until the first answer of a stay has come, the stored page and the caches of before are in use, as they always were. After a sign-in or a no no tag is known until the first answer by the public name has come, and that first one is taken as it comes. An instance from before the tag sends none: nothing is compared. A second computer that holds a copy of the whole instance (the same pairing and the same sessions) is the same instance to every check there is. The App has one view of an instance at a time, and its pop-ups are closed and waited for with it.
  - **Not yet, before the App Store version:** after a no on a path that had carried, when the fresh answer by the public name is ready under another tag, that one session is ended at the instance and a new sign-in made (a sign-in made while the old path still carried may have been seen at its far end). And a walk on a real iPhone of the cleaning itself: a message half written, a voice take, a Show Page half open at the moment the page is opened anew.
- **What forgets.** The public name's no; an answer for the kept key that names another endpoint or does not say lasting; an answer that offers no direct path; a `401` to the request (a sign-in is asked for), which also closes a path that has no deadline of its own; an answer with another sign-in tag (the record is replaced and unconfirmed again); signing out of avibe.bot and its confirmed list, with the key. An answer to a launch key says nothing of what the kept key has: it neither remembers nor forgets, and "lasting" in it is not taken.
- **What waits.** What the App sends natively by itself to a host routed through its listener (a recording left over, a receipt) waits while a dial from memory is on its way or held, three seconds and a half at most (`DirectPathController.nativeRoute`). The page's own requests go by the public origin until a path carries.
- **What a return consisted of** is one log line when a path from memory begins to carry: milliseconds from the dial to the question asked, the question answered, the dial through and the first carrying, and on whose word (`yes` or `answer`). His phone's numbers decide the next pieces.
- **Not in this version, each its own piece later.** With the tunnel down the public name cannot say yes, so a path from memory stays held: coming back during such an outage is the next piece. Two ways were written and set aside, and their history is in this PR up to `8a340ba3` and `a53b2995`: carrying before the word (on a yes of the last minutes, or on silence), which needs what such a path carried to be kept and undone; and carrying on the edge's own "no line to this instance" (`530` with `error code: 1033`, measured 2027-01-01), which needs to know without a server that the instance is still the account's. Also later: carrying at once on a recent yes, which is what makes a return "at once"; and the house's own line dead with the phone on its Wi-Fi, where a candidate is to ask the public name over the mobile network (`NWParameters.requiredInterfaceType = .cellular`), to be tried on a real iPhone.
- **A lasting answer has no deadline on this side.** The instance renews the admission and, when the session ends, closes the connection. The request is still made every 240 seconds: it carries the diagnostics and learns a changed endpoint.
- **Why a dial ended without a link** is counted by one fixed word and its source (`DirectDialFaults`, `dial_faults` in the request): `no_answer`, `refused`, `no_200`, `bind`, `key_changed`, `wrong_peer`, `given_up`, `other`; from `memory` or `answer`. A dial from memory that fails gets its word from the next answer: `key_changed` when that names another endpoint ID. A failed dial from memory reports no `answeredWithoutLink`: no answer was involved.
- **Why a rendezvous request ended without an accepted answer** is counted the same way, by one fixed word and by what stood at that moment (`DirectRequestFaults`, `request_faults` in the request): `page_not_ready` (the page was not there to ask through; nothing was asked), `refused_401`, `refused_403`, `refused` (any other answer that was not 200), `controlled`, `failed` (the network, the page's deadline, a redirect, an answer too large), `timed_out`, `cancelled` (broken off while under way: the App left, the network changed, its path ended, or another request took its place; counted where it is broken off, with what stood at that moment), `stale`, `rejected` (an answer came and was not accepted), `other`; with `path`, `dial` or `none`. Which wait follows depends on both: `page_not_ready` is asked again after half a second, up to forty times, whatever stands; any other failure after fifteen seconds while a path stands or a dial is under way, and up the retry ladder otherwise.

- **The key** is the App's own for the selected account and instance (`DirectHomeKeys`, since 2026-12-31; rendezvous contract, section 4a): made at the first selection of that instance and kept in the Keychain, readable only while the iPhone is unlocked, on this device only, never synchronized. It ends when the person signs out of avibe.bot, when avibe.bot's confirmed list shows another account or no longer lists the instance, and with the App: the item counts only beside a mark in the App's own preferences, so one that outlived a deletion is erased unread. A lapsed or unknown account session ends nothing. Where the Keychain cannot be read or cannot keep a new key (the iPhone is locked), the transport uses **a launch key** as before: made at the first selection that needs it, kept in memory, never stored. Making either opens nothing. Its public half is the `client_endpoint_id` of the request. **A stated limit:** a kept key is the same at every launch, so a relay sees one endpoint ID for this installation, account and instance from launch to launch, where a launch key gave it a new one each time; the ID names no person and no account.
- **The request** is a `POST` to an absolute URL native code builds from the selected instance's origin. The script refuses to run unless its document's origin is that origin. It copies the CSRF header from the `vibe_csrf_token` cookie, refuses redirects, checks the response's final URL, reads at most 16 KiB, and ends at its deadline (5 s, proposal). The answer returns through `callAsyncJavaScript`. No bridge method accepts an answer, and page script cannot reach the content world the script runs in.
- **A service worker is refused for the whole request** (rule). A content world does not keep a worker out, and neither does `cache: "no-store"`: a worker that controls the document answers its requests. The script listens for a change of controller before it first looks, and looks again before the request, after the response arrives, after each read of the body, and before it answers. Any controller at any of these moments, or any change in between, refuses the answer (`controlled`), which the transport treats as a failed request.
  - **Why looking afterwards is enough** (read, from the Service Workers specification): a request is intercepted only by the document's controller, and a document that has a controller keeps one until it unloads. So an interception leaves a controller to find.
  - **What is and is not shown.** The refusal at each moment is tested against a stand-in container placed in the script's own content world. One of its cases lets go of control again, which a real worker does not do; it only shows that a change is remembered. It has never met a real worker, because this App's WebViews have none: `testThisAppsWebViewsHaveNoServiceWorkerContainer` holds that `navigator.serviceWorker` is undefined in both worlds, in a secure context. If that test ever fails, a real worker can exist, and the refusal must be qualified against one before any build uses the direct path. On devices and on iOS 17 this is still to be checked (section 7).
- **Either answer speaks for one instance** (rule). `instance_id` and `hostname` are checked on `unavailable` as on `ready`. An answer for another instance, or for none, is a failed request: it brings no path up and takes none down.
- **An answer is accepted only if** its `version` is 1; `instance_id` and `hostname` are the selection's; `alpn` is `avibe-direct/1`; `client.endpoint_id` is this launch's; `endpoint.id` is 64 lowercase hex and not this launch's own; `generation` is 1 to 128 bytes; and the answer's own span is positive.
- **The lease.** An accepted answer becomes a lease: the answer and a deadline, `min(expires_at - issued_at, client.admitted_until - issued_at, 300)` seconds after **the moment the request was sent**, on a clock that never runs backwards (rule; rendezvous contract, section 5). The instance issued the answer after that moment, so the App's deadline is never later than the instance's own, whatever the phone's wall clock says and however long the answer took.
- **The deadline is data; its timer is only a wake-up** (rule). It is enforced in two places, because a decision on the main actor and the network action it leads to are separated by task hops and awaits:
  - **Where a network action starts,** as the `allowed` of its `directIrohCall` (section 3):

    | Start | What is asked |
    | --- | --- |
    | A dial's bind, connect, and its probe's open, CONNECT, and reads | The clock against the deadline of the lease the dial started under. A value, fixed for the dial. |
    | A live path's probe: open, CONNECT, and reads | The clock against the deadline of the lease in force when the probe started. A value, fixed for the probe. |
    | A stream's open | The path's authority: the clock against the lease's deadline, renewed by a newly accepted answer of the same generation; the path's suspension count against the one at the admission; and that the path has not ended. The caller of an open does not own the path, so this is the one authority with state, and the transport is its only writer. |
    | The rendezvous request | No lease. On the main actor, in the step that sends it: that it is still the current request. |
    | A committed stream's reads, writes, and half-close; every close, reset, and stop | Nothing. Committed streams live until their connection ends, and cleanup never waits for a right. |

    An action that is refused does not start, and the step that finds it refused closes what the stage before produced. A bind or a connect that ends after the deadline is followed by nothing.
  - **Where the main actor commits or reports.** `reconcileLease()` compares the clock with the deadline before a stream is admitted or adopted, before a probe is started, when a request, a dial, or a probe ends, on `pathDidFail`, on a network change, and when the lease's wake-up or the next-request timer fires. The stability and probe-spacing timers only keep counts and start nothing.
  
  So nothing is started, committed, or reported on a lease the clock has passed, however late its timer runs, and a timer that fires early only sets itself again. An answer of the same generation that arrives after the lease ran out renews the path only through a probe, whether or not the timer had fired.
- **A newer answer never lends an older dial or probe its time** (rule). An answer accepted during a dial replaces the dial. An answer of the same generation accepted while a probe of the live path is under way retires that probe and asks the same question again under the new lease; the path and what it carries are not touched.
- **A probe ends in one of three ways** (rule): the instance answered; it did not, which alone is a verdict on the path; or one of the probe's actions was not allowed to start, which is no verdict. The last, with a path whose lease has not run out, asks again under the lease in force.
- **Only a newly accepted answer replaces the lease** (rule). A refresh that fails, arrives late, or belongs to another selection extends nothing. When the deadline passes, nothing is opened, dialled, or probed under the answer any more (section 5).
- **Addresses.** Only numeric socket addresses of the class their `kind` names: `lan` is 10/8, 172.16/12, 192.168/16, or fc00::/7; `ipv6` is 2000::/3 without 2001::/23, 2001:db8::/32, 3fff::/20, and 2002::/16. Everything else is dropped, including IPv4-mapped and NAT64 forms, zones, names, and unknown kinds. The first 32 entries are looked at and at most eight kept. What is dialled is written again from the parsed bytes. An answer with no admitted address is treated as a failure.
- **`unavailable`** asks again after `retry_after_seconds`, kept between 30 s and 15 min.

## 5. One path at a time

A **session** is one endpoint and one connection for one accepted answer.

1. **Dial.** Bind an endpoint for the key the request named, then dial the answer's endpoint ID at the admitted addresses with the ALPN, in one `connect` (bounds: 2 s and 1.5 s, proposals). The peer's identity is compared again after the handshake.
2. **Probe.** Open a stream, write the canonical CONNECT head, and read the instance's `200` (1 s, proposal). The probe's stream is then abandoned. Only now is `usable(generation)` reported.
3. **Refresh.** The answer is asked again at 80 % of its lifetime, so the admission is extended before the sidecar ends it. A newly accepted answer of the same generation and endpoint keeps the session and moves its deadline. A failed refresh moves nothing and is tried again after 15 s; one that could not be made because the page was not ready, after 0.5 s (below).

| Event | Session | Report | Next |
| --- | --- | --- | --- |
| The connection closes (idle timeout, admission ended, sidecar gone) | Ended | `lost` | Ask again, by the retry ladder |
| `pathDidFail` for the current tags | Probed; kept if the probe passes | `lost` only if the probe fails | Ladder after a failure; at most one such probe a second |
| A network change | Kept, not usable for new streams | `verifying`, at once and once | Probe after 0.5 s of quiet |
| That probe passes | Usable again; its streams were never touched | `usable`, same generation | Ask the rendezvous again |
| That probe fails | Ended | `lost` | Ask again at once |
| A refresh answers with another generation, or `unavailable` | Ended before anything new is dialled | `lost`, then `usable(new)` when the new path answers | Dial the new answer, or wait as told |
| The answer's lifetime passes with no newer answer accepted | Kept, not usable: no new stream, no probe | `verifying` | Keep asking. The instance closes the connection when the admission ends, which is the first row. |
| A newly accepted answer of the same generation, after that | Probed | `usable`, same generation, if the probe passes; `lost` if not | — |
| The lifetime passes while the answer is still being dialled | — | — | The dial is closed; ladder |
| A network change with no session | — | — | Whatever was under way stops; start over after 0.5 s |
| An update of the system's path that changes nothing the transport depends on (`DirectIrohNetworkSnapshot`; remote-direct-ios.md section 7) | Unchanged | none | Counted as ignored; nothing else |
| `deselect`, a new `select` | Ended | none | — |
| The App enters the background | Ended | `lost` if a session was up | Start over on the return, if still selected |

- **Retry ladder** (proposal): 0.25 s, 1 s, 5 s, 15 s, 60 s, then 5 min. The first step is short because an admission notice can lose the race with a fast dial. The count is cleared by a path that stays usable for 30 s, and by a network change or a return to the foreground, so a path that flaps backs off.
- **A page that is still loading** (`pageNotReady`) is asked again after 0.5 s, up to 40 times, before it counts as a failure. Also while a path stands or a dial is under way (since build 107): nothing was asked of the instance, and a path from memory stands at the very start of a return, where the page is not ready; under the 15 s of a failed refresh such a return asked a quarter of a minute late.
- **`lost` is reported after the next attempt is arranged,** so the controller already sends new connections to the public origin when the report arrives.
- **The background** is handled by the transport itself as well as by the controller's `deselect`: no endpoint or socket outlives `didEnterBackground`.
- **An answer that runs out closes nothing by itself** (rule). The App stops using the path for anything new, and reports `verifying`, which closes no committed relay. Closing what the path carries on the phone's own timing would add nothing: the instance ends an expired admission's connection itself, and that arrives as `lost`.

## 6. Fencing

Every piece of work (a request, a dial, a probe, a session) carries a stamp, and a result whose stamp is no longer current changes nothing; whatever it produced is closed (rule).

`openStream(for:)` returns a stream only if, both before and after the binding's open:

- the tag's selection is the current one;
- the tag's rendezvous generation is the live session's;
- that session is usable, not being verified.

A stream that opens after any of these stopped holding is abandoned and the call throws, even if the same path is usable again by then: each time a path stops being usable the controller advances its path generation, so the tag the stream was asked under is stale. Ending a session cancels every stream opened on it.

**What owns each await, and what is checked after it.** Every state change happens on the main actor; each await below is the only place where state can move under an operation.

| Await | Owner, and what is asked where it starts | Checked again after it | Ends with | What may be left running |
| --- | --- | --- | --- | --- |
| The rendezvous script | The transport's one request task. Where it starts: the gate, and still the current request. | The request's stamp; the lease against the clock; the WebView still shows the origin; inside the script, the controller refusal | The answer, a refusal, the script's 5 s, the task's 8 s, or anything that starts or cancels a request | The script, until its own deadline |
| `bind`, `connect` | The one dial task. Where each starts: the gate, and the dial's lease. | The lease against the clock, then the dial's stamp | A result, its bound, or the dial's cancellation (`deselect`, a network change, the answer running out, the background) | The binding's call, until its endpoint is closed, which the dial does. A late endpoint or connection is closed. |
| A probe | The dial task, or the one probe task. Where its open, its CONNECT, and each read start: the gate, and the dial's or the probe's lease. | The lease against the clock, then the probe's stamp | A result, its bound, or its cancellation | Its stream is abandoned either way |
| `closed()` | One watcher per session | The session's identifier | The connection closing, which ending the session causes | Nothing |
| `openStream` | The caller. Where the open starts: the gate, and the path's authority at the suspension count of the admission. | The lease against the clock; then the session's identifier, its authority at that count, and that it is usable | A stream, an error, or the caller's cancellation | The binding's open; a stream it still produces is abandoned |
| A stream's `read` and `write` | The call, which its start created; the caller only waits | The half's state, under the stream's lock: if `cancel()` came first the caller gets `cancelled` | A result, `cancel()`, or the caller's cancellation, which cancels the stream | The binding's call (section 3), which still records its outcome |
| A stream's `closeWrite` | The call, which owns the sending half from the start of `finish` | The same | The same | The binding's `finish`: it records `finished`, or resets the half if it fails |
| Timers | The transport | The lease's wake-up and the next-request timer: the lease against the clock, first. The debounce: through the probe it starts. Stability and probe spacing: nothing; they only keep counts. | Firing or cancellation | Nothing |

Terminal states:

- **A binding call (`DirectIrohCall`):** not started, then either never started (its caller left first, or it was not allowed) or started and, later, done. Exactly one outcome reaches the caller; a success after the caller left goes to `discard` once, a failure then goes nowhere. A stream's own calls are the exception by design: they always start once recorded, because the half's state depends on them (section 3).
- **A stream:** cancelled is final and idempotent. Its sending half ends as finished (clean, never reset) or abandoned (reset once). Its receiving half ends as ended (clean, never stopped) or abandoned (stopped once). Section 3 has the states between.
- **A session:** usable, or suspended (being verified after a network change, or its lease has run out), any number of times, then ended. Ended is final; a new path is a new session with a new endpoint.
- **A lease:** in force from its acceptance until the clock reaches its deadline, a newer answer replaces it, or its dial or session ends. Run out is final for that lease: only a newly accepted answer brings a new one.

**Path generations.** The controller issues them and the transport cannot know the current one. Within one selection it keeps the highest generation it has seen in a tag, and after each report that ends or suspends a path it refuses tags at or below that mark: the controller advances its generation on each such report, so those tags are stale. This catches only tags the transport has seen a successor of; the suspension count above is what makes a pending open safe, and the controller's own check at the commit point stays the authority.

The mark starts again at every `select`. The transport assumes only what the seam says, that a selection's path generations never go down, and nothing about how the controller numbers them from one selection to the next: a tag of another selection is refused because its selection is not the current one, whatever its number.

## 7. Tests, and what they do not show

In `ios-shell`, on the simulator:

| Invariant | Tests |
| --- | --- |
| Address classes, spellings, and every refused form | `DirectRendezvousTests.testOnlyPrivateIPv4UniqueLocalAndGlobalIPv6AddressesAreAdmitted` |
| An answer is accepted only for the selected instance and this launch; every rejection | `testAReadyAnswerForTheSelectedInstanceIsAccepted`, `testAnAnswerThatDoesNotMatchTheSelectionIsRejected` |
| An answer for another instance is no answer, `unavailable` included, and takes no path down | `testAnUnavailableAnswerForAnotherInstanceIsNoAnswer`, `DirectIrohTransportTests.testAnAnswerForAnotherInstanceNeitherBringsAPathUpNorTakesOneDown` |
| Lifetime; at most eight addresses; unknown entries skipped; `unavailable` | `testTheLifetimeIsTheAnswersOwnSpanAndAtMostFiveMinutes`, `testAtMostEightCheckedAddressesAreKeptAndTheRestOfTheListIsSkipped`, `testAnUnavailableAnswerSaysWhenToAskAgain` |
| The request is the instance's own (method, CSRF, cookie, Origin, body); refusals, redirects, size, and deadline; only on the instance's origin | `DirectRendezvousFetcherTests.testTheRequestIsTheInstancesOwnAndItsAnswerComesBackUnchanged`, `testNothingIsAskedBeforeTheInstancesDocumentAndItsCookieAreThere` |
| A service worker in control before, at, during, or at the end of the request is refused; this App's WebViews have no container | `testAServiceWorkerThatControlsTheDocumentAtAnyMomentIsRefused`, `testThisAppsWebViewsHaveNoServiceWorkerContainer` |
| A page cannot answer in the instance's place or move the request | `testAPageCannotAnswerInTheInstancesPlaceOrMoveTheRequest` |
| A cancelled caller leaves at once; late values are discarded, also when they lose to a deadline; nothing starts after cancellation; deadlines | `DirectIrohByteStreamTests`, first four tests |
| Bytes, end of stream, backpressure, half-close | `testBytesPassBothWaysAndTheEndIsNil`, `testAWriteReturnsOnlyOnceTheTransportAcceptedIt` |
| `cancel()` and task cancellation end calls in progress at once; the stream is over; only open halves are abandoned | `testCancelEndsAReadAndAWriteInProgressAtOnce`, `testACancelledCallerEndsItsReadAtOnceAndTheStreamWithIt`, `testCancelAbandonsOnlyTheHalvesThatHaveNotEnded`, `testAStreamReleasedWithoutCancelIsAbandonedNotFinished`, `testACallerThatIsAlreadyCancelledHandsNothingToTheBinding` |
| The sending half: handed over at `closeWrite` and never reset by a cancel; finished once; a failed `finish` resets it once, with or without a cancel; nothing after `closeWrite`; one call at a time | `testACancelDuringCloseWriteNeverResetsTheSendingHalf`, `testAFinishThatFailsAbandonsTheSendingHalfExactlyOnce`, `testTheSendingHalfTakesNothingAfterCloseWriteAndIsFinishedOnce`, `testOneReadAndOneWriteAtATime` |
| The receiving half: a clean end and a cancel are one decision, in both orders; a failed call abandons its half only | `testACleanEndAndACancelAreOneDecision`, `testAReadOrAWriteThatFailsAbandonsItsHalfAndLeavesTheOther` |
| Nothing is bound before an accepted `ready` answer | `DirectIrohTransportTests.testNothingExistsBeforeAnAcceptedReadyAnswer`, `testAHostThatIsNotADNSNameIsNeverAskedFor` |
| Dial, identity, probe, and only then `usable` | `testAReadyAnswerIsDialledProbedAndOnlyThenReportedUsable`, `testAnotherIdentityOrARefusedProbeIsClosedAndNeverUsable` |
| Bounds, `deselect`, and late results | `testADialThatDoesNotAnswerEndsAtItsBoundAndALateConnectionIsClosed`, `testDeselectEndsADialAtOnceAndWhatArrivesLateIsClosed`, `testAnAnswerThatArrivesAfterDeselectChangesNothing` |
| An answer is not used past its lifetime; only a newly accepted answer renews it; the span counts from the request; a late answer is not accepted | `testAnAnswerIsNotUsedPastItsLifetimeAndOnlyANewAnswerRenewsIt`, `testAnAnswerCountsFromWhenItWasAskedForAndOneThatArrivesTooLateIsNotAccepted`, `testAnAnswerThatRunsOutWhileItIsDialledIsGivenUp` |
| The clock decides, not the timer: with the clock past the deadline and the timer not fired, no stream, probe, dial result, probe result, or late open is taken, and a same-generation answer renews only through a probe; a timer that fires early changes nothing | `testALeaseTheClockHasPassedIsNotUsedAlthoughItsTimerHasNotFired`, `testAProbeThatEndsAfterTheLeaseRanOutReportsNothing`, `testAStreamThatOpensAfterTheLeaseRanOutIsAbandoned`, `testAnAnswerAfterTheClockPassedTheLeaseRenewsOnlyThroughAProbe` |
| An action whose caller left before it started never starts, whatever ended the caller: cancellation while its task was asking, a deadline, cancellation before the call was made; one that is not allowed does not start; one that started first ends late and is discarded once | `DirectIrohByteStreamTests.testAnOperationWhoseCallerLeftBeforeItStartedNeverStarts`, `testAnOperationThatIsNotAllowedDoesNotStartAndOneThatStartedFirstEndsLate` |
| A bind that was set going and has not reached the binding starts nothing once its dial has ended: by its own bound and then a withdrawal or `deselect`, by a withdrawal, by the background | `DirectIrohTransportTests.testAStageThatWasSetGoingStartsNothingOnceItsDialHasEnded` |
| A same-generation answer while a probe is under way replaces the probe; the old probe starts nothing more and its end is no verdict; the path and its relays stay | `testARenewalWhileAProbeIsUnderWayReplacesTheProbeAndKeepsThePath` |
| No next stage starts after the deadline or a withdrawal: a late bind is followed by no connect, a late connect by no probe, a late probe open by no CONNECT; a probe or an open that was due starts nothing | `testNoStageOfADialStartsAfterItsLeaseRanOut`, `testNoStageOfADialStartsAfterItWasWithdrawn`, `testAProbeAndAnOpenThatWereDueStartNothingOnceTheLeaseRanOut` |
| An answer accepted during a dial replaces it, `unavailable` included; the old dial's result is closed; a refresh that fails during a dial ends nothing | `testAnAnswerAcceptedDuringADialReplacesItAndTheOldDialIsClosed`, `testAnUnavailableAnswerDuringADialEndsTheDial`, `testARefreshThatFailsDuringADialLeavesTheDialAndItsLease` |
| Path generations are compared within one selection only | `testPathGenerationsAreComparedWithinOneSelectionOnly` |
| Each other row of the table in section 5 | `testAClosedConnectionIsLostItsStreamsEndAndTheRendezvousIsAskedAgain`, `testANetworkChangeIsVerifyingThenUsableOnTheSamePathOrLost`, `testANetworkChangeBeforeAnyPathStartsOver`, `testAFailedCandidateProbesThePathAndOnlyADeadPathIsLost`, `testARefreshKeepsTheSameGenerationAndRetiresAReplacedOne`, `testFailuresBackOffAndAPageThatIsStillLoadingIsAskedAgainSoon` |
| Stream fencing and late opens | `testAStreamOpensOnlyUnderCurrentTags`, `testAStreamThatOpensAfterItsPathEndedIsAbandonedNotReturned`, `testAStreamThatOpensAcrossANetworkChangeOfItsPathIsAbandoned`, `testAStreamThatOpensAcrossTheRenewalOfItsAnswerIsAbandoned`, `testACancelledOpenEndsAtOnceAndItsLateStreamIsAbandoned` |
| Nothing lives in the background | `testNothingLivesInTheBackground`, `testATransportCreatedInTheBackgroundDoesNothingUntilTheForeground` |

**Not shown by any of this:**

- The stand-in suite does not qualify the real binding. Separate hosted `DirectIrohBindingTests` now exercise the published adapter over loopback (section 8); they do not qualify a device or the sidecar.
- Interoperability with the instance's sidecar, and the dead-path timings, which only the real sidecar's idle timeout produces.
- Devices: the Local Network prompt and its denial, real Wi-Fi, IPv6 and cellular, suspension, battery, and iOS 17; and that a WebView there has no service worker container either.
- A real service worker. The refusal is tested against a stand-in only (section 4).
- Every bound in `DirectIrohTiming`. They are proposals.

## 8. Still to implement and qualify

The adapter and seam are merged. The App-side interop consumer below is test-only; registration follows actual combined evidence and its exact-head merge decision.

1. **Adapter merged (#3736):** `DirectIrohBinding`, the `DirectIrohEngine` over the generated types. A1 compiles the unmodified generated wrapper in its own Swift module, `IrohLib`; the adapter imports it and qualifies every generated name, so none enters the App's namespace. With the adapter:
   - tests with two real endpoints in one process over loopback: bind (no relay, the ID from the key equals `endpoint.id()`), a wrong identity, and the stream mapping;
   - **resource bounds against the real binding**, which the stand-ins cannot show: repeated cancellation of `connect`, `openBi`, `read`, and `writeAll`; a stream that opens late; both halves blocked on a live connection; and the end of a session. Each must show that the binding's leftover calls end and that their number is bounded. If a cancelled stream on a live connection cannot be bounded without closing the connection, that trade-off goes to a decision with these measurements; it is not accepted here.
   - the interoperability test against the published sidecar, with staging below.
2. **The seam, done (#3537 is merged).** `DirectIrohTransport.swift` ends with the whole mapping: `DirectIrohSelection(_: DirectTarget)`, `DirectIrohStreamTag(_: DirectStreamTag)`, `DirectPathReport(_: DirectIrohReport)`, `extension DirectIrohByteStream: DirectByteStream {}`, and `extension DirectIrohTransport: DirectTransporting`.
   - **Which target is current has one authority, the path controller.** It exposes it read only as `selectedTarget`.
   - **The rendezvous request runs in `AppModel.directRendezvousWebView(for:)`.** That is the runtime controller's live primary WebView, handed out only if all of these hold:
     - the selection equals the controller's current target in every field;
     - the account's data store is the target's;
     - the target's runtime is the account's current one, shown or covered by Account.

     Otherwise it is `nil`, which the transport treats as a page that is not ready yet. The fetcher still checks the page's origin before and after its request.
   - **`DirectRendezvousWebViewSource` is the one late-bound link.** The transport is made before `AppModel`, which takes it at init, so the source is bound to the model once both exist. Unbound, it answers `pageNotReady` and asks nothing of the network.
   - **Tests:** `DirectPathAppTests` covers the hook against every field and route. It also runs the transport, over the stand-in engine, as the App's own transport: the controller's target, the primary WebView, the report reaching the page, a stream and a failed candidate through the seam, and sign-out.
   - **A loss is reported between detaching the path and closing it.** This holds for the background, an `unavailable` answer, a replacement answer, a failed probe, and a connection that closed by itself.
     - The transport first stops whatever needs no report and detaches the path. Then it reports `lost`, then cancels the path's streams and closes its connection.
     - After the report it does nothing more if the report started new work, such as another selection or a return to the foreground. That work is the new owner's.
     - In that same turn the controller takes the claims of the committed relays it closes (`DirectListenerLifecycle.claimForEvent`) and records the closure. In the foreground the closure is published at once. In the background it is pending.
     - A return is confirmed only once the listener has issued every relay close decided so far. Issued means the relays are cancelled and their authority ended; it does not wait for them to drain. Until then the re-bind attempt's successful completion is kept, the attempt stays current, and the foreground episode and its watchdog stay armed, so the existing foreground bound still applies.
       - The last close handles the completion again, from the start, and confirms in that same main-actor turn.
       - A fault already recorded is delivered first, and a background parks the attempt at once.
       - Settling (publishing pending closures, answering held status requests) never waits. So the first status a successful return settles includes the closure, for connections that have been told to end. A return that ends in the listener fault answers `failed` at once.
     - So a relay that the App or the path ended is counted once per host for the event, and never as one that ended on its own. The listener still drains the relays asynchronously and keeps their slots until their tasks end.
     - Lease run-out still closes nothing. Closes for a stopped runtime or an account change still count nothing.
     - The background loss is reported as `lostToBackground`. If the transport hears the background before the controller does, the controller enters its own background handling on that report, so the closure stays pending until the listener is ready again on the return (`remote-direct-ios.md` sections 9 and 10). Its own observer then finds the background already entered. In the other order the late report belongs to an ended selection and changes nothing.
3. **Registration source (this PR), with its own approval and the evidence of item 1:**
   - `NSLocalNetworkUsageDescription` is already present in both locales under the separately owned copy lane; this PR does not touch those resources.
   - `AvibeApp` retains one `DirectRendezvousWebViewSource`, creates `DirectIrohTransport(engine: DirectIrohBinding(), fetchRendezvous: source.fetch)`, passes it to `AppModel`, and then binds `source.appModel = model`. This is the line that makes a build use a transport. The source's weak model link is intentional; the App's strong source property keeps rendezvous requests live for the transport's lifetime; otherwise every request is `pageNotReady`.
   - The existing `DirectPathAppTests` positive composition test remains the stand-in control, while no-transport tests continue to cover the compatibility path.

`DirectIrohInteropTests` owns two explicit XCTest entries, engine and transport.
Both are compiled and linked by ordinary `ios-shell`; without the host fixture
they report **skipped: real interoperability not run**, not a native pass.
`DirectIrohInteropProtocolTests` separately covers the Swift control parser,
exact setup acknowledgment, preservation of result objects, and rejection of
local timeout/shutdown as negative peer evidence. These are protocol tests, not
sidecar evidence.

The host wire contract and runner remain owned by
`docs/testing/ios-direct-interop.md`. The consumer uses schema 2, the exact six
cases and 24-byte payload, and waits for the host's exact-case `setup_done`
acknowledgment before any case dial. Setup attempts use their own deadline;
negative cases never run setup or retry. Negative observations separate actual
`local_streams` (successful local bidi opens, including a probe) from
`payload_streams` (zero) and `usable` (false). There is no negative `case_streams`
field: only the host can independently prove zero ingress, both before and after
cleanup. An unadmitted peer may finish TLS then be refused by the sidecar's
post-handshake admission hook; the App observes a qualified native peer failure
from connect/open/read/write before fixture cleanup. Wrong-identity connect
success remains a hard failure even if no local stream opens. Error recognition
follows the pinned FFI conversion: outer ConnectError uses n0-error's
Display-based report; ConnectionError and stream errors use their derived Debug
forms. Timeout, local shutdown and unknown failures never count as rejection.
Test-owned forwarding observers record
native calls, probe bytes and cleanup; the transport tier uses the actual
`DirectIrohTransport` and rendezvous validator, with no production hooks. Its
only coverage skip is an empty admissible-address list on the first `admitted`
offer. Later address loss, rejection, local deadlines, malformed control, and
contradicted host verdicts fail. The test does not use the WebView/listener path.

Each App result case is retained unchanged in `engine.json` or `transport.json`;
only `type`/`schema` are added on the control channel. The independent host
verdict and reconciliation hash are required; the App cannot declare the host
passed. Evidence excludes endpoint/account identifiers and raw foreign errors.
Owned streams, connections, endpoints and the control socket are closed on both
success and failure. Native settlement and cleanup have explicit test budgets;
no App foreground deadline is changed.

Staging is deliberate: the merged host runner only executes native interop on a
clean, freshly fetched exact **merged master**. Therefore this source PR's gates
are full review, Codex, `ios-shell` compilation/unit tests and applicable lint,
not a fabricated premerge combined pass. After Product's source-only exact-head
go and lead merge, the coordinator/lead starts the existing merged-master hosted
dispatch; A2 inspects its provenance, both independent verdicts and artifacts.
Registration remains blocked until that real run succeeds. Runner queue, run,
artifact inspection and any corrective review are an explicit additional wait.
No host workflow or clean-master fence is weakened.

Adapter evidence already obtained in hosted run `43578084117`: 409 XCTest
cases, zero failures; pending connect settled in 0.00022325 s from close issuance
and full endpoint drain took 2.999156709 s, measured independently. The fixture
keeps a <3 s settlement gate and a separate <5 s full-drain allowance. Of 128
opens, 100 had completed before cancellation; both native halves were still in
flight before their cancellation exercise, and their calls settled after close.
These duration checks do not replace a device trial, sidecar interop, or a total
end-to-end cancellation SLA. Combined interop evidence is still outstanding.

## 9. Open

1. **D3 stays the iOS owner's.** This implements the first option (a fixed script in the runtime's WebView). It can run only while that WebView shows a document of the instance. A second hidden WebView on the instance origin would not depend on the page, at the cost of one more WebView per account.
2. **D4.** No preflight detects a denied Local Network permission: a denied dial fails like an unreachable address and the App stays on the public origin. Recognizing denial earlier would only save dials; it needs a device to design.
3. **Both halves busy** (section 3). The stock binding cannot end such a stream without closing its connection. No patched binding and no upstream change is authorized. The real-binding tests of section 8 measure it; the decision follows them.
4. **The sidecar closes a connection that has had no stream for five minutes.** An App left open on an idle page then sees `lost` and dials again. Whether to keep one idle stream instead is a measurement question.
