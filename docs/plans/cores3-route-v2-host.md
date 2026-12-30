# Managed CoreS3 route-first voice

Start from host `bae60f3724` (includes #6998 at `f5ea9c0cb3`). Preserve
`48f0d95aa6e534c10e901bee4c70065d0cf7fafd` as the isolated parser baseline.
Backend #617 at `447c96c4d2` and #628 at `ffde37698d` define the wire contract.
Verify source and synthetic replay without contacting a production host.

The managed listener still owns the capture, physical controls and Opus
playback. DeviceSessions still owns binding proof, result attribution and
matched receipts. On voiced managed captures, a capture-scoped Cloud socket
requests route v2 and startup diagnostics. Require the exact ready echo.
Pre-ready errors can use either deployed shape and only fixed diagnostics leave
Cloud transport. Legacy device and legacy host negotiation remains unchanged.

Measure capture stop to matched route arrival and to first device audio frame
separately. Backend `route_ms` tracks receipt of commit to route publication.
Accept transcript and route in either order. Only a
matching direct route and verified final text can expose bounded PCM to the
local player. Both route arrival and PCM held for late text have a 1.25 second
local cutoff within the existing realtime processing budget. Local MCP and
host rules take priority. Only the active capture
can prepare the existing started/first-frame/drained receipt. The host uses
one Cloud socket per capture, including on an idle link. Each Cloud answer
uses only that capture.

Delegate is silent on Cloud and waits for consistent `turn_done`. Use only the
verified original transcript through ordinary Session admission. Ignore the
model question. A matching punctuation-only transcript authorizes no
realtime audio. After a valid terminal frame it uses the same capture marker
as STT: try an eligible earlier result first, then the existing one-time
retry cue with a matched drain. A silent capture or invalid turn cannot set
this marker.

One realtime deadline covers Cloud, IPC and the final owner check. The
listener caps it at the existing admission fence at second 24 of 40. A
late playback grant cannot start. If `started` is already in flight, the
listener waits for the owner result. Whether Cloud finished or failed, an
explicit refusal permits one STT fallback from the saved capture within
the original admission window. Owner loss, an ambiguous reply, or a failed
first-frame check closes the link. After authorization, retain the player's
first packet, discard queued PCM on a provider error, and drain that envelope
without another reply.

Verify through synthetic Cloud WS, real local WSS and UDS, Opus, and durable
Session rows. Cover early route and late text, byte order, local priority,
missing or mismatched frames, a failure after playback, old ready, pre-ready
error categories, and ownership across active and idle lifecycles.
