import * as React from 'react';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { Link, Navigate, useLocation, useNavigate, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ArrowLeft, Folder, Loader2, MessageSquare, X } from 'lucide-react';
import clsx from 'clsx';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { Button } from '@/components/ui/button';
import { useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useUnsavedChangesActionGuard } from '@/context/useUnsavedChangesActionGuard';
import { isSelectableAgent, liveBotAgentNames } from '@/lib/bots';
import { desktopDragRegion } from '@/lib/desktopShell';
import { getLocalSnapshotPrincipal } from '@/lib/localSnapshots';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { isTouchCapableDevice, takeCarriedKeyboard } from '@/lib/softKeyboard';
import { useTopicListEnabled } from '@/lib/topicList/useTopicListEnabled';
import type { UnsavedChangesActionAuthorization } from '@/lib/unsavedChangesRegistry';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { useIosKeyboardInset } from '@/lib/useIosKeyboardInset';
import { useNewSession } from '@/lib/useNewSession';
import { AgentRoutePicker } from '../AgentRoutePicker';
import { Composer, type ComposerAttachment, type ComposerHandle } from '../Composer';
import { NeutralAgentFace } from './NeutralAgentFace';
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
import { readNewTopicAddress } from './newTopicPath';

const NEW_TOPIC_POST_TIMEOUT_MS = 60_000;

interface PendingNavigation {
  sessionId: string;
  authorization: UnsavedChangesActionAuthorization | undefined;
}

/**
 * A topic not yet begun (ui/design: topics/one-list/phone-new-topic). With whom, and in which
 * Project, was said by the ＋ that led here and stands in the address (`newTopicPath`): this
 * page asks for nothing but the words.
 *
 * The chat is created ONLY on the first explicit Send through the shared `useNewSession` hook,
 * never on opening the page. Without a Project the topic stands at the top of the list, in none.
 * Once begun, a send finishes even if the user leaves the page (clearing the draft on success,
 * keeping words on failure, or recording the uncertain chat link). After sending, replaces this
 * history entry with `/chat/:id` so Back returns to the list.
 */
export const NewTopicPage: React.FC = () => {
  const topicListEnabled = useTopicListEnabled();
  const { capabilities } = useInstanceAuthorization();
  const [searchParams] = useSearchParams();
  if (!topicListEnabled || !capabilities.can_chat) {
    return <Navigate to="/" replace />;
  }
  const { partner, projectId } = readNewTopicAddress(searchParams);
  // Another face, or another Project's ＋, is another topic: nothing of this one carries over.
  return <NewTopicPageInner key={JSON.stringify([partner, projectId])} partnerHandle={partner} initialProjectId={projectId} />;
};

const NewTopicPageInner: React.FC<{ partnerHandle: string | null; initialProjectId: string | null }> = ({
  partnerHandle: who,
  initialProjectId,
}) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  const isDesktop = useIsDesktop();
  const surfaceActive = useRouteSurfaceActive();
  const { capabilities } = useInstanceAuthorization();
  const { bots, listed: botsListed, canManage: canTalkInTopics, displayName, botForHandle } = useBots();
  const authorizeRouteAction = useUnsavedChangesActionGuard();
  const surfaceRef = useRef<HTMLDivElement | null>(null);
  const composerRef = useRef<ComposerHandle>(null);
  useIosKeyboardInset(surfaceRef);

  const sendInFlight = useSyncExternalStore(
    subscribeNewTopicDraftState,
    () => isNewTopicSendInFlight(who),
    () => false,
  );
  const storedUncertain = useSyncExternalStore(
    subscribeNewTopicDraftState,
    () => readNewTopicUncertain(who),
    () => null,
  );
  const storedFailedError = useSyncExternalStore(
    subscribeNewTopicDraftState,
    () => readNewTopicFailedError(who),
    () => null,
  );
  const draftResetVersion = useSyncExternalStore(
    subscribeNewTopicDraftState,
    () => readNewTopicDraftResetVersion(who),
    () => 0,
  );

  const handleUncertain = useCallback((sessionId: string, errorMessage: string) => {
    writeNewTopicFailedError(who, null);
    writeNewTopicUncertain(who, { sessionId, error: errorMessage });
  }, [who]);

  const handleFailed = useCallback((errorMessage: string) => {
    writeNewTopicFailedError(who, errorMessage);
  }, [who]);

  // Only the owner opens topics with partners, and one removed meanwhile is nobody to write
  // to. While the partners are not read yet he can write and send: the server knows them.
  const partner = canTalkInTopics ? botForHandle(who) ?? null : null;
  const partnerName = who === null ? null : partner ? displayName(partner) : who;
  const partnerGone = who !== null && partner === null && (!canTalkInTopics || botsListed);

  const ns = useNewSession({
    active: capabilities.can_chat,
    initialProjectId,
    allowNoProject: true,
    partner: who,
    continueAfterUnmount: true,
    createTimeoutMs: NEW_TOPIC_POST_TIMEOUT_MS,
    postTimeoutMs: NEW_TOPIC_POST_TIMEOUT_MS,
    loadErrorText: t('newSession.loadError'),
    createFailedText: t('newSession.createFailed'),
    errorText: t,
    onUncertain: handleUncertain,
    onFailed: handleFailed,
  });

  // Only the Project whose ＋ opened this page. One that is gone (archived, or no longer
  // his) is no place: the topic then stands in no Project, where fewer people can read
  // it, never in another one.
  const activeProject = ns.target;
  const projectGone = ns.selectedId !== null && ns.loaded && activeProject === null;
  const { setSelected } = ns;
  useEffect(() => {
    if (projectGone) setSelected(null);
  }, [projectGone, setSelected]);

  const [draftSeed, setDraftSeed] = useState<{ version: number; text: string }>(() => ({
    version: draftResetVersion,
    text: readNewTopicDraft(who),
  }));
  if (draftSeed.version !== draftResetVersion) {
    setDraftSeed({ version: draftResetVersion, text: readNewTopicDraft(who) });
  }
  const initialDraft = draftSeed.text;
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

  // Which Agent is the Project's default, else the instance's, and never asked. If that
  // is a Bot's Agent or unset, explicitly pin the one shown on `ns`, so the model picker
  // and the create POST agree.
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

  // The composer's route picker switches only the model, effort and speed.
  const lockedAgents = useMemo(
    () => (selectedAgent ? [selectedAgent] : selectableAgents),
    [selectedAgent, selectableAgents],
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
    if (text !== readNewTopicDraft(who)) {
      writeNewTopicFailedError(who, null);
    }
    writeNewTopicDraft(who, text);
  }, [who]);

  const activeUncertain = useMemo(
    () =>
      ns.uncertainSessionId
        ? { sessionId: ns.uncertainSessionId, error: ns.error ?? t('newSession.sendUncertain') }
        : storedUncertain,
    [ns.error, ns.uncertainSessionId, storedUncertain, t],
  );
  const visibleError = activeUncertain?.error
    ?? (partnerGone ? t('topics.new.partnerGone') : null)
    ?? ns.error
    ?? storedFailedError;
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
        || isNewTopicSendInFlight(who)
        || pendingNavigation !== null
        || activeUncertain !== null
      ) {
        return false;
      }
      const trimmed = text.trim();
      const hasPayload = trimmed.length > 0 || attachments.length > 0;
      if (!hasPayload) return false;

      // Keep the draft in storage in case send fails, even after leaving.
      writeNewTopicDraft(who, text);

      if (!ns.loaded || partnerGone || projectGone || ns.sending) return false;

      const authorization = authorizeRouteAction();
      if (authorization === null) return false;

      sendingGuardRef.current = true;
      writeNewTopicFailedError(who, null);
      const startSignOut = readNewTopicSignOutVersion();
      const startPrincipal = getLocalSnapshotPrincipal();
      const sameReader = () => isSameNewTopicReader(startPrincipal, startSignOut);
      const endSend = beginNewTopicSend(who);
      try {
        const result = await ns.send(text, attachments, metadata);
        // Never mutate draft/uncertain storage after sign-out or an account switch;
        // return `true` so Composer does not restore the prior reader's text or
        // call onDraftChange into the new reader's storage.
        if (!sameReader()) return true;
        if (result) {
          // Clear draft unconditionally on success — even if the user left this
          // page while the send was in flight — so reopening never offers a duplicate.
          clearNewTopicDraft(who);
          if (currentRef.current.mounted) {
            setPendingNavigation({ sessionId: result.sessionId, authorization });
          }
          return true;
        }
        // Failed (or uncertain): ensure the words remain in the draft even if the
        // user left the page while the request was in flight.
        writeNewTopicDraft(who, text);
        return false;
      } finally {
        sendingGuardRef.current = false;
        endSend();
      }
    },
    [
      activeUncertain,
      authorizeRouteAction,
      ns,
      pendingNavigation,
      partnerGone,
      projectGone,
      who,
    ],
  );

  const handleDismissUncertain = useCallback(() => {
    writeNewTopicUncertain(who, null);
    ns.clearUncertain();
  }, [ns, who]);

  // Ready to write at once, also when the same face is tapped again. On a phone only while
  // the keyboard that tap raised is held: a page opened by its address raises none.
  useEffect(() => {
    const focus = () => composerRef.current?.focusInput();
    if (!takeCarriedKeyboard(focus) && !isTouchCapableDevice()) focus();
  }, [location.key]);

  return (
    <div
      ref={surfaceRef}
      data-new-topic-page=""
      className="fixed inset-x-0 bottom-0 top-[var(--macos-stale-login-session-notice-h,0px)] z-40 flex flex-col bg-background md:relative md:inset-auto md:z-auto md:-mx-10 md:-my-8 md:h-[var(--app-vvh)] md:bg-transparent"
    >
      {/* Header: Back, and whom it is with. Nothing to visualize, rename, or archive yet. */}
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
          {partnerName !== null
            ? <BotAvatar avatar={partner?.avatar ?? null} name={partnerName} size={24} inList />
            : <NeutralAgentFace backend={selectedAgent?.backend} size={24} />}
          <h1 className="-ml-1 min-w-0 truncate text-[15px] font-semibold text-foreground">
            {partnerName ?? t('topics.new.title')}
          </h1>
          {activeProject ? (
            <span data-new-topic-project={activeProject.id} className="ml-auto flex min-w-0 items-center gap-1 text-xs text-muted">
              <Folder className="size-3.5 shrink-0" aria-hidden="true" />
              <span className="truncate">{activeProject.display_name}</span>
            </span>
          ) : null}
        </div>
      </div>

      {/* Empty transcript area (matches P10); overflow-hidden keeps landscape/keyboard tight viewports clean. */}
      <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-2.5 overflow-hidden px-6 text-center">
        <MessageSquare className="size-8 shrink-0 text-muted/60" strokeWidth={1.6} aria-hidden="true" />
        <p className="text-[13px] text-muted">{t('chat.transcriptEmpty')}</p>
      </div>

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

          <Composer
            key={draftResetVersion}
            ref={composerRef}
            stageMedia
            layout="stacked"
            // A partner answers as itself, and takes no files here yet.
            attachable={who === null}
            actions={who !== null ? null : (
              <AgentRoutePicker
                presentation="compact"
                agentLocked
                value={ns.agentRoute}
                agents={lockedAgents}
                onChange={ns.setAgentRoute}
                disabled={busySending || !ns.loaded}
                align="end"
                triggerClassName="max-w-[min(60vw,360px)]"
                speed={ns.speed}
                onSpeedChange={ns.setSpeed}
                shortcutEnabled={surfaceActive && !busySending && ns.loaded}
                onReturnFocus={() => composerRef.current?.focusInput()}
              />
            )}
            onSend={handleSend}
            onDraftChange={handleDraftChange}
            initialDraft={initialDraft}
            placeholder={partnerName !== null ? t('bots.conversation.placeholder', { name: partnerName }) : t('newSession.placeholder')}
            holdPlaceholder={partnerName !== null
              ? t('voice.composer.botPlaceholder', { name: partnerName })
              : t('voice.composer.homePlaceholder')}
            voiceTarget={partnerName !== null ? { name: partnerName, avatar: partner?.avatar ?? null } : {
              name: activeProject?.display_name ?? '',
              title: activeProject
                ? t('voice.composer.toNewSession', { project: activeProject.display_name })
                : t('voice.composer.toHere'),
            }}
            // What is still being read holds back only the send, never his writing.
            disabled={busySending}
            sendDisabled={!ns.loaded || Boolean(activeUncertain) || partnerGone || projectGone}
          />
        </div>
      </div>
    </div>
  );
};
