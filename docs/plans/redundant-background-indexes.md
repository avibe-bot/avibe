# Retire redundant background indexes (0126)

Run and definition writes maintain five shorter indexes even on new homes.
Homes that went through the 0003 renames can also maintain six old names.
Remove only these non-unique, unfiltered indexes, without changing accepted
writes, the compatibility epoch, or the predecessor's required schema.

| Retire | Keep (same keys or the same leading keys) |
| --- | --- |
| `ix_background_runs_session_created` | `ix_agent_runs_session_created` |
| `ix_background_runs_task_created`, `ix_agent_runs_definition_created` | `ix_agent_runs_definition_streak` |
| `ix_background_runs_status` | `ix_agent_runs_status_created` |
| `ix_agent_runs_session_status` | `ix_who_runs_incoming` |
| `ix_agent_runs_source_actor`, `ix_agent_runs_sender_status` | `ix_who_runs_outgoing` |
| `ix_background_tasks_type_enabled` | `ix_run_definitions_type_enabled` |
| `ix_background_tasks_session`, `ix_run_definitions_session` | `ix_run_definitions_session_pending` |
| `ix_background_tasks_updated` | `ix_run_definitions_updated` |

## Acceptance

- Prove the literal drops against a closed list of table/name pairs. Existing
  creation tests cannot catch broadening this to a required or unique index.
- Exercise both 0125 layouts, old named-column writes, downgrade to the five
  modern names only, re-upgrade and model parity. Check actual search keys
  before and after `ANALYZE`; result equality alone cannot rule out scans.
- Check both owners during offline compaction. A name on the wrong table must
  neither count toward reclaimable bytes nor be dropped.
- Move the Session cache window to `ix_messages_session_created_id` and prove
  the time range still bounds reads. Keep `ix_messages_session_created` while
  the predecessor names it in `INDEXED BY`.

Before release, verify the published predecessor against the candidate. A
same-epoch rollback uses that binary as-is, not an Alembic downgrade.
