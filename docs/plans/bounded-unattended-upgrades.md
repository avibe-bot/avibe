# Bound unattended package updates

Before downloading a release wheel, interpreter or dependencies, check available space on the scratch, cache and installation volumes. Sum budgets when they share a filesystem. This is a preflight estimate, not a reservation: an installer can still run out of space. Report the measured available and required bytes and affected path. Explicit installs use the same check, not the automatic retry policy.

For pip, check the installer interpreter’s selected library volume, not the caller’s Python prefix. Do not guess pip staging or cache locations. If pip’s scheme is ambiguous or the probe is unavailable, admit the update as before. In that case the last attempt records `space_check: skipped_unknown_pip_destination` in CLI and standalone version status.

After the first and second unattended install failures for an offered release, wait at least two and four hours respectively. After the third, pause that offer. A different offer or explicit update can proceed. Preserve the last failure across service restarts and metadata lookup errors. Keep restart and cutover refusals separate from failed installs.

The shared cache, installer arguments, activation and cleanup paths remain unchanged. Never run an automatic prune or clean. An optional manual maintenance command belongs only in CLI disk-space guidance. The version panel consumes `auto_update_status` separately; there is no new notification or setting.
