import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { useApi } from '../context/ApiContext';
import { parseServerLocalizedRejection, serverLocalizedRejectionMessage } from '../context/apiErrorParse';
import { useWorkbenchProjectsTree } from '../context/WorkbenchProjectsContext';
import type { ApiContextType, SessionSpeed, VibeAgentBrief, WorkbenchProject, WorkbenchSessionCreate } from '../context/ApiContext';
import { isAuthorizationRefusal } from './apiClient/authRefusal';
import { getLocalSnapshotPrincipal, subscribeLocalSnapshotForget } from './localSnapshots';
import { sortProjectsByRecent } from './projectOrder';
import { useLatestRef } from './useLatestRef';
import { agentDisplayLabel, isConfiguredAssistantId } from './agentBackends';
import { apiFetch } from './apiFetch';
import { prepareWorkSendOrigin } from './homeIdentity';
import { uploadWorkbenchAttachment, workbenchUploadErrorTranslationKey, WorkbenchUploadError, type WorkbenchUploadResult } from './workbenchUpload';
import type { ComposerAttachment } from '../components/workbench/Composer';
import { useRouteSurfaceActive } from './routeSurfaceActivity';
import type { TranslationKey } from '../i18n/types';

let signOutGeneration = 0;
subscribeLocalSnapshotForget(() => {
  signOutGeneration += 1;
});

interface UseNewSessionOptions {
  /** Re-run the per-open reset on the rising edge — sheets pass their `open`. Default true. */
  active?: boolean;
  /** Optional Project id to pre-select (e.g. ＋ on a Project row); falls back to most recent. */
  initialProjectId?: string | null;
  /** Without a pick the chat stands in no Project, instead of the most recent one (NewTopicPage). Default false. */
  allowNoProject?: boolean;
  /** The partner the chat is with: it answers as itself, so no Agent, model or speed is sent. */
  partner?: string | null;
  /** Let an already-begun Send finish even after the page unmounts (NewTopicPage). Default false. */
  continueAfterUnmount?: boolean;
  /** Optional timeout (ms) applied ONLY to creating the session (ends as failed). */
  createTimeoutMs?: number;
  /** Optional timeout (ms) applied ONLY to the message POST (uploads have no limit); abort ends as uncertain. */
  postTimeoutMs?: number;
  /** Pre-translated copy: the hook stays i18n-free, callers pass t(...) strings. */
  loadErrorText: string;
  createFailedText: string;
  /** Media/send errors use the same localized policy as the chat composer. */
  errorText?: (key: TranslationKey) => string;
  /** Optional callback fired when a send enters the uncertain state (survives unmount when continueAfterUnmount is true). */
  onUncertain?: (sessionId: string, errorMessage: string) => void;
  /** Optional callback fired when a send fails/is refused (survives unmount when continueAfterUnmount is true). */
  onFailed?: (errorMessage: string) => void;
}

// The agent/model/effort selection (agent route). Empty = the server default
// Agent. Fields allow null because the AgentRoutePicker emits null to clear
// model/effort when switching agents; send() drops nulls before creating so
// the create payload only carries real values.
export interface AgentRouteSelection {
  agent_backend?: string | null;
  agent_name?: string | null;
  agent_id?: string | null;
  agent_variant?: string | null;
  model?: string | null;
  reasoning_effort?: string | null;
}

export interface NewSessionState {
  projects: WorkbenchProject[];
  loaded: boolean;
  error: string | null;
  sending: boolean;
  uncertainSessionId: string | null;
  selectedId: string | null;
  setSelected: (id: string | null) => void;
  target: WorkbenchProject | null;
  needsProject: boolean;
  // The EFFECTIVE agent route (agent + model + effort): the user's pick, else
  // the selected project's default, else empty (= global default).
  agents: VibeAgentBrief[];
  agentsLoaded: boolean;
  agentsLoading: boolean;
  agentsError: boolean;
  projectsLoadError: boolean;
  retryAgents: () => void;
  defaultAgentName: string | null;
  /** Name for the picker's "Default" option: the project default's agent when set, else global. */
  effectiveDefaultAgentName: string | null;
  agentRoute: AgentRouteSelection;
  setAgentRoute: (patch: AgentRouteSelection) => void;
  /** Whether the new Session runs fast: starts at the remembered default, and a
   *  change here becomes that default. */
  speed: SessionSpeed;
  setSpeed: (speed: SessionSpeed) => void;
  /** Creates the selected session, uploads staged files, submits once, then
   * returns the navigation target. Failures leave the caller's draft intact. */
  /** ``metadata`` rides on the first message (a spoken one is ``{ input: 'voice' }``). */
  send: (text: string, attachments?: ComposerAttachment[], metadata?: Record<string, unknown>) => Promise<{ sessionId: string } | null>;
  /** Explicitly acknowledge and clear an uncertain send so the user can start fresh without auto-resubmitting. */
  clearUncertain: () => void;
  upsertSelectProject: (project: WorkbenchProject) => void;
}

const normalizeAgentName = (name: string) =>
  name.trim().toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^[-_]+|[-_]+$/g, '');

export function isProjectDefaultAgentAvailable(
  project: WorkbenchProject | null,
  agents: VibeAgentBrief[],
): boolean {
  const name = project?.default_agent?.agent_name;
  if (!name) return false;
  const normalizedName = normalizeAgentName(name);
  return agents.some(
    (agent) => normalizeAgentName(agent.name) === normalizedName && agent.enabled && !agent.archived,
  );
}

export function projectDefaultAgentRoute(
  project: WorkbenchProject | null,
  agents: VibeAgentBrief[],
): AgentRouteSelection {
  if (!isProjectDefaultAgentAvailable(project, agents)) return {};
  const def = project?.default_agent;
  return def
    ? {
        agent_name: def.agent_name,
        agent_id: def.agent_id,
        agent_variant: def.agent_variant,
        model: def.model,
        reasoning_effort: def.reasoning_effort,
      }
    : {};
}

type AgentProjectionResponse = Awaited<ReturnType<ApiContextType['listVibeAgents']>>;

export function createLatestAgentProjectionLoader(
  fetchAgents: () => Promise<AgentProjectionResponse>,
  applyProjection: (response: AgentProjectionResponse | null) => void,
  setProjectionLoaded: (loaded: boolean) => void,
  onError?: (error: unknown) => void,
) {
  let generation = 0;
  let stopped = false;

  return {
    load: async () => {
      const loadGeneration = ++generation;
      setProjectionLoaded(false);
      try {
        const response = await fetchAgents();
        if (!stopped && loadGeneration === generation) {
          applyProjection(response);
          setProjectionLoaded(true);
        }
      } catch (error) {
        if (!stopped && loadGeneration === generation) {
          if (onError) onError(error);
          else applyProjection(null);
          setProjectionLoaded(true);
        }
      }
    },
    stop: () => {
      stopped = true;
      generation += 1;
    },
  };
}

// Shared new-session create flow for the desktop Workbench home (`Workbench.tsx`)
// and the mobile NewSessionSheet. A thin layer over the shared projects provider
// (the project LIST + the create itself come from there, so a project/session
// created here shows up in the sidebar + Projects tree). It adds the picker
// selections (project + agent route), the transient sending/error state, and
// target resolution. Navigation + draft + the sheet's open/close lifecycle stay
// in the consumer.
export function useNewSession({
  active = true,
  initialProjectId = null,
  allowNoProject = false,
  partner = null,
  continueAfterUnmount = false,
  createTimeoutMs,
  postTimeoutMs,
  loadErrorText,
  createFailedText,
  errorText,
  onUncertain,
  onFailed,
}: UseNewSessionOptions): NewSessionState {
  const api = useApi();
  const surfaceActive = useRouteSurfaceActive();
  const onUncertainRef = useLatestRef(onUncertain);
  const onFailedRef = useLatestRef(onFailed);
  // `active` already gates the agent projection below; pass it to the tree too.
  // NewSessionSheet is mounted shell-wide, so an unconditional read would make
  // the tree bootstrap on every route again — exactly what activation prevents.
  const {
    projects: rawProjects,
    projectsLoaded,
    projectsError,
    createSessionForProject,
  } = useWorkbenchProjectsTree({ active });
  const [selectedId, setSelectedId] = useState<string | null>(initialProjectId);
  const [prevInitialProjectId, setPrevInitialProjectId] = useState<string | null>(initialProjectId);
  if (prevInitialProjectId !== initialProjectId) {
    setPrevInitialProjectId(initialProjectId);
    setSelectedId(initialProjectId);
  }
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const sendingRef = useRef(false);
  const [uncertainSessionId, setUncertainSessionId] = useState<string | null>(null);
  const uncertainRef = useRef<string | null>(null);
  const lifetime = useRef({ mounted: true, active, authorization: 0, generation: 0 });
  lifetime.current.active = active && surfaceActive;
  useEffect(() => {
    const current = lifetime.current;
    current.mounted = true;
    return () => { current.mounted = false; };
  }, []);
  // Only failed submissions keep a session. A retry under the same selection
  // reuses its upload scope; a different selection gets a new scope and uploads
  // the original files again. No session exists before the first explicit Send.
  const pendingSessionRef = useRef<{
    selection: string;
    id: string;
    uploads: Map<string, WorkbenchUploadResult>;
  } | null>(null);
  const [agents, setAgents] = useState<VibeAgentBrief[]>([]);
  const [defaultAgentName, setDefaultAgentName] = useState<string | null>(null);
  const [agentProjectionLoaded, setAgentProjectionLoaded] = useState(false);
  const [agentsLoadedOnce, setAgentsLoadedOnce] = useState(false);
  const [agentsError, setAgentsError] = useState(false);
  const retryAgentsRef = useRef<(() => void) | null>(null);
  // Fast mode starts where the last picker choice left it (docs/plans/fast-mode.md):
  // read again as the surface becomes active, since a chat's picker may have moved it.
  const [speed, setSpeedState] = useState<SessionSpeed>(null);
  const speedPickedRef = useRef(false);
  const speedActive = active && surfaceActive;
  useEffect(() => {
    if (!speedActive) return;
    speedPickedRef.current = false;
    let cancelled = false;
    api.getWorkbenchPrefs().then(
      (prefs) => {
        if (!cancelled && !speedPickedRef.current) setSpeedState(prefs?.fast_mode_default ? 'fast' : null);
      },
      () => undefined,
    );
    return () => {
      cancelled = true;
    };
  }, [api, speedActive]);
  const setSpeed = useCallback(
    (next: SessionSpeed) => {
      speedPickedRef.current = true;
      setSpeedState(next);
      void api.setFastModeDefault(next === 'fast').catch(() => undefined);
    },
    [api],
  );
  // The user's explicit pick in the composer; {} = "no pick, follow the
  // project/global default". Kept separate from the effective route (below) so
  // the project default can be derived live instead of copied into state.
  const [userPick, setUserPick] = useState<AgentRouteSelection>({});

  const projects = useMemo(
    () => (rawProjects ? sortProjectsByRecent(rawProjects.filter((project) => project.capabilities.can_chat)) : []),
    [rawProjects],
  );
  // The live list, not the last known one painted meanwhile: a create resolves
  // its project and pins that project's default route, so it waits for the server.
  // A chat in no Project needs no list of Projects.
  const inNoProject = allowNoProject && selectedId === null;
  // One with a partner needs no Agent either: the partner answers as itself.
  const loaded = ((agentProjectionLoaded && agentsLoadedOnce) || partner !== null) && (projectsLoaded || inNoProject);

  // Keep the authorized Agent projection live. Authorization changes clear the
  // API cache before this handler runs, so the refresh cannot retain a revoked
  // Agent in an already-open picker.
  useEffect(() => {
    if (!active) return;
    const loader = createLatestAgentProjectionLoader(
      () => api.listVibeAgents({ includeDisabled: false, quiet: true }),
      (res) => {
        if (res) {
          setAgents(res.agents);
          setDefaultAgentName(res.default_agent_name);
          setAgentsLoadedOnce(true);
          setAgentsError(false);
          setUserPick((current) => {
            if (!current.agent_name || res.agents.some((agent) => agent.name === current.agent_name)) {
              return current;
            }
            return {};
          });
          return;
        }
        setAgents([]);
        setDefaultAgentName(null);
        setAgentsLoadedOnce(false);
        setUserPick({});
      },
      setAgentProjectionLoaded,
      (err) => {
        setAgentsError(true);
        if (isAuthorizationRefusal(err)) {
          setAgents([]);
          setDefaultAgentName(null);
          setAgentsLoadedOnce(false);
          setUserPick({});
        }
      },
    );
    retryAgentsRef.current = () => {
      void loader.load();
    };
    void loader.load();
    const disconnect = api.connectWorkbenchEvents({
      onAuthorizationChanged: () => {
        lifetime.current.authorization += 1;
        void loader.load();
      },
    });
    return () => {
      retryAgentsRef.current = null;
      loader.stop();
      disconnect();
    };
  }, [active, api]);

  const retryAgents = useCallback(() => {
    retryAgentsRef.current?.();
  }, []);

  // A sheet open owns one submission lifetime. Closing discards that lifetime;
  // late responses cannot lock or navigate a later fresh sheet. Settings only
  // changes surfaceActive, so its retained home draft keeps the same lifetime.
  useEffect(() => {
    lifetime.current.generation += 1;
    sendingRef.current = false;
    pendingSessionRef.current = null;
    uncertainRef.current = null;
    setSending(false);
    setUncertainSessionId(null);
    setError(null);
  }, [active]);

  // selectedId is the explicit pick; fall back to the most-recent project so a
  // null or now-hidden selection still resolves a sane target.
  // Where a chat may stand in no Project, nothing is chosen for the user: no pick
  // means none, and a pick that is gone is a refusal, never another Project.
  const target = projects.find((p) => p.id === selectedId) ?? (allowNoProject ? null : projects[0] ?? null);
  const needsProject = loaded && !target && !allowNoProject;

  // Drop a stale pick when the selected project changes, so switching projects
  // falls back to the new project's default (React "adjust state while rendering
  // when a prop changes" pattern, guarded by the previous project id).
  const [pickedProjectId, setPickedProjectId] = useState<string | null>(null);
  if (target && pickedProjectId !== target.id) {
    setPickedProjectId(target.id);
    setUserPick((prev) => (Object.keys(prev).length ? {} : prev));
  }

  // The selected project's default Agent as a route. An archived binding stays
  // on the project for durable history, but the enabled catalog intentionally
  // excludes it, so a new chat falls back to the live global default.
  const projectDefaultAvailable = isProjectDefaultAgentAvailable(target, agents);
  const projectDefaultRoute = useMemo<AgentRouteSelection>(
    () => projectDefaultAgentRoute(target, agents),
    [target, agents],
  );

  // The GLOBAL default Agent resolved to a concrete route, looked up from the
  // agents list by name. The picker needs a concrete route to render the model
  // and to load its model column — an empty route leaves the backend unknown, so
  // the column never fetches and the trigger shows no model. Empty when there is
  // no default agent (or it isn't in the enabled list).
  const globalDefaultRoute = useMemo<AgentRouteSelection>(() => {
    if (!defaultAgentName) return {};
    const def = agents.find((agent) => agent.name === defaultAgentName);
    return def
      ? {
          agent_backend: def.backend,
          agent_name: def.name,
          agent_id: def.id,
          agent_variant: def.backend,
          model: def.model,
          reasoning_effort: def.reasoning_effort,
        }
      : {};
  }, [agents, defaultAgentName]);

  // The route the picker SHOWS when the user hasn't picked: the project default
  // if the project has one, else the resolved global default. Both are concrete
  // so the picker renders the agent + model and loads the model column.
  const hasProjectDefault = Object.keys(projectDefaultRoute).length > 0;
  const fallbackRoute = hasProjectDefault ? projectDefaultRoute : globalDefaultRoute;

  // EFFECTIVE route the picker DISPLAYS: the user's pick if any, else the
  // fallback default — DERIVED, not copied, so editing the project default in
  // Project Settings while this composer stays mounted updates it with no stale
  // state.
  const hasPick = Object.values(userPick).some((value) => value != null && value !== '');
  const agentRoute = hasPick ? userPick : fallbackRoute;

  // Route to POST on create. A user pick or a project default is pinned; the
  // bare global default stays EMPTY so the session is created agent-less and
  // dispatch resolves the live global default (see the agent-less default test
  // in tests/test_workbench_session_defaults.py). Display and create diverge
  // only for the untouched global default — the picker still SHOWS it above.
  const routeForCreate = hasPick ? userPick : projectDefaultRoute;

  // Merge the picker's PARTIAL patches (a lone {model} / {reasoning_effort}) onto
  // the route it is actually showing. Before the first pick userPick is empty, so
  // without this seed a model/effort edit would collapse to an identity-less
  // route and drop the agent. An all-null reset patch still clears back to the
  // fallback default (every field becomes null → hasPick false).
  const applyAgentRoute = useCallback(
    (patch: AgentRouteSelection) =>
      setUserPick((prev) => {
        const hasPrevPick = Object.values(prev).some((value) => value != null && value !== '');
        return { ...(hasPrevPick ? prev : fallbackRoute), ...patch };
      }),
    [fallbackRoute],
  );

  // Label for the picker's "Default" option: the project default's agent when
  // set, otherwise the global default agent.
  const rawEffectiveDefaultAgentName = projectDefaultAvailable
    ? target?.default_agent?.agent_name ?? defaultAgentName
    : defaultAgentName;
  const effectiveDefaultAgent = rawEffectiveDefaultAgentName
    ? agents.find((agent) => agent.name === rawEffectiveDefaultAgentName) || null
    : null;
  const removedAssistantLabel = errorText ? errorText('common.removedAssistant') : undefined;
  const effectiveDefaultAgentName = effectiveDefaultAgent
    ? agentDisplayLabel(effectiveDefaultAgent, removedAssistantLabel)
    : rawEffectiveDefaultAgentName && !isConfiguredAssistantId(rawEffectiveDefaultAgentName)
      ? rawEffectiveDefaultAgentName
      : isConfiguredAssistantId(rawEffectiveDefaultAgentName)
        ? (removedAssistantLabel ?? null)
        : null;

  const send = useCallback(
    async (text: string, attachments: ComposerAttachment[] = [], metadata?: Record<string, unknown>): Promise<{ sessionId: string } | null> => {
      const trimmed = text.trim();
      // Never create from a stale/empty/in-flight state; no target → caller opens New Project.
      if (uncertainRef.current) return null;
      const authorization = lifetime.current.authorization;
      const generation = lifetime.current.generation;
      const startSignOut = signOutGeneration;
      const startPrincipal = getLocalSnapshotPrincipal();
      const samePrincipal = () => {
        if (signOutGeneration !== startSignOut) return false;
        const current = getLocalSnapshotPrincipal();
        return !(current !== null && startPrincipal !== null && current !== startPrincipal);
      };
      const mountedAttempt = () => lifetime.current.mounted && lifetime.current.generation === generation;
      const currentAttempt = () =>
        continueAfterUnmount ? samePrincipal() : mountedAttempt();
      const stillAuthorized = () =>
        continueAfterUnmount
          ? samePrincipal()
          : currentAttempt() && lifetime.current.active && lifetime.current.authorization === authorization;
      const files = attachments;
      if (!stillAuthorized() || (!trimmed && files.length === 0) || sendingRef.current || !loaded || (!target && !inNoProject)) return null;
      const projectId = target?.id ?? null;
      sendingRef.current = true;
      setSending(true);
      setError(null);
      // routeForCreate pins a user pick or a project default; the bare global
      // default is empty here, so the payload carries only real fields and an
      // empty route sends nothing → the server resolves the global default.
      const overrides: Partial<WorkbenchSessionCreate> = {};
      if (routeForCreate.agent_name) overrides.agent_name = routeForCreate.agent_name;
      if (routeForCreate.agent_id) overrides.agent_id = routeForCreate.agent_id;
      const routeAgent = routeForCreate.agent_name
        ? agents.find((agent) => agent.name === routeForCreate.agent_name) || null
        : null;
      const backendForCreate = routeForCreate.agent_backend || routeAgent?.backend || null;
      if (backendForCreate) overrides.agent_backend = backendForCreate;
      if (routeForCreate.agent_variant || backendForCreate) {
        overrides.agent_variant = routeForCreate.agent_variant || backendForCreate || undefined;
      }
      if (routeForCreate.model) overrides.model = routeForCreate.model;
      if (routeForCreate.reasoning_effort) overrides.reasoning_effort = routeForCreate.reasoning_effort;
      if (speed === 'fast') overrides.speed = 'fast';
      const fields: Partial<WorkbenchSessionCreate> = partner ? { partner } : overrides;
      const selection = JSON.stringify([projectId, fields]);
      try {
        let pending = pendingSessionRef.current;
        if (!pending || pending.selection !== selection) {
          let createTimer: ReturnType<typeof setTimeout> | null = null;
          let session: Awaited<ReturnType<typeof createSessionForProject>>;
          try {
            const createPromise = createSessionForProject(projectId, fields);
            session = createTimeoutMs && createTimeoutMs > 0
              ? await Promise.race([
                  createPromise,
                  new Promise<never>((_resolve, reject) => {
                    createTimer = setTimeout(() => reject(new Error(createFailedText)), createTimeoutMs);
                  }),
                ])
              : await createPromise;
          } finally {
            if (createTimer !== null) clearTimeout(createTimer);
          }
          if (!currentAttempt()) return null;
          if (!session) throw new Error(createFailedText);
          pending = { selection, id: session.id, uploads: new Map() };
          pendingSessionRef.current = pending;
        }
        if (!stillAuthorized()) return null;
        const uploaded: WorkbenchUploadResult[] = [];
        for (const attachment of files) {
          if (!stillAuthorized()) return null;
          // A home attachment always carries its original file, never a token
          // from some other session. Upload IDs make same-scope retries safe.
          if (!attachment.file) throw new Error(createFailedText);
          let result = pending.uploads.get(attachment.localId);
          if (!result) {
            result = await uploadWorkbenchAttachment(pending.id, attachment.file, attachment.localId);
            pending.uploads.set(attachment.localId, result);
          }
          uploaded.push(result);
        }
        if (!stillAuthorized()) return null;
        // Ordinary message POST has no caller-supplied idempotency key. A
        // lost response or dispatch_pending can already have started a turn;
        // keep the draft and require inspection instead of offering resend.
        const uncertain = () => {
          if (!currentAttempt()) return;
          const message = errorText?.('newSession.sendUncertain') ?? createFailedText;
          onUncertainRef.current?.(pending.id, message);
          if (mountedAttempt()) {
            uncertainRef.current = pending.id;
            setUncertainSessionId(pending.id);
            setError(message);
          }
        };
        let response: Response;
        const postAbort = postTimeoutMs && postTimeoutMs > 0 ? new AbortController() : null;
        const postTimer = postAbort
          ? setTimeout(() => postAbort.abort(), postTimeoutMs)
          : null;
        try {
          const send = await prepareWorkSendOrigin({
            fallbackOwnerKey: getLocalSnapshotPrincipal(),
            signal: postAbort?.signal,
          });
          response = send.allowed
            ? await apiFetch(`/api/sessions/${encodeURIComponent(pending.id)}/messages`, {
                method: 'POST',
                headers: {
                  'Content-Type': 'application/json',
                  ...send.headers,
                },
                ...(postAbort ? { signal: postAbort.signal } : {}),
                body: JSON.stringify({
                  text: trimmed,
                  ...(uploaded.length ? { content: { text: trimmed, attachments: uploaded } } : {}),
                  ...(metadata ? { metadata } : {}),
                }),
              })
            : new Response(JSON.stringify({ ok: false, code: 'origin_revalidation_paused' }), {
                status: 409,
                headers: { 'Content-Type': 'application/json' },
              });
        } catch {
          uncertain();
          return null;
        } finally {
          if (postTimer !== null) clearTimeout(postTimer);
        }
        if (!currentAttempt()) return null;
        if (!response.ok) {
          const body = await response.json().catch(() => null);
          if (!currentAttempt()) return null;
          const rejected = body?.state === 'retired'
            || ([400, 403, 404, 409, 422].includes(response.status) && body?.dispatch_error !== 'dispatch_pending');
          if (!rejected) {
            uncertain();
            return null;
          }
          if ([403, 404, 409].includes(response.status)) pendingSessionRef.current = null;
          const localized = parseServerLocalizedRejection(body);
          if (localized) {
            onFailedRef.current?.(localized.message);
            if (mountedAttempt()) setError(localized.message);
            return null;
          }
          throw new Error(createFailedText);
        }
        const sessionId = pending.id;
        pendingSessionRef.current = null;
        return { sessionId };
      } catch (error) {
        if (!currentAttempt()) return null;
        // Retryable failures retain successful upload progress. A terminal
        // session boundary requires a new scope while the caller keeps Files.
        if (error instanceof WorkbenchUploadError && (
          error.code === 'session_not_found' || [403, 404, 409].includes(error.status ?? 0)
        )) pendingSessionRef.current = null;
        const serverReason = serverLocalizedRejectionMessage(error);
        const message = error instanceof WorkbenchUploadError && errorText
          ? errorText(workbenchUploadErrorTranslationKey(error))
          : serverReason ?? createFailedText;
        onFailedRef.current?.(message);
        if (mountedAttempt()) setError(message);
        return null;
      } finally {
        if (mountedAttempt()) {
          sendingRef.current = false;
          setSending(false);
        }
      }
    },
    [loaded, target, inNoProject, partner, routeForCreate, speed, agents, createSessionForProject, createFailedText, errorText, continueAfterUnmount, createTimeoutMs, postTimeoutMs, onUncertainRef, onFailedRef],
  );

  const clearUncertain = useCallback(() => {
    pendingSessionRef.current = null;
    uncertainRef.current = null;
    setUncertainSessionId(null);
    setError(null);
  }, []);

  // The dialog already committed the row through the provider (fenced against a
  // concurrent authorization change); this only points the sheet at it.
  const upsertSelectProject = useCallback((project: WorkbenchProject) => {
    setSelectedId(project.id);
  }, []);

  // Surface a project-load or initial agent-load failure when we have no list,
  // plus any create error raised here.
  const projectsLoadError = !projectsLoaded && projectsError != null && !inNoProject;
  const agentsLoadFailed = partner === null && agentsError;
  const visibleError = error ?? (projectsLoadError || (agentsLoadFailed && !agentsLoadedOnce) ? loadErrorText : null);

  return {
    projects,
    loaded,
    error: visibleError,
    sending,
    uncertainSessionId,
    selectedId,
    setSelected: setSelectedId,
    target,
    needsProject,
    agents,
    agentsLoaded: agentsLoadedOnce,
    agentsLoading: partner === null && !agentProjectionLoaded,
    agentsError: agentsLoadFailed,
    projectsLoadError,
    retryAgents,
    defaultAgentName,
    effectiveDefaultAgentName,
    agentRoute,
    setAgentRoute: applyAgentRoute,
    speed,
    setSpeed,
    send,
    clearUncertain,
    upsertSelectProject,
  };
}
