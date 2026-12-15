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

- [x] At V2 reservation, leave a trailing idle intact. Recheck the tip on first
  use so an arriving input is excluded. Keep the error for an unknown boundary.
- [x] On V1, use the active Turn's original delivery attempt to find its native
  part in the source session. Without this anchor, group consecutive inputs,
  tool steps and overlapping assistant output. Preserve a completed answer when
  native timing cannot distinguish a later steer from a new turn.
- [x] Only repair wrapped message ordering for a known runtime older than
  1.18.15. Check unknown and modern versions alongside the legacy repair test.
- [x] Exercise reservation through first use with constructed interrupted and
  failed V2 histories, and check V1 steers against OpenCode 1.19.6. The exact
  V2 missing-assistant sequence is synthetic. In loopback interrupt and failure
  runs, 2.0.32 wrote another assistant row before idle.

See the [original report](https://github.com/avibe-bot/avibe/pull/5488#issuecomment-7720912514),
[fork follow-up](https://github.com/avibe-bot/avibe/pull/5488#issuecomment-7721493553),
[version probe item 5](https://github.com/avibe-bot/avibe/pull/5452#issuecomment-7721490293)
and [mixed settings report](https://github.com/avibe-bot/avibe/pull/5499#issuecomment-7721937645).
