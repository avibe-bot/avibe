"""Frozen partial-index contracts for job Watch reconciliation and ownership."""

# SQLite must match the literal WHERE terms. Both extracts must short-circuit
# on bad JSON even on writes from older releases. The additive migration
# classifier admits this exact predicate, not arbitrary partial-index SQL.
UNRELEASED_JOB_WATCH_INDEX = "ix_run_definitions_unreleased_job_watch"
UNRELEASED_JOB_WATCH_PREDICATE = (
    "definition_type = 'watch' "
    "AND (CASE WHEN (json_valid(metadata_json) = 1) "
    "THEN json_extract(metadata_json, '$.watch_target.kind') END) = 'job' "
    "AND (CASE WHEN (json_valid(metadata_json) = 1) "
    "THEN json_extract(metadata_json, '$.watch_target.released_at') END) IS NULL"
)

# 0123: even a released or removed Watch owns its original job for adoption.
JOB_WATCH_OWNER_INDEX = "ix_run_definitions_job_owner"
JOB_WATCH_OWNER_KEY = (
    "(CASE WHEN (json_valid(metadata_json) = 1) "
    "THEN json_extract(metadata_json, '$.watch_target.job_id') END)"
)
JOB_WATCH_OWNER_PREDICATE = (
    "definition_type = 'watch' "
    "AND (CASE WHEN (json_valid(metadata_json) = 1) "
    "THEN json_extract(metadata_json, '$.watch_target.kind') END) = 'job'"
)
