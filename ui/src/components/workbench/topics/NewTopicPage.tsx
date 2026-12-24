import * as React from 'react';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { Link, Navigate, useNavigate, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ArrowLeft, Loader2, MessageSquare, X } from 'lucide-react';
import clsx from 'clsx';

import { Button } from '@/components/ui/button';
import type { VibeAgentBrief } from '@/context/ApiContext';
import { useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useUnsavedChangesActionGuard } from '@/context/useUnsavedChangesActionGuard';
import { isSelectableAgent, liveBotAgentNames } from '@/lib/bots';
import { desktopDragRegion } from '@/lib/desktopShell';
import { getLocalSnapshotPrincipal } from '@/lib/localSnapshots';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { canCreateLocalProject } from '@/lib/sessionInfo';
import { useTopicListEnabled } from '@/lib/topicList/useTopicListEnabled';
import type { UnsavedChangesActionAuthorization } from '@/lib/unsavedChangesRegistry';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { useIosKeyboardInset } from '@/lib/useIosKeyboardInset';
import { useNewSession } from '@/lib/useNewSession';
import { AgentRoutePicker } from '../AgentRoutePicker';
import { Composer, type ComposerAttachment, type ComposerHandle } from '../Composer';
import { LazyNewProjectDialog } from '../LazyNewProjectDialog';
import { NewTopicChips } from './NewTopicChips';
import {
  beginNewTopicSend,
  clearNewTopicDraft,
  isNewTopicSendInFlight,
  isSameNewTopicReader,
  readNewTopicDraft,
  readNewTopicDraftResetVersion,
  readNewTopicFailedError,
  readNewTopicSignOutVersion,
  readNewTopicUncertain,
  subscribeNewTopicDraftState,
  writeNewTopicDraft,
  writeNewTopicFailedError,
  writeNewTopicUncertain,
} from './newTopicDraft';

const NEW_TOPIC_POST_TIMEOUT_MS = 60_000;

const preloadNewProjectDialog = () => {
  void LazyNewProjectDialog.preload().catch(() => {});
};

interface PendingNavigation {
  sessionId: string;
  authorization: UnsavedChangesActionAuthorization | undefined;
}

/**
 * Full-page new-topic surface (ui/design: topics/one-list/phone-new-topic).
 *
 * The chat is created ONLY on the first explicit Send through the shared `useNewSession`
 * hook — never on opening the page — so changing Project before sending always creates
 * the chat in the final Project's folder. Once begun, a send finishes even if the user
 * leaves the page (clearing the draft on success, keeping words on failure, or recording
 * the uncertain chat link). After sending, replaces this history entry with `/chat/:id`
 * so Back returns to the list.
 */
export const NewTopicPage: React.FC = () => {
  const topicListEnabled = useTopicListEnabled();
  const { capabilities } = useInstanceAuthorization();
  if (!topicListEnabled || !capabilities.can_chat) {
    return <Navigate to="/" replace />;
  }
  return <NewTopicPageInner />;
};

const NewTopicPageInner: React.FC = () => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const initialProjectId = searchParams.get('project');
  const isDesktop = useIsDesktop();
  const surfaceActive = useRouteSurfaceActive();
  const { capabilities } = useInstanceAuthorization();
  const { bots, listed: botsListed } = useBots();
  const authorizeRouteAction = useUnsavedChangesActionGuard();
  const canCreateProject = canCreateLocalProject(capabilities);
  const surfaceRef = useRef<HTMLDivElement | null>(null);
  const composerRef = useRef<ComposerHandle>(null);
  useIosKeyboardInset(surfaceRef);

  const sendInFlight = useSyncExternalStore(
    subscribeNewTopicDraftState,
    isNewTopicSendInFlight,
    () => false,
  );
  const storedUncertain = useSyncExternalStore(
    subscribeNewTopicDraftState,
    readNewTopicUncertain,
    () => null,
  );
  const storedFailedError = useSyncExternalStore(
    subscribeNewTopicDraftState,
    readNewTopicFailedError,
    () => null,
  );
  const draftResetVersion = useSyncExternalStore(
    subscribeNewTopicDraftState,
    readNewTopicDraftResetVersion,
    () => 0,
  );

  const handleUncertain = useCallback((sessionId: string, errorMessage: string) => {
    writeNewTopicFailedError(null);
    writeNewTopicUncertain({ sessionId, error: errorMessage });
  }, []);

  const handleFailed = useCallback((errorMessage: string) => {
    writeNewTopicFailedError(errorMessage);
  }, []);

  const ns = useNewSession({
    active: capabilities.can_chat,
    initialProjectId,
    continueAfterUnmount: true,
    createTimeoutMs: NEW_TOPIC_POST_TIMEOUT_MS,
    postTimeoutMs: NEW_TOPIC_POST_TIMEOUT_MS,
    loadErrorText: t('newSession.loadError'),
    createFailedText: t('newSession.createFailed'),
    errorText: t,
    onUncertain: handleUncertain,
    onFailed: handleFailed,
  });

  // Pin the target Project once Projects load so activity in another Project never
  // swaps the chip under the user while they write, and if the pinned Project goes
  // away (archived/revoked), hold Send until they explicitly pick another.
  const [pinnedProjectId, setPinnedProjectId] = useState<string | null>(initialProjectId);
  const [prevInitialProjectId, setPrevInitialProjectId] = useState<string | null>(initialProjectId);
  if (prevInitialProjectId !== initialProjectId) {
    setPrevInitialProjectId(initialProjectId);
    setPinnedProjectId(initialProjectId);
  }
  if (pinnedProjectId === null && ns.loaded && ns.projects.length > 0) {
    setPinnedProjectId(ns.projects[0].id);
  }
  useEffect(() => {
    if (pinnedProjectId && ns.selectedId !== pinnedProjectId) {
      ns.setSelected(pinnedProjectId);
    }
  }, [ns, pinnedProjectId]);

  const pinnedProject = useMemo(
    () => (pinnedProjectId ? ns.projects.find((project) => project.id === pinnedProjectId) ?? null : null),
    [ns.projects, pinnedProjectId],
  );
  const pinnedProjectMissing = ns.loaded && pinnedProjectId !== null && pinnedProject === null;
  const activeProject = pinnedProjectMissing ? null : (pinnedProject ?? ns.target);

  const [draftSeed, setDraftSeed] = useState<{ version: number; text: string }>(() => ({
    version: draftResetVersion,
    text: readNewTopicDraft(),
  }));
  if (draftSeed.version !== draftResetVersion) {
    setDraftSeed({ version: draftResetVersion, text: readNewTopicDraft() });
  }
  const initialDraft = draftSeed.text;
  const [newProjectOpen, setNewProjectOpen] = useState(false);
  const [pendingNavigation, setPendingNavigation] = useState<PendingNavigation | null>(null);
  const sendingGuardRef = useRef(false);
  const navigationClaimRef = useRef<PendingNavigation | null>(null);
  const currentRef = useRef({ surfaceActive, mounted: true });
  useLayoutEffect(() => {
    currentRef.current = { surfaceActive, mounted: true };
    return () => {
      currentRef.current.mounted = false;
    };
  }, [surfaceActive]);

  useEffect(() => {
    if (canCreateProject) preloadNewProjectDialog();
  }, [canCreateProject]);

  // Complete navigation once the page owns the foreground (handles Settings
  // suspension mid-send identically to NewSessionSheet). `replace: true` ensures
  // Back from the newly created chat returns to the list, never to this empty page.
  useEffect(() => {
    if (!surfaceActive || !pendingNavigation || navigationClaimRef.current === pendingNavigation) {
      return;
    }
    navigationClaimRef.current = pendingNavigation;
    const { sessionId, authorization } = pendingNavigation;
    const go = () => navigate(`/chat/${encodeURIComponent(sessionId)}`, { replace: true });
    if (authorization) authorization.runNavigation(go);
    else go();
  }, [navigate, pendingNavigation, surfaceActive]);

  const botAgentNames = useMemo(
    () => liveBotAgentNames({ bots, listed: botsListed }),
    [bots, botsListed],
  );
  const selectableAgents = useMemo(
    () => ns.agents.filter((agent) => isSelectableAgent(agent, botAgentNames)),
    [ns.agents, botAgentNames],
  );

  // Derive chip and create payload from ONE route. If the inherited route points
  // to a non-selectable (Bot-owned) Agent or is unset, explicitly pin the shown
  // selectable Agent on `ns` so the chip, model picker, and create POST agree.
  const routeAgent = useMemo(
    () =>
      ns.agentRoute.agent_name
        ? selectableAgents.find((agent) => agent.name === ns.agentRoute.agent_name) ?? null
        : null,
    [ns.agentRoute.agent_name, selectableAgents],
  );
  const fallbackSelectableAgent = useMemo(() => {
    if (ns.defaultAgentName) {
      const def = selectableAgents.find((agent) => agent.name === ns.defaultAgentName);
      if (def) return def;
    }
    return selectableAgents[0] ?? null;
  }, [ns.defaultAgentName, selectableAgents]);

  useEffect(() => {
    if (!ns.loaded || routeAgent || !fallbackSelectableAgent) return;
    ns.setAgentRoute({
      agent_name: fallbackSelectableAgent.name,
      agent_id: fallbackSelectableAgent.id,
      agent_backend: fallbackSelectableAgent.backend,
      agent_variant: fallbackSelectableAgent.backend,
      model: fallbackSelectableAgent.model,
      reasoning_effort: fallbackSelectableAgent.reasoning_effort,
    });
  }, [fallbackSelectableAgent, ns, routeAgent]);

  const selectedAgent = routeAgent ?? fallbackSelectableAgent;

  // The composer's route picker is locked to the Agent chosen in Chip 1, so it
  // displays and switches ONLY the model, effort, and speed (never repeating the
  // Agent's name).
  const lockedAgents = useMemo(
    () => (selectedAgent ? [selectedAgent] : selectableAgents),
    [selectedAgent, selectableAgents],
  );

  const handleSelectAgent = useCallback(
    (agent: VibeAgentBrief) => {
      ns.setAgentRoute({
        agent_name: agent.name,
        agent_id: agent.id,
        agent_backend: agent.backend,
        agent_variant: agent.backend,
        model: agent.model,
        reasoning_effort: agent.reasoning_effort,
      });
    },
    [ns],
  );

  const handleSelectProject = useCallback(
    (projectId: string) => {
      setPinnedProjectId(projectId);
      ns.setSelected(projectId);
    },
    [ns],
  );

  const handleBack = useCallback(() => {
    const idx =
      typeof window !== 'undefined' && typeof window.history?.state?.idx === 'number'
        ? (window.history.state.idx as number)
        : 0;
    if (idx > 0) {
      navigate(-1);
    } else {
      navigate(isDesktop ? '/' : '/projects');
    }
  }, [isDesktop, navigate]);

  const handleDraftChange = useCallback((text: string) => {
    if (text !== readNewTopicDraft()) {
      writeNewTopicFailedError(null);
    }
    writeNewTopicDraft(text);
  }, []);

  const activeUncertain = useMemo(
    () =>
      ns.uncertainSessionId
        ? { sessionId: ns.uncertainSessionId, error: ns.error ?? t('newSession.sendUncertain') }
        : storedUncertain,
    [ns.error, ns.uncertainSessionId, storedUncertain, t],
  );
  const visibleError = activeUncertain?.error ?? ns.error ?? storedFailedError;
  const busySending = ns.sending || sendInFlight || pendingNavigation !== null;

  const handleSend = useCallback(
    async (
      text: string,
      attachments: ComposerAttachment[] = [],
      _references?: unknown,
      metadata?: Record<string, unknown>,
    ): Promise<boolean> => {
      if (
        !currentRef.current.surfaceActive
        || sendingGuardRef.current
        || isNewTopicSendInFlight()
        || pendingNavigation !== null
        || activeUncertain !== null
      ) {
        return false;
      }
      const trimmed = text.trim();
      const hasPayload = trimmed.length > 0 || attachments.length > 0;
      if (!hasPayload) return false;

      // Keep the draft in storage in case send fails (even after leaving) or the
      // user detours through NewProjectDialog.
      writeNewTopicDraft(text);

      if (ns.needsProject && canCreateProject) {
        setNewProjectOpen(true);
        return false;
      }

      if (pinnedProjectMissing) return false;

      const canCreate = ns.loaded && activeProject !== null && !ns.sending;
      if (!canCreate) return false;

      const authorization = authorizeRouteAction();
      if (authorization === null) return false;

      sendingGuardRef.current = true;
      writeNewTopicFailedError(null);
      const startSignOut = readNewTopicSignOutVersion();
      const startPrincipal = getLocalSnapshotPrincipal();
      const sameReader = () => isSameNewTopicReader(startPrincipal, startSignOut);
      const endSend = beginNewTopicSend();
      try {
        const result = await ns.send(text, attachments, metadata);
        // Never mutate draft/uncertain storage after sign-out or an account switch;
        // return `true` so Composer does not restore the prior reader's text or
        // call onDraftChange into the new reader's storage.
        if (!sameReader()) return true;
        if (result) {
          // Clear draft unconditionally on success — even if the user left this
          // page while the send was in flight — so reopening never offers a duplicate.
          clearNewTopicDraft();
          if (currentRef.current.mounted) {
            setPendingNavigation({ sessionId: result.sessionId, authorization });
          }
          return true;
        }
        // Failed (or uncertain): ensure the words remain in the draft even if the
        // user left the page while the request was in flight.
        writeNewTopicDraft(text);
        return false;
      } finally {
        sendingGuardRef.current = false;
        endSend();
      }
    },
    [
      activeProject,
      activeUncertain,
      authorizeRouteAction,
      canCreateProject,
      ns,
      pendingNavigation,
      pinnedProjectMissing,
    ],
  );

  const handleDismissUncertain = useCallback(() => {
    writeNewTopicUncertain(null);
    ns.clearUncertain();
  }, [ns]);

  const fallbackAgentLabel =
    ns.effectiveDefaultAgentName || t('newSession.defaultAgent');

  return (
    <div
      ref={surfaceRef}
      data-new-topic-page=""
      className="fixed inset-x-0 bottom-0 top-[var(--macos-stale-login-session-notice-h,0px)] z-40 flex flex-col bg-background md:relative md:inset-auto md:z-auto md:-mx-10 md:-my-8 md:h-[var(--app-vvh)] md:bg-transparent"
    >
      {/* Header: Back and 「新话题」 only — nothing to visualize, rename, or archive yet. */}
      <div
        data-chat-header=""
        data-tauri-drag-region={desktopDragRegion()}
        className={clsx(
          'h-[calc(2.75rem+env(safe-area-inset-top))] shrink-0 border-b border-border bg-background/92 px-4 pt-[env(safe-area-inset-top)] backdrop-blur',
          'md:h-auto md:bg-surface/70 md:px-8 md:py-2.5 md:pt-2.5',
        )}
      >
        <div
          data-tauri-drag-region={desktopDragRegion()}
          className="mx-auto flex h-full w-full max-w-[1080px] items-center gap-3 md:h-auto"
        >
          <Button
            type="button"
            variant="outline"
            size="icon"
            onClick={handleBack}
            aria-label={t('chat.back')}
            className="size-7 shrink-0"
          >
            <ArrowLeft className="size-3.5" />
          </Button>
          <h1 className="min-w-0 truncate text-[15px] font-semibold text-foreground">
            {t('topics.new.title')}
          </h1>
        </div>
      </div>

      {/* Empty transcript area (matches P10); overflow-hidden keeps landscape/keyboard tight viewports clean. */}
      <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-2.5 overflow-hidden px-6 text-center">
        <MessageSquare className="size-8 shrink-0 text-muted/60" strokeWidth={1.6} aria-hidden="true" />
        <p className="text-[13px] text-muted">{t('chat.transcriptEmpty')}</p>
      </div>

      {/* Compose dock with the two chips right above the input. */}
      <div
        className="shrink-0 px-4 pb-[max(1rem,env(safe-area-inset-bottom))] pt-3 md:px-8 md:pb-4"
        style={{ background: 'linear-gradient(to top, var(--background) 65%, transparent)' }}
      >
        <div className="mx-auto flex w-full max-w-[780px] flex-col gap-2">
          {!visibleError && sendInFlight && !ns.sending ? (
            <div
              role="status"
              data-new-topic-sending=""
              className="flex items-center gap-2 rounded-md border border-edge bg-surface px-3 py-2 text-[12px] text-muted"
            >
              <Loader2 className="size-3.5 shrink-0 animate-spin" aria-hidden="true" />
              <span>{t('chat.compose.sending')}</span>
            </div>
          ) : null}

          {visibleError ? (
            <div
              role="alert"
              className="flex items-start gap-2 break-words rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink"
            >
              <div className="min-w-0 flex-1">
                {visibleError}
                {activeUncertain ? (
                  <Link
                    className="ml-2 underline underline-offset-2"
                    to={`/chat/${encodeURIComponent(activeUncertain.sessionId)}`}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    {t('newSession.inspectSession')}
                  </Link>
                ) : null}
              </div>
              {activeUncertain ? (
                <button
                  type="button"
                  data-dismiss-uncertain=""
                  onClick={handleDismissUncertain}
                  aria-label={t('common.close')}
                  title={t('common.close')}
                  className="-mr-1 -mt-0.5 shrink-0 rounded p-1 text-destructive-ink/70 transition hover:bg-destructive/10 hover:text-destructive-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  <X className="size-3.5" aria-hidden="true" />
                </button>
              ) : null}
            </div>
          ) : null}

          <NewTopicChips
            agents={selectableAgents}
            selectedAgent={selectedAgent}
            fallbackAgentLabel={fallbackAgentLabel}
            fallbackBackend={ns.agentRoute.agent_backend}
            onSelectAgent={handleSelectAgent}
            projects={ns.projects}
            selectedProject={activeProject}
            emptyProjectLabel={pinnedProjectMissing ? t('topics.new.projectLabel') : undefined}
            onSelectProject={handleSelectProject}
            onNewProject={() => setNewProjectOpen(true)}
            disabled={busySending}
          />

          <Composer
            key={draftResetVersion}
            ref={composerRef}
            stageMedia
            layout="stacked"
            actions={
              <AgentRoutePicker
                presentation="compact"
                agentLocked
                value={ns.agentRoute}
                agents={lockedAgents}
                onChange={ns.setAgentRoute}
                disabled={busySending}
                align="end"
                triggerClassName="max-w-[min(60vw,360px)]"
                speed={ns.speed}
                onSpeedChange={ns.setSpeed}
                shortcutEnabled={surfaceActive && !busySending && ns.loaded}
                onReturnFocus={() => composerRef.current?.focusInput()}
              />
            }
            onSend={handleSend}
            onDraftChange={handleDraftChange}
            initialDraft={initialDraft}
            placeholder={t('newSession.placeholder')}
            holdPlaceholder={t('voice.composer.homePlaceholder')}
            voiceTarget={{
              name: activeProject?.display_name ?? '',
              title: activeProject
                ? t('voice.composer.toNewSession', { project: activeProject.display_name })
                : t('voice.composer.toHere'),
            }}
            disabled={busySending || !ns.loaded}
            sendDisabled={Boolean(activeUncertain) || pinnedProjectMissing}
            autoFocus
          />

          {ns.needsProject ? (
            <div className="px-2 text-[10.5px] text-gold-ink">
              {t('workbench.home.noProjectForChat')}
            </div>
          ) : null}
        </div>
      </div>

      {newProjectOpen && canCreateProject ? (
        <LazyNewProjectDialog
          initialPath={activeProject?.folder_path}
          onClose={() => setNewProjectOpen(false)}
          onCreated={(project) => {
            setNewProjectOpen(false);
            setPinnedProjectId(project.id);
            ns.upsertSelectProject(project);
          }}
        />
      ) : null}
    </div>
  );
};
