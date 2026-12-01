# Device cut: capacity inputs and calibration

The planner has no default profile, release selector, startup or update caller. It takes no rollback action. Its inputs are observations of recognized pre-cut sources on dedicated read transactions, not evidence or authorization. It measures the widths of eligible evidence, stage/debt and missing private index keys, not all messages or Health days. Budget exhaustion or unknown input is not a numerical shortfall. `plan` needs calibrated coefficients, fresh journal sizes, usable capacity after quotas and affirmed pool identities. Group APFS volumes sharing a container; distinct device numbers do not establish independent space. `reserve` acquires real blocks per role before yielding and releases only the requested role. Subsequent SQLite allocation can still lose a race.

## What the ext4 measurements establish

`tests/fixtures/device_cut_profile.py` reproduces the frozen fit for offline ledger checks. It is not a production selector or admission check. The mobile estimate is fitted to the 16 frozen cells in `tests/fixtures/device_cut_ext4.csv`. It includes image payload and row widths, debt rows, missing-index rows and keys, and a separate WAL term at the store's page size. Before margin, it covers every measured mobile peak within +11.4%. The v1 P8 cut succeeded with exactly 63,913,984 bytes free (observed peak plus 1 MiB) and with 63,307,776 bytes free (prediction frozen before either trial). Those are two successful budgets, not a minimum or a guarantee for other layouts.

Main uses a conservative WAL allowance, **not a tight fit**: at least 1,000 frames at the main page size plus 24 bytes per frame, allowing more for a larger transaction. The original main estimate was at most 82.9 times the observed peak; the conservative bound applies to WAL mode only. In DELETE mode P5D and P7 grew by 1,413,120 main bytes over 18,000 additional stage rows (78.5 bytes/row). The revised estimate adds 100 bytes per stage row, rounded up to a 4 KiB block, without rewriting historical predictions. This is not a measured high-row 4 KiB DELETE cell. More than 40,000 stage rows, 1,000,000 evidence rows or 2,000,000 index rows is outside the calibrated range and yields an unknown plan. Reserving several extra megabytes is preferable to estimating exactly which main pages a small cut dirties. The threshold is not a universal SQLite WAL ceiling: a pinned reader or a larger transaction can prevent a reset. The cut must establish the planned journal conditions before using the estimate. The test compares measured main-pool growth to the allowance; it does not claim a WAL-only trace. Temp showed no sampled growth, which does not prove no spill; keep a separate sort allowance. The allocation margin per consuming pool is the larger of 4 MiB and 3% of that pool’s estimate, rounded up to whole bytes. Shared roles get one margin, not one each. Existing journals and the margin are separate from the frozen peak predictions. No whole-database size or anticipated cleanup enters the fit.

## Cross-filesystem check: APFS

Hosted run `46736320795` (job `142961059053`) exercised P6 and P8 on three separate APFS containers. Both cuts finished. P6 stayed within the frozen ext4 predictions on main, mobile and temp. P8 stayed within prediction on main and temp; mobile used **64,352,256 bytes** against **63,307,776 bytes** predicted before margin. The comparison failed by **1,044,480 bytes (1.65%)**. This is a holdout result, not an input to the fit.

The 4 MiB floor per consuming pool covered the allocation difference at this size; the 3% term lets the allowance grow with the estimate. At P8 the floor dominated: more than four times the largest observed miss and left 3,149,824 bytes of headroom on P8 mobile. The mobile coefficients and frozen Linux ledger remain unchanged. Two APFS observations do not establish a bound for every filesystem.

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
