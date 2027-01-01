import type { AgentBotSummary, BotAvatar, BotMatter, BotRooms, BotTurnError } from '../../bots';
import type { HarnessDefinitionHealth, HarnessLifecycleState } from './harness';
import type { SessionSpeed } from './settings';

export interface McpServerSummary {
  name: string;
  description?: string;
  transport?: string;
  source?: 'avibe' | 'claude' | 'codex' | 'opencode' | 'antigravity' | 'project';
  sourcePath?: string;
  /** `global`, or the project scope of a row from the project's `.mcp.json`. */
  scope?: string;
  /** Project rows: pending_approval, needs_config, not_generated, needs_login or ok. */
  state?: string;
  /** Project rows: the `${VAR}` names still unset, and every name the entry uses. */
  missingVariables?: string[];
  placeholders?: string[];
  command?: string;
  url?: string;
  revision?: string | null;
  generatedAt?: string;
  serverVersion?: string;
  auth?: 'none' | 'needs_login' | 'ok';
  toolCount?: number;
  tools?: { name: string; description?: string }[];
  diagnostics?: string[];
}
export interface McpError { type: string; message: string; field?: string; hint?: string }
/** Masked definition from GET /api/mcp/{name}: env/header values are always blank. */
export interface McpDefinition {
  name: string;
  description?: string;
  transport: {
    type: 'stdio' | 'streamable_http';
    command?: string;
    args?: string[];
    cwd?: string;
    url?: string;
    env?: Record<string, string>;
    headers?: Record<string, string>;
    has_env?: Record<string, boolean>;
    has_headers?: Record<string, boolean>;
  };
}
export interface McpResult { ok: boolean; error?: McpError }
export type McpOAuthMutationResult = McpResult & { name?: string };
export interface McpTool { name: string; description?: string; inputSchema?: unknown; flags: { flag: string; kind: string; required: boolean }[] }

export type VibeAgentBrief = {
  id: string;
  name: string;
  display_name: string;
  description: string | null;
  backend: string;
  model: string | null;
  reasoning_effort: string | null;
  /** Processing tier for a Bot's conversation ("fast" or null); absent on non-Bot Agents. */
  speed?: SessionSpeed;
  enabled: boolean;
  archived: boolean;
  archived_at: string | null;
  source: string;
  updated_at: string;
  /** The Bot this Agent is, if any (docs/plans/bots.md D1). Absent on older servers. */
  bot?: AgentBotSummary | null;
  /** The Bot it was until its role was removed: setting it again brings that one back. Absent on older servers. */
  former_bot?: { handle: string; display_name: string; avatar: BotAvatar | null } | null;
  /** Saved display name for user-added ACP backends (preserves original casing). */
  backend_display_name?: string | null;
  /** Optional capability flags for user-added ACP backends. */
  backend_capabilities?: { can_resume?: boolean; offers_models?: boolean } | null;
};

export type VibeAgentFull = VibeAgentBrief & {
  system_prompt: string | null;
  metadata: Record<string, unknown>;
  created_at: string;
};

export type VibeAgentOnboardingItem = {
  id: string;
  name: string;
  display_name?: string | null;
  backend: string;
  backend_display_name?: string | null;
  source: string;
  enabled: boolean;
  status: 'not_onboarded' | 'private' | 'published' | 'managed_elsewhere';
  access_level: 'private' | 'scope' | 'public' | null;
  group_ids: string[];
  policy_revision: number | null;
  applied_acl_revision: number | null;
};

export type VibeAgentOnboardingResult = {
  ok: boolean;
  available: boolean;
  organization_id: string | null;
  console_url?: string;
  agents: VibeAgentOnboardingItem[];
  counts: {
    total: number;
    system: number;
    custom: number;
    not_onboarded: number;
    private: number;
    published: number;
    conflicts: number;
  };
  created?: number;
  unchanged?: number;
  conflicts?: number;
  sync?: { ok?: boolean; error?: string };
};

export type VibeAgentCreatePayload = {
  name: string;
  backend: string;
  description?: string | null;
  model?: string | null;
  reasoning_effort?: string | null;
  system_prompt?: string | null;
  metadata?: Record<string, unknown>;
  enabled?: boolean;
};

// Agent Skills (askill CLI). The backend returns the askill --json envelope,
// optionally enriched; logical failures come back as { ok: false, error }
// with HTTP 200 (callers branch on `ok`, like the agents endpoints).
export type SkillScope = 'global' | 'project';
export type AskillAgentRef = { id: string; name: string };
export type SkillsErrorBody = { code: string; message: string; details?: unknown };
export type SkillBrief = {
  name: string;
  scope: SkillScope;
  path: string;
  agents: AskillAgentRef[];
  description?: string | null;
  version?: string | null;
  // Enriched natively by `list --json` (askill v0.1.13+).
  tags?: string[];
  sourceType?: string | null;
  sourceUrl?: string | null;
  installSource?: string | null;
  installedAt?: string | null;
  updatedAt?: string | null;
};
export type SkillsListResult = {
  ok: boolean;
  error?: SkillsErrorBody;
  filters?: { scope: string; agents: AskillAgentRef[] };
  summary?: { global: number; project: number };
  skills?: SkillBrief[];
  /** Set when the selected project has no folder configured: the backend
   *  returned global skills only (project-scoped skills aren't possible). */
  project_no_folder?: boolean;
};
export type SkillAiBreakdown = { key: string; label: string; score: number };
export type SkillSearchItem = {
  id: string | number;
  name: string;
  description: string;
  owner: string;
  repo: string | null;
  tags: string[];
  stars: number | null;
  aiScore: number | null;
  aiBreakdown: SkillAiBreakdown[];
  updatedAt: string | null;
  installSource: string;
  url: string | null;
};
export type SkillsFindResult = {
  ok: boolean;
  error?: SkillsErrorBody;
  query?: string;
  count?: number;
  skills?: SkillSearchItem[];
};
export type SkillDiscovered = { name: string; description: string; path?: string | null };
export type SkillsPreviewResult = {
  ok: boolean;
  error?: SkillsErrorBody;
  action?: string;
  source?: Record<string, unknown>;
  skills?: SkillDiscovered[];
};
export type SkillsMutationResult = { ok: boolean; error?: SkillsErrorBody; [key: string]: unknown };
// Result of uploading a .zip: the server unpacks it and previews the skills
// inside; `dir` is the server-side path to install from via addSkill.
export type SkillsUploadResult = {
  ok: boolean;
  error?: SkillsErrorBody;
  dir?: string;
  skills?: SkillDiscovered[];
};
export type SkillCheckStatus = 'update_available' | 'up_to_date' | 'uncheckable';
export type SkillCheckItem = {
  name: string;
  scope: SkillScope;
  status: SkillCheckStatus;
  localVersion?: string | null;
  remoteVersion?: string | null;
  reason?: string | null;
};
export type SkillsCheckResult = {
  ok: boolean;
  error?: SkillsErrorBody;
  summary?: { total: number; updateAvailable: number; upToDate: number; uncheckable: number };
  skills?: SkillCheckItem[];
};

export type VibeAgentUpdatePayload = {
  name?: string;
  description?: string | null;
  model?: string | null;
  reasoning_effort?: string | null;
  speed?: SessionSpeed;
  system_prompt?: string | null;
  metadata?: Record<string, unknown>;
  enabled?: boolean;
};

// Events streamed by ``GET /api/events`` — the broker JSON-encodes each
// payload as ``{type, data}`` (older servers may include ``ts``).
// ``connectWorkbenchEvents`` parses and dispatches to type-specific handlers;

export type RunningAgentState = 'active' | 'idle' | 'orphan';

export type RunningAgent = {
  backend: string;
  state: RunningAgentState;
  base_session_id: string | null;
  composite_key: string | null;
  workdir: string | null;
  pid: number | null;
  pid_shared: boolean;
  native_session_id: string | null;
  model: string | null;
  elapsed_seconds: number | null;
  session_id: string | null;
  title: string | null;
  platform: string | null;
  scope_type: string | null;
  scope_display_name: string | null;
  /** The session's visibility; null for a process with no session row. */
  visibility: 'foreground' | 'background' | 'system' | 'topic' | null;
  trigger_source: 'human' | 'agent' | 'scheduled' | 'watch' | 'webhook' | 'callback' | null;
  agent_name: string | null;
  openable_in_chat: boolean;
};

export type RunningAgentCounts = {
  total: number;
  active: number;
  idle: number;
  orphan: number;
  by_backend: Record<string, number>;
};

export type RunningAgentsResult =
  | { ok: true; agents: RunningAgent[]; counts: RunningAgentCounts; unreachable?: false }
  | { ok: false; unreachable: true; agents: RunningAgent[]; counts: Partial<RunningAgentCounts> };

/** Owner metadata on a unified wait row (`GET /api/harness/waits`, `GET /api/bots/<handle>/card`). */
export type BotCardWaitOwner = {
  session_id: string | null;
  title: string | null;
  handle: string | null;
  deleted: boolean;
};

/** Runtime process summary on a Watch wait row; `running` is `null` when unknown. */
export type BotCardWaitRuntime = {
  running: boolean | null;
};

/** One wait row in a partner card's `waits` preview (at most 3 items). */
export type BotCardWait = {
  kind: 'task' | 'watch';
  id: string;
  name: string;
  owner: BotCardWaitOwner | null;
  lifecycle_state: HarnessLifecycleState | null;
  health: HarnessDefinitionHealth | null;
  consecutive_failures: number | null;
  problem: boolean;
  next_run_at: string | null;
  waiting_since: string | null;
  finished_at: string | null;
  runtime: BotCardWaitRuntime | null;
};

/** Partner card returned by `GET /api/bots/<handle>/card` (`vibe/ui_bot_card.py`).
 *  Carries activity and scoped card facts only (identity fields live on `GET /api/bots`).
 *  Fields omitted by the server (due to viewer permissions or older server versions)
 *  stay `undefined` ("not known"), never fabricated as empty or zero. */
export type BotCardAddress = {
  address: string;
  writes_from: boolean;
};

/** A wait of its own: for a matter (`of`) of another partner or Session (`who`), or for the user's answer to a message of it. */
export type BotCardNext = {
  name: string;
  /** What it wrote to itself for then. */
  message: string;
  of?: string;
  who?: { handle?: string; display_name?: string; title?: string };
  answer?: { session_id: string; message_id: string };
};

export type BotCard = {
  handle: string;
  session_id: string;
  /** Interruption sentence (`null` under the current server contract). */
  when?: null;
  /** Partner's own status line (out of its closing slip). Absent when not permitted or not known. */
  line?: string | null;
  /** ISO timestamp when `line` was set. Absent when not permitted or not known. */
  line_set_at?: string | null;
  /** What it has in hand, the newest words first. `line` then holds only their names. Absent when not permitted or not known. */
  matters?: BotMatter[];
  /** Whether the partner's latest settled turn failed. Absent when not permitted or not known. */
  last_turn_failed?: boolean;
  /** Error summary for the latest failed turn, or `null` when none. Absent when not permitted or not known. */
  last_turn_error?: BotTurnError | null;
  /** Bound IM rooms (`groups` and `direct`). Absent when not permitted or not known. */
  rooms?: BotRooms | null;
  /** Up to 3 upcoming waits for this partner. Absent when not known or not permitted. */
  waits?: BotCardWait[];
  /** What it waits for by name, the newest first. Absent when not known or not permitted. */
  next?: BotCardNext[];
  /** Total active waits for this partner. Absent when not known or not permitted. */
  wait_count?: number;
  /** Currently running Sessions spawned by this partner; `null` when controller is unreachable;
   *  absent when not permitted or not known. */
  running_count?: number | null;
  /** Memory directory path (owner only). Absent when not permitted or not known. */
  directory?: string | null;
  /** Open mailbox addresses of this partner (writer first), visible to every card reader when letters are released. */
  addresses?: BotCardAddress[];
};
