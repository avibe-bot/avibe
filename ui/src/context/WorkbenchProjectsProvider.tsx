import { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { useApi } from './ApiContext';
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
import { isRootChatStartError } from './apiErrorParse';
import { useLatestRef } from '../lib/useLatestRef';
import { orderProjects } from '../lib/projectOrder';
import { overwritesRefusedFields, useCoalescedWrite } from '../lib/useCoalescedWrite';
import { useConsumerActivation } from '@/lib/useConsumerActivation';
import {
  createWorkbenchSessionReadOwnership,
  type WorkbenchSessionReadStamp,
} from '../lib/workbenchSessionReadOwnership';
import {
  getLocalSnapshotPrincipal,
  subscribeLocalSnapshotPrincipal,
} from '../lib/localSnapshots';
import { readExpandedProjects, rememberExpandedProjects } from '../lib/projectExpansionSnapshot';
import { TopicUnreadProvider } from '../lib/topicList/TopicUnreadProvider';
import { readStoredTopicList } from '../lib/topicList/snapshot';
import { keepProjects, keyOf, patchTopic, ROOT, setGroupFlags, topicRowFrom } from '../lib/topicList/state';
import type { TopicRowData } from '../lib/topicList/types';
import {
  TopicListContext,
  TopicListSearchContext,
  type TopicListStore,
  type TopicSearchFn,
} from '../lib/topicList/useTopicList';
import { useTopicListStore } from '../lib/topicList/useTopicListStore';

// How long the first list waits for the projects the reader left open.
const EXPANSION_READ_LIMIT_MS = 400;

// The rows on screen that came from the snapshot rather than from the server,
// and the reader they were stored for.
type PaintedProjectsSnapshot = { principal: string; ids: Set<string> };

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

const isProjectAgentConflictError = (err: unknown): boolean =>
  (err as { code?: unknown } | null | undefined)?.code === 'project_agent_conflict';

const PROJECT_GONE_CODES = new Set(['project_archived', 'project_not_found']);
const isProjectGoneError = (err: unknown): boolean =>
  PROJECT_GONE_CODES.has((err as { code?: unknown } | null | undefined)?.code as string);

// Single source of truth for the workbench projects and topic list. The desktop
// WorkbenchSidebar (always mounted) and the mobile ProjectsPage (route) both
// consume it, so it's a PROVIDER (one EventSource + one cache) rather than a
// per-consumer hook. Navigation stays in consumers — this is mounted outside
// <RouterProvider>. Unread stays in WorkbenchInboxContext.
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
  const [projects, setProjects] = useState<WorkbenchProject[] | null>(null);
  const [projectsError, setProjectsError] = useState<string | null>(null);
  const [isReorderingProjects, setIsReorderingProjects] = useState(false);
  const pendingProjectOrderRef = useRef<string[] | null>(null);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [creating, setCreating] = useState<Set<string>>(new Set());

  // Stale-closure-safe mirrors. ``projectsRef`` is owned by ``commitProjects``
  // together with the state so reads see writes immediately rather than a render
  // later. ``sessionsRef`` is moved by ``topics.connect`` on every topic state
  // publish.
  const projectsRef = useRef<WorkbenchProject[] | null>(null);
  const sessionsRef = useRef<Record<string, ProjectSessionsState>>({});
  const { source: topics, shown: shownTopics, draw: drawTopics } = useTopicListStore();
  const inboxStore = useContext(WorkbenchInboxStoreContext);
  // Projects whose topics are on screen by themselves, whether or not they are open in
  // the list (``useTopicList({ place })``), by how many surfaces show them.
  const placesOnScreenRef = useRef(new Map<string, number>());
  const expandedRef = useRef<Set<string>>(new Set());
  expandedRef.current = expanded;
  const sessionProjectRef = useRef<Map<string, string>>(new Map());
  const cachedRowRefreshInFlightRef = useRef<Set<string>>(new Set());
  const pendingCachedRowRefreshRef = useRef<Set<string>>(new Set());
  // All reads owned by this provider share one ordering fence.
  const readOwnershipRef = useRef(createWorkbenchSessionReadOwnership());
  // The newest default-Agent pick per project, so an earlier write's response can
  // be recognised as already outdated by the time it arrives.
  const latestProjectRouteRef = useRef(new Map<string, ProjectDefaultAgent>());
  // The route each project was last CONFIRMED to hold by the server.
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
  // Local snapshot state. ``paintedSnapshotRef`` names the rows painted from the
  // stored topic list that no live read has replaced yet; ``snapshotOnScreen``
  // keeps ``projectsLoaded`` false while they are on screen.
  const paintedSnapshotRef = useRef<PaintedProjectsSnapshot | null>(null);
  const [snapshotOnScreen, setSnapshotOnScreen] = useState(false);
  const snapshotRetiredRef = useRef(false);
  // The projects the last live list named, or null before one (and after an
  // authorization change).
  const liveProjectIdsRef = useRef<Set<string> | null>(null);
  const setPaintedSnapshot = useCallback((next: PaintedProjectsSnapshot | null) => {
    paintedSnapshotRef.current = next;
    setSnapshotOnScreen(next !== null);
  }, []);

  // ── The projects the reader left open come back with the list ──────────────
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
  // and whichever read applied the restore fetches what its answer left out.
  const restoredUnloadedRef = useRef(new Set<string>());

  /** The stored set while it is still to be applied for the reader named now. */
  const pendingExpansion = useCallback((): Promise<string[]> | null => {
    const principal = getLocalSnapshotPrincipal();
    if (!principal) return null;
    let entry = expansionRef.current;
    if (!entry || entry.principal !== principal) {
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
    const unloaded = missing.filter((projectId) => !topics.paintPlace(projectId));
    // The list's read can be from before the reader was named, and then it did not ask for
    // these: drawn rows are owed a read of their own like missing ones, until an answer
    // has brought them (``listRead``).
    for (const projectId of missing) restoredUnloadedRef.current.add(projectId);
    if (unloaded.length === 0) return;
    for (const projectId of unloaded) {
      restoredUnloadedRef.current.add(projectId);
      topics.tell(setGroupFlags(projectId, { loading: true }));
    }
  }, [topics]);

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
      (projectId) => listed.has(projectId) && !expandedRef.current.has(projectId),
    );
    const unmatched = [...candidates].filter((projectId) => !listed.has(projectId));
    entry.pending = live ? null : new Set(unmatched);
    // What a live list no longer has is dropped from the record too, even with
    // nothing to open.
    if (live && unmatched.length > 0) void rememberExpandedProjects([...expandedRef.current, ...restored]);
    if (restored.length === 0) return;
    expandedRef.current = new Set([...expandedRef.current, ...restored]);
    setExpanded((prev) => new Set([...prev, ...restored]));
    drawOpenedRows(restored);
  }, [drawOpenedRows]);

  /** Read the window of each restored project the read that opened it did not
   *  bring, or could not: a failed read shows its retry, not a skeleton. */
  const loadRestoredWindows = useCallback(() => {
    const owed = [...restoredUnloadedRef.current];
    restoredUnloadedRef.current.clear();
    for (const projectId of owed) {
      if (expandedRef.current.has(projectId) || placesOnScreenRef.current.has(projectId)) {
        void topics.readPlace(projectId);
      }
    }
  }, [topics]);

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

  const projectIsInTree = useCallback(
    (projectId: string) =>
      projectId === ROOT || (projectsRef.current?.some((project) => project.id === projectId) ?? false),
    [],
  );

  const canIssueRead = useCallback(
    (kind: 'revalidation' | 'population', projectId?: string) => {
      if (kind === 'revalidation' && !isActive()) return false;
      return projectId === undefined || projectIsInTree(projectId);
    },
    [isActive, projectIsInTree],
  );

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
  // named.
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
    liveProjectIdsRef.current = accessibleIds;
    topics.tell(keepProjects(nextProjects));
    // The same set when nothing left the list: a new one would store it again.
    expandedRef.current = new Set([...expandedRef.current].filter((id) => accessibleIds.has(id)));
    setExpanded((prev) => {
      const kept = [...prev].filter((id) => accessibleIds.has(id));
      return kept.length === prev.size ? prev : new Set(kept);
    });
    restoreExpansion(accessibleIds, { live: true });
    setCreating((prev) => new Set([...prev].filter((projectId) => accessibleIds.has(projectId))));
  }, [commitProjects, restoreExpansion, setPaintedSnapshot, topics]);

  const discardAuthorizedTree = useCallback(() => {
    // Fence the reads already in flight first: a response that left the server
    // before the change must not repopulate the cache we are dropping.
    const cachedProjectIds = new Set([
      ...Object.keys(sessionsRef.current),
      ...(projectsRef.current ?? []).map((project) => project.id),
    ]);
    readOwnershipRef.current.acceptMutation([
      'projects',
      'projects-bootstrap',
      'projects-authorization',
      ...[...cachedProjectIds].map((projectId) => `project:${projectId}`),
      ...[...sessionProjectRef.current.keys()].map((sessionId) => `project-session:${sessionId}`),
    ]);
    commitProjects(null, { confirmed: null });
    snapshotRetiredRef.current = true;
    setPaintedSnapshot(null);
    liveProjectIdsRef.current = null;
    topics.discard();
    sessionsRef.current = {};
    expandedRef.current = new Set();
    restoredUnloadedRef.current.clear();
    const expansion = expansionRef.current;
    if (expansion) Object.assign(expansion, { applied: true, pending: null, ids: [] });
    sessionProjectRef.current.clear();
    pendingCachedRowRefreshRef.current.clear();
    setProjectsError(null);
    setExpanded(new Set());
    setCreating(new Set());
  }, [commitProjects, setPaintedSnapshot, topics]);

  const fetchProjects = useCallback(async () => topics.readList(), [topics]);

  const reconcileProjectTree = useCallback(
    async () => (isActive() ? topics.readList() : undefined),
    [isActive, topics],
  );

  useLayoutEffect(() => topics.connect({
    api: () => api,
    hasReader: isActive,
    openProjects: async () => {
      // The first list waits for the projects the reader left open.
      const stored = await (pendingExpansion() ?? []);
      return [...new Set([...expandedRef.current, ...placesOnScreenRef.current.keys(), ...stored])];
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
    publish: (state, moves) => {
      sessionsRef.current = state.groups;
      drawTopics(state, moves);
    },
  }));

  // Bootstrap on the first active consumer rather than on mount, and revalidate
  // whenever the tree goes from unread to read again.
  const readTreeForActiveConsumer = useCallback(() => {
    if (isActive()) void topics.readList();
  }, [isActive, topics]);

  useEffect(() => {
    if (!active) return;
    readTreeForActiveConsumer();
  }, [active, readTreeForActiveConsumer]);

  // Paint the last known list while the first live read is in flight.
  const seedSnapshotRef = useRef<(principal: string | null) => void>(() => {});
  useEffect(() => {
    let cancelled = false;
    const dropPainted = () => {
      const painted = paintedSnapshotRef.current;
      if (!painted) return;
      setPaintedSnapshot(null);
      commitProjects((prev) => {
        const kept = prev?.filter((project) => !painted.ids.has(project.id)) ?? [];
        return kept.length > 0 ? kept : null;
      });
    };
    const seed = async (principal: string | null) => {
      if (!principal || !isActive()) return;
      const restoring = pendingExpansion();
      if (snapshotRetiredRef.current && !restoring) return;
      const [, storedTopics] = await Promise.all([
        restoring ?? [],
        !snapshotRetiredRef.current ? readStoredTopicList() : null,
      ]);
      if (cancelled || getLocalSnapshotPrincipal() !== principal) return;
      const storedAny = !!storedTopics && (storedTopics.projects.length > 0 || storedTopics.pages[ROOT].rows.length > 0);
      if (storedTopics && (storedAny || projectsRef.current !== null)) topics.paint(storedTopics, principal);
      if (projectsRef.current !== null) {
        if (restoring && liveProjectIdsRef.current) {
          restoreExpansion(liveProjectIdsRef.current, { live: true });
          loadRestoredWindows();
        }
        return;
      }
      const painted = storedTopics?.projects;
      if (!painted || snapshotRetiredRef.current) return;
      if (painted.length === 0 && !storedAny) return;
      const listed = new Set(painted.map((project) => project.id));
      setPaintedSnapshot({ principal, ids: listed });
      projectsReaderRef.current = principal;
      commitProjects(painted);
      restoreExpansion(listed, { live: false });
      if (!topics.isReading()) loadRestoredWindows();
    };
    seedSnapshotRef.current = (principal) => void seed(principal);
    const unsubscribe = subscribeLocalSnapshotPrincipal((principal) => {
      const painted = paintedSnapshotRef.current;
      if (principal && painted && principal !== painted.principal) dropPainted();
      const expansion = expansionRef.current;
      if (principal && expansion && expansion.principal !== principal) {
        expansionRef.current = null;
        restoredUnloadedRef.current.clear();
        expandedRef.current = new Set();
        setExpanded(new Set());
      }
      if (principal) {
        const otherTopics = topics.dropForReader(principal);
        const otherProjects = projectsReaderRef.current !== null && projectsReaderRef.current !== principal;
        if (otherTopics || otherProjects) {
          forgetProjects();
          if (isActive()) void topics.readList();
        }
        projectsReaderRef.current ??= principal;
      }
      void seed(principal);
    });
    return () => {
      cancelled = true;
      seedSnapshotRef.current = () => {};
      unsubscribe();
    };
  }, [commitProjects, forgetProjects, isActive, loadRestoredWindows, pendingExpansion, restoreExpansion, setPaintedSnapshot, topics]);

  // Every change to what is open is stored at once, so a reload cannot lose a toggle.
  useEffect(() => {
    const expansion = expansionRef.current;
    if (!expansion?.applied || expansion.principal !== getLocalSnapshotPrincipal()) return;
    void rememberExpandedProjects(new Set([...expanded, ...(expansion.pending ?? [])]));
  }, [expanded]);

  useEffect(() => {
    if (active) seedSnapshotRef.current(getLocalSnapshotPrincipal());
  }, [active]);

  // The topic list keeps what a write's answer does not carry (sentence, time), and
  // applies the write again to the answers of reads that were already out.
  const patchSession = useCallback(
    (sessionId: string, patch: (session: WorkbenchSession) => WorkbenchSession) => {
      topics.change(patchTopic(sessionId, (row) => {
        const patched = patch(row);
        // Where it stands is the move's to say: this answer can be from before one.
        return patched === row ? row : topicRowFrom({ ...patched, project_id: row.project_id, scope_id: row.scope_id }, row);
      }));
    },
    [topics],
  );

  const refreshCachedSessionRow = useCallback(async function refreshCachedSessionRow(sessionId: string) {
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

  const fetchSessions = useCallback(
    async (projectId: string, opts?: { append?: boolean }) =>
      topics.readPlace(projectId, { more: opts?.append }),
    [topics],
  );

  // Keep the tree live via SSE events.
  useEffect(() => {
    const disconnect = api.connectWorkbenchEvents({
      onConnected: () => {
        topics.reconnected();
        void reconcileProjectTree();
      },
      onProjectsChanged: () => {
        acceptProjectsMutation();
        if (isActive()) void fetchProjects();
      },
      onAuthorizationChanged: () => {
        discardAuthorizedTree();
        if (isActive()) readTreeForActiveConsumer();
      },
      onSessionActivity: (data) => {
        // A row read on its own (``refreshCachedSessionRow``) is from before this.
        acceptSessionMutation(null, data.session_id);
        topics.onActivity(data);
      },
      onSessionStatus: ({ session_id, agent_status }) => {
        acceptSessionMutation(projectIdForSession(session_id), session_id);
        patchSession(session_id, (s) => (s.agent_status === agent_status ? s : { ...s, agent_status }));
        if (agent_status !== 'running') void refreshCachedSessionRow(session_id);
      },
      onTurnEnd: ({ session_id }) => {
        acceptSessionMutation(projectIdForSession(session_id), session_id);
        void refreshCachedSessionRow(session_id);
      },
      onInboxSessionUpdated: (row) => {
        topics.onInboxRow(row);
      },
      onInboxUnreadChanged: (data) => {
        topics.onUnread(data);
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
    refreshCachedSessionRow,
    topics,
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
      if (willExpand) {
        const state = sessionsRef.current[projectId];
        if (!state || state.sessions === null) topics.paintPlace(projectId);
        if (!state || state.sessions === null || state.error || state.stale) void fetchSessions(projectId);
      }
    },
    [fetchSessions, topics],
  );

  const showPlace = useCallback((projectId: string) => {
    const onScreen = placesOnScreenRef.current;
    const state = sessionsRef.current[projectId];
    const current = onScreen.has(projectId) || expandedRef.current.has(projectId);
    onScreen.set(projectId, (onScreen.get(projectId) ?? 0) + 1);
    if (!current || !state?.sessions) {
      if (!state?.sessions) drawOpenedRows([projectId]);
      if (!state?.sessions || state.error || state.stale) void fetchSessions(projectId);
    }
    return () => {
      const left = (onScreen.get(projectId) ?? 1) - 1;
      if (left > 0) onScreen.set(projectId, left);
      else onScreen.delete(projectId);
    };
  }, [drawOpenedRows, fetchSessions]);

  const dropProject = useCallback(
    (projectId: string) => {
      acceptProjectsMutation();
      acceptSessionMutation(projectId);
      const painted = paintedSnapshotRef.current !== null;
      if (painted) snapshotRetiredRef.current = true;
      commitProjects((prev) => {
        if (!prev) return prev;
        const next = prev.filter((p) => p.id !== projectId);
        return painted && next.length === 0 ? null : next;
      });
      topics.change(keepProjects(projectsRef.current ?? []));
      setExpanded((prev) => {
        if (!prev.has(projectId)) return prev;
        const next = new Set(prev);
        next.delete(projectId);
        return next;
      });
    },
    [acceptProjectsMutation, acceptSessionMutation, commitProjects, topics],
  );

  const createSessionForProject = useCallback(
    async (projectId: string | null, overrides?: Partial<WorkbenchSessionCreate>): Promise<WorkbenchSession | null> => {
      if (projectId === null) {
        const write = readOwnershipRef.current.beginRead('projects-authorization');
        try {
          const session = await api.createSession({ ...overrides, project_id: null });
          if (!readOwnershipRef.current.isMutationCurrent(write, 'projects-authorization')) return session;
          acceptSessionMutation(null, session.id);
          topics.created(session);
          return session;
        } catch (err) {
          console.error('[workbench] create session failed', err);
          if (isRootChatStartError(err)) throw err;
          return null;
        }
      }
      setCreating((prev) => new Set(prev).add(projectId));
      const alreadyLoaded = sessionsRef.current[projectId]?.sessions != null;
      try {
        const session = await api.createSession({ project_id: projectId, ...overrides });
        sessionProjectRef.current.set(session.id, projectId);
        acceptSessionMutation(projectId, session.id);
        if (alreadyLoaded) topics.created(session);
        setExpanded((prev) => {
          if (prev.has(projectId)) return prev;
          const next = new Set(prev);
          next.add(projectId);
          return next;
        });
        if (!alreadyLoaded) void fetchSessions(projectId);
        return session;
      } catch (err) {
        if (isProjectGoneError(err)) {
          dropProject(projectId);
          void fetchProjects();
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
    [acceptSessionMutation, api, dropProject, fetchProjects, fetchSessions, topics],
  );

  const renameProject = useCallback(
    async (projectId: string, name: string) => {
      try {
        const updated = await api.updateProject(projectId, { display_name: name });
        acceptProjectsMutation();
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
      if (forkingRef.current.has(sessionId)) return null;
      forkingRef.current.add(sessionId);
      const alreadyLoaded = projectId != null && sessionsRef.current[projectId]?.sessions != null;
      try {
        const session = await api.forkSession(sessionId);
        if (projectId) sessionProjectRef.current.set(session.id, projectId);
        acceptSessionMutation(projectId, session.id);
        if (projectId == null) {
          topics.created(session);
          return session;
        }
        if (alreadyLoaded) topics.created(session);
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
    [acceptSessionMutation, api, fetchSessions, topics],
  );

  const sendProjectRoute = useCallback(
    async (route: ProjectDefaultAgent, projectId: string): Promise<boolean> => {
      if (contradictedProjectRouteRef.current.has(projectId)) {
        showToast(t('errors.project_agent_conflict'), 'error');
        return false;
      }
      const expectedAgentId = confirmedProjectRouteRef.current.get(projectId)?.agent_id ?? null;
      try {
        const updated = await api.updateProject(projectId, {
          agent_id: route.agent_id,
          expected_agent_id: expectedAgentId,
          agent_name: route.agent_name,
          agent_variant: route.agent_variant,
          model: route.model,
          reasoning_effort: route.reasoning_effort,
        });
        acceptProjectsMutation();
        const superseded = route !== latestProjectRouteRef.current.get(projectId);
        const serverRoute = updated.default_agent ?? null;
        if (!superseded) latestProjectRouteRef.current.delete(projectId);
        commitProjectFields(projectId, superseded ? null : { default_agent: serverRoute }, {
          confirmedRoute: serverRoute,
        });
        return true;
      } catch (err) {
        if (isProjectAgentConflictError(err)) contradictedProjectRouteRef.current.add(projectId);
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
      standsAlone: overwritesRefusedFields,
      onSettled: useCallback(
        (projectId: string, committed: boolean) => {
          latestProjectRouteRef.current.delete(projectId);
          if (committed) return;
          const confirmed = confirmedProjectRouteRef.current;
          if (confirmed.has(projectId)) {
            commitProjectFields(projectId, { default_agent: confirmed.get(projectId) ?? null });
          }
          void fetchProjects();
        },
        [commitProjectFields, fetchProjects],
      ),
    },
  );

  const setProjectDefaultAgent = useCallback(
    (projectId: string, route: ProjectDefaultAgent) => {
      acceptProjectsMutation();
      latestProjectRouteRef.current.set(projectId, route);
      commitProjectFields(projectId, { default_agent: appliedRoute(route) });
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
      // A row of the topic list takes the pin alone: the rest of this answer can be older
      // than what the stream has told meanwhile.
      patchSession(sessionId, (s) => ({ ...s, pinned: updated.pinned }));
    },
    [acceptSessionMutation, api, patchSession],
  );

  const archiveSession = useCallback(
    async (projectId: string | null, sessionId: string): Promise<WorkbenchSession | void> => {
      const archived = await api.archiveSession(sessionId);
      acceptSessionMutation(projectId, sessionId);
      sessionProjectRef.current.delete(sessionId);
      topics.onActivity({ session_id: sessionId, scope_id: null, event: 'archived' });
      return archived;
    },
    [acceptSessionMutation, api, topics],
  );

  const upsertProject = useCallback(
    (project: WorkbenchProject) => {
      acceptProjectsMutation();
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
    async (payload: { folder_path: string; display_name?: string; description?: string }): Promise<WorkbenchProject | null> => {
      const write = readOwnershipRef.current.beginRead('projects-authorization');
      const project = await api.createProject(payload);
      if (!readOwnershipRef.current.isMutationCurrent(write, 'projects-authorization')) return null;
      const alreadyVisible = projectsRef.current?.some((p) => p.id === project.id);
      upsertProject(project);
      if (!alreadyVisible) void fetchProjects();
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
      commitProjects((prev) => prev && orderProjects(prev, result.projects.map((p) => p.id)));
    } catch {
      pendingProjectOrderRef.current = null;
      if (readOwnershipRef.current.isMutationCurrent(write, 'projects-authorization')) {
        commitProjects((prev) => prev && orderProjects(prev, expectedOrder));
      }
    } finally {
      pendingProjectOrderRef.current = null;
      setIsReorderingProjects(false);
      void fetchProjects();
    }
  }, [acceptProjectsMutation, api, commitProjects, fetchProjects]);

  // The topic list is drawn with the moves still under way laid over it.
  const rowsShown: Record<string, ProjectSessionsState> = shownTopics.groups;
  const sessionsOf = useCallback(
    (projectId: string) => rowsShown[projectId] ?? EMPTY_SESSIONS,
    [rowsShown],
  );
  const isExpanded = useCallback((projectId: string) => expanded.has(projectId), [expanded]);
  const creatingSession = useCallback((projectId: string) => creating.has(projectId), [creating]);
  const loadMore = useCallback(
    (projectId: string) => {
      void fetchSessions(projectId, { append: true });
    },
    [fetchSessions],
  );
  const reloadSessions = useCallback(
    (projectId: string) => {
      void fetchSessions(projectId);
    },
    [fetchSessions],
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

  const topicList = useMemo<TopicListStore>(() => ({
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
  }), [activate, isExpanded, projects, projectsError, projectsLoaded, showPlace, shownTopics, toggleExpanded, topics]);

  const topicListSearch = useMemo<TopicSearchFn>(() => topics.search, [topics]);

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
              <TopicUnreadProvider list={shownTopics}>{children}</TopicUnreadProvider>
            </TopicListContext.Provider>
          </TopicListSearchContext.Provider>
        </WorkbenchProjectsContext.Provider>
      </WorkbenchProjectsSnapshotContext.Provider>
    </WorkbenchProjectsActionsContext.Provider>
  );
};
