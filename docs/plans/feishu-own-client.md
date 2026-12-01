# Feishu/Lark: our own client instead of `lark-oapi`

## Background

The Feishu adapter uses a small part of `lark-oapi`: five IM v1 message calls,
the long-connection client that delivers events, and the event dispatcher for
four event types. The SDK's package `__init__` imports every generated API, so
an instance with Feishu enabled loads about 10,600 extra modules and about
400,000 tracked objects, which costs about two seconds of start-up and about
180 MiB of resident memory. Importing a single submodule costs the same,
because Python runs the package `__init__` first.

## Goal

The adapter talks to Feishu with code we own: plain HTTPS for the calls, and
our own implementation of the long connection. `lark-oapi` leaves the runtime
dependencies. Users see no change: the same messages, cards, files, reactions,
reconnects and error texts.

## Steps

1. **Message calls** (`modules/im/feishu_api.py`). The five endpoints go over
   aiohttp, like the calls the adapter already sent itself, with the adapter's
   own tenant-token cache.
2. **Event parsing.** Our own dispatch of the four event types, while the
   SDK's socket client still delivered them, run so that it could be stopped.
   No gain yet: importing any part of the SDK costs all of it.
3. **Long connection** (`modules/im/feishu_ws.py`). Our own client beside the
   SDK's behind a temporary switch (`sdk`, `listen`, `parallel`, `own`), with a
   local fake Feishu server and differential tests driving both clients with
   the same script. The connection runs on a thread and loop of its own, so
   that answers do not wait behind the adapter's loop.
4. **Removal.** After the shadow stages, our client is the only one: the
   switch, the frame tap, the history check and the SDK's connection are gone,
   and `lark-oapi` leaves the dependencies altogether. What it sent, read and
   delivered in the differential tests was recorded first
   (`tests/fixtures/feishu_lark_oapi_1_7_5.json`) and the tests now hold our
   client to that recording.

## The long-connection protocol

Feishu documents the limits but not the wire protocol; it is read from the
official open-source SDKs (Python, Go, Node), which agree on everything below
except where noted.

Documented by Feishu:

- An event must be handled within 3 seconds. Otherwise it is sent again after
  15 seconds, 5 minutes, 1 hour and 6 hours, four times at most. Delivery is at
  least once; `event_id` identifies an event.
- At most 50 connections per app. With several connections, each event goes to
  one of them at random.
- A card callback must be answered within 3 seconds and is not sent again.

From SDK source:

- **Endpoint.** `POST {domain}/callback/ws/endpoint` with `AppID` and
  `AppSecret` returns a `wss://` URL carrying a one-time ticket, and a client
  configuration (`PingInterval`, `ReconnectCount`, `ReconnectInterval`,
  `ReconnectNonce`). Code 0 succeeds; 1 and 1000040343 are retried; any other
  code is final.
- **Handshake.** A plain WebSocket handshake on that URL. A refusal carries
  `Handshake-Status`, `Handshake-Msg` and `Handshake-Autherrcode`: 403, and 514
  with 1000040350 (connection limit), are final; the rest are retried.
- **Frame.** Each WebSocket message is one protobuf `Frame` (proto2): `SeqID`,
  `LogID`, `service`, `method` (0 control, 1 data), `headers` (key and value
  pairs), `payload_encoding`, `payload_type`, `payload`, `LogIDNew`. Header keys:
  `type` (`event`, `card`, `ping`, `pong`), `message_id`, `sum`, `seq`,
  `trace_id`, `biz_rt`.
- **Ping.** A control frame with `type=ping` on connect and every
  `PingInterval` seconds. The `pong` reply may carry a new client configuration
  as JSON, applied at once.
- **Fragments.** `sum` is the number of pieces and `seq` the zero-based index;
  pieces share a `message_id` and are joined in order when all have arrived.
- **Acknowledgement.** The received frame goes back with the payload replaced
  by `{"code": 200}`, by `{"code": 500}` when the handler failed, or with
  `"data"` (base64 of the handler's JSON result) for a card callback. A handled
  event also gets a `biz_rt` header (milliseconds spent); a failed one does not.
  An event in pieces is answered once, on the piece that completed it. Only
  `type=event` frames are handled.
- **Reconnect.** After a random wait of up to `ReconnectNonce` seconds, fetch a
  new endpoint and connect; then every `ReconnectInterval` seconds. There is no
  exponential back-off. The server can change all four values.
- **Credentials.** The connection does not use the tenant access token and has
  nothing to refresh; every reconnect fetches a new endpoint.

The SDKs differ on detecting a dead peer, which is outside the protocol: Python
relies on the WebSocket library's keepalive, Go on a read deadline, Node on
nothing by default.

## Equivalence

- **Differential tests, then a recording.** For the calls, a loopback stub
  recorded what the SDK and `FeishuApi` each sent for the same call and what
  each made of the same reply. For the long connection, both clients connected
  to the same fake server and had to dispatch the same events and send the
  same acknowledgement bytes, and the codec was held against the SDK's
  generated protobuf class. Before the SDK was dropped, its side of each test
  was recorded from 1.7.5; the tests compare with that recording now.
- **Shadow on the owner's instance,** behind the switch, from 11-21 to 11-30:
  listen (our codec ran on the SDK connection's frames: 0 mismatches over
  every frame of 5 real messages, 9 card clicks and more than 3,000 pings and
  pongs), parallel (both connections; 0 failures on ours over three days, one
  real card click handled by it), own (ours alone: the record is in the step-3
  pull request). A history check matched each direct chat's history against
  the events received while the switch was not `sdk`; it found nothing
  missing, though the owner's messages of those days were in a group, which
  it does not read.
- **The switch on a running instance** was walked on the local regression
  environment (sdk, listen, parallel, own, back): one connection after each
  step, two in parallel, and the stopped one never came back.

## Known by design

- An unregistered event type is acknowledged with 200 and ignored. The SDK
  answered 500, which made Feishu send it four more times.
- An event id is remembered for 7 hours instead of 30 seconds, so that none of
  Feishu's four retries is handled as a new event. The table is in memory; a
  retry that arrives after a restart is handled again, as before.
- A card click's deduplication key is still forgotten after 30 seconds: a
  deliberate repeat of the same click must go through.
- A transport failure (timeout, connection refused) now raises aiohttp's
  exception where it raised httpx's. Feishu's own refusals keep their `code` and
  `msg`, and the token refusal keeps the SDK's wording.
- A reply that is JSON but not an envelope raises `FeishuApiError` where the
  SDK raised from inside its models. A send that Feishu calls a success but
  answers without a data object still fails at the call site, as it did.
- A reply is read for what the adapter uses (`code`, `msg`, `data.message_id`,
  `data.chat_id`). The SDK parsed all of `data` into its models, so a malformed
  field the adapter never reads failed the call; it no longer does.
- The token request does not follow a redirect: the app secret goes to Feishu
  and nowhere else. The SDK's `requests` call followed one.
- Requests carry aiohttp's `User-Agent`, not the SDK's.
- Calls that miss the token cache together share one token request; the SDK
  got the same effect by blocking the loop while it fetched.
- The configured `proxy_url` is still not applied to Feishu traffic; with the
  SDK gone nothing stands in the way of applying it, but that is a change of
  behaviour for anyone who set it, and is not part of this work.
- Our connection differs from the SDK's client where the SDK was at fault:
  the endpoint request gives up when the peer says nothing for 30 seconds
  (the SDK's has no timeout), a stop is a cancellation of the one task that
  runs the connection, and an event whose last piece is delivered twice is
  handled once.
- The endpoint request is still sent with `requests`, on the connection's own
  thread, as the SDK's client sends it: the proxy it goes through or past and
  the certificates it trusts then follow from the environment exactly as with
  the SDK, and one attempt is one request. It carries the app secret, so that
  is not a place for a second implementation of those rules. As with the
  SDK's client, the request holds the thread: `stop()` returns false while
  one is out, the thread ends when it returns, and nothing follows from its
  reply. Sending it beside the loop was tried and dropped: a request that
  cannot be cancelled then outlives a stop that has reported success.
- Nothing the peer says in words is logged by our connection, only kinds of
  failure and numbers: a refusal can quote the secret or the ticket back in
  spellings no filter can list.
- On bytes that are not well-formed protobuf our codec is stricter than the
  SDK's parser; such a frame is logged as unreadable and not answered.
- `lark.long_connection`, written by 3.2.8 and 3.2.9 for the shadow stages, is
  ignored when a config is loaded and dropped at the next save.
- The setup wizard's temporary connection (our client) refuses every event
  (answer 500), as the SDK's empty dispatcher did, so that Feishu sends it
  again and a running adapter receives it.
- The event shapes are those of lark-oapi 1.7.5, the last release the adapter
  used.
- A malformed envelope (a schema or uuid that is not text, a 2.0 event without
  a header, a body of the wrong shape) is refused as the SDK refused it. Only
  a well-formed event of a type we do not handle is acknowledged and ignored.

## Todo

- [x] 1. Message calls and the 7-hour event memory (#4047)
- [x] 2. Event parsing; the SDK's connection made stoppable (#4057)
- [x] 3. Own long connection, fake server, differential tests, switch (#4067)
- [x] 4. Shadow stages on the owner's instance (listen, parallel, own)
- [x] 5. `lark-oapi` out of the dependencies; the switch and its diagnostics removed
