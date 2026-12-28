export type HarnessSessionSummary = {
  session_title: string | null;
  session_platform: string | null;
  session_scope_kind: string | null;
  session_label: string | null;
  session_is_workbench: boolean;
  session_openable: boolean;
};

// What a task/watch is *doing*, derived server-side from columns that already
// exist. ``enabled`` is a switch and was being read as a state, which made a
// one-shot that finished on its own indistinguishable from one the user paused.
// ``lifecycle_detail`` is set only on ``finished`` rows and says how they ended.
export type HarnessLifecycleState = 'running' | 'waiting' | 'paused' | 'finished';
export type HarnessLifecycleDetail = 'normal' | 'timeout' | 'error' | 'missed' | 'canceled';
export type HarnessDefinitionHealth = 'failing' | 'degraded' | 'healthy' | 'unknown';

// The fields every task/watch row reads to describe its state.
export type HarnessDefinitionState = {
  lifecycle_state: HarnessLifecycleState | null;
  lifecycle_detail: HarnessLifecycleDetail | null;
  // When the scheduler will fire this next; null when nothing is promised.
  next_run_at: string | null;
  // When the current wait began — set only while ``waiting``, so a paused row's
  // last start reads as history rather than a wait anyone is still in.
  waiting_since: string | null;
  // When the run that makes this row ``running`` actually started. Null while
  // that run is still queued, and null in every other state — a duration for
  // "how long has this been running" must come from the run that is running,
  // not from whenever the row last did anything.
  running_since: string | null;
  retired_at?: string | null;
  lifecycle_finished_at?: string | null;
  // Derived from this definition's own settled run outcomes, never from
  // ``last_run_at``/``last_error``: those are overwritten on every fire, so one
  // success used to erase days of failure and a daily-failing cron rendered
  // identically to a daily-succeeding one.
  //
  // ``failing`` = the newest verdict failed. ``degraded`` = the newest succeeded
  // but a failure is still inside the window — a success downgrades, it does not
  // clear. ``unknown`` = health could not be computed, which must not read as a
  // clean bill of health.
  health: HarnessDefinitionHealth | null;
  // How many verdicts back the failure run reaches, and how many failures are in
  // the window at all. Both age out on their own; neither is acknowledgment state.
  consecutive_failures: number;
  recent_failures: number;
  // Watches separate waiter health above from the Agent Runs created by events.
  // Tasks omit these because their execution is already the definition health.
  processing_health?: HarnessDefinitionHealth | null;
  processing_consecutive_failures?: number;
  processing_recent_failures?: number;
};

export type HarnessTask = HarnessSessionSummary & HarnessDefinitionState & {
  id: string;
  name: string | null;
  owner?: HarnessWaitOwner | null;
  wait_group?: HarnessWaitGroup | null;
  agent_name: string | null;
  agent_display_name?: string | null;
  backend_display_name?: string | null;
  agent_display_state?: string | null;
  agent_removed?: boolean;
  session_policy: string | null;
  session_id: string | null;
  session_key: string;
  prompt: string;
  message: string;
  message_payload: Record<string, unknown> | null;
  schedule_type: string;
  cron: string | null;
  run_at: string | null;
  timezone: string;
  post_to: string | null;
  deliver_key: string | null;
  enabled: boolean;
  created_at: string | null;
  updated_at: string | null;
  last_run_at: string | null;
  last_run_id: string | null;
  last_error: string | null;
  resume_blocked?: {
    code: string;
    owner_session_id: string;
  } | null;
  // Command tasks: a scheduled definition that runs a subprocess instead of
  // prompting an Agent. Non-null ``shell_command`` OR a non-empty ``command``
  // argv is what makes a row one (see ``taskIsCommand``); its ``prompt`` is
  // empty and — when ``metadata.on_failure`` is ``"none"`` — it has no session
  // at all, so nothing here may be assumed present.
  //
  // ``/api/harness/tasks`` serves the raw store row, so these are exactly the
  // keys ``_scheduled_task_from_row`` writes: ``metadata`` already decoded, not
  // ``metadata_json``.
  shell_command?: string | null;
  command?: unknown[] | null;
  timeout_seconds?: number | null;
  last_exit_code?: number | null;
  metadata?: Record<string, unknown> | null;
  // Where a command task's subprocess runs. Null is not "nowhere": a definition
  // bound to a Session follows that Session's workdir, read live at fire time
  // (``_bound_session_workdir``), so the pane names the source rather than
  // printing a blank.
  cwd?: string | null;
};

export type HarnessWatchRuntime = {
  running: boolean;
  pid?: number | null;
  started_at?: string | null;
  updated_at?: string | null;
};

export type HarnessWatch = HarnessSessionSummary & HarnessDefinitionState & {
  id: string;
  name: string | null;
  owner?: HarnessWaitOwner | null;
  wait_group?: HarnessWaitGroup | null;
  agent_name: string | null;
  agent_display_name?: string | null;
  backend_display_name?: string | null;
  agent_display_state?: string | null;
  agent_removed?: boolean;
  session_policy: string | null;
  session_id: string | null;
  session_key: string;
  command: unknown[];
  shell_command: string | null;
  prefix: string | null;
  message: string | null;
  message_payload: Record<string, unknown> | null;
  cwd: string | null;
  mode: string;
  timeout_seconds: number;
  lifetime_timeout_seconds: number;
  retry_exit_codes: number[];
  retry_delay_seconds: number;
  post_to: string | null;
  deliver_key: string | null;
  enabled: boolean;
  created_at: string | null;
  updated_at: string | null;
  last_started_at: string | null;
  last_finished_at: string | null;
  retired_at: string | null;
  last_event_at: string | null;
  last_error: string | null;
  last_exit_code: number | null;
  // Decoded server-side metadata includes durable Watch admission facts such as
  // the circuit-breaker incident; it is troubleshooting evidence, not a new UI
  // lifecycle state.
  metadata: Record<string, unknown> | null;
  runtime: HarnessWatchRuntime;
  // Whether the waiter process is alive. ``null`` means we have never seen a
  // heartbeat for it, which is not the same as having seen it exit — the row
  // must not report a dead waiter on the strength of never having looked.
  process_alive: boolean | null;
};

export type HarnessRunStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'canceled' | (string & {});

// Everything the list endpoint accepts. The UI offers four of these as chips
// (see ``harnessLifecycle.ts``); the per-state values stay valid so a deep link
// can name one exactly.
export type HarnessDefinitionStatus =
  | 'all'
  | 'active'
  | 'running'
  | 'waiting'
  | 'paused'
  | 'finished';

// Counts are per *state*, one bucket per lifecycle value plus the total, so a
// chip spanning two states sums them client-side rather than asking the server
// for a bucket named after a chip.
export type HarnessDefinitionCounts = {
  total: number;
  running: number;
  waiting: number;
  paused: number;
  finished: number;
  [key: string]: number;
};

export type HarnessRunCounts = {
  all: number;
  queued: number;
  running: number;
  succeeded: number;
  failed: number;
  canceled: number;
  [key: string]: number;
};

// Present on GET /api/harness/runs/{id} when a succeeded run of a Session that
// speaks via `vibe send` has no result_text: names the chat where its words
// stand and the first visible message there (null if it only spoke elsewhere).
export type HarnessRunSaid = {
  session_id: string;
  message_id: string | null;
};

// A run carries the same resolved session summary as a task/watch, so the same
// DetailSession component renders all three. ``callback_session`` is nested
// rather than prefix-flattened for exactly that reason.
export type HarnessRun = HarnessSessionSummary & {
  id: string;
  request_type: string | null;
  run_type: string | null;
  status: HarnessRunStatus;
  definition_id: string | null;
  // The task/watch this run came from, named. Present even when soft-deleted —
  // a run outlives its definition — with ``definition_deleted`` telling the UI
  // to show the name without a link.
  definition_name: string | null;
  definition_kind: 'task' | 'watch' | null;
  definition_deleted: boolean;
  callback_session: HarnessSessionSummary | null;
  task_id: string | null;
  source_kind: string | null;
  // Polymorphic: a session id when ``source_kind === 'agent'``, otherwise a
  // parent run id, a vault request handle, or a human's name. Render it raw
  // only when ``source_session`` is null — that is the resolved form, and it is
  // non-null exactly when the actor names a session.
  source_actor: string | null;
  // ``source_actor`` narrowed to the session case, so the UI never has to
  // re-derive "is this string an id?" from ``source_kind``.
  source_session_id: string | null;
  source_session: HarnessSessionSummary | null;
  parent_run_id: string | null;
  // Legacy final-callback and internal failure/Vault delivery lineage; retained for old rows.
  callback_session_id: string | null;
  callback_run_id: string | null;
  callback_status: string | null;
  callback_error: string | null;
  agent_name: string | null;
  agent_id: string | null;
  agent_display_name?: string | null;
  agent_backend: string | null;
  backend_display_name?: string | null;
  agent_display_state?: string | null;
  agent_removed?: boolean;
  model: string | null;
  reasoning_effort: string | null;
  session_policy: string | null;
  session_key: string | null;
  session_id: string | null;
  post_to: string | null;
  deliver_key: string | null;
  prompt: string | null;
  message: string | null;
  message_payload: Record<string, unknown> | null;
  result_text: string | null;
  result_payload: Record<string, unknown> | null;
  // Detail-only (`GET /api/harness/runs/{id}`): object when it spoke, null when
  // it ended without a word, absent when not such a run.
  said?: HarnessRunSaid | null;
  message_ids: string[];
  cancel_requested: boolean;
  cancel_requested_at: string | null;
  pid: number | null;
  exit_code: number | null;
  error: string | null;
  stdout: string | null;
  stderr: string | null;
  created_at: string | null;
  started_at: string | null;
  completed_at: string | null;
  updated_at: string | null;
  metadata: Record<string, unknown>;
  ok: boolean | null;
};

export type HarnessRunsParams = {
  status?: HarnessRunStatus;
  runType?: string;
  // Comma-serialized server-side exclusion. ``run_type`` is an equality match,
  // so "everything except watcher heartbeats" needs its own param — and an
  // exclusion keeps a future run type visible by default instead of dropping it.
  excludeRunType?: string[];
  agentName?: string;
  definitionId?: string;
  query?: string;
  page?: number;
  limit?: number;
};

export type HarnessDefinitionsParams = {
  status?: HarnessDefinitionStatus;
  query?: string;
  page?: number;
  limit?: number;
};

export type HarnessPageResultBase<TCounts> = {
  counts: TCounts;
  total: number;
  page: number;
  limit: number;
  has_more: boolean;
};

export type HarnessTasksResult = HarnessPageResultBase<HarnessDefinitionCounts> & {
  tasks: HarnessTask[];
};

export type HarnessWatchesResult = HarnessPageResultBase<HarnessDefinitionCounts> & {
  watches: HarnessWatch[];
};

export type HarnessRunsResult = HarnessPageResultBase<HarnessRunCounts> & {
  runs: HarnessRun[];
  // Every run_type present in the ledger, so the selector can offer a type the
  // UI has no built-in name for. Optional: an older server omits it.
  run_types?: string[];
};

export type HarnessCountsResult = {
  tasks: HarnessDefinitionCounts;
  watches: HarnessDefinitionCounts;
  runs: HarnessRunCounts;
};

/** Compact waits summary from `GET /api/harness/waits/counts`.
 *  `null` means the field was absent or invalid (not known, never "none"). */
export type HarnessWaitsCounts = {
  waiting: number | null;
  problem: number | null;
};

export type HarnessWaitsCountsResult = {
  ok: boolean;
  counts: HarnessWaitsCounts;
};

export type HarnessBootstrapParams = {
  tab?: 'tasks' | 'watches' | 'runs';
  status?: HarnessDefinitionStatus | HarnessRunStatus;
  /** Runs tab only — mirrors the dedicated /api/harness/runs filters so the
   * first paint already reflects the active filter instead of flashing an
   * unfiltered page. */
  run_type?: string;
  exclude_run_type?: string[];
  query?: string;
  /** Scope tasks/watches to a bound session (background-work banner deep-link). */
  session_id?: string;
  page?: number;
  limit?: number;
  quiet?: boolean;
};

export type HarnessBootstrapResult = {
  counts: HarnessCountsResult;
  tab: 'tasks' | 'watches' | 'runs';
  page: HarnessTasksResult | HarnessWatchesResult | HarnessRunsResult;
};

export type HarnessWaitGroup = 'waiting' | 'problem' | 'paused' | 'finished';

export type HarnessWaitOwner = {
  session_id: string | null;
  title: string | null;
  handle: string | null;
  deleted: boolean;
};

export type HarnessWaitRow = {
  kind: 'task' | 'watch';
  id: string;
  name: string | null;
  owner: HarnessWaitOwner;
  lifecycle_state: HarnessLifecycleState | null;
  lifecycle_detail?: HarnessLifecycleDetail | null;
  health: HarnessDefinitionHealth | null;
  consecutive_failures: number;
  problem: boolean;
  next_run_at: string | null;
  waiting_since: string | null;
  finished_at: string | null;
  runtime: { running: boolean | null } | null;
  is_command?: boolean;
};

export type HarnessWaitCounts = {
  waiting: number;
  problem: number;
  paused: number;
  finished: number;
};

export type HarnessWaitsParams = {
  group?: HarnessWaitGroup;
  owner?: string;
  q?: string;
  page?: number;
  limit?: number;
};

export type HarnessWaitsResult = {
  ok: boolean;
  waits: HarnessWaitRow[];
  counts: HarnessWaitCounts;
  page: number;
  limit: number;
  total: number;
  has_more?: boolean;
};

export type HarnessTaskRunNowResult = {
  ok: boolean;
  run?: { id: string } & Partial<HarnessRun>;
  queued: boolean;
};

// =============================================================================
// Running agents (live process view)
// =============================================================================

