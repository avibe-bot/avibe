import * as React from 'react';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Link, Navigate, useNavigate, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ArrowLeft, MessageSquare } from 'lucide-react';
import clsx from 'clsx';

import { Button } from '@/components/ui/button';
import type { VibeAgentBrief } from '@/context/ApiContext';
import { useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useUnsavedChangesActionGuard } from '@/context/useUnsavedChangesActionGuard';
import { isSelectableAgent, liveBotAgentNames } from '@/lib/bots';
import { desktopDragRegion } from '@/lib/desktopShell';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { canCreateLocalProject } from '@/lib/sessionInfo';
import { useTopicListEnabled } from '@/lib/topicList/useTopicListEnabled';
import type { UnsavedChangesActionAuthorization } from '@/lib/unsavedChangesRegistry';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { useIosKeyboardInset } from '@/lib/useIosKeyboardInset';
import { useNewSession, type NewSessionSendResult } from '@/lib/useNewSession';
import { AgentRoutePicker } from '../AgentRoutePicker';
import { Composer, type ComposerAttachment, type ComposerHandle } from '../Composer';
import { LazyNewProjectDialog } from '../LazyNewProjectDialog';
import { NewTopicChips } from './NewTopicChips';
import { clearNewTopicDraft, readNewTopicDraft, writeNewTopicDraft } from './newTopicDraft';

const preloadNewProjectDialog = () => {
  void LazyNewProjectDialog.preload().catch(() => {});
};

interface PendingNavigation {
  sessionId: string;
  seed: NewSessionSendResult | null;
  authorization: UnsavedChangesActionAuthorization | undefined;
}

/**
 * Full-page new-topic surface (ui/design: topics/one-list/phone-new-topic).
 *
 * The chat is created ONLY on the first explicit Send through the shared `useNewSession`
 * hook — never on opening the page — so changing Project before sending always creates
 * the chat in the final Project's folder. After sending, replaces this history entry with
 * `/chat/:id` carrying a seed of the first message so Back returns to the list and the
 * transcript paints immediately with zero empty-page flash.
 */
export const NewTopicPage: React.FC = () => {
  const topicListEnabled = useTopicListEnabled();
  if (!topicListEnabled) {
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

  const lastSentRef = useRef<NewSessionSendResult | null>(null);
  const ns = useNewSession({
    active: capabilities.can_chat,
    initialProjectId,
    loadErrorText: t('newSession.loadError'),
    createFailedText: t('newSession.createFailed'),
    errorText: t,
    onSent: (sent) => {
      lastSentRef.current = sent;
    },
  });

  const [initialDraft] = useState<string>(() => readNewTopicDraft());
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
    const { sessionId, seed, authorization } = pendingNavigation;
    const go = () =>
      navigate(`/chat/${encodeURIComponent(sessionId)}`, {
        replace: true,
        state: seed
          ? {
              topicSeed: {
                session: seed.session,
                message: seed.message,
              },
            }
          : undefined,
      });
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

  const selectedAgent = useMemo(() => {
    const name = ns.agentRoute.agent_name;
    if (name) {
      const match = selectableAgents.find((agent) => agent.name === name);
      if (match) return match;
    }
    if (ns.defaultAgentName) {
      const def = selectableAgents.find((agent) => agent.name === ns.defaultAgentName);
      if (def) return def;
    }
    return selectableAgents[0] ?? null;
  }, [ns.agentRoute.agent_name, ns.defaultAgentName, selectableAgents]);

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
    writeNewTopicDraft(text);
  }, []);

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
        || pendingNavigation !== null
      ) {
        return false;
      }
      const trimmed = text.trim();
      const hasPayload = trimmed.length > 0 || attachments.length > 0;
      if (!hasPayload) return false;

      // Keep the draft in storage in case send fails or the user detours through
      // NewProjectDialog.
      writeNewTopicDraft(text);

      if (ns.needsProject && canCreateProject) {
        setNewProjectOpen(true);
        return false;
      }

      const canCreate = ns.loaded && ns.target !== null && !ns.sending && !ns.uncertainSessionId;
      if (!canCreate) return false;

      const authorization = authorizeRouteAction();
      if (authorization === null) return false;

      sendingGuardRef.current = true;
      lastSentRef.current = null;
      try {
        const result = await ns.send(text, attachments, metadata);
        if (!currentRef.current.mounted) return false;
        if (result) {
          clearNewTopicDraft();
          const latestSent = lastSentRef.current as NewSessionSendResult | null;
          const seed = latestSent?.sessionId === result.sessionId ? latestSent : null;
          setPendingNavigation({ sessionId: result.sessionId, seed, authorization });
          return true;
        }
        return false;
      } finally {
        sendingGuardRef.current = false;
      }
    },
    [authorizeRouteAction, canCreateProject, ns, pendingNavigation],
  );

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

      {/* Empty transcript area (matches P10). */}
      <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-2.5 px-6 text-center">
        <MessageSquare className="size-8 text-muted/60" strokeWidth={1.6} aria-hidden="true" />
        <p className="text-[13px] text-muted">{t('chat.transcriptEmpty')}</p>
      </div>

      {/* Compose dock with the two chips right above the input. */}
      <div
        className="shrink-0 px-4 pb-[max(1rem,env(safe-area-inset-bottom))] pt-3 md:px-8 md:pb-4"
        style={{ background: 'linear-gradient(to top, var(--background) 65%, transparent)' }}
      >
        <div className="mx-auto flex w-full max-w-[780px] flex-col gap-2">
          {ns.error ? (
            <div
              role="alert"
              className="break-words rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink"
            >
              {ns.error}
              {ns.uncertainSessionId ? (
                <Link
                  className="ml-2 underline underline-offset-2"
                  to={`/chat/${encodeURIComponent(ns.uncertainSessionId)}`}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {t('newSession.inspectSession')}
                </Link>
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
            selectedProject={ns.target}
            onSelectProject={ns.setSelected}
            onNewProject={() => setNewProjectOpen(true)}
            disabled={ns.sending || pendingNavigation !== null}
          />

          <Composer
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
                disabled={ns.sending || pendingNavigation !== null}
                align="end"
                triggerClassName="max-w-[min(60vw,360px)]"
                speed={ns.speed}
                onSpeedChange={ns.setSpeed}
                shortcutEnabled={surfaceActive && !ns.sending && ns.loaded && pendingNavigation === null}
                onReturnFocus={() => composerRef.current?.focusInput()}
              />
            }
            onSend={handleSend}
            onDraftChange={handleDraftChange}
            initialDraft={initialDraft}
            placeholder={t('newSession.placeholder')}
            holdPlaceholder={t('voice.composer.homePlaceholder')}
            voiceTarget={{
              name: ns.target?.display_name ?? '',
              title: ns.target
                ? t('voice.composer.toNewSession', { project: ns.target.display_name })
                : t('voice.composer.toHere'),
            }}
            disabled={ns.sending || !ns.loaded || pendingNavigation !== null}
            sendDisabled={Boolean(ns.uncertainSessionId)}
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
          initialPath={ns.target?.folder_path}
          onClose={() => setNewProjectOpen(false)}
          onCreated={(project) => {
            setNewProjectOpen(false);
            ns.upsertSelectProject(project);
          }}
        />
      ) : null}
    </div>
  );
};
