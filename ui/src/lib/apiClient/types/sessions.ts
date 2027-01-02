import type { MentionReference } from '../../mentions';
import type { QuotedPassage } from '../../passages';
import type { InboxCategory } from '../../notificationPreferences';
import type { RowSummary } from '../../conversationRowSummary';
import type { TopicSentence } from '../../topicList/types';
import type { WorkbenchEventConnectionState } from '../../workbenchEventConnection';
import type { VibeAgentBrief } from './botsAgents';
import type { HarnessRunStatus } from './harness';
import type { SessionSpeed, TunnelQualitySnapshot } from './settings';
import type { ArchiveUnavailableSummary } from './todos';

// Workbench project — a scope row with platform='avibe' / scope_type='project'.
// ``folder_path`` mirrors ``scope_settings.workdir`` and is what Agent runs
// pick up as their cwd.
// A project's default Agent route (backend + agent + model + effort), stored on
// the project and inherited by new sessions created under it. ``null`` (or an
// absent field) means "no project default" → fall back to the global default.
export type ProjectDefaultAgent = {
  agent_backend: string | null;
  agent_id: string | null;
  agent_name: string | null;
  agent_variant: string | null;
  model: string | null;
  reasoning_effort: string | null;
};

export type WorkbenchProject = {
  id: string;
  scope_id: string;
  display_name: string;
  description?: string;
  folder_path: string;
  created_at: string;
  last_active_at: string | null;
  archived: boolean;
  default_agent?: ProjectDefaultAgent | null;
  metadata?: Record<string, unknown>;
  capabilities: {
    can_chat: boolean;
    has_folder: boolean;
  };
};

export type ProjectSessionsPage = {
  sessions: WorkbenchSession[];
  next_before_id: string | null;
};

export type WorkbenchProjectsBootstrap = {
  projects: WorkbenchProject[];
  sessions: Record<string, ProjectSessionsPage | undefined>;
};

// Workbench session — a row in ``agent_sessions`` created via /api/sessions.
// ``project_id`` is the short ``proj_<hex>`` suffix of ``scope_id``.
export type WorkbenchSession = {
  id: string;
  scope_id: string | null;
  project_id: string | null;
  title: string | null;
  agent_id: string | null;
  agent_name: string | null;
  /** Live display name or preserved historical snapshot for configured assistants. */
  agent_display_name?: string | null;
  agent_backend: string | null;
  agent_variant: string | null;
  model: string | null;
  reasoning_effort: string | null;
  /** Optional because payloads cached by an older client predate the field. */
  speed?: SessionSpeed;
  status: string;
  /** Storage projection, not a user preference: ``foreground`` = an ordinary chat,
   *  ``background`` = hidden and undelivered, ``system`` = a row the RUNTIME owns
   *  (kept out of session lists, still an Inbox destination — today the
   *  workspace-notifications session, which accepts no turn, see
   *  ``sessionReadOnlyReason``). Optional because payloads cached by an older client
   *  predate the field; the server always sends it. */
  visibility?: 'foreground' | 'background' | 'system' | 'topic';
  /** The handle of the partner who answers here (``visibility: 'topic'``). */
  partner?: string | null;
  /** In a topic: the partner's own Session, whose Turn, queue and model this room shows. */
  person_id?: string | null;
  pinned: boolean;
  /** Live agent-runtime status driving the sidebar dot: idle (gray) /
   *  running (green) / failed (red). Distinct from the lifecycle ``status``. */
  agent_status: 'idle' | 'running' | 'failed';
  /** Present and true only when this Session's context has been rewritten. */
  context_edited?: boolean;
  /** Unread agent reply count carried on ``GET /api/sessions?unscoped=1`` rows. */
  unread?: number;
  workdir: string | null;
  native_session_id: string | null;
  created_at: string;
  updated_at: string;
  last_active_at: string | null;
  metadata: Record<string, unknown>;
  /** Optional server-provided restore hint on an archived session. */
  restorable?: boolean;
  /** True when this archived topic's owning Project is archived. */
  project_archived?: boolean;
};

export type ArchivePreview = {
  tasks: number;
  watches: number;
  runs: number;
  queued: number;
  show_page_online?: boolean;
};

export type ArchivedChatRow = {
  id: string;
  title: string | null;
  project_id: string | null;
  project_name: string | null;
  archived_at: string;
  restorable: boolean;
  code: string | null;
  /** Partner handle when this archived row is a partner's topic; null for an ordinary chat. */
  partner?: string | null;
  /** Stored partner display name (present even if the partner was later removed, when still known). */
  partner_name?: string | null;
};

export type ArchivedChatsPage = {
  total: number;
  rows: ArchivedChatRow[];
  next: string | null;
};

export type WorkbenchSessionReadResult = {
  status: number;
  session: WorkbenchSession | null;
  /** Project-level chat grant; omitted when the payload has no usable flag. */
  capabilities?: { can_chat: boolean };
};


export type WorkbenchSessionCreate = {
  /** `null`: a chat in no Project, which works in the instance's default folder. */
  project_id: string | null;
  /** A topic with this partner; it takes no Agent, model or speed. */
  partner?: string;
  // Optional: when omitted the server resolves the current default Agent.
  agent_backend?: string;
  agent_id?: string;
  agent_name?: string;
  agent_variant?: string;
  model?: string;
  reasoning_effort?: string;
  speed?: 'fast';
  title?: string;
  metadata?: Record<string, unknown>;
  /** Reuse a leftover untouched empty topic for this caller and place, else mark the new one empty. */
  reuse_empty?: boolean;
  opened_empty?: boolean;
  /** Session IDs this browser knows have local unsent work (e.g. non-owner drafts) and must not be reused. */
  exclude_session_ids?: string[];
};

export type WorkbenchSessionUpdate = {
  title: string | null;
  agent_id: string | null;
  agent_name: string | null;
  // Session execution snapshot, not a scope/default route selector.
  agent_backend: string;
  agent_variant: string;
  model: string | null;
  reasoning_effort: string | null;
  speed: SessionSpeed;
  pinned: boolean;
};

// One Vibe Agent row from ``/agents`` (brief view used in list rendering).
// ``source`` distinguishes system-builtin agents from user-created ones —
// system agents lock the ``backend`` field and refuse delete, but their
// model / effort / system_prompt / enabled state are still editable.

export type WorkbenchEventEnvelope<T = unknown> = {
  type: string;
  data: T;
  ts?: number;
};

export type WorkbenchEventHandlers = {
  /**
   * A stream is live and reaching this consumer, and any gap before now is
   * over. Every gap ends here, on either of the two legs a stream is carried
   * over: the browser socket breaking (an error, a page that came back to a
   * stream that could not prove it survived, a heartbeat that stopped arriving)
   * is recovered by reconnecting, and this fires once the new subscription
   * exists; the UI server's controller bridge dropping and coming back is
   * recovered in place, and this fires when it does. Nothing replays either
   * gap, so this is also the one place to re-read whatever this consumer keeps
   * live off the stream — including the window between its own first read and
   * this subscription.
   *
   * Consumers must not re-derive when a gap happened. Neither the reactivation
   * edge nor `onEventBridgeStatus` is that signal: a returning page whose stream
   * never broke has missed nothing, and a bridge report is a level rather than
   * an edge. Both verdicts are made in one place, and a consumer recomputing
   * them will drift from it.
   *
   * It carries no payload, deliberately. Which leg came back, and whether any
   * handshake stands behind this edge at all -- a page returning onto a stream
   * that could not prove it survived says to catch up now, rather than wait for
   * a replacement several backoff windows away -- are distinctions a catch-up
   * cannot branch on without silently skipping the gaps it does not recognise.
   * So there is nothing here to branch on. `onEventBridgeStatus` stays the level
   * a bridge indicator renders from, and is not a second catch-up trigger: every
   * bridge recovery arrives here too, so refetching from both would charge each
   * one twice.
   */
  onConnected?: () => void;
  onProjectsChanged?: () => void;
  /** The Owner's Bots changed (created, set, edited, reordered, removed): refetch
   *  ``GET /api/bots``. ``handle`` is a hint, not a filter; ``order_only`` marks a
   *  recency or status-line update where route and profile did not change. */
  onBotsChanged?: (data: { handle?: string; order_only?: boolean }) => void;
  /** This account's notification switches changed, on this device or another.
   *  The server sends it only to the account's own streams; it is taken as a
   *  nudge to re-read, so the read path stays the one place a record is adopted. */
  onNotificationPreferencesChanged?: () => void;
  /** Shared to-dos changed (put in, struck, put back, hurry or line updated): re-read GET /api/todos. */
  onTodosChanged?: (data: { session_id?: string }) => void;
  /** This person's own saved messages changed on any device: re-read GET /api/keeps. */
  onKeepsChanged?: () => void;
  onConnectionState?: (state: WorkbenchEventConnectionState) => void;
  onEventBridgeStatus?: (data: { connected: boolean }) => void;
  onAuthorizationChanged?: (data: {
    project_ids?: string[];
    resource_kinds?: string[];
    instance_authorization_revision?: number;
  }) => void;
  onMessageNew?: (data: WorkbenchMessage) => void;
  onMessageUpdated?: (data: WorkbenchMessage) => void;
  // ``visibility`` (contract A6): the backend carries the session's current
  // foreground/background on visibility/scope changes so the Inbox can drop /
  // restore the card live. Absent on pre-M1 backends ⇒ consumers no-op.
  onSessionActivity?: (data: {
    session_id: string;
    scope_id: string | null;
    event: string;
    title?: string | null;
    visibility?: 'foreground' | 'background' | 'topic';
    pinned?: boolean;
    // Client-synthesized marker (never on a real backend event): a foreground
    // restore, so the projects tree grows its window to bring the row back.
    restored?: boolean;
    // With the topic list on, for a chat of that list: its Project, null for none.
    // ``moved``: a Project this reader may not read is left out.
    project_id?: string | null;
    previous_project_id?: string | null;
    /** Partner handle when this session is a partner's topic. */
    partner?: string | null;
    sorted_at?: string;
    /** The words ``sorted_at`` is the time of, null for none. Absent: they are what they were. */
    sentence?: TopicSentence | null;
  }) => void;
  onInboxUnreadChanged?: (data: {
    session_id?: string;
    scope_id?: string | null;
    delta?: number;
    unread_counts: Record<string, number>;
    unread_by_session?: Record<string, number>;
    /** Server-classified category for every unread Session (including partner topics). */
    category_by_session?: Record<string, InboxCategory>;
    /** Sessions explicitly marked unread by the reader. */
    marked_unread?: string[];
    /** With the topic list on: the place of every unread chat of that list. */
    unread_projects?: Record<string, string | null>;
  }) => void;
  // A session's inbox card changed — new agent reply, or the user replied.
  // Carries the recomputed per-session row so consumers upsert + re-sort in
  // place without a refetch (the realtime "bump to top" signal).
  // With the topic list on, a chat of that list also brings its row's words and
  // time: ``sentence`` null means there is none now, absent means unchanged.
  onInboxSessionUpdated?: (data: InboxSession & { sentence?: TopicSentence | null; sorted_at?: string }) => void;
  // Session-level turn lifecycle (the controller is the authority): a turn for
  // this session started / settled. Drives the Chat working indicator + Stop
  // button without the browser having to infer turn end from message rows.
  onTurnStart?: (data: { session_id: string }) => void;
  onTurnEnd?: (data: { session_id: string }) => void;
  // A session's live agent-runtime status changed (idle/running/failed) — the
  // sidebar dot recolors from this without a refetch. Same controller→browser
  // bus as turn.start/turn.end; published only when the value actually moves.
  onSessionStatus?: (data: { session_id: string; agent_status: 'idle' | 'running' | 'failed' }) => void;
  // The send-while-busy queue for a session changed (enqueue / flush / remove).
  onQueueUpdated?: (data: { session_id: string }) => void;
  // A Task / Watch definition was created, edited, enabled, paused or removed.
  // Instance-scoped like the two below, and `definition_type` is a hint, not a
  // filter: below runtime management the server reduces the frame to `{}`, so a
  // consumer that reads the field must still refetch when it is absent.
  onDefinitionsUpdated?: (data: { definition_type?: string }) => void;
  onRunsUpdated?: (data: {
    run_id: string;
    status: HarnessRunStatus;
    run_type?: string;
    session_id?: string;
    definition_id?: string;
    updated_at?: string;
    cancel_requested?: boolean;
  }) => void;
  onVaultsUpdated?: (data: {
    scope: string;
    request_id?: string;
    request_status?: string;
    grant_id?: string;
    grant_status?: string;
    secret_name?: string;
  }) => void;
  onDeviceRequestsUpdated?: (data: Record<string, unknown>) => void;
  /** Partner mailboxes changed on this device or another: refetch `GET /api/mail/mailboxes`. */
  onMailboxesUpdated?: () => void;
  /** Friends, requests, proposals, or sent invitations changed: refetch `/api/mail/friends*`. */
  onFriendsUpdated?: () => void;
  onRemoteAccessQuality?: (data: TunnelQualitySnapshot) => void;
  onAny?: (event: WorkbenchEventEnvelope) => void;
  onError?: (err: Event) => void;
};

/** `by`: the partner whose chat it is, or a person. `mine`: this reader's own. */
export type MessageReaction = { emoji: string; by: 'agent' | 'user'; mine?: boolean };
/** An emoji on some of the words, as the message writes them, at the `nth` place where they stand. */
export type MessageMark = MessageReaction & { text: string; nth: number };

/** The message another one points at, as this reader may see it now. */
export type MessageQuote = {
  message_id: string;
  number: number | null;
  author: 'user' | 'agent' | string;
  author_name: string | null;
  at: string;
  state: 'ok' | 'withdrawn';
  text?: string;
  /** The same with names where `text` has mentions, as this reader may see them. Absent without any. */
  shown?: string;
  kind?: 'image' | 'file' | 'letter';
  name?: string | null;
  /** Of a letter (`kind`): its row as the list 「邮件」 has it now. Absent for whoever may not read letters. */
  letter?: unknown;
  /** The words are a sentence somebody picked, not the message by its first line. */
  picked?: boolean;
  /** The message says more than the words here. */
  more?: boolean;
  /** In a draft and in what still waits: the picked words, to send again. */
  selection?: string | null;
  /** The partner named the message it answers; nobody chose to show it. Worth showing when something stands between. */
  answers?: boolean;
  /** Which `> ` lines of the answer are words of his, and of which message. */
  sentences?: QuotedSentence[];
};

/** `lines` lines from `line` on, counted from 0, of the text that quotes. */
export type QuotedSentence = { line: number; lines: number; text: string; shown?: string; message_id: string };

// One row from the platform-agnostic ``messages`` table.
/** Where in his text words of a message stand, with their marks, and what else is known of them (`lib/passages`). */
export type PlacedPassage = { start: number; end: number; message_id: string; source?: string; nth?: number; revision?: number };

export type WorkbenchMessage = {
  id: string;
  quote?: MessageQuote;
  passages?: PlacedPassage[];
  /** His message in a topic with a partner, until the partner has received it; then absent. */
  delivery_pending?: boolean;
  /** The eyes stand on it, the last message of his in its chat: since the instance has it, and from the moment it was
   *  taken in, since then. What the partner says after that answers it. */
  seen_at?: string;
  /** It has not been taken in yet: whatever the partner says meanwhile is about something else. */
  seen_waits?: boolean;
  /** A request to the model is known to have left with it. */
  seen_read?: boolean;
  /** The Turn that took it in has ended. */
  seen_over?: boolean;
  /** Emojis put on it, in the order they came. */
  reactions?: MessageReaction[];
  marks?: MessageMark[];
  /** How often they have changed. The higher one is the later one, whichever comes in last. */
  reactions_count?: number;
  /** On ``message.updated`` alone: the row was taken away, and no read lists it any more. */
  removed?: boolean;
  scope_id: string | null;
  session_id: string | null;
  platform: string;
  author: 'user' | 'agent' | 'system' | string;
  // First-class message type: 'user' | 'harness' | 'assistant' | 'tool_call' |
  // 'notify' | 'result'. Distinct from the coarse author — the chat renders
  // 'notify' as a terminal status marker, and the inbox previews 'result' only.
  type: 'user' | 'harness' | 'assistant' | 'tool_call' | 'notify' | 'result' | string;
  // Origin of the message, distinct from the coarse ``author`` role: a
  // harness-triggered prompt uses author/type='harness'. Drives the transcript's
  // "Scheduled task" / "Watch" provenance tag.
  source: 'user' | 'agent' | 'harness' | string | null;
  author_id: string | null;
  author_name: string | null;
  /** Read-side author lifecycle state (e.g. ``'removed'`` when the configured assistant was deleted). */
  author_display_state?: string | null;
  /** Read-side actor on partner-main-chat ``topic_opened`` / ``topic_ended`` lines, resolved per reader. */
  topic_actor?: {
    kind: 'you' | 'partner' | 'person' | 'owner';
    name?: string | null;
    handle?: string | null;
  } | null;
  // Read-side display name for a human sender on an Organization instance,
  // resolved from author_id. Absent on a personal instance and whenever the
  // sender cannot be resolved; never carries the underlying email address.
  sender_label?: string | null;
  // Read-side provenance for an agent-callback ("自动触发") harness message (A9a):
  // the session that triggered the run, resolved from the run's source_actor.
  // Present only on agent_run harness messages; enables the source-session chip
  // + /chat/<source_session_id> deep-link.
  source_session_id?: string | null;
  source_session_title?: string | null;
  source_session_agent_name?: string | null;
  native_message_id: string | null;
  parent_native_message_id: string | null;
  // Server-owned read projection. Durable Message rows never carry this field.
  // ``inbox_card``: the page's own, a row drawn from an Inbox card (chatListSeed).
  projection?: 'claimed_delivery' | 'inbox_card' | null;
  // Queue/bootstrap include unaccepted steers as well as editable queued rows.
  // Durable transcript Messages do not carry Delivery state.
  state?: string;
  // Server-owned queued Delivery recovery projection, not Message metadata.
  requires_explicit_retry?: boolean;
  retry_reason?: string | null;
  /** Held only because its chat has no model; goes by itself once a model is connected. */
  waits_for_model?: boolean;
  // Queue read only: a typed message whose Turn ended with its delivery never confirmed. Kept (state
  // `retired`) until the person sends it again or removes it; it holds nothing back.
  unconfirmed?: boolean;
  /** On a `queued` row: it met a Turn that was just ending, and the next one begins with it. */
  next_turn?: boolean;
  /** On an `unconfirmed` row: the server refused it for certain, so it did not go out. In a partner's topic,
   *  on his own message: he stopped before the partner had it, and it never goes by itself. */
  unsent?: boolean;
  unsent_reason?: string | null;
  /** Why, on an `unsent` row, in the reader's language, where a person can do something about it. */
  error?: { message?: string } | null;
  text: string;
  /** Present and true only when this message was modified by context rewrite. */
  edited?: boolean;
  content: Record<string, unknown>;
  metadata: Record<string, unknown>;
  created_at: string;
  updated_at: string;
  delivered_at: string | null;
  read_at: string | null;
  /** Monotonic revision counter on an eligible Bot message (starts at 1; absent when never eligible or switch off). */
  revision?: number;
  /** UTC ISO timestamp of the latest rewrite or withdrawal; null for revision 1. */
  revised_at?: string | null;
  /** True on a message put back to the very words the owner had read, after he answered them late. */
  revision_restored?: boolean;
  /** True when the Bot withdrew this message; the row remains in the list with cleared content. */
  withdrawn?: boolean;
  /** Highest revision of this message shown to the owner on any device; null/absent if none recorded. */
  seen_revision?: number | null;
  /** True only on `type: 'output'` successor rows written below the user's reply when a split restores an older revision (served with the switch on or off). */
  revision_successor?: boolean;
};

// One highlighted message-content hit from GET /api/search/messages, split by
// the server so the UI never has to locate the match: ``prefix`` + ``match`` +
// ``suffix`` reconstruct a window of the message text, with ``match`` the part
// to highlight (empty when the snippet is just leading context).
export type MessageSnippet = {
  prefix: string;
  match: string;
  suffix: string;
};

// A single matching message within a session group. The row chip derives its
// role from author/type/source so harness prompts remain distinct from both
// human input and agent output.
export type MessageSearchMatch = {
  id: string;
  author: string;
  source: string | null;
  type: 'user' | 'harness' | 'result' | string;
  created_at: string;
  snippet: MessageSnippet;
};

// Matches grouped by their session, with enough session/project context to
// render a group header and (in P3/P4) navigate into the chat at the match.
export type MessageSearchSession = {
  session_id: string;
  title: string | null;
  project_id: string | null;
  project_name: string | null;
  // True when the session is archived (only possible with includeArchived) —
  // the group is marked in the results and the chat opens read-only.
  archived: boolean;
  // Partner handle when this group is a partner's topic.
  partner?: string | null;
  archive_unavailable?: boolean;
  matches: MessageSearchMatch[];
};

/** The wordings a partner gave one message, oldest first; `total` counts also those before the first sent. */
export type MessageVersion = {
  revision: number;
  at: string;
  text: string;
  content: { quick_replies?: string[]; references?: MentionReference[] };
};
export type MessageVersions = { message_id: string; total: number; versions: MessageVersion[] };

export type MessageSearchResult = {
  sessions: MessageSearchSession[];
  total: number;
  session_count: number;
  archive_unavailable?: ArchiveUnavailableSummary | null;
};

// Union item for the background-work banner. Backend activities (from the
// process-local SessionActivityRegistry) and live-derived harness items
// (watches / scheduled tasks / delegated agent runs) share this shape. The
// legacy fields stay for backward compatibility; `item_kind` / `label` /
// `since` / `schedule_type` are the unified fields the banner renders and
// routes on. `item_kind` is optional so a pre-union payload degrades to a
// backend activity.
export type SessionActivityItemKind = 'backend_activity' | 'watch' | 'task' | 'agent_run';

export type SessionActivityState = {
  id: string;
  backend: string;
  runtime_key: string;
  session_id: string | null;
  kind: string;
  status: string;
  description: string | null;
  started_at: string;
  updated_at: string;
  item_kind?: SessionActivityItemKind;
  label?: string | null;
  since?: string;
  schedule_type?: 'at' | 'cron' | null;
  // A historical final-callback route returns here; false is not a promise to report.
  returns_here?: boolean | null;
};

export type ModelRecoveryState = {
  request_id: string;
  phase: 'waiting' | 'attempting';
  attempt_count: number;
  started_at: string;
  window_end: string;
  source_id: string | null;
  reason: string | null;
  next_eligible_at: string | null;
};

export type SessionRuntimeState = {
  in_flight: boolean | null;
  foreground: 'idle' | 'running' | 'unknown';
  native_turn_started: boolean;
  pending_input_count: number;
  background_activities: SessionActivityState[];
  pending_activity_output_count: number;
  connection: 'connected' | 'reconnecting' | 'disconnected' | 'unknown';
  backend?: string;
  recovered_agent_status?: boolean;
  model_recovery?: ModelRecoveryState[];
  /** UTC ISO timestamp while a pre-restart writer is still holding the Session; absent once released. */
  leftover_since?: string | null;
};

export type WorkbenchSessionBootstrap = {
  session: WorkbenchSession;
  capabilities: { can_chat: boolean };
  agents: VibeAgentBrief[];
  default_agent_name: string | null;
  config: {
    ui?: {
      chat_message_font_size?: unknown;
      show_agent_activity?: unknown;
      show_tool_calls?: unknown;
      [key: string]: unknown;
    };
    [key: string]: unknown;
  } | null;
  messages: WorkbenchMessage[];
  /** ``messages`` leaves out what woke the partner (``isDetailMessage``). */
  details_hidden?: boolean;
  /** When the last one left out came: what failed before it can no longer be tried again. */
  last_detail_at?: string | null;
  next_after_id: string | null;
  next_before_id?: string | null;
  queued: WorkbenchMessage[];
  draft: { text: string; updated_at: string | null; quote?: MessageQuote; passages?: QuotedPassage[] };
  turn_state: SessionRuntimeState;
  unread_count?: number;
  first_unread_message_id?: string | null;
  restore_points?: {
    enabled: boolean;
    return_available?: boolean;
  };
  context_rewrite?: {
    enabled: boolean;
  };
};

// One row of the per-session ("Slack-like") inbox feed from ``GET /api/inbox``.
// Aggregated per session at query time: ``preview_text`` is the latest reply the
// chat shows, also when somebody has written since; a row says ``summary``. ``last_activity_at`` (the sort key) is the time of the last message
// a person can see in that chat, theirs or the Agent's: no step, no unseen final
// text and no machine input moves it. ``last_message_author`` wrote that message.
export type InboxSession = {
  session_id: string;
  scope_id: string | null;
  project_id: string | null;
  project_name: string | null;
  title: string | null;
  last_activity_at: string;
  last_message_author: string | null;
  /** Who answers there, for the face before the title: a topic's partner, else the Agent's backend. */
  partner?: string | null;
  agent_backend?: string | null;
  /** The words of the message ``last_activity_at`` is the time of, short, and who wrote them. */
  summary?: RowSummary | null;
  /** Preview message id for bounded `until_message_id` mark-read writes. */
  preview_message_id?: string | null;
  preview_text: string;
  preview_at: string | null;
  unread_count: number;
  unread: boolean;
  /** Bot conversation or ordinary Session, by the server's Bot registry. */
  category?: InboxCategory;
  archive_unavailable?: boolean;
};

/** A stranger's first letter that rang and has not been seen yet (owner only). */
export type InboxFirstLetter = {
  id: string;
  letter: string;
  address: string;
  partner: string;
  name: string | null;
  at: string;
  rang_at: string;
  text: string;
};

export type InboxFeedResult = {
  sessions: InboxSession[];
  next_cursor: string | null;
  unread_by_session: Record<string, number>;
  /** Server-classified category for every unread Session (including partner topics). */
  category_by_session?: Record<string, InboxCategory>;
  /** Sessions explicitly marked unread by the reader. */
  marked_unread?: string[];
  /** Stranger first letters that rang and have not been seen yet (owner only). */
  first_letters?: InboxFirstLetter[];
  /** The chats whose eyes stand, and since when (`lib/seenChats`). */
  seen_by_session?: Record<string, string>;
  /** Those of them whose message has not been taken in yet. */
  seen_waiting?: string[];
  /** The emojis in this person's menu (`lib/atHand`). */
  at_hand?: string[];
  unread_total: number;
  unread_sessions: number;
  /** ``unread_total`` split by category. The page splits its own live map the
   *  same way (``lib/notificationPreferences``); these serve readers without one,
   *  such as the push worker. */
  unread_by_category?: Record<InboxCategory, number>;
  /** Unread in the caller's loud categories: the worker's and the desktop app's badge. */
  badge_total?: number;
  archive_unavailable?: ArchiveUnavailableSummary | null;
};

// =============================================================================
// Harness (scheduled tasks / watches / runs)
// =============================================================================

// Server-resolved view of a task/watch's bound session, for the cards. A
// workbench session carries a title; an IM session resolves to its platform +
// channel display name.
//
// ``session_is_workbench`` chooses the icon and which label to show.
// ``session_openable`` — and only it — decides whether the label is a link:
// ``/chat/<id>`` opens IM-bound sessions too, so linking on "is workbench" hid
// working destinations behind a bare id. One predicate answers it for every
// surface (``storage/agent_session_rows.py::session_openable_in_chat``).
