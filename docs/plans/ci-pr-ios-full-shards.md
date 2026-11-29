# Two hosted workers for an already-selected whole PR XCTest target

The split point is the compiled selector's `[target]` verdict, not a path glob or
an iOS workflow invocation. A small named/class selection still runs on its
original runner. Each selected scheme builds once. A compile-only fixture stays
compile-only. The legacy/advisory path, unpartitioned master, required caller
checks and exact-master release qualification do not use the shard protocol.

## Evidence and failure boundary

- The builder records the target's unfiltered enabled catalog, the selector's
  mandatory methods and named exclusions. The master-only sidecar interop has
  no PR verdict. The two opt-in capture/Show methods are not claimed unless
  the original selector requires them; then their real fixtures must run.
- Both workers download the builder's immutable artifact ID. The plan digest,
  merge SHA, run/attempt, host architecture, Xcode build and simulator SDK must
  match; the archive digest covers the actual generated Debug products and
  `.xctestrun` files. The schedule contract reads its JSON only from the XCTest
  bundle; both hosts check its bytes against the merge's canonical Git blob.
  Use a full workflow rerun for a new attempt; never fill
  missing evidence from a different attempt.
- Each worker runs only its assigned methods against the prebuilt spec, with
  parallel testing off. Each result artifact contains the plan, driver exit
  codes/logs and original xcresults. The verdict reads both bundles again with
  `xcresulttool`, checks target-qualified case identities (including duplicates)
  and outcomes, and reconciles the disjoint assignments with the discovery
  catalog. Every assigned method needs exactly one terminal receipt. With a
  zero exit, a nonmandatory `Skipped` or `Expected Failure` is named but never
  counts as a pass. Mandatory methods and isolated retries must be `Passed`.
  The whole target (not each worker) needs at least one actual `Passed` before
  it can be green. One worker, a test count or a green producer is not proof.
- Workers do not spend retry slots. Only a completed exit 65 whose own log
  meets the existing selected-suite stall rule **and** whose failed methods
  match the xcresult may request recovery. Across **both** workers of that
  target, no incidental result besides `Passed`/`Skipped` is allowed in this
  case. The verifier enforces the remaining
  three-method per-PR budget (including inline tests) before running any of
  those methods once, individually, from the original products. It checks each
  isolated result and retains the existing weekly stall evidence.

## Acceptance and rollback

Local tests use copied artifacts and synthetic Apple tool responses; they do
not qualify transport, boot or XCTest on hosted Xcode. Use the first naturally
selected whole-target PR to verify those boundaries. Record the push and SHA,
run/attempt, jobs/runner labels, product and result bytes, pack/hash/unpack,
upload/download, test execution, result verification and any isolated retry.
Use actual job/step timestamps. For each scheduling gap report predecessor
completion to worker start (not all of it is proven runner queue); include
initial queueing, both workers' different start times and the verdict job.
Report the latest required check and push-to-all-required-green: shard runtime
alone is not the PR critical path. Retain cancelled, failed and superseded
heads separately, plus actual Mac execution minutes. No dispatched benchmark,
no extrapolation from ideal parallelism. Revert this change as a unit if the
proof fails or transfer/queue overhead outweighs an observed improvement.
