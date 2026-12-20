"""Frozen 0126 drop contract. Never reuse these names for other indexes."""

# The 0003 table renames could leave these names behind. Offline compaction
# may remove only this subset, including on databases that predate 0126.
LEGACY_BACKGROUND_INDEXES = (
    ("agent_runs", "ix_background_runs_session_created"),
    ("agent_runs", "ix_background_runs_task_created"),
    ("agent_runs", "ix_background_runs_status"),
    ("run_definitions", "ix_background_tasks_type_enabled"),
    ("run_definitions", "ix_background_tasks_session"),
    ("run_definitions", "ix_background_tasks_updated"),
)

# All are non-unique, unfiltered and unpinned. A surviving index has the
# same leading keys, including for legacy names whose modern twin also goes.
REDUNDANT_BACKGROUND_INDEXES = frozenset({
    *LEGACY_BACKGROUND_INDEXES,
    ("agent_runs", "ix_agent_runs_definition_created"),
    ("agent_runs", "ix_agent_runs_session_status"),
    ("agent_runs", "ix_agent_runs_source_actor"),
    ("agent_runs", "ix_agent_runs_sender_status"),
    ("run_definitions", "ix_run_definitions_session"),
})
