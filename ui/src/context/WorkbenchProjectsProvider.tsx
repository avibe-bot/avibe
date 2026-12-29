import { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { useApi } from './ApiContext';
import { isAuthorizationRefusal } from '../lib/apiClient/authRefusal';
import { useToast } from './ToastContext';
import { WorkbenchInboxStoreContext } from './WorkbenchInboxContext';
import type { ProjectDefaultAgent, WorkbenchProject, WorkbenchSession, WorkbenchSessionCreate } from './ApiContext';
import {
  WorkbenchProjectsActionsContext,
  WorkbenchProjectsContext,
  WorkbenchProjectsSnapshotContext,
  type ProjectSessionsState,
  type WorkbenchProjectsActions,
  type WorkbenchProjectsTree,
} from './WorkbenchProjectsContext';
import { UNSCOPED_SESSIONS_KEY } from '../lib/unscopedSessionsKey';
import { isRootChatStartError } from './apiErrorParse';
import { useUnscopedSessions } from './useUnscopedSessions';
import { useLatestRef } from '../lib/useLatestRef';
import { createdReconcileMinCount } from '../lib/sessionVisibilityEvents';
import { orderProjectSessions } from '../lib/sessionPinning';
import { orderProjects } from '../lib/projectOrder';
import { overwritesRefusedFields, useCoalescedWrite } from '../lib/useCoalescedWrite';
import { errorMessage } from '@/lib/errorMessage';
import { announceExperimentsChanged } from '@/lib/experimentsChanged';
import { useConsumerActivation } from '@/lib/useConsumerActivation';
import { WORKBENCH_LIST_PAGE_SIZE } from '../lib/workbenchListPageSize';
import {
  createWorkbenchSessionReadOwnership,
  type WorkbenchSessionReadStamp,
} from '../lib/workbenchSessionReadOwnership';
import {
  getLocalSnapshotPrincipal,
  readLocalSnapshot,
  subscribeLocalSnapshotPrincipal,
  writeLocalSnapshot,
} from '../lib/localSnapshots';
import {
  cachedProjectSessions,
  cachedSessionProjects,
  forgetProjectSessions,
  forgetProjectSessionsListing,
  hydrateProjectSessionSnapshots,
  rememberProjectSessions,
  type ProjectSessionsSnapshot,
} from '../lib/projectSessionSnapshots';
import { sessionActivityInboxAction } from '../lib/inboxActivity';
import { readExpandedProjects, rememberExpandedProjects } from '../lib/projectExpansionSnapshot';
import { TopicUnreadProvider } from '../lib/topicList/TopicUnreadProvider';
import { readStoredTopicList } from '../lib/topicList/snapshot';
import { keepProjects, keyOf, patchTopic, ROOT, setGroupFlags, topicRowFrom } from '../lib/topicList/state';
import { isTopicListOn, subscribeTopicListSwitch } from '../lib/topicList/switchStore';
import type { TopicRowData } from '../lib/topicList/types';
import {
  NO_TOPIC_LIST,
  NO_TOPIC_SEARCH,
  TopicListContext,
  TopicListSearchContext,
  type TopicListStore,
  type TopicSearchFn,
} from '../lib/topicList/useTopicList';
import { useTopicListStore } from '../lib/topicList/useTopicListStore';

// How many sessions to load per page under a project. The server clamps the
// /api/sessions limit (to 200) and returns a cursor (next_before_id); both the
// desktop sidebar and the mobile Projects page append the next page via a
// "Load more" control rather than loading every session up front. Both surfaces
// and the topic list share `WORKBENCH_LIST_PAGE_SIZE` so every group opens with
// the same compact first page before lazy loading longer histories.
const SESSIONS_PAGE_SIZE = WORKBENCH_LIST_PAGE_SIZE;
const RECONNECT_SESSIONS_PAGE_SIZE = 200;
// How long the first list waits for the projects the reader left open.
const EXPANSION_READ_LIMIT_MS = 400;

// The project list as the last live bootstrap returned it, so opening the
// sidebar or the Projects page paints it before the bootstrap answers
// (docs/plans/web-ui-local-cache.md). Only the list: the projects the reader left
// open are a record of their own (``projectExpansionSnapshot``), and each one's
// first page is another (``projectSessionSnapshots``).
const PROJECTS_SNAPSHOT_KEY = 'projects:bootstrap';
const PROJECTS_SNAPSHOT_SCHEMA = 1;

type ProjectsSnapshot = { projects: WorkbenchProject[] };

// Only rows every consumer can render and sort (``sortProjectsByRecent`` compares
// ``last_active_at || created_at`` as strings): an unreadable record means no paint.
const parseProjectsSnapshot = (value: unknown): ProjectsSnapshot | null => {
  if (!value || typeof value !== 'object') return null;
  const { projects } = value as Partial<ProjectsSnapshot>;
  if (!Array.isArray(projects)) return null;
  const rowsValid = projects.every((project) =>
    project && typeof project === 'object'
    && typeof project.id === 'string'
    && typeof project.scope_id === 'string'
    && typeof project.display_name === 'string'
    && typeof project.folder_path === 'string'
    && typeof project.created_at === 'string'
    && (project.last_active_at == null || typeof project.last_active_at === 'string')
    && !!project.capabilities && typeof project.capabilities === 'object'
    && typeof project.capabilities.can_chat === 'boolean');
  return rowsValid ? { projects } : null;
};

// The rows on screen that came from the snapshot rather than from the server,
// and the reader they were stored for.
type PaintedProjectsSnapshot = { principal: string; ids: Set<string> };

// The first page of a window the server just answered, as the project's session
// snapshot stores it. A window read wider than one page still begins with that
// page, and the server's cursor after a full page is its last row's id.
const firstPageOf = (rows: WorkbenchSession[], cursor: string | null): ProjectSessionsSnapshot =>
  rows.length > SESSIONS_PAGE_SIZE
    ? { sessions: rows.slice(0, SESSIONS_PAGE_SIZE), next_before_id: rows[SESSIONS_PAGE_SIZE - 1].id }
    : { sessions: rows, next_before_id: cursor };

const EMPTY_SESSIONS: ProjectSessionsState = {
  sessions: null,
  loading: false,
  loadingMore: false,
  cursor: null,
  error: false,
};

// What a commit learned about a project's route straight from the server. Only
// the route, because that is all a confirmation is for: it is the compare-and-set
// token the next write must expect to find, so a whole row would invite a caller
// to pass one it has not actually had confirmed.
type ProjectRouteConfirmation = { id: string; default_agent?: ProjectDefaultAgent | null };

// What a route pick means for the cached row: an all-null route is the user
// CLEARING the default, which the row carries as no default agent at all. One
// helper because two places have to agree — the optimistic write and the overlay
// that defends it against incoming rows.
const appliedRoute = (route: ProjectDefaultAgent): ProjectDefaultAgent | null => {
  const cleared = !(
    route.agent_id || route.agent_name || route.agent_variant || route.model || route.reasoning_effort
  );
  return cleared ? null : route;
};

// The one rejection that is evidence about our compare-and-set token rather than
// about the pick: the server compared `expected_agent_id` against the project's
// current agent and they differed, so whatever we had confirmed is no longer what
// is stored. Duck-typed on ``code`` like ``isSessionArchivedError`` — the shared
// JSON helpers already parsed the 409 body into an ``ApiError`` carrying it — so a
// plain ``Error`` from a network failure is correctly not a conflict.
const isProjectAgentConflictError = (err: unknown): boolean =>
  (err as { code?: unknown } | null | undefined)?.code === 'project_agent_conflict';

// The server's answer to a write into a project that was archived or deleted
// since this document read it. Duck-typed on ``code`` the same way.
const PROJECT_GONE_CODES = new Set(['project_archived', 'project_not_found']);
const isProjectGoneError = (err: unknown): boolean =>
  PROJECT_GONE_CODES.has((err as { code?: unknown } | null | undefined)?.code as string);

// Scan every project's loaded rows for a session id and apply `patch`; returns a
// new state only when something actually changed (so unrelated consumers don't
// re-render). Used for both the status-dot and title SSE patches — keyed on
// session_id, so it doesn't depend on the server's scope_id format.
function patchSessionRow(
  prev: Record<string, ProjectSessionsState>,
  sessionId: string,
  patch: (session: WorkbenchSession) => WorkbenchSession,
  reorder = false,
): Record<string, ProjectSessionsState> {
  let changed = false;
  const next: Record<string, ProjectSessionsState> = {};
  for (const [projectId, state] of Object.entries(prev)) {
    if (!state.sessions) {
      next[projectId] = state;
      continue;
    }
    let rowChanged = false;
    const rows = state.sessions.map((s) => {
      if (s.id !== sessionId) return s;
      const updated = patch(s);
      if (updated !== s) rowChanged = true;
      return updated;
    });
    next[projectId] = rowChanged
      ? { ...state, sessions: reorder ? orderProjectSessions(rows) : rows }
      : state;
    if (rowChanged) changed = true;
  }
  return changed ? next : prev;
}

// Drop a session id from every project's loaded rows — used when an archive
// broadcast (possibly from another tab) should remove the row live. Returns a
// new state only when a row was actually removed.
function removeSessionRow(
  prev: Record<string, ProjectSessionsState>,
  sessionId: string,
): Record<string, ProjectSessionsState> {
  let changed = false;
  const next: Record<string, ProjectSessionsState> = {};
  for (const [projectId, state] of Object.entries(prev)) {
    if (!state.sessions) {
      next[projectId] = state;
      continue;
    }
    const rows = state.sessions.filter((s) => s.id !== sessionId);
    if (rows.length !== state.sessions.length) {
      next[projectId] = { ...state, sessions: rows };
      changed = true;
    } else {
      next[projectId] = state;
    }
  }
  return changed ? next : prev;
}

// `agent_activity`: the agent produced output with nobody replying, so the row's
// rank moved on its own. Rate-limited at the source (one per minute per session,
// see storage.workbench_sessions_service.touch_session_agent_activity), which is
// why an event that fires on agent output can drive a reconcile at all.
const REORDER_ACTIVITY_EVENTS = new Set([
  'created',
  'restored',
  'user_message',
  'show_event',
  'agent_activity',
]);
// Coalesce bursty background `agent_activity` events per project before issuing
// a listSessions reconcile, avoiding fenced retry storms when multiple agents
// produce output concurrently while still bounding worst-case staleness.
const AGENT_ACTIVITY_RECONCILE_DEBOUNCE_MS = 450;
const AGENT_ACTIVITY_RECONCILE_MAX_WAIT_MS = 1_500;

// Single source of truth for the workbench projects/sessions tree. The desktop
// WorkbenchSidebar (always mounted) and the mobile ProjectsPage (route) both
// consume it, so it's a PROVIDER (one EventSource + one cache) rather than a
// per-consumer hook — mirroring WorkbenchInboxContext, which made the same call
// for the same "sidebar + page both need live SSE data" situation. Owns: load +
// paginate + dedupe sessions, reconnect reconcile (chunked, survives the 200-row
// server clamp), live status/title via SSE, create/rename/archive. Navigation
// stays in consumers — this is mounted outside <RouterProvider>. Unread stays in
// WorkbenchInboxContext (both consumers read it directly).
export const WorkbenchProjectsProvider: React.FC<{ children: ReactNode }> = ({ children }) => {
  const api = useApi();
  const { t } = useTranslation();
  // The write paths here report their own failures through ``apiFetch``; this is
  // for the one refusal that never reaches the network (see ``sendProjectRoute``).
  const { showToast } = useToast();
  // The tree is workbench-only data behind an app-level provider. Nothing under
  // /admin renders a project, so nothing there should pay for the bootstrap —
  // neither on load nor on an SSE reconnect.
  const { active, isActive, activate } = useConsumerActivation();
  const { state: unscopedState, actions: unscoped } = useUnscopedSessions(api);
  const [projects, setProjects] = useState<WorkbenchProject[] | null>(null);
  const [projectsError, setProjectsError] = useState<string | null>(null);
  const [isReorderingProjects, setIsReorderingProjects] = useState(false);
  const pendingProjectOrderRef = useRef<string[] | null>(null);
  const agentActivityReconcileTimersRef = useRef<
    Map<string, { timer: ReturnType<typeof setTimeout>; firstAt: number }>
  >(new Map());
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [sessions, setSessions] = useState<Record<string, ProjectSessionsState>>({});
  const [creating, setCreating] = useState<Set<string>>(new Set());

  // Stale-closure-safe mirrors so the SSE (re)connect reconcile reads the current
  // expanded set + loaded window without re-subscribing the stream on every change.
  // ``projectsRef`` is deliberately NOT assigned on render like the two below:
  // the reads consult it BEFORE issuing a request (see ``canIssueRead``), so it has
  // to be true when a write returns rather than one render later. ``commitProjects``
  // owns it together with the state; nothing else writes either half.
  const projectsRef = useRef<WorkbenchProject[] | null>(null);
  const sessionsRef = useRef<Record<string, ProjectSessionsState>>({});
  // With the topic list on the rows are published by its source, which moves this
  // mirror with every change (``topics.connect`` below), not by this render.
  const [topicsOn, setTopicsOn] = useState(isTopicListOn);
  if (!topicsOn) sessionsRef.current = sessions;
  const { source: topics, shown: shownTopics, draw: drawTopics } = useTopicListStore();
  const inboxStore = useContext(WorkbenchInboxStoreContext);
  // Projects whose topics are on screen by themselves, whether or not they are open in
  // the list (``useTopicList({ place })``), by how many surfaces show them.
  const placesOnScreenRef = useRef(new Map<string, number>());
  const expandedRef = useRef<Set<string>>(new Set());
  expandedRef.current = expanded;
  // Projects with an in-flight session fetch — serialises first-page / load-more /
  // reconcile per project so they can't race or truncate an append.
  const inFlightRef = useRef<Set<string>>(new Set());
  const pendingReconcileRef = useRef<Map<string, number>>(new Map());
  const sessionProjectRef = useRef<Map<string, string>>(new Map());
  const cachedRowRefreshInFlightRef = useRef<Set<string>>(new Set());
  const pendingCachedRowRefreshRef = useRef<Set<string>>(new Set());
  // All reads owned by this provider share one ordering fence. A bootstrap,
  // paginated read, or targeted row read that started before a newer mutation
  // must not commit its snapshot after that mutation is accepted.
  const readOwnershipRef = useRef(createWorkbenchSessionReadOwnership());
  // Initial/manual project fetches and reconnect bootstraps claim the same
  // global resources. Serialize them and retain trailing intents so a later
  // failed recovery cannot invalidate an earlier successful snapshot.
  const bootstrapReadInFlightRef = useRef(false);
  // Whether this document has ever loaded the tree, which is what decides the
  // read a returning consumer takes (see the activation effect below).
  const treeInitialFetched = useRef(false);
  const fetchProjectsPendingRef = useRef<{ cache?: boolean } | null>(null);
  const projectTreePendingRef = useRef(false);
  // The newest default-Agent pick per project, so an earlier write's response can
  // be recognised as already outdated by the time it arrives.
  const latestProjectRouteRef = useRef(new Map<string, ProjectDefaultAgent>());
  // The route each project was last CONFIRMED to hold by the server. It cannot be
  // read off the list below, because that list also carries picks the server has
  // not accepted yet. Two things read it, and both need the same value:
  //
  //  - the compare-and-set token a route write must expect — expecting a pick the
  //    server refused is what turns one rejected write into a deterministic
  //    ``project_agent_conflict`` on the retry;
  //  - where a REJECTED burst puts the row back. That is this ref rather than a
  //    per-burst snapshot because a burst can commit in PARTS: the Agent pick can
  //    land and the effort pick folded in behind it can fail, and rolling back to
  //    where the burst started would then undo a change the server is holding.
  //    Every commit and every read advances this ref, so "the last state the
  //    server confirmed" needs no bookkeeping of its own.
  const confirmedProjectRouteRef = useRef(new Map<string, ProjectDefaultAgent | null>());
  // The projects whose confirmation the server has CONTRADICTED: a
  // ``project_agent_conflict`` is the one failure that says the entry above is
  // wrong, because the token it produced is exactly what the server compared. The
  // route it still holds is unknown until a read answers, so the entry stays (it is
  // also the rollback target, and inventing a route to display would be worse than
  // showing a stale one for a moment) and the doubt is recorded beside it.
  //
  // While a project is in here, ``sendProjectRoute`` refuses to write it at all —
  // read at the one place the token is DERIVED, so it holds for a brand-new burst
  // and not only for a patch already waiting. The alternatives are both wrong
  // rather than merely worse: sending the contradicted token is a request we know
  // the server will refuse, and re-deriving the token from what the conflict (or a
  // fresh read) says is stored turns compare-and-set into last-writer-wins, which
  // is the lost update the token exists to prevent. Cleared wherever the
  // confirmation is re-established — one place, below.
  const contradictedProjectRouteRef = useRef(new Set<string>());
  const fetchProjectsRunnerRef = useRef<(options?: { cache?: boolean }) => void>(() => {});
  const projectTreeRunnerRef = useRef<() => void>(() => {});
  const fetchSessionsRunnerRef = useRef<(projectId: string) => void>(() => {});
  // Local snapshot state. ``paintedSnapshotRef`` names the rows painted from the
  // snapshot that no live bootstrap has replaced yet; the state mirror is what
  // keeps ``projectsLoaded`` false while they are on screen. ``snapshotRetiredRef``
  // is set by the first live bootstrap, or by an authorization change dropping the
  // tree; after either, this document never paints the snapshot again.
  const paintedSnapshotRef = useRef<PaintedProjectsSnapshot | null>(null);
  const [snapshotOnScreen, setSnapshotOnScreen] = useState(false);
  const snapshotRetiredRef = useRef(false);
  // Session windows painted from a project's session snapshot, by project, with
  // the reader they were stored for; a live read of the window replaces them.
  const paintedWindowsRef = useRef(new Map<string, string>());
  // The projects the last live list named, or null before one (and after an
  // authorization change). A stored session page for any other project is stale.
  const liveProjectIdsRef = useRef<Set<string> | null>(null);
  const forgetSessionsOfUnlistedProjects = useCallback(() => {
    const listed = liveProjectIdsRef.current;
    if (!listed) return;
    for (const projectId of cachedSessionProjects()) {
      if (!listed.has(projectId)) forgetProjectSessions(projectId);
    }
  }, []);
  const setPaintedSnapshot = useCallback((next: PaintedProjectsSnapshot | null) => {
    paintedSnapshotRef.current = next;
    setSnapshotOnScreen(next !== null);
  }, []);

  // Expanding a project draws its last stored first page in the same render,
  // while the live read that replaces it is in flight. Only onto a window
  // nothing has loaded, and never an empty page: the empty state is the live
  // answer's to show.
  const paintCachedWindow = useCallback((projectId: string) => {
    if (isTopicListOn()) return topics.paintPlace(projectId);
    const principal = getLocalSnapshotPrincipal();
    const cached = cachedProjectSessions(projectId);
    if (!principal || !cached || cached.sessions.length === 0) return false;
    paintedWindowsRef.current.set(projectId, principal);
    setSessions((prev) => {
      if (prev[projectId]?.sessions != null) return prev;
      return {
        ...prev,
        [projectId]: { sessions: cached.sessions, cursor: cached.next_before_id, loading: false, loadingMore: false, error: false },
      };
    });
    return true;
  }, [topics]);

  // ── The projects the reader left open come back with the list ──────────────
  // The stored set is read once per reader and applied to the first list this
  // tree commits, IN that commit: the painted snapshot or the first live answer,
  // whichever lands first. Both bootstrap reads wait for it before they ask (one
  // local read, well inside the request it precedes), so no live list can commit
  // first and draw a restored project closed for a frame. Until it is applied the
  // open set is not stored either, so the empty set a document starts with cannot
  // overwrite the one the reader left.
  //
  // Only a live list says a project is gone. The painted one can be older than
  // the stored set (a project created just before a reload whose bootstrap
  // failed), so it opens what it holds and leaves the rest ``pending``, still
  // stored, for the live list to open or drop.
  const expansionRef = useRef<{
    principal: string;
    ids: string[] | null;
    read: Promise<string[]>;
    /** Some list has been restored onto; from then on every change is stored. */
    applied: boolean;
    /** Stored ids no list has opened yet; null once a live list has settled them. */
    pending: Set<string> | null;
  } | null>(null);
  // Restored projects with nothing to show yet: they draw their skeleton rows,
  // and whichever bootstrap applied the restore reads what its answer left out.
  const restoredUnloadedRef = useRef(new Set<string>());

  /** The stored set while it is still to be applied for the reader named now. */
  const pendingExpansion = useCallback((): Promise<string[]> | null => {
    const principal = getLocalSnapshotPrincipal();
    if (!principal) return null;
    let entry = expansionRef.current;
    if (!entry || entry.principal !== principal) {
      // The first list waits for this read, so a store that never answers (WebKit
      // has had IndexedDB opens that hang) costs at most this, and restores nothing.
      const read = Promise.race([
        readExpandedProjects(),
        new Promise<string[]>((resolve) => { window.setTimeout(() => resolve([]), EXPANSION_READ_LIMIT_MS); }),
      ]);
      const created: NonNullable<typeof entry> = { principal, ids: null, read, applied: false, pending: null };
      void read.then((ids) => { created.ids = ids; });
      entry = created;
      expansionRef.current = entry;
    }
    return entry.applied && entry.pending === null ? null : entry.read;
  }, []);

  /** The rows of projects opened by something other than a click: the stored ones, or
   *  a skeleton while the read that opened them is out. */
  const drawOpenedRows = useCallback((projectIds: readonly string[]) => {
    const missing = projectIds.filter((projectId) => !sessionsRef.current[projectId]?.sessions);
    const unloaded = missing.filter((projectId) => !paintCachedWindow(projectId));
    // The list's read can be from before the reader was named, and then it did not ask for
    // these: with the topic list on, drawn rows are owed a read of their own like missing
    // ones, until an answer has brought them (``listRead``).
    if (isTopicListOn()) for (const projectId of missing) restoredUnloadedRef.current.add(projectId);
    if (unloaded.length === 0) return;
    for (const projectId of unloaded) restoredUnloadedRef.current.add(projectId);
    if (isTopicListOn()) {
      for (const projectId of unloaded) topics.tell(setGroupFlags(projectId, { loading: true }));
      return;
    }
    setSessions((prev) => {
      const next = { ...prev };
      for (const projectId of unloaded) {
        if (next[projectId]?.sessions == null) next[projectId] = { ...EMPTY_SESSIONS, ...next[projectId], loading: true };
      }
      return next;
    });
  }, [paintCachedWindow, topics]);

  /** Open the stored projects ``listed`` holds, with the rows they had: called in
   *  the same render as the list it is checked against. ``live`` says the list is
   *  the server's, which settles the stored ids it does not hold: they are gone. */
  const restoreExpansion = useCallback((listed: ReadonlySet<string>, { live }: { live: boolean }) => {
    const entry = expansionRef.current;
    if (!entry || entry.ids === null || entry.principal !== getLocalSnapshotPrincipal()) return;
    if (entry.applied && entry.pending === null) return;
    const candidates = entry.pending ?? new Set(entry.ids);
    entry.applied = true;
    const restored = [...candidates].filter(
      (projectId) => (listed.has(projectId) || projectId === UNSCOPED_SESSIONS_KEY) && !expandedRef.current.has(projectId),
    );
    const unmatched = [...candidates].filter(
      (projectId) => !listed.has(projectId) && projectId !== UNSCOPED_SESSIONS_KEY,
    );
    entry.pending = live ? null : new Set(unmatched);
    // What a live list no longer has is dropped from the record too, even with
    // nothing to open.
    if (live && unmatched.length > 0) void rememberExpandedProjects([...expandedRef.current, ...restored]);
    if (restored.length === 0) return;
    expandedRef.current = new Set([...expandedRef.current, ...restored]);
    setExpanded((prev) => new Set([...prev, ...restored]));
    const projectIds = restored.filter((id) => id !== UNSCOPED_SESSIONS_KEY);
    if (projectIds.length > 0) drawOpenedRows(projectIds);
  }, [drawOpenedRows]);

  /** Read the window of each restored project the bootstrap that opened it did
   *  not bring, or could not: a failed read shows its retry, not a skeleton. */
  const loadRestoredWindows = useCallback(() => {
    const owed = [...restoredUnloadedRef.current];
    restoredUnloadedRef.current.clear();
    for (const projectId of owed) {
      if (expandedRef.current.has(projectId) || placesOnScreenRef.current.has(projectId)) fetchSessionsRunnerRef.current(projectId);
    }
  }, []);

  // The list and its mirror move together. The mirror used to be written on render,
  // so after a write that added a project it stayed one render behind — which is why
  // the reads below could only check "does the tree still hold this project?" AFTER
  // their request and discard the response, and why asking beforehand would have
  // dropped the window a just-created project needs. A read cannot decline a request
  // on an answer it can only trust afterwards.
  //
  // ``confirmed`` names the rows THIS commit takes from the server, which is also
  // where the compare-and-set token for a route write comes from. Declared per
  // commit rather than inferred from the list, because a commit can install a
  // server row into a list that still holds another project's optimistic pick —
  // and recording that pick as confirmed is exactly the mistake the token exists
  // to prevent. Omitting it records nothing, so the cost of a future commit
  // forgetting is a stale token (one loud conflict, then a re-read) rather than a
  // wrong one.
  const commitProjects = useCallback(
    (
      next:
        | WorkbenchProject[]
        | null
        | ((prev: WorkbenchProject[] | null) => WorkbenchProject[] | null),
      options?: { confirmed?: ProjectRouteConfirmation[] | null },
    ) => {
      const incoming = typeof next === 'function' ? next(projectsRef.current) : next;
      const requested = incoming && pendingProjectOrderRef.current
        ? orderProjects(incoming, pendingProjectOrderRef.current)
        : incoming;
      // ── The in-flight pick outranks every incoming row ────────────────────
      // A read that STARTS after a pick still answers with what the server held
      // before the PATCH committed, and its read stamp is legitimately current —
      // so the ordering fence cannot refuse it and the highlight would jump back
      // to the old Agent until the PATCH response arrives. The same is true of
      // any other producer of a row (a rename response, a find-or-create upsert,
      // a reconnect reconcile). Applied HERE rather than at each of them: the
      // callers are what keeps growing, the property is one. `confirmed` below is
      // deliberately untouched — a read still records what the server actually
      // holds, which is exactly the compare-and-set token the next write needs.
      const inFlight = latestProjectRouteRef.current;
      const resolved =
        requested && inFlight.size
          ? requested.map((project) =>
              inFlight.has(project.id)
                ? { ...project, default_agent: appliedRoute(inFlight.get(project.id)!) }
                : project,
            )
          : requested;
      projectsRef.current = resolved;
      if (options && 'confirmed' in options) {
        const confirmed = confirmedProjectRouteRef.current;
        const contradicted = contradictedProjectRouteRef.current;
        // Whatever the server just told us about a project's route replaces our
        // doubt about it, so the two move together: this is the only place either
        // is written, which is what keeps "contradicted" from outliving the read
        // that answers it.
        if (options.confirmed === null) {
          confirmed.clear();
          contradicted.clear();
        } else {
          for (const project of options.confirmed ?? []) {
            confirmed.set(project.id, project.default_agent ?? null);
            contradicted.delete(project.id);
          }
        }
      }
      setProjects(resolved);
    },
    [],
  );

  // ── A mutation commits the fields it wrote, never the row it saw ─────────────
  // Every project mutation answers with a snapshot of the row as that request
  // found it, so its authority is scoped to the fields that request changed: a
  // rename's copy of the route can be older than a pick still in flight, and a
  // route response's copy of the name can be older than a rename that has already
  // committed. Installing either whole reinstates state the server has since
  // replaced, with no read scheduled to correct it. Mutations therefore hand over
  // FIELDS — and pass ``fields: null`` when their answer has been superseded and
  // only its confirmation is still worth keeping.
  //
  // ``confirmedRoute`` is the route the server just said it holds, which is where
  // the next write's compare-and-set token comes from. Passed explicitly rather
  // than read out of ``fields``, because an optimistic pick writes that same field
  // with a value the server has not accepted yet.
  const commitProjectFields = useCallback(
    (
      projectId: string,
      fields: Partial<WorkbenchProject> | null,
      options?: { confirmedRoute: ProjectDefaultAgent | null },
    ) => {
      commitProjects(
        (prev) =>
          prev && fields ? prev.map((p) => (p.id === projectId ? { ...p, ...fields } : p)) : prev,
        options ? { confirmed: [{ id: projectId, default_agent: options.confirmedRoute }] } : undefined,
      );
    },
    [commitProjects],
  );

  // ── One question, asked immediately before every read request ────────────────
  // Every read this provider owns commits into a cache, and two things can make
  // that commit impossible or pointless before the response even arrives. There may
  // be no reader: a REVALIDATION is by definition a read the next activation would
  // redo, so with nothing rendering the tree it is dropped (a POPULATING read
  // produces what nothing else will and is exempt by declaration — see
  // ``fetchSessions``). Or there may be no address: an authorization change, an
  // archive, or a document that never loaded the tree leaves the project's window
  // with nowhere to land, which every read already detects by discarding its own
  // response.
  //
  // Both used to be answered somewhere other than the moment of asking — the first
  // at the call sites that triggered a read, the second after the request had
  // already been paid for — and each new trigger or each extra page then had to
  // remember. So it is ONE predicate, evaluated per REQUEST rather than per read: a
  // paging read asks it before every page, and a read that loops to retry asks it
  // again before the retry.
  const projectIsInTree = useCallback(
    (projectId: string) =>
      projectId === ROOT || (projectsRef.current?.some((project) => project.id === projectId) ?? false),
    [],
  );

  const canIssueRead = useCallback(
    (kind: 'revalidation' | 'population', projectId?: string) => {
      if (kind === 'revalidation' && !isActive()) return false;
      // A tree-wide read is its own address: the bootstrap is what CREATES the list
      // a per-project read is checked against.
      return projectId === undefined || projectIsInTree(projectId);
    },
    [isActive, projectIsInTree],
  );

  const flushBootstrapReadIntent = useCallback(() => {
    if (bootstrapReadInFlightRef.current) return;
    const pendingFetch = fetchProjectsPendingRef.current;
    if (pendingFetch) {
      fetchProjectsPendingRef.current = null;
      // ``fetchProjects`` is a POPULATING read and therefore exempt from the gate
      // the reads apply to themselves (see ``fetchSessions``) — a window a write
      // just expanded must not stay empty. A retry queued because a mutation
      // invalidated the read in flight has no such window to fill once the last
      // reader has detached, because activation re-reads unconditionally. So the
      // one read that cannot state demand for itself states it here, where its
      // retry is spent: keeping it would issue a bootstrap on a route that
      // renders no project, and after an authorization change it would repopulate
      // the tree ``discardAuthorizedTree`` just dropped, since invalidating the
      // read in flight is itself what queues the retry.
      if (canIssueRead('revalidation')) {
        fetchProjectsRunnerRef.current(pendingFetch);
        return;
      }
    }
    if (projectTreePendingRef.current) {
      // Ungated on purpose: this retry runs ``reconcileProjectTree``, a
      // revalidation that declines itself while nothing reads the tree — and
      // takes the window-preserving path if demand returned in the meantime.
      projectTreePendingRef.current = false;
      projectTreeRunnerRef.current();
    }
  }, [canIssueRead]);

  const queueFetchProjectsIntent = useCallback((options?: { cache?: boolean }) => {
    const pending = fetchProjectsPendingRef.current;
    fetchProjectsPendingRef.current =
      options?.cache === false || pending?.cache === false
        ? { cache: false }
        : pending ?? options ?? {};
    queueMicrotask(flushBootstrapReadIntent);
  }, [flushBootstrapReadIntent]);

  const queueProjectTreeIntent = useCallback(() => {
    projectTreePendingRef.current = true;
    queueMicrotask(flushBootstrapReadIntent);
  }, [flushBootstrapReadIntent]);

  const acceptSessionMutation = useCallback((projectId?: string | null, sessionId?: string) => {
    const resources = ['projects-bootstrap'];
    if (projectId) resources.push(`project:${projectId}`);
    if (sessionId) resources.push(`project-session:${sessionId}`);
    readOwnershipRef.current.acceptMutation(resources);
  }, []);

  const acceptProjectsMutation = useCallback(() => {
    readOwnershipRef.current.acceptMutation('projects');
  }, []);

  const projectIdForSession = useCallback((sessionId: string): string | null => {
    const known = sessionProjectRef.current.get(sessionId);
    if (known) return known;
    return Object.entries(sessionsRef.current).find(([, state]) =>
      state.sessions?.some((session) => session.id === sessionId),
    )?.[0] ?? null;
  }, []);

  // Whose projects are held, as of the read that brought them; null until a reader is
  // named. Unlike the topics' reader it outlives a sign-out and a turn of the switch,
  // because the projects do.
  const projectsReaderRef = useRef<string | null>(null);
  const forgetProjects = useCallback(() => {
    commitProjects(null, { confirmed: null });
    setPaintedSnapshot(null);
    liveProjectIdsRef.current = null;
    projectsReaderRef.current = null;
    setProjectsError(null);
  }, [commitProjects, setPaintedSnapshot]);

  const applyProjectsSnapshot = useCallback((nextProjects: WorkbenchProject[], reader: string | null) => {
    projectsReaderRef.current = reader;
    const accessibleIds = new Set(nextProjects.map((project) => project.id));
    // A live answer replaces the whole list, painted rows included, and ends the
    // local snapshot's part in this document.
    snapshotRetiredRef.current = true;
    setPaintedSnapshot(null);
    commitProjects(nextProjects, { confirmed: nextProjects });
    // Stored as the server sent it, not as the list now reads: ``commitProjects``
    // lays in-flight route picks and a pending reorder over these rows, and those
    // are not the server's answer. The store tags the record with the reader
    // current now, the one this answer is committed for, and drops the write if
    // the reader changes before it lands. Nothing else writes the snapshot, so no
    // later edit can be stored under a reader that never received it.
    // The topic list stores its own record, with its rows (lib/topicList/snapshot).
    if (!isTopicListOn()) {
      void writeLocalSnapshot(PROJECTS_SNAPSHOT_KEY, PROJECTS_SNAPSHOT_SCHEMA, {
        projects: nextProjects,
      } satisfies ProjectsSnapshot);
    }
    // A project the reader no longer sees takes its stored Sessions with it (and
    // again once the stored pages have loaded, if this list came first).
    liveProjectIdsRef.current = accessibleIds;
    forgetSessionsOfUnlistedProjects();
    for (const projectId of [...paintedWindowsRef.current.keys()]) {
      if (!accessibleIds.has(projectId)) paintedWindowsRef.current.delete(projectId);
    }
    if (isTopicListOn()) topics.tell(keepProjects(nextProjects));
    else setSessions((prev) =>
      Object.fromEntries(
        Object.entries(prev).filter(([projectId]) => accessibleIds.has(projectId)),
      ),
    );
    // The same set when nothing left the list: a new one would store it again.
    // Keep the legacy unscoped-sessions group open state alongside accessible Projects.
    const keepExpandedId = (id: string) => accessibleIds.has(id) || id === UNSCOPED_SESSIONS_KEY;
    expandedRef.current = new Set([...expandedRef.current].filter(keepExpandedId));
    setExpanded((prev) => {
      const kept = [...prev].filter(keepExpandedId);
      return kept.length === prev.size ? prev : new Set(kept);
    });
    restoreExpansion(accessibleIds, { live: true });
    setCreating((prev) => new Set([...prev].filter((projectId) => accessibleIds.has(projectId))));
    for (const projectId of [...pendingReconcileRef.current.keys()]) {
      if (!accessibleIds.has(projectId)) pendingReconcileRef.current.delete(projectId);
    }
  }, [commitProjects, forgetSessionsOfUnlistedProjects, restoreExpansion, setPaintedSnapshot, topics]);

  // A reconnect and an authorization change are not the same kind of signal. A
  // reconnect says "you may have missed events", so deferring it while nothing
  // reads the tree costs nothing — activation re-reads anyway. An authorization
  // change says "what you already hold may no longer be authorized", and that
  // cannot wait for a consumer: the cache outlives the gate, and every recovery
  // path here deliberately PRESERVES what it has (``fetchProjects`` keeps the old
  // list when the read fails), so a tree loaded before the change would render
  // revoked rows on the way back. Dropping it returns this provider to exactly
  // its pre-mount state — which is what every document that never read the tree
  // already has — so the next activation bootstraps as a fresh load.
  const clearAgentActivityReconcileTimer = useCallback((projectId?: string) => {
    const timers = agentActivityReconcileTimersRef.current;
    if (projectId !== undefined) {
      const entry = timers.get(projectId);
      if (entry) {
        clearTimeout(entry.timer);
        timers.delete(projectId);
      }
      return;
    }
    for (const entry of timers.values()) {
      clearTimeout(entry.timer);
    }
    timers.clear();
  }, []);

  useEffect(() => () => clearAgentActivityReconcileTimer(), [clearAgentActivityReconcileTimer]);

  const discardAuthorizedTree = useCallback(() => {
    clearAgentActivityReconcileTimer();
    // Fence the reads already in flight first: a response that left the server
    // before the change must not repopulate the cache we are dropping.
    const cachedProjectIds = new Set([
      ...Object.keys(sessionsRef.current),
      ...(projectsRef.current ?? []).map((project) => project.id),
    ]);
    readOwnershipRef.current.acceptMutation([
      'projects',
      'projects-bootstrap',
      // A read is not the only producer of a cached row: a create commits one
      // too, and it is in flight across exactly the same window. This resource
      // is bumped ONLY here, so an unrelated rename or archive cannot refuse a
      // create that authorization never touched.
      'projects-authorization',
      ...[...cachedProjectIds].map((projectId) => `project:${projectId}`),
      ...[...sessionProjectRef.current.keys()].map((sessionId) => `project-session:${sessionId}`),
    ]);
    commitProjects(null, { confirmed: null });
    // The snapshot was stored under the old authorization: never paint it again.
    snapshotRetiredRef.current = true;
    setPaintedSnapshot(null);
    paintedWindowsRef.current.clear();
    liveProjectIdsRef.current = null;
    topics.discard();
    unscoped.discard();
    sessionsRef.current = {};
    expandedRef.current = new Set();
    restoredUnloadedRef.current.clear();
    // Nothing stored before the change is restored after it, nor stored again,
    // whether a list had opened it yet or not: the stored set is settled as
    // empty, and what the reader opens from here on is stored as usual.
    const expansion = expansionRef.current;
    if (expansion) Object.assign(expansion, { applied: true, pending: null, ids: [] });
    sessionProjectRef.current.clear();
    pendingReconcileRef.current.clear();
    pendingCachedRowRefreshRef.current.clear();
    // Pre-mount state includes "never loaded": the next activation must take the
    // authoritative first-page bootstrap, not a reconcile onto a dropped window.
    treeInitialFetched.current = false;
    setProjectsError(null);
    setSessions({});
    setExpanded(new Set());
    setCreating(new Set());
  }, [clearAgentActivityReconcileTimer, commitProjects, setPaintedSnapshot, topics, unscoped]);

  // ── An outstanding window width is a DEBT, not a queued read ────────────────
  // A foreground restore asks for one row more than is loaded, because the row it
  // restored ranks just past the window. That minimum is the only record of it:
  // every other path sizes a project's window from the rows already cached, so a
  // read carrying the minimum that is then dropped — by the demand gate, by a
  // navigation, by a mutation — takes the restored row with it, and no later
  // revalidation puts it back.
  //
  // So the minimum is cleared by the commit that SATISFIES it, never by the attempt
  // that carries it, and every read that sizes a window takes its target from
  // ``windowTarget``. A refused request leaves the debt outstanding, which is what
  // makes the next activation rebuild the width the restore asked for instead of
  // the width the cache happens to hold.
  //
  // That makes it a LEVEL, so it is also the wrong thing for the reconcile loop to
  // re-enter on: it says work is owed, never that another attempt could pay it, and
  // a read that keeps failing would keep re-reading the same unpayable debt. The
  // loop re-enters on the ordering fence instead — see the tail of ``reconcileSessions``.
  const queueReconcile = useCallback((projectId: string, minCount = 0) => {
    const pending = pendingReconcileRef.current.get(projectId) ?? 0;
    pendingReconcileRef.current.set(projectId, Math.max(pending, minCount));
  }, []);

  const windowTarget = useCallback(
    (projectId: string) =>
      Math.max(
        sessionsRef.current[projectId]?.sessions?.length ?? 0,
        pendingReconcileRef.current.get(projectId) ?? 0,
      ),
    [],
  );

  // Only a read that sized itself to the debt may settle it. ``fetchSessions``
  // deliberately does not: it pages, it does not widen, so the reconcile it hands
  // the project to afterwards is what pays.
  const settlePendingReconcile = useCallback(
    (projectId: string, committedCount: number, exhausted: boolean) => {
      const pending = pendingReconcileRef.current.get(projectId);
      if (pending === undefined) return;
      // A wider minimum queued while this read was in flight is a different debt,
      // and it outlives a window that was already sized for the smaller one.
      if (exhausted || pending <= committedCount) pendingReconcileRef.current.delete(projectId);
    },
    [],
  );

  const acceptProjectRows = useCallback(
    (read: WorkbenchSessionReadStamp, projectId: string, rows: WorkbenchSession[]) => {
      for (const session of rows) {
        readOwnershipRef.current.claimRead(read, `project-session:${session.id}`);
        sessionProjectRef.current.set(session.id, projectId);
      }
    },
    [],
  );

  const applyBootstrapSessions = useCallback((
    read: WorkbenchSessionReadStamp,
    pages: Record<string, { sessions: WorkbenchSession[]; next_before_id: string | null } | undefined>,
  ) => {
    for (const [projectId, page] of Object.entries(pages)) {
      if (!page) continue;
      acceptProjectRows(read, projectId, page.sessions);
      paintedWindowsRef.current.delete(projectId);
      restoredUnloadedRef.current.delete(projectId);
      rememberProjectSessions(projectId, firstPageOf(page.sessions, page.next_before_id));
    }
    setSessions((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const [projectId, page] of Object.entries(pages)) {
        if (!page) continue;
        next[projectId] = {
          sessions: page.sessions,
          cursor: page.next_before_id,
          loading: false,
          loadingMore: false,
          error: false,
        };
        changed = true;
      }
      return changed ? next : prev;
    });
  }, [acceptProjectRows]);

  const fetchProjects = useCallback(async (options?: { cache?: boolean }) => {
    if (isTopicListOn()) return topics.readList();
    if (bootstrapReadInFlightRef.current) {
      queueFetchProjectsIntent(options);
      return;
    }
    bootstrapReadInFlightRef.current = true;
    const reader = getLocalSnapshotPrincipal();
    // The list this read commits opens what the reader left open, so it waits for
    // that set (see ``restoreExpansion``).
    const restoring = pendingExpansion();
    const stored = restoring ? await restoring : [];
    const read = readOwnershipRef.current.beginRead(['projects', 'projects-bootstrap']);
    const retryAfterMutation = () => {
      if (readOwnershipRef.current.isCurrent(read, ['projects', 'projects-bootstrap'])) return;
      // Upgrade any already-pending cached fetch to the authoritative retry.
      queueFetchProjectsIntent({ cache: false });
    };
    // The first live list brings the first page of every open project with it, in
    // the same round trip: one restored, or one opened on the painted snapshot. A
    // later list leaves the windows alone, since a bootstrap page REPLACES one.
    const open = liveProjectIdsRef.current === null
      ? [...new Set([...expandedRef.current, ...stored])].filter((id) => id !== UNSCOPED_SESSIONS_KEY)
      : [];
    try {
      const result = await api.getWorkbenchProjectsBootstrap(open.length > 0
        ? { cache: options?.cache, projectIds: open, status: 'active', limit: SESSIONS_PAGE_SIZE }
        : { cache: options?.cache });
      const projectsCurrent = readOwnershipRef.current.isCurrent(read, 'projects');
      if (projectsCurrent) applyProjectsSnapshot(result.projects, reader);
      if (!readOwnershipRef.current.isCurrent(read, 'projects-bootstrap')) {
        retryAfterMutation();
        return;
      }
      const pages = Object.fromEntries(
        Object.entries(result.sessions ?? {}).filter(([projectId]) =>
          readOwnershipRef.current.isCurrent(read, ['projects-bootstrap', `project:${projectId}`]),
        ),
      );
      applyBootstrapSessions(read, pages);
      if (!projectsCurrent) {
        retryAfterMutation();
        return;
      }
      setProjectsError(null);
    } catch (err) {
      // On 401/403 refusal drop revoked projects and sessions immediately; on transient
      // failures keep any list we had and surface the error with retry.
      if (readOwnershipRef.current.isCurrent(read, ['projects', 'projects-bootstrap'])) {
        if (isAuthorizationRefusal(err)) discardAuthorizedTree();
        setProjectsError(errorMessage(err) ?? String(err));
      } else {
        retryAfterMutation();
      }
    } finally {
      bootstrapReadInFlightRef.current = false;
      loadRestoredWindows();
      flushBootstrapReadIntent();
    }
  }, [api, applyBootstrapSessions, applyProjectsSnapshot, discardAuthorizedTree, flushBootstrapReadIntent, loadRestoredWindows, pendingExpansion, queueFetchProjectsIntent, topics]);

  // (Re)connect reconcile: rebuild a project's ALREADY-paged-in window (not just
  // page 1) so a transient SSE reconnect / controller restart doesn't truncate an
  // expanded project back to the first page. Pages in chunks because the server
  // clamps the limit to 200 — a single large request would silently truncate
  // windows >200 rows. Silent (no loading flag) so visible rows don't flicker.
  const reconcileSessions = useCallback(
    async (projectId: string, opts?: { minCount?: number }) => {
      // The topic list is patched exactly by what happened, and reads by itself what
      // it cannot know (lib/topicList/source).
      if (isTopicListOn()) return;
      // The demand gate belongs to the READS, not to the events that trigger them.
      // Guarding the paths this provider happened to know about — activation, a
      // reconnect, a queued retry — left every other trigger of a request-backed
      // revalidation to remember it, and there are more triggers than guards:
      // session activity, a pin re-order, a status or turn-end row refresh, a
      // trailing reconcile from a failed bootstrap. Stated at the read it becomes a
      // property of the read instead, and a long-lived admin tab stops paging in a
      // window it never shows. This read asks it per REQUEST (``canIssueRead``,
      // below) rather than on the way in, because it is a LOOP: an entry gate that
      // has already passed keeps rebuilding a multi-page window across the
      // navigation that removed its last reader.
      // Only the width is carried here. Whether the in-flight read must run again
      // is the fence's answer, not this guard's: every trigger that can arrive
      // mid-read accepts its mutation first (``acceptSessionMutation`` fences
      // ``project:<id>``), so the read in flight is already stale and its own tail
      // re-enters. A second record of that decision would be a second owner.
      if (inFlightRef.current.has(projectId)) {
        clearAgentActivityReconcileTimer(projectId);
        queueReconcile(projectId, opts?.minCount ?? 0);
        return;
      }
      // Recorded before the first request, so a gate refusal on page one loses the
      // width no more than a refusal between pages does.
      if (opts?.minCount) queueReconcile(projectId, opts.minCount);
      while (true) {
        const targetCount = windowTarget(projectId);
        if (targetCount === 0) return; // nothing loaded to reconcile
        clearAgentActivityReconcileTimer(projectId);
        inFlightRef.current.add(projectId);
        const read = readOwnershipRef.current.beginRead(`project:${projectId}`);
        let stale = false;
        try {
          const acc: WorkbenchSession[] = [];
          const seen = new Set<string>();
          let before: string | undefined;
          let nextBeforeId: string | null = null;
          do {
            // Both loops pass through here: the next page of this window, and the
            // fresh read the outer retry starts after a mutation refused this one.
            if (!canIssueRead('revalidation', projectId)) return;
            const pageLimit = Math.min(
              RECONNECT_SESSIONS_PAGE_SIZE,
              Math.max(SESSIONS_PAGE_SIZE, targetCount - acc.length),
            );
            const res = await api.listSessions({
              projectId,
              status: 'active',
              limit: pageLimit,
              beforeId: before,
              cache: false,
            });
            if (!projectIsInTree(projectId)) return;
            if (!readOwnershipRef.current.isCurrent(read, `project:${projectId}`)) {
              stale = true;
              break;
            }
            for (const s of res.sessions) {
              if (!seen.has(s.id)) {
                seen.add(s.id);
                acc.push(s);
              }
            }
            nextBeforeId = res.next_before_id;
            before = res.next_before_id ?? undefined;
          } while (before && acc.length < targetCount);
          if (!stale && readOwnershipRef.current.isCurrent(read, `project:${projectId}`)) {
            acceptProjectRows(read, projectId, acc);
            paintedWindowsRef.current.delete(projectId);
            rememberProjectSessions(projectId, firstPageOf(acc, nextBeforeId));
            setSessions((prev) => ({
              ...prev,
              [projectId]: { sessions: acc, cursor: nextBeforeId, loading: false, loadingMore: false, error: false },
            }));
            settlePendingReconcile(projectId, acc.length, nextBeforeId === null);
          }
        } catch {
          stale = !readOwnershipRef.current.isCurrent(read, `project:${projectId}`);
          /* keep the current window on a current failed reconcile */
        } finally {
          inFlightRef.current.delete(projectId);
        }
        // Re-enter on evidence THIS pass produced, and nothing else: a mutation
        // arrived that its response can no longer describe. A failed request is not
        // that evidence — it says the attempt could not be made, so retrying it here
        // is an unbounded retry of whatever just failed. The width it could not pay
        // stays outstanding for the next activation or event to pay instead, which
        // is exactly what a debt is for. Testing the debt here is what would spin.
        if (!stale) return;
        // Carry the width forward as the debt itself: ``setSessions`` has not
        // rendered yet, so the next pass cannot read it back off the cache.
        queueReconcile(projectId, targetCount);
      }
    },
    [acceptProjectRows, api, canIssueRead, clearAgentActivityReconcileTimer, projectIsInTree, queueReconcile, settlePendingReconcile, windowTarget],
  );

  const scheduleAgentActivityReconcile = useCallback(
    (projectId: string) => {
      // An in-flight reconcile or fetchSessions pass for this project has
      // already been fenced by `acceptSessionMutation` and will re-enter on
      // its own; avoid arming an orphaned trailing timer behind it.
      if (inFlightRef.current.has(projectId)) {
        clearAgentActivityReconcileTimer(projectId);
        queueReconcile(projectId, 0);
        return;
      }
      const timers = agentActivityReconcileTimersRef.current;
      const now = Date.now();
      const existing = timers.get(projectId);
      const firstAt = existing?.firstAt ?? now;
      if (existing) clearTimeout(existing.timer);
      const remainingMax = Math.max(0, AGENT_ACTIVITY_RECONCILE_MAX_WAIT_MS - (now - firstAt));
      const delay = Math.min(AGENT_ACTIVITY_RECONCILE_DEBOUNCE_MS, remainingMax);
      const timer = setTimeout(() => {
        timers.delete(projectId);
        void reconcileSessions(projectId, { minCount: 0 });
      }, delay);
      timers.set(projectId, { timer, firstAt });
    },
    [clearAgentActivityReconcileTimer, queueReconcile, reconcileSessions],
  );

  const reconcileProjectTree = useCallback(async function reconcileProjectTree() {
    clearAgentActivityReconcileTimer();
    if (isTopicListOn()) return isActive() ? topics.readList() : undefined;
    // Revalidation: dropped while nothing reads the tree (see ``reconcileSessions``).
    // Also a loop — one bootstrap per window-size group — so the question is asked
    // before each of them rather than once on the way in.
    if (bootstrapReadInFlightRef.current) {
      queueProjectTreeIntent();
      return;
    }
    bootstrapReadInFlightRef.current = true;
    const reader = getLocalSnapshotPrincipal();
    const restoring = pendingExpansion();
    if (restoring) await restoring;
    const retryAfterInvalidation = (read: WorkbenchSessionReadStamp) => {
      if (readOwnershipRef.current.isCurrent(read, ['projects', 'projects-bootstrap'])) return;
      queueProjectTreeIntent();
    };
    const bootstrapGroups = new Map<number, string[]>();
    const largeProjectIds: string[] = [];
    for (const [projectId, state] of Object.entries(sessionsRef.current)) {
      if (!state || state.sessions === null) continue;
      // The width to rebuild is the cached one, or the wider one an undelivered
      // restore is still owed — this is where a debt the demand gate declined to
      // pay while nothing read the tree is finally honoured.
      const loadedCount = windowTarget(projectId);
      if (inFlightRef.current.has(projectId)) {
        queueReconcile(projectId, loadedCount);
        continue;
      }
      if (loadedCount > RECONNECT_SESSIONS_PAGE_SIZE) {
        largeProjectIds.push(projectId);
        continue;
      }
      const limit = Math.max(SESSIONS_PAGE_SIZE, Math.min(RECONNECT_SESSIONS_PAGE_SIZE, loadedCount || SESSIONS_PAGE_SIZE));
      const group = bootstrapGroups.get(limit) ?? [];
      group.push(projectId);
      bootstrapGroups.set(limit, group);
    }
    const read = readOwnershipRef.current.beginRead(['projects', 'projects-bootstrap']);
    try {
      const groups = Array.from(bootstrapGroups.entries());
      if (groups.length === 0) {
        if (!canIssueRead('revalidation')) return;
        const result = await api.getWorkbenchProjectsBootstrap({ cache: false });
        if (readOwnershipRef.current.isCurrent(read, 'projects')) applyProjectsSnapshot(result.projects, reader);
      } else {
        let nextProjects: WorkbenchProject[] | null = null;
        const pages: Record<string, { sessions: WorkbenchSession[]; next_before_id: string | null }> = {};
        for (const [limit, projectIds] of groups) {
          // A window-size group per request: leaving the workbench between two of
          // them stops the rest, rather than finishing a rebuild nobody reads.
          if (!canIssueRead('revalidation')) return;
          const result = await api.getWorkbenchProjectsBootstrap({
            projectIds,
            status: 'active',
            limit,
            cache: false,
          });
          if (!readOwnershipRef.current.isCurrent(read, 'projects-bootstrap')) {
            retryAfterInvalidation(read);
            return;
          }
          nextProjects = result.projects;
          for (const [projectId, page] of Object.entries(result.sessions ?? {})) {
            const currentCount = sessionsRef.current[projectId]?.sessions?.length ?? 0;
            if (
              page &&
              !inFlightRef.current.has(projectId) &&
              currentCount <= limit &&
              readOwnershipRef.current.isCurrent(read, ['projects-bootstrap', `project:${projectId}`])
            ) {
              pages[projectId] = page;
            } else {
              queueReconcile(projectId, currentCount);
            }
          }
        }
        if (readOwnershipRef.current.isCurrent(read, 'projects') && nextProjects) {
          applyProjectsSnapshot(nextProjects, reader);
        }
        const currentPages = Object.fromEntries(
          Object.entries(pages).filter(([projectId]) =>
            readOwnershipRef.current.isCurrent(read, ['projects-bootstrap', `project:${projectId}`]),
          ),
        );
        applyBootstrapSessions(read, currentPages);
        for (const [projectId, page] of Object.entries(currentPages)) {
          settlePendingReconcile(projectId, page.sessions.length, page.next_before_id === null);
        }
      }
      if (!readOwnershipRef.current.isCurrent(read, ['projects', 'projects-bootstrap'])) {
        retryAfterInvalidation(read);
        return;
      }
      if (readOwnershipRef.current.isCurrent(read, 'projects')) setProjectsError(null);
      for (const projectId of largeProjectIds) {
        void reconcileSessions(projectId);
      }
    } catch (err) {
      if (!readOwnershipRef.current.isCurrent(read, ['projects', 'projects-bootstrap'])) {
        retryAfterInvalidation(read);
        return;
      }
      if (isAuthorizationRefusal(err)) {
        discardAuthorizedTree();
        setProjectsError(errorMessage(err) ?? String(err));
        return;
      }
      if (readOwnershipRef.current.isCurrent(read, 'projects')) setProjectsError(errorMessage(err) ?? String(err));
      const projectIds = [...bootstrapGroups.values()].flat();
      for (const projectId of [...projectIds, ...largeProjectIds]) {
        void reconcileSessions(projectId);
      }
    } finally {
      bootstrapReadInFlightRef.current = false;
      loadRestoredWindows();
      flushBootstrapReadIntent();
    }
  }, [api, applyBootstrapSessions, applyProjectsSnapshot, canIssueRead, clearAgentActivityReconcileTimer, discardAuthorizedTree, flushBootstrapReadIntent, isActive, loadRestoredWindows, pendingExpansion, queueProjectTreeIntent, queueReconcile, reconcileSessions, settlePendingReconcile, topics, windowTarget]);

  useLayoutEffect(() => topics.connect({
    api: () => api,
    hasReader: isActive,
    openProjects: async () => {
      // The first list waits for the projects the reader left open, as the bootstrap does.
      const stored = await (pendingExpansion() ?? []);
      return [...new Set([...expandedRef.current, ...placesOnScreenRef.current.keys(), ...stored])]
        .filter((id) => id !== UNSCOPED_SESSIONS_KEY);
    },
    isOpen: (projectId) => expandedRef.current.has(projectId) || placesOnScreenRef.current.has(projectId),
    unreadKnown: () => inboxStore?.getSnapshot().unreadLoaded === true,
    inTree: projectIsInTree,
    projects: {
      begin: () => readOwnershipRef.current.beginRead('projects'),
      accept: (stamp, listed) => {
        if (!readOwnershipRef.current.isCurrent(stamp as WorkbenchSessionReadStamp, 'projects')) return false;
        applyProjectsSnapshot(listed, getLocalSnapshotPrincipal());
        return true;
      },
    },
    listRead: (error) => {
      setProjectsError(error);
      // What the answer brought is not owed any more; after a failure the list's own
      // retry reads everything.
      for (const projectId of [...restoredUnloadedRef.current]) {
        const { sessions: rows, painted } = topics.state().groups[projectId] ?? {};
        if (error !== null || (rows && !painted)) restoredUnloadedRef.current.delete(projectId);
      }
      loadRestoredWindows();
    },
    refused: announceExperimentsChanged,
    publish: (state, moves) => {
      sessionsRef.current = state.groups;
      drawTopics(state, moves);
    },
  }));

  fetchProjectsRunnerRef.current = (options) => void fetchProjects(options);
  projectTreeRunnerRef.current = () => void reconcileProjectTree();

  // Bootstrap on the first active consumer rather than on mount, and revalidate
  // whenever the tree goes from unread to read again — the same contract as
  // ``ShowPagesInventoryStore.activate()``. WHICH read that is depends on what is
  // already cached, because ``applyBootstrapSessions`` REPLACES each project's
  // window with page one: a user who paged past the first eight sessions, stepped
  // onto an admin route (detaching the last reader) and came back would watch
  // those rows disappear and have to page through them again.
  // ``reconcileProjectTree`` is the window-preserving read, and it is already the
  // resumption path for the other signal that can arrive at a loaded tree — a
  // reconnect — so a returning consumer takes it too. The first-page bootstrap is
  // reserved for a tree that has none of this to preserve.
  //
  // One owner for that choice, because activation is not the only caller: an
  // authorization change re-reads for an active consumer too, and it drops the
  // window first — so "which read" has to be answered from the cache as it is at
  // that moment, not from which event asked.
  const readTreeForActiveConsumer = useCallback(() => {
    if (!treeInitialFetched.current) {
      treeInitialFetched.current = true;
      void fetchProjects();
      return;
    }
    void reconcileProjectTree();
  }, [fetchProjects, reconcileProjectTree]);

  useEffect(() => {
    if (!active) return;
    readTreeForActiveConsumer();
  }, [active, readTreeForActiveConsumer]);

  // ── The switch turns over in an open page ───────────────────────────────────
  // The two lists have different rows, so what was read for one is not shown as the
  // other: the rows go, the projects and which of them are open stay, and the list
  // is read the other way, if it was being read at all. The reads still out are
  // fenced, on either side.
  const topicsOnRef = useRef(topicsOn);
  useLayoutEffect(() => {
    const turnOver = () => {
      const on = isTopicListOn();
      if (on === topicsOnRef.current) return;
      topicsOnRef.current = on;
      setTopicsOn(on);
      const read = treeInitialFetched.current;
      const open = [...expandedRef.current];
      acceptProjectsMutation();
      acceptSessionMutation();
      for (const projectId of Object.keys(sessionsRef.current)) acceptSessionMutation(projectId);
      topics.discard();
      unscoped.onSwitchChanged(on);
      sessionsRef.current = {};
      setSessions({});
      paintedWindowsRef.current.clear();
      restoredUnloadedRef.current.clear();
      pendingReconcileRef.current.clear();
      sessionProjectRef.current.clear();
      clearAgentActivityReconcileTimer();
      // The next list brings the open projects' rows with it, as the first one does.
      liveProjectIdsRef.current = null;
      // Projects kept from another reader, or from before anyone is named, are not drawn
      // as this list's.
      if (on && projectsReaderRef.current !== null && projectsReaderRef.current !== getLocalSnapshotPrincipal()) forgetProjects();
      treeInitialFetched.current = false;
      if (!read || !isActive()) return;
      drawOpenedRows(open.filter((id) => id !== UNSCOPED_SESSIONS_KEY));
      readTreeForActiveConsumer();
    };
    turnOver();
    return subscribeTopicListSwitch(turnOver);
  }, [acceptProjectsMutation, acceptSessionMutation, clearAgentActivityReconcileTimer, drawOpenedRows, forgetProjects, isActive, readTreeForActiveConsumer, topics, unscoped]);

  // Paint the last known list while the first live bootstrap is in flight. Only
  // for a document that reads the tree (the same demand that starts the
  // bootstrap), only onto an empty list, and only until a live answer lands, so
  // it never overwrites live data. A route pick made on a painted row still
  // derives its compare-and-set token from server confirmations alone: the paint
  // records none.
  //
  // The reader can change under a painted list: a cold start can replay one
  // reader's session and its check confirm another. The painted rows are then
  // the other reader's, so they go the moment a different reader is named,
  // before any live answer.
  const seedSnapshotRef = useRef<(principal: string | null) => void>(() => {});
  useEffect(() => {
    let cancelled = false;
    const dropPainted = () => {
      const painted = paintedSnapshotRef.current;
      if (!painted) return;
      setPaintedSnapshot(null);
      // Back to the empty, still-loading list unless a live write added rows.
      commitProjects((prev) => {
        const kept = prev?.filter((project) => !painted.ids.has(project.id)) ?? [];
        return kept.length > 0 ? kept : null;
      });
    };
    // Session windows painted for another reader go too, back to a window the
    // live read in flight (if any) will fill.
    const dropPaintedWindows = (principal: string) => {
      const others = [...paintedWindowsRef.current].filter(([, owner]) => owner !== principal).map(([id]) => id);
      if (others.length === 0) return;
      for (const projectId of others) paintedWindowsRef.current.delete(projectId);
      setSessions((prev) => {
        const next = { ...prev };
        for (const projectId of others) {
          if (!prev[projectId]) continue;
          next[projectId] = { ...EMPTY_SESSIONS, loading: inFlightRef.current.has(projectId) };
        }
        return next;
      });
    };
    const seed = async (principal: string | null) => {
      // The session snapshots load into memory now, so expanding a project can
      // draw its cached rows in the same render.
      const on = isTopicListOn();
      const hydrated = principal && isActive() && !on
        ? hydrateProjectSessionSnapshots().then(forgetSessionsOfUnlistedProjects)
        : null;
      if (!principal || !isActive()) return;
      const restoring = pendingExpansion();
      if (snapshotRetiredRef.current && !restoring) return;
      const [snapshot, stored, storedTopics] = await Promise.all([
        snapshotRetiredRef.current || on
          ? null
          : readLocalSnapshot(PROJECTS_SNAPSHOT_KEY, PROJECTS_SNAPSHOT_SCHEMA, parseProjectsSnapshot),
        restoring ?? [],
        on && !snapshotRetiredRef.current ? readStoredTopicList() : null,
      ]);
      // A restored project draws its stored rows in the same render as the list.
      if (stored.length > 0 && hydrated) await hydrated;
      if (cancelled || getLocalSnapshotPrincipal() !== principal || on !== isTopicListOn()) return;
      const storedAny = !!storedTopics && (storedTopics.projects.length > 0 || storedTopics.pages[ROOT].rows.length > 0);
      if (storedTopics && (storedAny || projectsRef.current !== null)) topics.paint(storedTopics, principal);
      if (projectsRef.current !== null) {
        // A live list is on screen already, because the reader was named after it
        // landed: what they left open opens on it.
        if (restoring && liveProjectIdsRef.current) {
          restoreExpansion(liveProjectIdsRef.current, { live: true });
          loadRestoredWindows();
        }
        return;
      }
      const painted = snapshot?.projects ?? storedTopics?.projects;
      if (!painted || snapshotRetiredRef.current) return;
      // An empty list stays unpainted: the empty state is the live answer's to show.
      // Topics in no project are not an empty list.
      if (painted.length === 0 && !storedAny) return;
      const listed = new Set(painted.map((project) => project.id));
      setPaintedSnapshot({ principal, ids: listed });
      projectsReaderRef.current = principal;
      commitProjects(painted);
      restoreExpansion(listed, { live: false });
      // A bootstrap in flight asked for these windows and reads what it left out
      // when it settles; one that settled already (a failure can beat the paint)
      // left that to this.
      if (!bootstrapReadInFlightRef.current && !topics.isReading()) loadRestoredWindows();
    };
    seedSnapshotRef.current = (principal) => void seed(principal);
    const unsubscribe = subscribeLocalSnapshotPrincipal((principal) => {
      const painted = paintedSnapshotRef.current;
      if (principal && painted && principal !== painted.principal) dropPainted();
      if (principal) dropPaintedWindows(principal);
      // The projects another reader left open are not this reader's to see open.
      const expansion = expansionRef.current;
      if (principal && expansion && expansion.principal !== principal) {
        expansionRef.current = null;
        restoredUnloadedRef.current.clear();
        expandedRef.current = new Set();
        setExpanded(new Set());
      }
      if (!isTopicListOn() && principal && projectsReaderRef.current !== null && projectsReaderRef.current !== principal) {
        unscoped.discard();
        if (unscoped.isActive()) void unscoped.refresh({ forceFirstPage: true });
      }
      // Another reader's topics go as well, with their projects, live ones included.
      // Then the new reader's list is read: last, so that it asks for nothing of theirs.
      if (isTopicListOn() && principal) {
        const otherTopics = topics.dropForReader(principal);
        const otherProjects = projectsReaderRef.current !== null && projectsReaderRef.current !== principal;
        if (otherTopics || otherProjects) {
          forgetProjects();
          if (isActive()) void topics.readList();
        }
      }
      if (principal) projectsReaderRef.current ??= principal;
      void seed(principal);
    });
    return () => {
      cancelled = true;
      seedSnapshotRef.current = () => {};
      unsubscribe();
    };
  }, [commitProjects, forgetProjects, forgetSessionsOfUnlistedProjects, isActive, loadRestoredWindows, pendingExpansion, restoreExpansion, setPaintedSnapshot, topics, unscoped]);

  // Every change to what is open is stored at once, so a reload cannot lose a
  // toggle: an expand, a collapse, a project a new Session opened, or one that
  // left the list. Never before the stored set is applied (``restoreExpansion``),
  // and with the stored ids no live list has settled yet.
  useEffect(() => {
    const expansion = expansionRef.current;
    if (!expansion?.applied || expansion.principal !== getLocalSnapshotPrincipal()) return;
    void rememberExpandedProjects(new Set([...expanded, ...(expansion.pending ?? [])]));
  }, [expanded]);

  useEffect(() => {
    if (active) seedSnapshotRef.current(getLocalSnapshotPrincipal());
  }, [active]);

  // ── A write reaches the rows of whichever list is on ─────────────────────────
  // The topic list keeps what a write's answer does not carry (sentence, time), and
  // applies the write again to the answers of reads that were already out.
  const patchSession = useCallback(
    (sessionId: string, patch: (session: WorkbenchSession) => WorkbenchSession, reorder = false) => {
      if (isTopicListOn()) {
        topics.change(patchTopic(sessionId, (row) => {
          const patched = patch(row);
          // Where it stands is the move's to say: this answer can be from before one.
          return patched === row ? row : topicRowFrom({ ...patched, project_id: row.project_id, scope_id: row.scope_id }, row);
        }));
        return;
      }
      setSessions((prev) => patchSessionRow(prev, sessionId, patch, reorder));
      unscoped.patchRow(sessionId, patch, reorder);
    },
    [topics, unscoped],
  );

  const refreshCachedSessionRow = useCallback(async function refreshCachedSessionRow(sessionId: string) {
    // Revalidation: dropped while nothing reads the tree (see ``reconcileSessions``).
    // The binding this refreshes gates an action on a row nobody is rendering, and
    // the reconcile on the next activation re-reads the row anyway. Asked inside the
    // loop, because another event landing mid-flight makes this read go round again.
    if (cachedRowRefreshInFlightRef.current.has(sessionId)) {
      pendingCachedRowRefreshRef.current.add(sessionId);
      return;
    }
    cachedRowRefreshInFlightRef.current.add(sessionId);
    try {
      while (true) {
        pendingCachedRowRefreshRef.current.delete(sessionId);
        const projectId = Object.entries(sessionsRef.current).find(([, state]) =>
          state.sessions?.some((session) => session.id === sessionId && !session.native_session_id),
        )?.[0];
        if (!projectId) return;
        if (!canIssueRead('revalidation', projectId)) return;
        const resource = `project-session:${sessionId}`;
        const read = readOwnershipRef.current.beginRead(resource);
        const asked = topics.now();
        let stale = false;
        try {
          const updated = await api.getSession(sessionId, { cache: false });
          stale = !readOwnershipRef.current.isCurrent(read, resource) || topics.hasNewer(sessionId, asked);
          if (!stale) {
            sessionProjectRef.current.set(updated.id, projectId);
            patchSession(sessionId, () => updated);
            return;
          }
        } catch {
          stale = !readOwnershipRef.current.isCurrent(read, resource);
          if (!stale && !pendingCachedRowRefreshRef.current.has(sessionId)) return;
          /* current best-effort failures are recovered by reconnect reconcile */
        }
        if (!stale && !pendingCachedRowRefreshRef.current.has(sessionId)) return;
      }
    } finally {
      cachedRowRefreshInFlightRef.current.delete(sessionId);
      if (pendingCachedRowRefreshRef.current.delete(sessionId)) {
        queueMicrotask(() => void refreshCachedSessionRow(sessionId));
      }
    }
  }, [api, canIssueRead, patchSession, topics]);

  // Load the first page (append=false) or the next page (append=true) of a
  // project's sessions, with dedupe + per-project serialisation.
  //
  // Deliberately NOT demand-gated, unlike the reconciles above: this read POPULATES
  // a window, so nothing else will produce what it fetches. Its readers reach it
  // only while they render the tree (``toggleExpanded`` / ``loadMore`` /
  // ``reloadSessions``), and its remaining callers are writes that just created a
  // session or a project and expanded it — dropping those would leave the group the
  // user opened rendering empty until they collapsed it, which is a worse trade than
  // the one request. Same for ``fetchProjects``: the authoritative first load, whose
  // only droppable path is the queued retry ``flushBootstrapReadIntent`` already gates.
  //
  // Exempt from the DEMAND half only. A populating read still has to have somewhere
  // to land, and this one already knows the answer — the membership check below
  // discards every response that arrives for a project the tree does not hold. A
  // cold /chat/:id visit that forks a session reaches this with a tree it never
  // loaded, so that request was paid for and thrown away; asking first is the same
  // question, one round-trip earlier.
  const fetchSessions = useCallback(
    async function fetchSessions(projectId: string, opts?: { append?: boolean; cache?: boolean }) {
      if (isTopicListOn()) return topics.readPlace(projectId, { more: opts?.append });
      // A painted window is not a page the server answered: paging on from its
      // cursor would merge the next live page into cached rows. Read the first
      // page instead, which replaces them.
      const append = (opts?.append ?? false) && !paintedWindowsRef.current.has(projectId);
      if (append && !sessionsRef.current[projectId]?.cursor) return; // nothing more to load
      if (!canIssueRead('population', projectId)) return;
      if (inFlightRef.current.has(projectId)) return; // serialise per project
      inFlightRef.current.add(projectId);
      setSessions((prev) => {
        const cur = prev[projectId] ?? EMPTY_SESSIONS;
        return {
          ...prev,
          [projectId]: append ? { ...cur, loadingMore: true } : { ...cur, loading: true, error: false },
        };
      });
      const beforeId = append ? sessionsRef.current[projectId]?.cursor ?? undefined : undefined;
      const read = readOwnershipRef.current.beginRead(`project:${projectId}`);
      let retryAfterInvalidation = false;
      try {
        const res = await api.listSessions({
          projectId,
          status: 'active',
          limit: SESSIONS_PAGE_SIZE,
          beforeId,
          ...(opts?.cache === false ? { cache: false } : {}),
        });
        if (!projectIsInTree(projectId)) return;
        const currentRead = readOwnershipRef.current.isCurrent(read, `project:${projectId}`);
        retryAfterInvalidation = !currentRead && readOwnershipRef.current.isLatestRead(read);
        if (currentRead) {
          acceptProjectRows(read, projectId, res.sessions);
          if (!append) {
            paintedWindowsRef.current.delete(projectId);
            rememberProjectSessions(projectId, { sessions: res.sessions, next_before_id: res.next_before_id });
          }
        }
        setSessions((prev) => {
          const cur = prev[projectId] ?? EMPTY_SESSIONS;
          if (!currentRead) {
            return {
              ...prev,
              [projectId]: append ? { ...cur, loadingMore: false } : { ...cur, loading: false },
            };
          }
          const existing = append ? cur.sessions ?? [] : [];
          // Cursor pages can overlap if a row's last_active_at shifts between
          // fetches (the cursor is just a row id resolved against current
          // activity); drop ids we already hold so rows never duplicate.
          const seen = new Set(existing.map((s) => s.id));
          const merged = [...existing, ...res.sessions.filter((s) => !seen.has(s.id))];
          return {
            ...prev,
            [projectId]: { sessions: merged, cursor: res.next_before_id, loading: false, loadingMore: false, error: false },
          };
        });
      } catch (err) {
        const currentRead = readOwnershipRef.current.isCurrent(read, `project:${projectId}`);
        retryAfterInvalidation = !currentRead && readOwnershipRef.current.isLatestRead(read);
        const refused = isAuthorizationRefusal(err);
        setSessions((prev) => {
          const cur = prev[projectId] ?? EMPTY_SESSIONS;
          if (!readOwnershipRef.current.isLatestRead(read)) return prev;
          if (!currentRead) {
            return append
              ? { ...prev, [projectId]: { ...cur, loadingMore: false } }
              : { ...prev, [projectId]: { ...cur, loading: false } };
          }
          if (refused) {
            return {
              ...prev,
              [projectId]: { sessions: null, cursor: null, loading: false, loadingMore: false, error: true },
            };
          }
          // Load-more failure: keep the list + cursor so the button stays usable.
          // First-page failure: flag error and leave `sessions` as-is (null on initial
          // failure, or the previously loaded rows on refresh failure) so no surface
          // mistakes a failed read for "no conversations yet".
          return append
            ? { ...prev, [projectId]: { ...cur, loadingMore: false } }
            : { ...prev, [projectId]: { ...cur, loading: false, error: true } };
        });
      } finally {
        inFlightRef.current.delete(projectId);
        if (retryAfterInvalidation) {
          queueMicrotask(() => {
            // The retry a refused response queues is a REVALIDATION wearing this
            // read's name: with no reader left there is no window to keep filled,
            // because activation re-reads unconditionally. Same asymmetry, and the
            // same place it is spent, as ``flushBootstrapReadIntent``.
            if (!canIssueRead('revalidation', projectId)) return;
            if (!inFlightRef.current.has(projectId)) void fetchSessions(projectId, { ...opts, cache: false });
          });
        } else if (pendingReconcileRef.current.has(projectId)) {
          // The debt stays in the map either way; the reconcile reads it back
          // through ``windowTarget`` instead of being handed a copy.
          void reconcileSessions(projectId);
        }
      }
    },
    [acceptProjectRows, api, canIssueRead, projectIsInTree, reconcileSessions, topics],
  );
  useEffect(() => {
    fetchSessionsRunnerRef.current = (projectId) => void fetchSessions(projectId);
  }, [fetchSessions]);

  // Keep the tree live: patch a row's status dot / title from SSE, and refetch
  // projects + every loaded project's window when the stream (re)opens (the
  // crash-recovery reset that runs server-side during a drop has no subscriber to
  // broadcast to, so listSessions is the authoritative source on reconnect).
  useEffect(() => {
    const disconnect = api.connectWorkbenchEvents({
      // A reconnect only has a tree to recover when one was being read; while no
      // consumer reads it, activation is what fetches a fresh one. That is the
      // read's own rule now (``reconcileSessions``), so this handler — like every
      // other trigger below — states the intent and lets the read decide.
      onConnected: () => {
        topics.reconnected();
        unscoped.onReconnected();
        void reconcileProjectTree();
      },
      onProjectsChanged: () => {
        acceptProjectsMutation();
        if (isActive()) void fetchProjects({ cache: false });
      },
      // An authorization change is invalidation rather than revalidation, and the
      // two answer different questions. Demand decides whether a replacement READ
      // is worth issuing; it never decides whether the cache the change voided is
      // dropped. Putting the drop in the no-consumer branch reads as "nothing is
      // watching, so let it go" when the actual reason is that these rows may no
      // longer be authorized — so with a consumer the tree merely revalidated, and
      // ``fetchProjects`` deliberately KEEPS the old list when a read fails.
      // Revoked projects would stay on screen for as long as the replacement took,
      // and indefinitely if it never landed. Drop at the edge, then re-read only
      // for a consumer — which, the window having gone with the cache, is the
      // authoritative first load rather than a reconcile of nothing.
      onAuthorizationChanged: () => {
        discardAuthorizedTree();
        if (isActive()) readTreeForActiveConsumer();
        if (!isTopicListOn() && unscoped.isActive()) void unscoped.refresh({ forceFirstPage: true });
      },
      onSessionActivity: (data) => {
        if (isTopicListOn()) {
          // A row read on its own (``refreshCachedSessionRow``) is from before this.
          acceptSessionMutation(null, data.session_id);
          topics.onActivity(data);
          return;
        }
        const projectId =
          projectsRef.current?.find((project) => project.scope_id === data.scope_id)?.id ??
          (typeof data.project_id === 'string' && data.project_id ? data.project_id : null) ??
          projectIdForSession(data.session_id);
        unscoped.onActivity(data);
        if (projectId) sessionProjectRef.current.set(data.session_id, projectId);
        acceptSessionMutation(projectId, data.session_id);
        // Archived or hidden: the stored first page that lists it is out of date
        // for every reader, so it goes, rather than paint the Session again.
        if (sessionActivityInboxAction(data) === 'drop') forgetProjectSessionsListing(data.session_id, projectId);
        if (data.event === 'archived' || data.event === 'deleted') {
          sessionProjectRef.current.delete(data.session_id);
          // Terminal archive or empty-topic discard (here or in another tab) — drop the row live.
          setSessions((prev) => removeSessionRow(prev, data.session_id));
          return;
        }
        if (data.event === 'updated') {
          const hasTitle = Object.prototype.hasOwnProperty.call(data, 'title');
          const hasPinned = typeof data.pinned === 'boolean';
          if (!hasTitle && !hasPinned) return;
          const nextTitle = data.title ?? null;
          setSessions((prev) =>
            patchSessionRow(
              prev,
              data.session_id,
              (session) => {
                const titleChanged = hasTitle && session.title !== nextTitle;
                const pinnedChanged = hasPinned && session.pinned !== data.pinned;
                if (!titleChanged && !pinnedChanged) return session;
                return {
                  ...session,
                  ...(titleChanged ? { title: nextTitle } : {}),
                  ...(pinnedChanged ? { pinned: data.pinned as boolean } : {}),
                };
              },
              hasPinned,
            ),
          );
          if (hasPinned) {
            if (projectId) {
              const loaded = sessionsRef.current[projectId]?.sessions?.length ?? 0;
              void reconcileSessions(projectId, { minCount: loaded });
            }
          }
          return;
        }
        if (!REORDER_ACTIVITY_EVENTS.has(data.event)) return;
        if (!projectId) return;
        // Grow the window ONLY for a synthesized foreground-restore (`data.restored`,
        // set by visibilityActivityEvents on Undo): reconcile one past the loaded
        // page so a restored row ranked just past it returns (a flat minCount 1 stops
        // at the first page → Undo looks broken). A real backend `created` (a new
        // session, never marked) keeps the original minCount 1 — otherwise repeated
        // local create/fork, which already prepend the row before this event fires,
        // would inflate the window by one each time (Codex r3). See createdReconcileMinCount.
        if (data.event === 'agent_activity') {
          scheduleAgentActivityReconcile(projectId);
          return;
        }
        const loaded = sessionsRef.current[projectId]?.sessions?.length ?? 0;
        const minCount =
          data.event === 'created' || data.event === 'restored'
            ? createdReconcileMinCount(data.event === 'restored' || !!data.restored, loaded)
            : 0;
        void reconcileSessions(projectId, { minCount });
      },
      onSessionStatus: ({ session_id, agent_status }) => {
        acceptSessionMutation(projectIdForSession(session_id), session_id);
        patchSession(session_id, (s) => (s.agent_status === agent_status ? s : { ...s, agent_status }));
        if (agent_status !== 'running') void refreshCachedSessionRow(session_id);
      },
      onTurnEnd: ({ session_id }) => {
        acceptSessionMutation(projectIdForSession(session_id), session_id);
        // The first turn can bind the native_session_id server-side, but the
        // status event only carries the dot state. Refresh the cached row so
        // actions gated on native binding, such as Fork session, unlock without
        // waiting for a full sidebar reload.
        void refreshCachedSessionRow(session_id);
      },
      onInboxSessionUpdated: (row) => {
        if (isTopicListOn()) topics.onInboxRow(row);
      },
      onInboxUnreadChanged: (data) => {
        if (isTopicListOn()) topics.onUnread(data);
      },
    });
    return disconnect;
  }, [
    acceptSessionMutation,
    acceptProjectsMutation,
    api,
    discardAuthorizedTree,
    isActive,
    fetchProjects,
    patchSession,
    projectIdForSession,
    readTreeForActiveConsumer,
    reconcileProjectTree,
    reconcileSessions,
    refreshCachedSessionRow,
    scheduleAgentActivityReconcile,
    topics,
    unscoped,
  ]);

  const toggleExpanded = useCallback(
    (projectId: string) => {
      const willExpand = !expandedRef.current.has(projectId);
      setExpanded((prev) => {
        const next = new Set(prev);
        if (willExpand) next.add(projectId);
        else next.delete(projectId);
        return next;
      });
      if (projectId === UNSCOPED_SESSIONS_KEY) {
        if (willExpand && !isTopicListOn()) unscoped.ensureLoaded();
        return;
      }
      if (willExpand) {
        // Fetch the first page if never loaded or the last load failed (a healthy
        // loaded project keeps the pages the user already paged in).
        const state = sessionsRef.current[projectId];
        if (!state || state.sessions === null) paintCachedWindow(projectId);
        if (!state || state.sessions === null || state.error || state.stale) void fetchSessions(projectId);
      }
    },
    [fetchSessions, paintCachedWindow, unscoped],
  );

  const showPlace = useCallback((projectId: string) => {
    const onScreen = placesOnScreenRef.current;
    const state = sessionsRef.current[projectId];
    const current = onScreen.has(projectId) || expandedRef.current.has(projectId);
    onScreen.set(projectId, (onScreen.get(projectId) ?? 0) + 1);
    if (!current || !state?.sessions) {
      if (!state?.sessions) drawOpenedRows([projectId]);
      // Before the list is there this is refused, and the list brings the rows or, if
      // it was asked for already, has them read when it lands (``listRead``).
      if (!state?.sessions || state.error || state.stale) void fetchSessions(projectId);
    }
    return () => {
      const left = (onScreen.get(projectId) ?? 1) - 1;
      if (left > 0) onScreen.set(projectId, left);
      else onScreen.delete(projectId);
    };
  }, [drawOpenedRows, fetchSessions]);

  // ── A project the server no longer has leaves the tree at once ─────────────
  // Archiving it here, or learning from a refused write that it was archived or
  // deleted elsewhere. The reads in flight still describe the project, so they
  // are fenced first and cannot put the row back. A painted snapshot still holds
  // it too, so once a painted row is known to be gone this document stops
  // painting the snapshot, and a painted list it empties goes back to loading
  // rather than to the empty state, which is the live answer's to show.
  const dropProject = useCallback(
    (projectId: string) => {
      clearAgentActivityReconcileTimer(projectId);
      acceptProjectsMutation();
      acceptSessionMutation(projectId);
      forgetProjectSessions(projectId);
      paintedWindowsRef.current.delete(projectId);
      const painted = paintedSnapshotRef.current !== null;
      if (painted) snapshotRetiredRef.current = true;
      commitProjects((prev) => {
        if (!prev) return prev;
        const next = prev.filter((p) => p.id !== projectId);
        return painted && next.length === 0 ? null : next;
      });
      if (isTopicListOn()) topics.change(keepProjects(projectsRef.current ?? []));
      setExpanded((prev) => {
        if (!prev.has(projectId)) return prev;
        const next = new Set(prev);
        next.delete(projectId);
        return next;
      });
    },
    [acceptProjectsMutation, acceptSessionMutation, clearAgentActivityReconcileTimer, commitProjects, topics],
  );

  // A session this document just created or forked goes to the top of its project's
  // rows; with the topic list on also to the root's, and it is read once more there
  // for what a create does not answer.
  const prependSession = useCallback((projectId: string, session: WorkbenchSession) => {
    if (isTopicListOn()) {
      topics.created(session);
      return;
    }
    setSessions((prev) => {
      const cur = prev[projectId] ?? EMPTY_SESSIONS;
      const rows = cur.sessions ?? [];
      return {
        ...prev,
        [projectId]: {
          ...cur,
          sessions: orderProjectSessions([session, ...rows.filter((s) => s.id !== session.id)]),
        },
      };
    });
  }, [topics]);

  const createSessionForProject = useCallback(
    async (projectId: string | null, overrides?: Partial<WorkbenchSessionCreate>): Promise<WorkbenchSession | null> => {
      if (projectId === null) {
        // In no Project: no bucket of this tree to place it in. The one list has a
        // place for it, its root.
        const write = readOwnershipRef.current.beginRead('projects-authorization');
        try {
          const session = await api.createSession({ ...overrides, project_id: null });
          // Another reader's list by now: the topic exists, and is not painted into it.
          if (!readOwnershipRef.current.isMutationCurrent(write, 'projects-authorization')) return session;
          acceptSessionMutation(null, session.id);
          if (isTopicListOn()) topics.created(session);
          else unscoped.scheduleRefresh();
          return session;
        } catch (err) {
          console.error('[workbench] create session failed', err);
          if (isRootChatStartError(err)) throw err;
          return null;
        }
      }
      setCreating((prev) => new Set(prev).add(projectId));
      // Whether this project's list is already cached. If not, we must NOT seed a
      // partial cache: toggleExpanded treats any loaded entry as "already loaded"
      // and would never fetch the project's existing sessions, hiding them.
      const alreadyLoaded = sessionsRef.current[projectId]?.sessions != null;
      try {
        // No overrides → omit agent fields so the server defers to the default Agent.
        const session = await api.createSession({ project_id: projectId, ...overrides });
        sessionProjectRef.current.set(session.id, projectId);
        acceptSessionMutation(projectId, session.id);
        if (alreadyLoaded) prependSession(projectId, session);
        setExpanded((prev) => {
          if (prev.has(projectId)) return prev;
          const next = new Set(prev);
          next.add(projectId);
          return next;
        });
        if (!alreadyLoaded) void fetchSessions(projectId); // load the full list incl. the new one
        return session;
      } catch (err) {
        // The row outlived its project: painted from the snapshot, or a live row
        // whose archive this document missed. The API layer already showed the
        // localized reason, so the only thing left is to stop offering the row
        // and let a live read bring the list in line. No navigation: null.
        if (isProjectGoneError(err)) {
          dropProject(projectId);
          void fetchProjects({ cache: false });
        }
        console.error('[workbench] create session failed', err);
        return null;
      } finally {
        setCreating((prev) => {
          const next = new Set(prev);
          next.delete(projectId);
          return next;
        });
      }
    },
    [acceptSessionMutation, api, dropProject, fetchProjects, fetchSessions, prependSession, topics, unscoped],
  );

  const renameProject = useCallback(
    async (projectId: string, name: string) => {
      try {
        const updated = await api.updateProject(projectId, { display_name: name });
        acceptProjectsMutation();
        // Only the field this request changed (see ``commitProjectFields``), and no
        // confirmation: a rename is not route truth, and recording its copy of the
        // route would hand the compare-and-set token a route the server may have
        // replaced since — making the user's next pick a deterministic
        // ``project_agent_conflict``.
        commitProjectFields(projectId, { display_name: updated.display_name });
      } catch (err) {
        console.error('[workbench] rename project failed', err);
      }
    },
    [acceptProjectsMutation, api, commitProjectFields],
  );

  const updateProjectDescription = useCallback(
    async (projectId: string, description: string) => {
      try {
        const updated = await api.updateProject(projectId, { description });
        acceptProjectsMutation();
        commitProjectFields(projectId, { description: updated.description });
      } catch (err) {
        console.error('[workbench] update project description failed', err);
      }
    },
    [acceptProjectsMutation, api, commitProjectFields],
  );
  const forkingRef = useRef(new Set<string>());
  const forkSession = useCallback(
    async (projectId: string | null, sessionId: string): Promise<WorkbenchSession | null> => {
      // One copy at a time: the menu that asked may be gone, so it cannot say that one is on its way.
      if (forkingRef.current.has(sessionId)) return null;
      forkingRef.current.add(sessionId);
      // A standalone session (no project-bound scope, so `project_id: null`) has no
      // bucket in this tree. The fork itself is session-keyed, so it still runs —
      // only the cache placement below is skipped, otherwise "fork" would silently
      // do nothing for every session outside a project (Codex).
      const alreadyLoaded = projectId != null && sessionsRef.current[projectId]?.sessions != null;
      try {
        const session = await api.forkSession(sessionId);
        if (projectId) sessionProjectRef.current.set(session.id, projectId);
        acceptSessionMutation(projectId, session.id);
        if (projectId == null) {
          if (isTopicListOn()) topics.created(session);
          return session;
        }
        if (alreadyLoaded) prependSession(projectId, session);
        setExpanded((prev) => {
          if (prev.has(projectId)) return prev;
          const next = new Set(prev);
          next.add(projectId);
          return next;
        });
        if (!alreadyLoaded) void fetchSessions(projectId);
        return session;
      } catch (err) {
        console.error('[workbench] fork session failed', err);
        return null;
      } finally {
        forkingRef.current.delete(sessionId);
      }
    },
    [acceptSessionMutation, api, fetchSessions, prependSession, topics],
  );

  const sendProjectRoute = useCallback(
    async (route: ProjectDefaultAgent, projectId: string): Promise<boolean> => {
      // The compare-and-set token is derived HERE, at send time, from the last
      // route the server confirmed — never from the cache, which is showing the
      // pick this very request is trying to install. That is what keeps a
      // rejected pick from poisoning the next one: expecting the route the server
      // refused would make every retry a deterministic conflict.
      //
      // And if that confirmation has been contradicted, no token can be derived at
      // all, so the write does not go out: the server has told us our token is
      // wrong, and it is the only party that can say what the right one is. Refused
      // here rather than at the writer's admission of a waiting patch, because this
      // is the single line every project-route write passes through — a pick made
      // after the burst ended reaches exactly the same answer. The user is told the
      // same thing the 409 says, since a click that silently reverts is the lag this
      // whole path exists to remove; the toast layer collapses the repeat when this
      // is the same incident's second pick.
      if (contradictedProjectRouteRef.current.has(projectId)) {
        showToast(t('errors.project_agent_conflict'), 'error');
        return false;
      }
      const expectedAgentId = confirmedProjectRouteRef.current.get(projectId)?.agent_id ?? null;
      try {
        // Always send the full 5-field route: a complete set is coherent whether
        // the user picked an agent (all set) or cleared it (all null → default
        // dropped).
        const updated = await api.updateProject(projectId, {
          agent_id: route.agent_id,
          expected_agent_id: expectedAgentId,
          agent_name: route.agent_name,
          agent_variant: route.agent_variant,
          model: route.model,
          reasoning_effort: route.reasoning_effort,
        });
        acceptProjectsMutation();
        // Only the newest pick's response is still the truth: a pick made while
        // this request was in flight is already on screen, and installing this
        // answer would drag the row back to the route the user clicked past — the
        // lag this optimistic path exists to remove. The response is still
        // recorded as confirmed, because the server did take it: that is what the
        // follow-up write must expect to find.
        const superseded = route !== latestProjectRouteRef.current.get(projectId);
        // The route the server derived — the picker composes a pick with no backend,
        // because only the server knows which backend an Agent belongs to.
        const serverRoute = updated.default_agent ?? null;
        // Nothing is left for the overlay to protect once THIS pick is the newest
        // one, and leaving it up would re-apply the backend-less optimistic route on
        // top of the route the server derived: the cache would keep a route the
        // server never sent until an unrelated refresh, and a picker that has lost
        // the Agent list could no longer tell which model or effort options to offer.
        if (!superseded) latestProjectRouteRef.current.delete(projectId);
        commitProjectFields(projectId, superseded ? null : { default_agent: serverRoute }, {
          confirmedRoute: serverRoute,
        });
        return true;
      } catch (err) {
        // A conflict is the server saying the token above was wrong, so it is the
        // one failure that invalidates the confirmation the NEXT send would derive
        // its token from. Record the doubt where the confirmation lives; nothing
        // built on it stands on its own until a read answers.
        if (isProjectAgentConflictError(err)) contradictedProjectRouteRef.current.add(projectId);
        // apiFetch already surfaced the toast; the settle re-read below is what
        // puts the optimistic row back to what the server actually holds.
        console.error('[workbench] set project default agent failed', err);
        return false;
      }
    },
    [acceptProjectsMutation, api, commitProjectFields, showToast, t],
  );

  const { write: writeProjectRoute, isSaving: isSavingDefaultAgent } = useCoalescedWrite<ProjectDefaultAgent>(
    'project-route',
    sendProjectRoute,
    {
      // Asked as the relation it is, not asserted for this owner: a pick overwrites
      // every field the refused one wrote, because ``sendProjectRoute`` composes the
      // full 5-field route either way — so a refusal says nothing about the pick
      // waiting behind it, and dropping it would discard the user's newest choice
      // for nothing. Should a route payload ever narrow to the field the user
      // touched (as the session picker's does), the same answer covers it without
      // this line changing. The one precondition a pick does NOT carry — the
      // compare-and-set token — is enforced where it is derived, above.
      standsAlone: overwritesRefusedFields,
      onSettled: useCallback(
        (projectId: string, committed: boolean) => {
          latestProjectRouteRef.current.delete(projectId);
          if (committed) return;
          // A rejected pick lives only in this cache, so the rollback is local:
          // put back the last route the server CONFIRMED. Synchronous and complete
          // on its own — the previous revision awaited a whole-tree re-read
          // instead, which is a read this provider may only be able to QUEUE
          // (``fetchProjects`` records a trailing intent when one is already in
          // flight), so the refused route stayed on screen after the indicator had
          // gone. The confirmation, not a snapshot of where the burst started: a
          // burst that committed its Agent pick and then had an effort pick refused
          // must keep the Agent the server took.
          const confirmed = confirmedProjectRouteRef.current;
          if (confirmed.has(projectId)) {
            commitProjectFields(projectId, { default_agent: confirmed.get(projectId) ?? null });
          }
          // Still re-read, unawaited: the confirmation is what the server told THIS
          // document, and a compare-and-set conflict means someone else has moved
          // the route since — only a read can say to what. The revert above is
          // already on screen, so nothing waits for it, and a pick made meanwhile
          // fences it through ``acceptProjectsMutation``.
          void fetchProjects({ cache: false });
        },
        [commitProjectFields, fetchProjects],
      ),
    },
  );

  const setProjectDefaultAgent = useCallback(
    (projectId: string, route: ProjectDefaultAgent) => {
      // The picker highlight is CONTROLLED by this cache, so the pick lands here
      // within the click and the request follows behind it. `acceptProjectsMutation`
      // stops a projects read that is already in flight from re-installing the
      // pre-pick route on top of it.
      acceptProjectsMutation();
      latestProjectRouteRef.current.set(projectId, route);
      // Through the commit path, not ``setProjects``: the ref it keeps in step is
      // what every read and reconcile of this cache addresses, so an optimistic row
      // written past it would be invisible to them and lost on the next commit.
      commitProjectFields(projectId, { default_agent: appliedRoute(route) });
      // Nothing to record for a rollback: the settle above restores the last
      // CONFIRMED route, which every commit and read already maintains.
      writeProjectRoute(projectId, route);
    },
    [acceptProjectsMutation, commitProjectFields, writeProjectRoute],
  );

  const archiveProject = useCallback(
    async (projectId: string) => {
      try {
        await api.archiveProject(projectId);
        dropProject(projectId);
      } catch (err) {
        console.error('[workbench] archive project failed', err);
      }
    },
    [api, dropProject],
  );

  const renameSession = useCallback(
    async (projectId: string | null, sessionId: string, title: string) => {
      // Empty string clears to "untitled" server-side. Patch from the REST
      // response so the row updates even if the session.activity SSE drops; the
      // broadcast then reconciles the same value. Throws on failure (caller's
      // inline editor catches it) so a failed rename leaves the old title.
      const updated = await api.updateSession(sessionId, { title });
      acceptSessionMutation(projectId, sessionId);
      patchSession(sessionId, (s) => ({ ...s, title: updated.title }));
    },
    [acceptSessionMutation, api, patchSession],
  );

  const setSessionPinned = useCallback(
    async (projectId: string | null, sessionId: string, pinned: boolean) => {
      const updated = await api.updateSession(sessionId, { pinned });
      acceptSessionMutation(projectId, sessionId);
      // Session-keyed: patches whatever project holds the row (none, for a
      // standalone session). Only the pinned-first re-order needs a project.
      // A row of the topic list takes the pin alone: the rest of this answer can be older
      // than what the stream has told meanwhile.
      patchSession(sessionId, (s) => (isTopicListOn() ? { ...s, pinned: updated.pinned } : updated), true);
      if (projectId == null) {
        if (!isTopicListOn()) unscoped.scheduleRefresh();
        return;
      }
      const loaded = sessionsRef.current[projectId]?.sessions?.length ?? 0;
      void reconcileSessions(projectId, { minCount: loaded });
    },
    [acceptSessionMutation, api, patchSession, reconcileSessions, unscoped],
  );

  const archiveSession = useCallback(
    async (projectId: string | null, sessionId: string): Promise<WorkbenchSession | void> => {
      // Archive is terminal — the API reclaims bound tasks/watches/runs server-side.
      // Drop the row from the tree on success; throw so the caller's dialog can react.
      const archived = await api.archiveSession(sessionId);
      acceptSessionMutation(projectId, sessionId);
      sessionProjectRef.current.delete(sessionId);
      forgetProjectSessionsListing(sessionId, projectId);
      if (isTopicListOn()) {
        topics.onActivity({ session_id: sessionId, scope_id: null, event: 'archived' });
        return archived;
      }
      if (projectId == null) {
        unscoped.removeRow(sessionId);
        unscoped.scheduleRefresh();
        return archived;
      }
      setSessions((prev) => {
        const state = prev[projectId];
        if (!state?.sessions) return prev;
        return {
          ...prev,
          [projectId]: { ...state, sessions: state.sessions.filter((s) => s.id !== sessionId) },
        };
      });
      return archived;
    },
    [acceptSessionMutation, api, topics, unscoped],
  );

  const upsertProject = useCallback(
    (project: WorkbenchProject) => {
      acceptProjectsMutation();
      // create_project is find-or-create by path: opening a tracked folder returns
      // the existing project, refreshed. Keep its slot, append new rows, expand.
      // The route this snapshot carries can be older than a pick still in flight;
      // defending that is ``commitProjects``' job now, not this call site's. Only
      // the CONFIRMATION stays here: this is a mutation response, so it may not
      // record a token for a route whose write has not answered yet.
      const routeInFlight = latestProjectRouteRef.current.has(project.id);
      commitProjects(
        (prev) => prev?.some((p) => p.id === project.id)
          ? prev.map((p) => p.id === project.id ? project : p)
          : [...(prev ?? []), project],
        routeInFlight ? undefined : { confirmed: [project] },
      );
      setExpanded((prev) => {
        const next = new Set(prev);
        next.add(project.id);
        return next;
      });
      // New / restored project → load its real list; an already-open one keeps its
      // paged-in window instead of being truncated to the first page.
      const state = sessionsRef.current[project.id];
      if (!state || state.sessions === null || state.error) void fetchSessions(project.id);
    },
    [acceptProjectsMutation, commitProjects, fetchSessions],
  );

  // ── A write is the OTHER producer of a cached row ───────────────────────────
  // ``discardAuthorizedTree`` fences the reads in flight, because a read is how
  // rows normally arrive. But a create carries a row too, over the same await,
  // and it was issued under the gate that just changed — so leaving the commit
  // at the call site put the one path that can SEED a dropped tree outside the
  // fence: the response lands, `prev` is null, and `[project]` re-creates the
  // cache from an authorization the document no longer has.
  //
  // Owning the request here is what makes the stamp unforgeable by a caller: the
  // epoch is taken before the request leaves and spent before the commit, and no
  // call site can hold a row without one. `null` is not a failure — the project
  // was created — it means this document must not paint it.
  const createProject = useCallback(
    async (payload: { folder_path: string; display_name?: string }): Promise<WorkbenchProject | null> => {
      const write = readOwnershipRef.current.beginRead('projects-authorization');
      const project = await api.createProject(payload);
      if (!readOwnershipRef.current.isMutationCurrent(write, 'projects-authorization')) return null;
      const alreadyVisible = projectsRef.current?.some((p) => p.id === project.id);
      upsertProject(project);
      // A restored project may have a saved slot outside the currently visible
      // list. Reopening a visible project already has the right slot locally.
      if (!alreadyVisible) void fetchProjects({ cache: false });
      return project;
    },
    [api, upsertProject, fetchProjects],
  );

  const reorderProjects = useCallback(async (order: string[], expectedOrder: string[]) => {
    if (pendingProjectOrderRef.current || order.every((id, index) => id === expectedOrder[index])) return;
    const write = readOwnershipRef.current.beginRead('projects-authorization');
    pendingProjectOrderRef.current = order;
    setIsReorderingProjects(true);
    acceptProjectsMutation();
    commitProjects((prev) => prev);
    try {
      const result = await api.reorderProjects(order, expectedOrder);
      if (!readOwnershipRef.current.isMutationCurrent(write, 'projects-authorization')) return;
      pendingProjectOrderRef.current = null;
      acceptProjectsMutation();
      // A reorder owns positions only. A concurrent rename/route save owns its
      // fields, even if this response was captured before that save completed.
      commitProjects((prev) => prev && orderProjects(prev, result.projects.map((p) => p.id)));
    } catch {
      pendingProjectOrderRef.current = null;
      if (readOwnershipRef.current.isMutationCurrent(write, 'projects-authorization')) {
        commitProjects((prev) => prev && orderProjects(prev, expectedOrder));
      }
      // The shared API layer reports the failure; re-read also resolves an
      // ambiguous transport failure where the server may have saved the move.
    } finally {
      pendingProjectOrderRef.current = null;
      setIsReorderingProjects(false);
      void fetchProjects({ cache: false });
    }
  }, [acceptProjectsMutation, api, commitProjects, fetchProjects]);

  // The topic list is drawn with the moves still under way laid over it.
  const rowsShown: Record<string, ProjectSessionsState> = topicsOn ? shownTopics.groups : sessions;
  const sessionsOf = useCallback(
    (projectId: string) => {
      if (projectId === UNSCOPED_SESSIONS_KEY) return topicsOn ? EMPTY_SESSIONS : unscopedState;
      return rowsShown[projectId] ?? EMPTY_SESSIONS;
    },
    [rowsShown, topicsOn, unscopedState],
  );
  const isExpanded = useCallback((projectId: string) => expanded.has(projectId), [expanded]);
  const creatingSession = useCallback((projectId: string) => creating.has(projectId), [creating]);
  const loadMore = useCallback(
    (projectId: string) => {
      if (projectId === UNSCOPED_SESSIONS_KEY) {
        unscoped.loadMore();
        return;
      }
      void fetchSessions(projectId, { append: true });
    },
    [fetchSessions, unscoped],
  );
  const reloadSessions = useCallback(
    (projectId: string) => {
      if (projectId === UNSCOPED_SESSIONS_KEY) {
        void unscoped.refresh();
        return;
      }
      void fetchSessions(projectId);
    },
    [fetchSessions, unscoped],
  );

  // Rows painted from the snapshot are not the server's answer: anything that
  // treats the list as loaded waits for a live one.
  const projectsLoaded = projects !== null && !snapshotOnScreen;

  const actionsValue = useMemo<WorkbenchProjectsActions>(
    () => ({
      createSessionForProject,
      forkSession,
      renameProject,
      updateProjectDescription,
      reorderProjects,
      isReorderingProjects,
      setProjectDefaultAgent,
      isSavingDefaultAgent,
      archiveProject,
      renameSession,
      setSessionPinned,
      archiveSession,
      createProject,
    }),
    [
      createSessionForProject,
      forkSession,
      renameProject,
      updateProjectDescription,
      reorderProjects,
      isReorderingProjects,
      setProjectDefaultAgent,
      isSavingDefaultAgent,
      archiveProject,
      renameSession,
      setSessionPinned,
      archiveSession,
      createProject,
    ],
  );

  const value = useMemo<WorkbenchProjectsTree>(
    () => ({
      projects,
      projectsLoaded,
      projectsError,
      refreshProjects: fetchProjects,
      activate,
      activateUnscoped: unscoped.activate,
      sessionsOf,
      expanded,
      isExpanded,
      toggleExpanded,
      loadMore,
      reloadSessions,
      creatingSession,
      ...actionsValue,
    }),
    [
      projects,
      projectsLoaded,
      projectsError,
      fetchProjects,
      activate,
      unscoped.activate,
      sessionsOf,
      expanded,
      isExpanded,
      toggleExpanded,
      loadMore,
      reloadSessions,
      creatingSession,
      actionsValue,
    ],
  );

  const topicList = useMemo<TopicListStore>(() => {
    if (!topicsOn) return NO_TOPIC_LIST;
    return {
      projects,
      projectsLoaded,
      projectsError,
      group: (place) => {
        const { sessions: rows, total, cursor, loading, loadingMore, error } = shownTopics.groups[keyOf(place)] ?? EMPTY_SESSIONS;
        return {
          rows: rows as TopicRowData[] | null,
          total: total ?? rows?.length ?? 0,
          hasMore: cursor !== null,
          loading,
          loadingMore,
          error,
        };
      },
      isOpen: isExpanded,
      toggle: toggleExpanded,
      loadMore: (place) => void topics.readPlace(keyOf(place), { more: true }),
      reload: (place) => void (place === null ? topics.readList() : topics.readPlace(place)),
      move: topics.move,
      search: topics.search,
      activate,
      show: showPlace,
    };
  }, [activate, isExpanded, projects, projectsError, projectsLoaded, showPlace, shownTopics, toggleExpanded, topics, topicsOn]);

  const topicListSearch = useMemo<TopicSearchFn>(
    () => (topicsOn ? topics.search : NO_TOPIC_SEARCH),
    [topics, topicsOn],
  );

  const valueRef = useLatestRef(value);
  useLayoutEffect(() => {
    valueRef.current = value;
  }, [value, valueRef]);
  const getSnapshot = useCallback(() => valueRef.current, [valueRef]);

  return (
    <WorkbenchProjectsActionsContext.Provider value={actionsValue}>
      <WorkbenchProjectsSnapshotContext.Provider value={getSnapshot}>
        <WorkbenchProjectsContext.Provider value={value}>
          <TopicListSearchContext.Provider value={topicListSearch}>
            <TopicListContext.Provider value={topicList}>
              <TopicUnreadProvider list={topicsOn ? shownTopics : null}>{children}</TopicUnreadProvider>
            </TopicListContext.Provider>
          </TopicListSearchContext.Provider>
        </WorkbenchProjectsContext.Provider>
      </WorkbenchProjectsSnapshotContext.Provider>
    </WorkbenchProjectsActionsContext.Provider>
  );
};
