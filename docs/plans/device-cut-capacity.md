# Device cut: capacity inputs and calibration

The planner has no default profile, release selector, startup or update caller. It takes no rollback action. Its inputs are observations of recognized pre-cut sources on dedicated read transactions, not evidence or authorization. It measures the widths of eligible evidence, stage/debt and missing private index keys, not all messages or Health days. Budget exhaustion or unknown input is not a numerical shortfall. `plan` needs calibrated coefficients, fresh journal sizes, usable capacity after quotas and affirmed pool identities. Group APFS volumes sharing a container; distinct device numbers do not establish independent space. `reserve` acquires real blocks per role before yielding and releases only the requested role. Subsequent SQLite allocation can still lose a race.

## Isolated runner: one cell

Use disposable APFS and non-cloning ext4 pools, first shared then independent. Never run this on a developer home. Set `TMPDIR`, `DEVICE_MOBILE_POOL`, `DEVICE_TEMP_POOL` to existing dedicated scratch roots. Set each cell's parameters below; the two last axes vary eligible key/receipt width and source page size, not unrelated transcript data. For example:

```sh
export DEVICE_CAPACITY_RUNNER=isolated DEVICE_JOURNAL=WAL
export DEVICE_SHAPE=v1 DEVICE_ROWS=1000 DEVICE_MAIN_ROWS=1000
export DEVICE_UNRELATED_MIB=0 DEVICE_KEY_WIDTH=96 DEVICE_PAGE_SIZE=16384
base=$(mktemp -d "$TMPDIR/device-measure.XXXXXXXX") || exit 1
python -m pytest -q -s --basetemp="$base" tests/fixtures/measure_device_cut.py || exit 1
rm -r "$base"
```

Run each row in both WAL (an actual prewritten, held WAL) and DELETE, on each filesystem and topology. `DEVICE_ROWS` is per private family. Main counts seed operations/attempts, links, installation and destination Sessions; when private data overlaps, seed associations, opt-out and callback-bearing requests, single and conflicting Run matches, and archived Sessions. Measurement includes stage, reconciliation and replay.

| Shape | Private rows | Main rows | Unrelated MiB | Key width | Page bytes |
|---|---:|---:|---:|---:|---:|
| empty | 0 | 0 | 0 | 8 | 16384 (pilot P1) |
| current | 1000 | 0 | 0 and 1024 | 8 | 4096 |
| current | 1000 | 1000 | 0 and 1024 | 8 | 4096 |
| current | 1000 | 1000 | 0 | 96 | 4096 and 16384 |
| v1 and v2 | 1000 | 1000 | 0 | 96 | 4096 and 16384 |
| v1, v2 and current | 100000 | 0 | 0 | 8 | 4096 |
| current | 1000 | 10000 | 0 | 96 | 16384 |

Record the head, OS/filesystem, container and quota IDs, SQLite/Python versions and cell dimensions. The sampler records one second of idle variation before the cut and a peak per device-number group. Never attribute a shared group's peak to any individual role. If different devices share backing capacity, the samples are **not independent**; do not sum them. Noise and missed transient allocations make samples unsuitable as upper bounds. Confirm with independent allocation tracing or dedicated quota sweeps. Calibrate only after the true edges, missing indexes, greatest admissible widths and debt are covered. Separately test actual integrated migration, kill/ENOSPC at irreversible boundaries and forward recovery. A slice integrity check certifies no unrelated pages and no single measured cell establishes a general MB guarantee.
