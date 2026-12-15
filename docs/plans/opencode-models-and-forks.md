# OpenCode model settings and session forks

## Model settings

An untagged V2 relay may declare only its SDK package and base URL. Settings
recognized the relay, but saving a model wrote OpenAI options. OpenCode 2.0.32
also rejects enabled Anthropic thinking without a token budget.

- [x] Resolve the adapter separately in each provider stanza. A valid explicit
  custom adapter wins over the SDK package, as it does in Settings. A shared
  provider ID must not pass V2 package information to V1 or V1 npm to V2.
- [x] Keep the legacy V1 format and Hub overlays. On V2, use the shared Claude
  model rule and token budgets. Keep explicit off and OpenAI-compatible output.
- [x] Test both directions of mixed configuration and explicit adapter priority.
  Check budget, disabled, adaptive high and adaptive minimal mapped to low
  against a loopback upstream using OpenCode 2.0.32.

Saving a model updates its variants. There is no background configuration
rewrite. An alias that hides the Claude family uses the existing budget fallback.

## Forks and session identity

A queued OpenCode run can follow a settled steered turn before its own input
reaches the native session. A failed version read could also trigger a legacy
history repair and replace a healthy session.

- [x] Save the ID of the last V2 idle when a run is queued. On first use,
  pass the next row as the exclusive native fork boundary. This keeps idle in
  the child, including when that child is forked again during its first turn.
  If there is no successor, the settled tip is still current. A missing saved
  idle fails the fork. The optional ID travels through existing request and
  session metadata. Older reservations retain their existing behavior.
- [x] On V1, follow the active Turn's original attempt even before its message
  is materialized. For IM or a missing part, use the active poll's pre-prompt
  message IDs. When a snapshot is empty, exclude history older than the poll.
  Without either source, preserve earlier inputs and completed replies unless
  the assistant output overlaps the next input.
- [x] Repair wrapped message ordering only for a known runtime older than
  1.18.15. If V1 health omits its version, use the serving generation's binary
  version. A missing V2 version never triggers legacy repair.
- [x] Check interrupted and failed V2 histories through reservation, a later
  completed turn and first use. The exact missing-assistant sequence is
  synthetic. Real 2.0.32 interrupt and failure runs wrote an assistant before
  idle. Check repeated forks on 2.0.32 and ordinary and streaming steers on
  1.19.6 using isolated loopback upstreams.

See the [original report](https://github.com/avibe-bot/avibe/pull/5488#issuecomment-7720912514),
[fork follow-up](https://github.com/avibe-bot/avibe/pull/5488#issuecomment-7721493553),
[version probe item 5](https://github.com/avibe-bot/avibe/pull/5452#issuecomment-7721490293),
[mixed settings report](https://github.com/avibe-bot/avibe/pull/5499#issuecomment-7721937645)
and [version and fork review](https://github.com/avibe-bot/avibe/pull/5499#issuecomment-7722272002).
