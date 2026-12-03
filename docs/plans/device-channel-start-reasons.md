# Device channel: local startup diagnostics

`device_upgrade.start_result` is a presentation value: `{reason, pid?, label?, path?}`. A wait is not a failed start. A verified pre-cut home can run ordinary work while activation waits, including a compatible open on an unfamiliar additive revision. An interrupted cut cannot enter ordinary startup without fresh recovery admission. No diagnostic grants permission to migrate, signal a process, replace storage or erase Health.

After a service child exits, its launcher calls `vibe.device_cutover_handoff.refused_start_result(pid=child_pid, writer_start=birth_observed_at_spawn, since=invocation_wall_time)`. A wait, mismatched generation, stale or invalid record, or unavailable safe read returns `None`. A supervisor failure before child launch belongs to the restart job, not this reader.

The reader accepts only a bounded, private, singly linked regular file at `runtime/device-handoff.json`. This does not authenticate the record against another process running as the same user. A projected path is derived from the selected home. A PID and label are projected only for an identified predecessor whose birth still matches and whose label is readable. Conflicting records do not identify anyone. Outer handoff metadata is not part of the projection.

| Reason | Meaning | Optional fields |
|---|---|---|
| `registry_link_target_missing` | Registry link has no target; start refused | `path` |
| `registry_unreadable` | Registry could not be read; start refused | `path` |
| `registry_recovery_files_present` | Recovery files cannot be attributed; refused before SQLite opens | `path` |
| `registry_phase_unknown` | Safe ordinary preparation could not be established; start refused | none |
| `registry_busy` | Contention prevented a required registry check; this attempt refused | none |
| `device_recovery_busy` | Storage was busy during guarded update or recovery; this attempt refused | none |
| `device_recovery_failed` | Guarded update or recovery failed; no inference about a particular file or rollback | none |
| `partial_cut_waiting_for_recovery` | An incomplete cut requires fresh exclusion; ordinary start refused | none |
| `partial_cut_waiting_for_process` | An identified predecessor blocks that recovery | `pid`, `label` |
| `partial_cut_record_conflict` | Conflicting process records block that recovery | none |
| `coverage_unknown` | Process coverage is incomplete; verified pre-cut work can run | none |
| `coverage_unknown_process` | Coverage is incomplete with an identified predecessor | `pid`, `label` |
| `record_conflict` | Process records conflict; verified pre-cut work can run | none |
| `waiting_for_previous_service`, `waiting_for_previous_ui` | Waiting for the observed generation to exit | `pid`, `label` |
| `waiting_for_admission` | Exclusion is not available; verified pre-cut work can defer the update | none |
| `registry_uninitialized` | Ordinary initialization is allowed; device activation is deferred | none |
| `installer_busy` | Verified pre-cut work can run while the installer holds exclusion | none |
| `sealing` | The authorized update is in progress | none |
| `waiting_for_new_listener` | Storage preparation finished; this is not a readiness acknowledgement | none |
| `device_cut_space_short` | Less than the fixed floor is free on a disk the move writes to; verified pre-cut work can run and the update hold applies | none |
| `private_store_unavailable` | Ordinary startup can run; private Health work cannot. Not proof of permanent loss | none |

With no main database, a `-journal`, `-wal` or `-shm` at its name blocks first creation. An existing zero-byte main with only a rollback journal can be an interrupted first transaction; it is not equivalent to missing main with an orphan journal. Do not delete individual recovery files on this evidence.

The storage failure record is best effort: a full or inaccessible volume can also prevent writing it. The service retains the original exception. This backend contract does not change the Desktop receipt vocabulary or prove that a particular launcher displays a reason. Neither this record nor a `paired` phase establishes device readiness.
