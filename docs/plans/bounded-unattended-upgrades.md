# Bounded unattended package upgrades

## Change contract

Avibe's package installer must leave neither an unpacked wheel nor an extra persistent cache generation behind on ordinary success or failure. Its existing generation retention protects running environments; cache cleanup must never use a package name, modification time, symlink target or shared-cache directory diff as proof of ownership. Existing shared cache bytes cannot be reclaimed automatically without provenance. Measure the bandwidth and time cost of isolating new attempts against a warm shared cache before committing to that implementation.

An eligible unattended package install must check free space before downloading payloads, retry with delays and stop after three failures of the same offer. Manual install remains available. Identifying a newer offer or observing the installed target retires stale failures; a failed metadata lookup must not. Diagnostics distinguish a failed installer from a device update hold, concurrent install or pending restart. Preserve existing release selection, notification and restart behavior. The backend exports structured state; it does not render a panel, add a notification or change settings.

## Baseline (3.2.11 and master 3838445f)

- `UpdateChecker._do_check` invokes `_perform_update` at each eligible check; an install failure only logs. The existing blocked-version state concerns activation and restart. Backend CLI installers already have a three-attempt limit and a six-hour release settling period.
- `do_upgrade` records a generic nonzero-exit message and keeps stderr/stdout separately. `_perform_update` prints the generic message in the headline and the output afterwards. `_run_install_command` verifies the selected backend CLI even on exit zero. Failed readback does not currently report the invocation's ENOSPC, and a historical npm debug log cannot prove the cause of a new attempt.
- `execute_upgrade_plan` uses a temporary directory for the release wheel and constraints. `do_upgrade` discards a failed staged candidate on nonzero exit, validation failure, timeout or exception before activation. Neither owns uv's shared cache. SQLite's free-space policy protects backup/migration work; it does not precede this package download.

## Validation

1. Read-only shared-cache inventory; three successful installs in isolated Incus; same wheel warm/shared and private comparison of wall-time and network bytes; once on a space-limited test filesystem. Record separately what the failed attempt and what successful installs left behind.
2. Focused backend tests: actual installer execution boundary and both cleanup outcomes, dry-run/no writes, sibling/symlink sentinels, ENOSPC versus ambiguous failures, free-space measurement on the destination and scratch filesystems, backoff across reload/target changes and manual bypass. API shape consumed separately by the version panel and CLI.
3. Exact-head deletion-safety review, Codex, CI, zero open threads. Release lead merges; installed-package update-out walk on the carrying RC.
