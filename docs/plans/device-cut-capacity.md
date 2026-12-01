# Device cut: capacity inputs and calibration

The standalone planner is not on any startup, migration, update or serving path. It has no default capacity profile. Do not pass a guessed coefficient to activate it. It takes no rollback action. A whole-image quick check is no longer a by-product of evidence publication; the live private input recognizer and physical seal checks keep their own contracts.

`observe` takes dedicated read transactions on recognized pre-cut inputs (or a positively witnessed absent private input). It measures the widths of eligible evidence, stage/debt input and missing private index keys, not all messages, Runs or Health days. A deadline, VM instruction budget or oversized query key stops the plan; an incomplete plan has no shortfall amount. Observations do not replace post-seal extraction. `plan` needs a measured profile, fresh journal sizes, pool identities and usable capacity after quotas: group roles sharing space (including different APFS volumes sharing a container). Unknown quotas/topology are not independent pools. Main, mobile and SQLite temp have different costs; no backup role. `reserve` acquires all files before yielding. A failure frees earlier allocations; unlinked files die with their owner. The issuer releases the relevant blocks immediately before use. There is still a race with quotas and unrelated writers. Only a verified pre-cut positive deficit has a numerical meaning; this library does not decide what to serve or install.

## Isolated-runner measurement request

Use disposable APFS and non-cloning Linux filesystems, not a developer home. Set `TMPDIR`, `DEVICE_MOBILE_POOL`, and `DEVICE_TEMP_POOL` to provisioned scratch roots, first on a shared capacity pool and then on separate pools. Supply the repository's normal test dependencies. This explicit test is not part of ordinary pytest discovery:

```sh
export DEVICE_CAPACITY_RUNNER=isolated
for DEVICE_JOURNAL in WAL DELETE; do
  for DEVICE_SHAPE in empty v1 v2 current; do
    for DEVICE_ROWS in 0 1000 100000; do
      for DEVICE_UNRELATED_MIB in 0 1024; do
        export DEVICE_JOURNAL DEVICE_SHAPE DEVICE_ROWS DEVICE_UNRELATED_MIB
        base=$(mktemp -d "$TMPDIR/device-measure.XXXXXXXX") || exit 1
        python -m pytest -q -s --basetemp="$base" tests/fixtures/measure_device_cut.py || exit 1
        rm -r "$base"
      done
    done
  done
done
```

Record head, OS/filesystem, actual pool and quota identities, SQLite/Python versions, data and journal modes, page sizes, observed per-pool high water, and final image sizes. The sampled deltas are lower bounds on peak consumption, **not** calibration coefficients. Also exercise the tagged schedule/Health/notice fixtures with long eligible keys/receipts, pre-existing WAL, distinct page sizes, callback conflicts and staged debt. Capture high water with independent allocation tracing or dedicated quota sweeps: transient sort files can disappear between samples. Following exact-edge integration, repeat with the actual migration and exercise kill/real ENOSPC around each irreversible commit, staging, anchor, rename and final promotion. Confirm forward-only recovery, matching evidence and no duplicate committed effects. Compare per-pool demand with actual peaks in regression before accepting a profile; measurements from one small current-shape home do not establish an upper bound.
