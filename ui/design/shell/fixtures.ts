import type { AskTurnOffState } from '@/lib/useAskTurnOff';
import type { TranslationKey } from '@/i18n/types';
import type {
  InboxFirstLetter,
  InboxSession,
  InstanceCapabilities,
  KeepItem,
  StruckTodoItem,
  TodoItem,
  WorkbenchMessage,
  WorkbenchProject,
  WorkbenchSession,
} from '@/context/ApiContext';
import type { ListStatus, TodosStatus } from '@/components/workbench/todo/todoStore';
import type { BotRuntimeStatus } from '@/context/BotsContext';
import type { RuntimeStatus } from '@/context/StatusContext';
import type { ServiceReadiness } from '@/lib/useServiceReadiness';
import type { Bot, BotAvatar, BotLimit, MainBotUnavailableCode } from '@/lib/bots';
import type { InboxFilter } from '@/lib/inboxFilterMemory';
import type { NotificationPreferences } from '@/lib/notificationPreferences';
import type { TopicPlace, TopicRowData } from '@/lib/topicList/types';
import { DENIED_INSTANCE_CAPABILITIES, OWNER_INSTANCE_CAPABILITIES, type InstanceKind, type InstanceRole } from '@/lib/sessionInfo';

import { DESIGN_NOW } from './clock';
import type { DesignSocketMessage, DesignStreamEvent } from './network';

/** Fixture data for `TopicListContext` and `TopicUnreadContext` in `DesignShell`. */
export interface TopicListFixture {
  /** Topics at the root (in no Project), in display order. */
  root?: TopicRowData[];
  /** Total open topics at the root (defaults to `root.length`; > `root.length` sets `hasMore: true`). */
  rootTotal?: number;
  /** Topics per Project id, in display order. */
  byProject?: Record<string, TopicRowData[]>;
  /** Total open topics per Project id (defaults to `byProject[id].length`; > loaded sets `hasMore: true`). */
  totalByProject?: Record<string, number>;
  /** Expanded Project ids (defaults to `fixtures.expandedProjects ?? []`). */
  open?: string[];
  /** Unloaded unread sessions mapped to their place (`null` = root, or Project id). */
  unreadPlaces?: Record<string, TopicPlace>;
  /** Project ids where moving a topic returns `'ask-shared'` until confirmed. */
  sharedProjects?: string[];
}

/** Fixture data for `TodosContext` in `DesignShell` (no network calls unless explicitly exercised). */
export interface TodosFixture {
  todos?: TodoItem[];
  struckToday?: StruckTodoItem[];
  todosStatus?: TodosStatus;
  todosLoadedOnce?: boolean;
  todosRefreshFailed?: boolean;
  keeps?: KeepItem[];
  keepsStatus?: ListStatus;
  keepsLoadedOnce?: boolean;
  keepsRefreshFailed?: boolean;
}

/** What a frame can set. Everything is optional; omitted parts are empty, not loading. */
export interface WorkbenchFixtures {
  /** Shared to-dos and private saved items served to `TodosContext` in `DesignShell`. */
  todos?: TodosFixture;
  /** Design-only microphone preview; no capture or persisted preference. */
  microphone?: {
    platform: 'desktop' | 'ios';
    state: import('@/components/settings/MicrophoneSettingsPage').MicrophoneSettingsState;
    devices?: import('@/lib/voiceInput').VoiceInputDevice[];
  };
  capabilities?: InstanceCapabilities;
  /** What every ask-before-signing switch shows for turning it off; frames never reach the sandbox,
   *  so it is 'unavailable' (this build can't) unless a frame draws another state. */
  askTurnOff?: AskTurnOffState;
  /** An Organization instance (shared transcripts name their senders); a personal one when omitted. */
  instanceKind?: InstanceKind;
  /** The viewer's instance role (Owner by default; set to 'member' to preview non-Owner visibility). */
  instanceRole?: InstanceRole | null;
  /** The principal the viewer's own Chat rows are written as (`local`, `remote:<sub>`). */
  readerPrincipal?: string;
  /** `/api/session` says the one list of topics is on (`topic_list`); off when omitted.
   *  Pass `true` for the switch with empty groups on `fixtures.projects`, or a `TopicListFixture`
   *  to populate `TopicListContext` and `TopicUnreadContext` in `DesignShell`. */
  topicList?: boolean | TopicListFixture;
  /** `/api/session` says letters between friends are on (`letters`); off when omitted. */
  letters?: boolean;
  /** `/api/session` says a partner may rewrite its latest message (`revise_latest`); off when omitted. */
  reviseLatest?: boolean;
  /** The reader the local snapshot store (and its in-memory view) is kept for, as the app names it once
   *  `/api/session` answers. Unnamed unless a frame draws what that store decides: a chat opened on what
   *  its lists already know (`chat/skeleton/*`). */
  localSnapshotReader?: string;
  /** The service status the shell polls (`GET /status`), as the Status provider serves it. */
  status?: RuntimeStatus;
  /** The service readiness the shell derives from `/health`, `/ready`, and `/status`. */
  readiness?: ServiceReadiness;
  /** Active service control action in flight (e.g. 'start'), as StatusProvider exposes while a control call runs. */
  statusControlPending?: string | null;
  projects?: WorkbenchProject[];
  /** The project list has not arrived yet (the tree's `projects` is null). */
  projectsLoading?: boolean;
  /** Sessions under each project id (keyed by projectId). */
  sessionsByProject?: Record<string, WorkbenchSession[]>;
  /** Standalone active sessions for the legacy "Not in a Project" group. */
  unscopedSessions?: WorkbenchSession[];
  expandedProjects?: string[];
  /** Expanded projects whose first page of Sessions is still being read. */
  sessionsLoading?: string[];
  /** Projects with more Sessions past the loaded ones (a Load more control). */
  moreSessions?: string[];
  /** Projects whose next page of Sessions is being read (Load more pressed). */
  sessionsLoadingMore?: string[];
  inboxSessions?: InboxSession[];
  /** Stranger first letters standing in the Inbox (owner only). */
  firstLetters?: InboxFirstLetter[];
  /** The Inbox's first page has not arrived yet. */
  inboxLoading?: boolean;
  /** The Inbox's first read failed and nothing is cached. */
  inboxFailed?: boolean;
  unreadBySession?: Record<string, number>;
  /** The chats whose eyes stand: his last message was read and is not answered yet. */
  seenChats?: string[];
  /** Inbox states a frame stacks, by name (a moment drawn as the Inbox before and after a change);
   *  `InboxStateProvider` serves one in place of `inboxSessions` and `unreadBySession`. */
  inboxStates?: Record<string, { inboxSessions: InboxSession[]; unreadBySession: Record<string, number> }>;
  /** Notification switches for the frame (merged over `DEFAULT_NOTIFICATION_PREFERENCES`). */
  notificationPreferences?: Partial<NotificationPreferences>;
  /** The Owner's Bots, served as `GET /api/bots` to the real Bots provider. */
  bots?: Bot[];
  /** The places for custom Bots served beside them; by default the custom Bots in `bots` of eight (`botLimitOf`). */
  botLimit?: BotLimit;
  /** Agent status of Bot Sessions, by Session id (the running dot). */
  botStatus?: Record<string, BotRuntimeStatus>;
  /** Optional `main_bot_unavailable` code on the owner's `GET /api/bots` and matching 409 on `GET /api/sessions/main`. */
  mainBotUnavailable?: MainBotUnavailableCode;
  /** The phone link has failed through every back-off on an answer carrying the instance's restart
   *  sentence: the shell's notice bar renders it verbatim (`useDeviceChannelRestartHint`). */
  deviceChannelRestartHint?: import('@/lib/deviceLink').DeviceChannelRestartHint;
  /** The page is the Avibe desktop app's own window (`isDesktopShell()`), not a browser tab. */
  desktopShell?: boolean;
  /** Keyboard convention for Desktop frames, independent of the capture machine. */
  desktopPlatform?: 'macos' | 'windows';
  /** Design-only native notification preference; never reads or writes the host's settings. */
  desktopNotifications?: {
    enabled: boolean;
    authorization: import('@/lib/desktopShell').DesktopNotificationAuthorization;
    failSave?: boolean;
  };
  /** The desktop shell answers Computer Use's native actions: turning it on, or on and off
   *  (`computerUseShellActions()`). Its calls never settle, so a frame shows a change in flight. */
  desktopComputerUse?: 'on' | 'on-off';
  /** The desktop app shares the Show this window displays (`__AVIBE_DESKTOP_SHOW_SHARE__`); with `desktopShell`.
   *  The design browser has no Tauri command channel, so a share does not start. */
  desktopShowShare?: boolean;
  /** Native installation is simulated; no application or host state is written. */
  desktopShowEntry?: boolean;
  /** The page is a native Show window the desktop app opened (`__AVIBE_NATIVE_APP_WINDOW__`), which
   *  shares its Show and exports it (`__AVIBE_DESKTOP_SHOW_EXPORT__`). */
  nativeShowWindow?: boolean;
  /** The page runs in mobile Safari on iPhone (`isRealMobileSafari()`), for surfaces like InstallHint. */
  mobileSafari?: boolean;
  /** The page runs in the Avibe phone app (`window.avibeNative`, `hasNativeCapability()`), with these
   *  capabilities and versions; its calls answer nothing and it sends no events. */
  nativeShell?: Record<string, number>;
  /** The selected instance's name the phone app's `app.info` gives (`instancePresentation`). */
  nativeInstanceName?: string;
  /** What the phone app's `direct.status()` answers (with the `direct` capability): the status, and
   *  what the shell adds for diagnosis (`path`, `connections`). */
  nativeDirectStatus?: Record<string, unknown>;
  /** The Inbox tab the frame's visit was left on; a visit otherwise opens on Unread. */
  inboxTab?: InboxFilter;
  /** Web Storage entries the frame starts with (a remembered preference, such as a collapsed section). */
  storage?: Record<string, string>;
  /** API responses by path plus query (`/api/inbox?session=ses_pm&limit=1`) or by path, for anything else a frame fetches.
   *  A `Response` is served as is (a file's raw text); a string at a page path (`/show/<id>/`) is the URL an iframe
   *  the page opens there is drawn from (a design asset, or `?frame=<id>&theme=…&lang=…` for another frame of this
   *  canvas; give that frame `wait`, since the inner load is not part of its readiness). */
  api?: Record<string, unknown>;
  /** Proposed copy for shipped strings, by locale key: a shipped component in this frame reads it in place
   *  of today's (`chat.compose.placeholder`). Like kit copy, it moves to `src/i18n` when the design ships. */
  copy?: Record<string, { zh: string; en: string }>;
  /** Messages a WebSocket receives once it opens, by path prefix (`/api/terminal/`): the terminal's ready frame and output. */
  sockets?: Record<string, DesignSocketMessage[]>;
  /** Events the page's event stream delivers, each `after` ms once the page opens it (a reply arriving, a turn ending). */
  stream?: DesignStreamEvent[];
  /** Toasts on screen when the frame opens, as the App's toast draws them: what the page just said
   *  (「已退出…」). By locale key for a shipped sentence; `draft` for a proposed one that has no key yet
   *  (it moves to `src/i18n` when the surface ships). */
  toasts?: (
    | { key: TranslationKey; values?: Record<string, string>; type?: 'success' | 'error' | 'warning' }
    | { draft: { zh: string; en: string }; type?: 'success' | 'error' | 'warning' }
  )[];
}

/** Everything the frame's providers fetch, as the network stub serves it. */
export function apiResponses(fixtures: WorkbenchFixtures = {}): Record<string, unknown> {
  // Any write first reads a CSRF token, so every frame can draw a component that saves.
  const responses: Record<string, unknown> = { '/api/csrf-token': { csrf_token: 'design' } };
  const capabilities = fixtures.capabilities ?? owner;
  const isOwner = capabilities.is_instance_owner === true;
  if (fixtures.bots) {
    responses['/api/bots'] = isOwner
      ? {
          ok: true,
          bots: fixtures.bots,
          limit: fixtures.botLimit ?? botLimitOf(fixtures.bots),
          ...(fixtures.mainBotUnavailable ? { main_bot_unavailable: fixtures.mainBotUnavailable } : {}),
        }
      : {
          ok: true,
          bots: fixtures.bots.map(({ handle, display_name, avatar, session_id, builtin }) => ({
            handle,
            display_name,
            avatar,
            session_id,
            builtin,
            agent_status: fixtures.botStatus?.[session_id] ?? 'idle',
          })),
        };
  } else if (capabilities.can_read_instance) {
    responses['/api/bots'] = { ok: true, bots: [] };
  }
  // Every Bot Session is read for its status dot; idle unless the frame says otherwise.
  for (const bot of fixtures.bots ?? []) {
    const { session_id: sessionId, builtin, handle } = bot;
    const status = fixtures.botStatus?.[sessionId] ?? 'idle';
    const row = session(sessionId, '', '', { scope_id: null, project_id: null, agent_status: status });
    responses[`/api/sessions/${sessionId}`] = row;
    responses[`/api/bots/${handle}/card`] = {
      ok: true,
      card: {
        handle,
        session_id: sessionId,
        ...(isOwner ? { directory: `/Users/lin/.avibe/bots/${handle}` } : {}),
        rooms: bot.rooms ?? { groups: 0, direct: 0 },
        running_count: 0,
        wait_count: 0,
        waits: [],
      },
    };
    // The main Bot's conversation is also read through `/api/sessions/main`, which is owner-only.
    if (builtin && isOwner && !fixtures.mainBotUnavailable) responses['/api/sessions/main'] = { session: row };
  }
  if (isOwner && fixtures.mainBotUnavailable) {
    responses['/api/sessions/main'] = new Response(
      JSON.stringify({ ok: false, error: { code: fixtures.mainBotUnavailable, message: fixtures.mainBotUnavailable } }),
      { status: 409, headers: { 'content-type': 'application/json' } },
    );
  }
  return { ...responses, ...fixtures.api };
}

export const owner = OWNER_INSTANCE_CAPABILITIES;
/** Read-only instance capabilities (reads Bots and Sessions; cannot chat or manage). */
export const viewer: InstanceCapabilities = {
  ...DENIED_INSTANCE_CAPABILITIES,
  can_read_instance: true,
  can_use_show_pages: true,
};

/** The phone app's bridge, as `ios/Avibe/NativeBridge.swift` advertises it (`nativeShell`). */
export const IOS_APP_CAPABILITIES = { accountPresentation: 2, app: 1, haptics: 1, keyboardResizesViewport: 1, viewport: 1, voice: 1 };

/** The owner's phone as a frame draws it: iPhone 17 Pro, 402×874pt, the Dynamic Island's 62pt above
 *  and the home indicator's 34pt below, the page drawn edge to edge (the phone app, a Home Screen web app). */
export const IPHONE_17_PRO = { width: 402, height: 874, safeArea: { top: 62, bottom: 34 } };
/** The App Store's 6.9-inch screenshot size in points (1320×2868 at 3×). */
export const IPHONE_17_PRO_MAX = { width: 440, height: 956, safeArea: { top: 62, bottom: 34 } };

/** What the server reports for these Bots (docs/plans/bots.md D12): every Bot but the main one takes one of eight places. */
export const botLimitOf = (bots: readonly Bot[]): BotLimit => ({ count: bots.filter((each) => !each.builtin).length, max: 8 });

const at = (minutesAgo: number) => new Date(DESIGN_NOW - minutesAgo * 60_000).toISOString();

export const project = (id: string, name: string, extra: Partial<WorkbenchProject> = {}): WorkbenchProject => ({
  id,
  scope_id: `avibe::project::${id}`,
  display_name: name,
  folder_path: `/Users/demo/${name}`,
  created_at: at(60 * 24 * 30),
  last_active_at: at(30),
  archived: false,
  capabilities: { can_chat: true, has_folder: true },
  ...extra,
});

export const session = (id: string, projectId: string, title: string, extra: Partial<WorkbenchSession> = {}): WorkbenchSession => ({
  id,
  scope_id: `avibe::project::${projectId}`,
  project_id: projectId,
  title,
  agent_id: 'agent_vibey',
  agent_name: 'vibey',
  agent_backend: 'vibey',
  agent_variant: 'vibey',
  model: 'gpt-6-astra',
  reasoning_effort: 'high',
  status: 'active',
  visibility: 'foreground',
  pinned: false,
  agent_status: 'idle',
  workdir: null,
  native_session_id: null,
  created_at: at(600),
  updated_at: at(20),
  last_active_at: at(20),
  metadata: {},
  ...extra,
});

export const inboxRow = (
  sessionId: string,
  projectName: string | null,
  title: string,
  preview: string,
  minutesAgo: number,
  unread = 0,
  who: Pick<InboxSession, 'partner' | 'agent_backend' | 'summary' | 'preview_message_id'> = {},
): InboxSession => ({
  session_id: sessionId,
  scope_id: null,
  project_id: null,
  project_name: projectName,
  title,
  last_activity_at: at(minutesAgo),
  last_message_author: 'agent',
  summary: preview ? { text: preview } : null,
  preview_message_id: `msg_${sessionId}`,
  ...who,
  preview_text: preview,
  preview_at: at(minutesAgo),
  unread_count: unread,
  unread: unread > 0,
});

/** The project list the sidebar frames share. */
export const demoProjects = [
  project('proj_avibe', 'avibe'),
  project('proj_chainbot', 'chainbot'),
  project('proj_relay', 'ai-relay'),
  project('proj_work', 'ai-work'),
  project('proj_article', 'x-article'),
  project('proj_askill', 'askill-workspace'),
];

export const demoSessions: Record<string, WorkbenchSession[]> = {
  proj_avibe: [
    session('ses_demo_cache', 'proj_avibe', '修复中途断缓存', { agent_status: 'running' }),
    session('ses_demo_inbox', 'proj_avibe', '收件箱分类设计'),
    session('ses_demo_pr', 'proj_avibe', 'PR #3073 交付', { agent_status: 'failed' }),
  ],
};

/** A Bot as `GET /api/bots` lists it; a list of them is in the server's order (the main Bot first, then by recent use). */
export const bot = (handle: string, displayName: string, role: string, avatar: BotAvatar | null): Bot => ({
  handle,
  display_name: displayName,
  avatar,
  role,
  agent_name: handle,
  session_id: `ses_${handle}`,
  builtin: handle === 'main',
  hide_details: true,
  voice: 'longanlingxin_v3.1',
});

/** The main Bot as a new install has it: the mascot, and the localized default name. */
export const mainBot = bot('main', '', "The user's main Bot and first point of contact.", { kind: 'mascot' });
export const demoBots = [
  mainBot,
  bot('cso', '首席安全官', '依赖与权限的安全审计，每周汇报', { kind: 'emoji', emoji: '🛡️', hue: 200 }),
  bot('pm', '产品经理', '需求池整理与优先级', { kind: 'emoji', emoji: '🧭', hue: 42 }),
];

/** A fourth Bot, for a team that no longer fits at a glance. */
export const researchBot = bot('research', '市场研究员', '竞品与市场动态，每周五一份简报', { kind: 'emoji', emoji: '🔭', hue: 265 });

/** One transcript row of a Session, as `GET /api/sessions/<id>/bootstrap` returns it. */
export const message = (sessionId: string, id: string, author: 'user' | 'agent', text: string, minutesAgo: number): WorkbenchMessage => ({
  id,
  scope_id: null,
  session_id: sessionId,
  platform: 'avibe',
  author,
  type: author === 'user' ? 'user' : 'result',
  source: author === 'user' ? 'user' : 'agent',
  author_id: null,
  author_name: null,
  native_message_id: null,
  parent_native_message_id: null,
  text,
  content: { text },
  metadata: author === 'agent' ? { author_backend: 'vibey' } : {},
  created_at: at(minutesAgo),
  updated_at: at(minutesAgo),
  delivered_at: null,
  read_at: null,
});

const turnState = (running: boolean) => ({
  in_flight: running,
  foreground: running ? 'running' : 'idle',
  native_turn_started: running,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
});

/** The API a Bot's conversation page reads: its Session, transcript, and turn state, with its
 *  Agent listed as the Bot so the reply header and route read as the Bot. Non-owner frames omit
 *  the Agent list and owner/chat-only endpoints to mirror the backend contract. */
export function botConversationApi(
  subject: Bot,
  bots: Bot[],
  messages: WorkbenchMessage[],
  running = false,
  options?: { canChat?: boolean; owner?: boolean },
): Record<string, unknown> {
  const id = subject.session_id;
  const isOwner = options?.owner ?? true;
  const canChat = options?.canChat ?? true;
  const agents = isOwner
    ? bots.map((each) => ({
        id: `agent_${each.handle}`,
        name: each.agent_name,
        backend: 'vibey',
        enabled: true,
        archived: false,
        source: each.builtin ? 'builtin' : 'user',
        model: 'gpt-6-astra',
        reasoning_effort: 'high',
        description: each.role,
        bot: { handle: each.handle, display_name: each.display_name, builtin: each.builtin },
      }))
    : [];
  const conversation = session(id, '', subject.display_name, {
    scope_id: null,
    project_id: null,
    agent_id: isOwner ? `agent_${subject.handle}` : null,
    agent_name: isOwner ? subject.agent_name : null,
    agent_status: running ? 'running' : 'idle',
    workdir: isOwner ? `/Users/demo/.avibe/bots/${subject.handle}` : null,
    metadata: { kind: subject.builtin ? 'main' : 'bot' },
  });
  return {
    [`/api/sessions/${id}`]: conversation,
    [`/api/sessions/${id}/bootstrap`]: {
      session: conversation,
      capabilities: { can_chat: canChat },
      agents,
      default_agent_name: isOwner ? 'vibey' : null,
      config: { ui: {} },
      messages,
      queued: [],
      next_after_id: null,
      next_before_id: null,
      draft: { text: '', updated_at: null },
      turn_state: turnState(running),
    },
    [`/api/sessions/${id}/turn-state`]: turnState(running),
    [`/api/show-pages/${id}/access`]: {
      ok: true, mode: 'unmanaged', ownership_status: 'unmanaged', access_level: 'private',
      can_use: true, can_manage: false, can_publish_public: false, group_ids: [],
    },
    '/api/devices/requests/pending': { requests: [] },
    '/api/workbench/prefs': { ok: true, background_work_banner_enabled: true, fast_mode_default: false },
    ...(isOwner || canChat
      ? {
          '/api/vault/requests': { ok: true, requests: [] },
          '/api/asr/status': { available: false },
          '/api/models/agents/vibey/models': { ok: false },
        }
      : {}),
  };
}
