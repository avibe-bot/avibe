# Claude native Source recovery

Issue: #5087. Scenario: `MH-RETRY-NATIVE-003`.

A native Anthropic Source with priority over an API-key Source becomes eligible
for the next normal turn when its cooldown expires. Keep the existing order,
native readiness check, and fixed failure cooldowns. Neither elapsed time, a
read-only probe, an API-key response, nor a local-only Claude result proves that
the native Source recovered.

After a Claude turn retries the paused native Source and returns a successful
inference result, persist healthy state for the exact Source and cooldown that
admitted that turn. The existing attempt-generation fence prevents a result from
settling a replaced Source or overwriting a newer attempt. A successful write
clears the old deadline and reason and emits the existing recovery event. The
Source and chain APIs, and the page backed by them, then read the same durable
change. No change to Hub HTTP recovery or native routing policy is needed.

Validate against the rc9 tag and current `master` with a synthetic Claude SDK
and Hub adapter, a controlled clock, a disposable V2 config, and the Source/chain
HTTP readback. Verify the state after reopening the store. No real account or
provider request is involved.
