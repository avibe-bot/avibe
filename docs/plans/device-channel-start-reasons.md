# Device channel: local startup diagnostics

A wait is not a failed service start. A verified pre-cut instance can run ordinary work while device activation waits. An interrupted cut that cannot obtain fresh exclusion refuses ordinary startup. No diagnostic, path, PID, or receipt grants permission to migrate, signal a process, restore files, or erase Health.

`device_upgrade.start_result` is the presentation contract: `{reason}` plus only the fields listed below. The existing outer `reason` and blocker metadata remain handoff diagnostics. The launcher's post-exit reader is `vibe.device_cutover_handoff.refused_start_result(pid=child_pid, since=invocation_wall_time)`. It reads the same bounded `runtime/device-handoff.json` record and returns the same projection, or `None` for waits, a different PID, an old record or an invalid record. An attributable PID/label is a last observation, not a live stop target. `path` is derived from the current home, never copied from the record. Neither surface changes the existing Desktop receipt.

| Local start reason | Outcome | What clears it | Local fields |
|---|---|---|---|
| `registry_link_target_missing` | Refuses | Restore the missing link target, or intentionally select a fresh home | path |
| `registry_unreadable` | Refuses | The database becomes readable | path |
| `registry_recovery_files_present` | Refuses before opening SQLite | Recover the matching database generation together, or preserve the directory and select a new home | none |
| `registry_phase_unknown` | Refuses | Establish consistent main/receipt/baseline evidence; no automatic repair based on this reason | none |
| `registry_busy` | Refuses this attempt after the bounded read timeout | Release the lock and retry | none |
| `partial_cut_waiting_for_recovery` | Refuses | Fresh recovery admission under exclusion | none |
| `partial_cut_waiting_for_process` | Refuses | The blocker exits and fresh exclusion succeeds | last observed PID, label |
| `partial_cut_record_conflict` | Refuses | Process attribution and records agree, then fresh exclusion succeeds | last observed PID, label; not a stop target |
| `coverage_unknown` | Ordinary pre-cut start can run; device features wait | Eligibility and exclusion become provable | none |
| `coverage_unknown_process` | Ordinary pre-cut start can run; device features wait | The observation becomes classifiable or the process exits | last observed PID, label |
| `record_conflict` | Ordinary pre-cut start can run; device features wait | Process attribution and records agree | last observed PID, label; not a stop target |
| `waiting_for_previous_service`, `waiting_for_previous_ui` | Handoff waits | The observed generation exits | last observed PID, label |
| `waiting_for_admission` | Handoff waits; a proven pre-cut service can defer | Admission becomes available | none |
| `registry_uninitialized` | Ordinary initialization is allowed; device activation deferred | Ordinary preparation establishes a recognized predecessor and a subsequent handoff obtains exclusion | none |
| `installer_busy` | Ordinary pre-cut start can run; device features wait | The installer releases exclusion and a later attempt succeeds | none |
| `sealing` | Handoff in progress | The authorized cut completes | none |
| `waiting_for_new_listener` | Storage preparation finished; not a readiness acknowledgement | A new listener is verified | none |
| `private_store_unavailable` | Ordinary owned start can run; Health and private work cannot proceed | Reverify the original pair, or finish an authorized replacement when supported | none; not itself evidence of permanent loss |

On an absent main, `-journal`, `-wal`, or `-shm` at the registry name blocks initialization. On an existing zero-byte main, unattributed WAL/SHM blocks it, but a rollback journal alone does not: a first transaction can legitimately leave the original empty file and its journal. Never tell someone to delete the individual files to clear this condition.

This backend contract is not proof that every Desktop version or launcher displays the reasons. Bundled and attached Desktop startup, the CLI start output and localized presentation require their own exercised consumers. Neither this table nor a `paired` phase is a device-channel readiness or release claim.
