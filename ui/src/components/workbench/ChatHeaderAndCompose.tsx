import { desktopDragRegion } from '../../lib/desktopShell';
import { createPortal } from 'react-dom';
import { useDesktopWindowChrome } from '../../context/DesktopWindowChromeContext';
import { forwardRef, memo, useEffect, useImperativeHandle, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { ArrowLeft, EyeOff, FilePenLine, History, MessageSquarePlus, Pencil, RotateCcw, Search, Square } from 'lucide-react';
import clsx from 'clsx';
import { useApi } from '../../context/ApiContext';
import { useToast } from '../../context/ToastContext';
import { useBots } from '../../context/BotsContext';
import { botSessionPath, isBotSessionId, type BotAvatar as BotAvatarSpec } from '../../lib/bots';
import { BotAvatar } from '../ui/bot-avatar';
import { BotConversationTitle } from './bots/BotSwitch';
import type { VoiceTarget } from '../voice/VoiceCard';
import type { VibeAgentBrief, WorkbenchSession } from '../../context/ApiContext';
import { isNativeShell } from '../../lib/native';
import { isIosDevice } from '../../lib/platform';
import { refreshFastModels } from '../../lib/modelLabelMemory';
import type { ShowPageLinkInfo } from '../../lib/showPageLinks';
import type { ShowPageAccess } from '../../lib/showPageAccess';
import { showPagePrivatePath } from '../../apps/showPageAvatar';
import { AgentRoutePicker } from './AgentRoutePicker';
import { findInChatShortcutLabel } from './chatShortcuts';
import { ChatSessionActionMenu, type SessionActionDescriptor } from './sessionActions';
import { ShowPageShareControl } from './ShowPageShareControl';
import { ShowPageAnnotateControl } from './ShowPageAnnotateControl';
import { ShowPageLaunchControl } from './ShowPageLaunchControl';
import type { AnnotationBridge } from './useShowPageAnnotation';
import { isEndedTopic, showPageControlActions, type SessionReadOnlyReason } from './sessionArchived';
import { InstallHint } from '../InstallHint';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Input } from '../ui/input';
import { Composer, type ComposerAttachment, type ComposerHandle, type ComposerProps } from './Composer';
import type { MentionReference } from '../../lib/mentions';
import { sessionAgentDisplayName } from './sessionAgentName';
import { agentDisplayLabel } from '@/lib/agentBackends';

export interface ComposeProps {
  composerRef: React.Ref<ComposerHandle>;
  /** The live route picker for the composer's action row; null when read-only. */
  actions: React.ReactNode;
  readVoiceContext: ComposerProps['readVoiceContext'];
  readHeldRevisions?: ComposerProps['readHeldRevisions'];
  onSend: (text: string, attachments?: ComposerAttachment[], references?: MentionReference[], metadata?: Record<string, unknown>) => void;
  busy: boolean;
  sessionId?: string;
  initialDraft: string | null;
  onDraftChange: (text: string) => void;
  onSearchAgents: ComposerProps['onSearchAgents'];
  onSearchSessions: ComposerProps['onSearchSessions'];
  // Read-only session: the composer is inert and explains why — which is the reason
  // this is the REASON and not a boolean. "Archived, read-only" is the wrong sentence
  // on a runtime-owned row that was never archived.
  readOnlyReason: SessionReadOnlyReason | null;
  /** A Bot's conversation, or a topic with it: the Bot's name, for the "working" placeholder. */
  botName?: string | null;
  /** An ended topic: writing in it brings it back, and the empty box says so. */
  ended?: boolean;
  /** A message sent while the Session works reaches it at once (the steer setting), as in a Bot's
   *  conversation, so the composer promises no queue. */
  sendsNow?: boolean;
  /** Who a message spoken by holding the composer goes to. */
  voiceTarget: VoiceTarget;
  /** The quote that goes with the next message. */
  above?: React.ReactNode;
  /** Keep attachments staged client-side while a brand-new topic is still being created. */
  stageMedia?: boolean;
  /** Observe live attachment list changes. */
  onAttachmentsChange?: (attachments: ComposerAttachment[]) => void;
  /** Declarative signal of whether the composer holds any unsent text, attachment, or voice capture. */
  onUnsentContentChange?: (hasUnsent: boolean) => void;
  /** Fires once the composer's input is mounted and ready to take over a carried keyboard. */
  onInputReady?: () => void;
}

export const Compose = memo(function Compose({ composerRef, actions, readVoiceContext, readHeldRevisions, onSend, busy, sessionId, initialDraft, onDraftChange, onSearchAgents, onSearchSessions, readOnlyReason, botName, ended = false, sendsNow, voiceTarget, above, stageMedia, onAttachmentsChange, onUnsentContentChange, onInputReady }: ComposeProps) {
  const { t } = useTranslation();
  const readOnly = readOnlyReason !== null;
  return (
    // shrink-0 pins the bar at the bottom of the fixed-height chat container; the
    // gradient fades the transcript out behind it (no opaque band / hard border)
    // so the input sits close to the bottom edge. The input row is the shared
    // <Composer>, also used by the Workbench home.
    <div
      className="shrink-0 px-4 pb-[max(1rem,env(safe-area-inset-bottom))] pt-3 md:px-8 md:pb-4"
      style={{ background: 'linear-gradient(to top, var(--background) 65%, transparent)' }}
    >
      <Composer
        ref={composerRef}
        onSend={onSend}
        // The chat draws a message as it leaves. A topic not begun yet makes its session first (`stageMedia`).
        drawsSent={!stageMedia}
        busy={busy}
        sessionId={sessionId}
        onInputReady={onInputReady}
        stageMedia={stageMedia}
        onAttachmentsChange={onAttachmentsChange}
        onUnsentContentChange={onUnsentContentChange}
        initialDraft={initialDraft}
        onDraftChange={onDraftChange}
        onSearchAgents={onSearchAgents}
        onSearchSessions={onSearchSessions}
        readVoiceContext={readVoiceContext}
        readHeldRevisions={readHeldRevisions}
        layout="stacked"
        above={above}
        actions={actions}
        // Read-only archived session: reuse the composer's own disabled +
        // placeholder props rather than swapping in a notice bar. ``busy`` is NOT
        // reliably false here — archive commits before the controller turn is
        // cancelled, and this page bootstraps ``working`` from the controller's
        // turn state — so the composer itself suppresses the busy branch while
        // ``disabled`` (``busyControls``), which is what keeps Stop off an archived
        // chat and lets this placeholder win. autoFocus is dropped so opening an
        // archived chat doesn't pop the keyboard on an inert box.
        disabled={readOnly}
        placeholder={
          readOnlyReason === 'system'
            ? // A runtime-owned row (the workspace-notifications session): the server
              // answers ``403 reserved_session`` here, so say what it receives rather
              // than "archived", which it is not.
              t('chat.compose.placeholderSystem')
            : readOnlyReason === 'archived'
              ? t('chat.compose.placeholderArchived')
              : ended
                ? t('topics.endedPlaceholder')
                : botName
                ? t('bots.conversation.placeholder', { name: botName })
                : undefined
        }
        // A Bot takes the user's message into the Turn it is on (docs/plans/bots.md
        // D4), so its conversation names who is working and promises no queue. Any
        // Session says the same, without a name, while the steer setting is on.
        busyPlaceholder={ended ? t('topics.endedPlaceholder') : botName
          ? t('bots.conversation.working', { name: botName })
          : sendsNow ? t('chat.compose.placeholderBusySteer') : undefined}
        busySendsNow={botName != null || sendsNow === true}
        // Where a hold would record, the Bot's line also names the gesture.
        holdPlaceholder={botName && !ended ? t('voice.composer.botPlaceholder', { name: botName }) : undefined}
        voiceTarget={voiceTarget}
        autoFocus={!readOnly}
      />
    </div>
  );
});

export interface TitleFieldHandle {
  startEditing: () => void;
}

// A Bot's empty conversation is the Bot greeting the user in its own voice: there
// is no automatic self-introduction, so this is what the user reads first (D5). A
// custom Bot adds the role the user wrote for it; the main Bot's role is Agent-facing
// text, so its caller passes none.
export const BotConversationEmpty: React.FC<{ name: string; avatar: BotAvatarSpec | null; role: string }> = ({ name, avatar, role }) => {
  const { t } = useTranslation();
  return (
    <div className="flex flex-1 flex-col items-center justify-center gap-3 px-6 text-center">
      {/* The conversation's own face: the mascot stands on the page, without a well. */}
      <BotAvatar avatar={avatar} name={name} size={64} />
      <div className="max-w-[420px] text-[15px] font-semibold text-foreground">{t('bots.conversation.emptyTitle', { name })}</div>
      {role && <div className="max-w-[440px] text-[13px] leading-relaxed text-foreground/80">{role}</div>}
      <div className="max-w-[440px] text-balance text-[13px] leading-relaxed text-muted">{t('bots.conversation.emptyBody', { name })}</div>
    </div>
  );
};

export interface ChatRoutePickerProps {
  session: WorkbenchSession;
  agents: VibeAgentBrief[];
  defaultAgentName: string | null;
  // Applies to the local row first, then persists — never awaited by the picker.
  onPatch: (changes: Partial<WorkbenchSession>) => void;
  /** A queued ``onPatch`` write is still in flight. */
  patchSaving?: boolean;
  working: boolean;
  /** A Bot's conversation: its Agent is internal to the Bot, so the picker shows
   *  and moves only the model, effort, and speed (docs/plans/bots.md D5); the
   *  server refuses any other route. */
  lockAgent?: boolean;
  /** True while this chat surface is visible and writable, so the switch-model
   *  shortcut can open the picker. */
  shortcutEnabled?: boolean;
  /** Return keyboard focus to the chat composer after closing the picker via keyboard. */
  onReturnFocus?: () => void;
}

// The live session's agent/model/effort picker, hosted by the composer's action
// row: the route is "who answers the next message", so it sits beside Send.
// Read-only sessions never mount it — their header names the frozen route.
export const ChatRoutePicker: React.FC<ChatRoutePickerProps> = ({ session, agents, defaultAgentName, onPatch, patchSaving, working, lockAgent = false, shortcutEnabled = false, onReturnFocus }) => {
  const { t } = useTranslation();
  const api = useApi();
  const defaultAgent = defaultAgentName ? agents.find((agent) => agent.name === defaultAgentName) : null;
  // Mirrors update_session's guard. A session with a NATIVE conversation can
  // still move to another backend: the server replaces the conversation and
  // hands the next turn a handoff (docs/plans/2026-10-22-session-backend-switch.md).
  // It stays on its backend while a turn is RUNNING (the in-flight turn binds
  // its native on the current route any moment) or as a pending fork. A bound
  // session also has no "default" choice, which would clear it to a blank
  // backend. A locked session with a KNOWN backend keeps the picker open for
  // same-backend agent/model changes; locked with a BLANK backend (the
  // global-default route mid-turn) has no valid choice at all — every concrete
  // pick would 409 — so the picker disables until the turn settles. Idle
  // blank-backend rows with a native (legacy, pre-backfill) stay enabled: the
  // server allows their one-time "initial pin".
  const concreteBackend = session.agent_backend?.trim() || null;
  // A fast turn's response confirms or contradicts the fast tier on its hop, so
  // the picker reads that answer again when one ends: the mark follows what ran.
  const fastBackend = session.speed === 'fast' ? (concreteBackend ?? defaultAgent?.backend ?? null) : null;
  const wasWorkingRef = useRef(working);
  useEffect(() => {
    if (wasWorkingRef.current && !working && fastBackend) refreshFastModels(api, fastBackend);
    wasWorkingRef.current = working;
  }, [api, fastBackend, working]);
  const nativeBound = Boolean(session.native_session_id);
  const pendingForkBackend =
    !session.native_session_id &&
    session.metadata?.created_via === 'session_fork' &&
    typeof session.metadata?.fork_source_backend === 'string'
      ? session.metadata.fork_source_backend.trim() || null
      : null;
  const backendLocked = working || Boolean(pendingForkBackend);
  const pinnedBackend = lockAgent
    ? concreteBackend
    : pendingForkBackend ?? (backendLocked ? concreteBackend : null);
  const canClearToDefault = !lockAgent && !backendLocked && !nativeBound;
  // A Bot's conversation shows only the model and effort: its Agent is the Bot's
  // own, read here only for its backend and default model.
  const pickableAgents = lockAgent ? agents.filter((agent) => agent.name === session.agent_name) : agents;
  const pickerDisabled = working && !concreteBackend && !pendingForkBackend;
  const defaultRoute = defaultAgent
    ? {
        agent_name: defaultAgent.name,
        agent_id: defaultAgent.id,
        agent_backend: defaultAgent.backend,
        agent_variant: defaultAgent.backend,
        model: defaultAgent.model,
        reasoning_effort: defaultAgent.reasoning_effort,
      }
    : undefined;
  const inheritsDefault = !session.agent_name && !session.agent_backend;
  return (
    <AgentRoutePicker
      presentation="compact"
      value={session}
      agents={pickableAgents}
      agentLocked={lockAgent}
      onChange={onPatch}
      saving={patchSaving}
      disabled={pickerDisabled}
      allowedBackends={pinnedBackend ? [pinnedBackend] : undefined}
      defaultLabel={
        canClearToDefault
          ? defaultAgent
            ? t('newSession.defaultAgentNamed', { name: agentDisplayLabel(defaultAgent, t('common.removedAssistant')) })
            : t('newSession.defaultAgent')
          : undefined
      }
      defaultRoute={defaultRoute}
      isDefaultRoute={inheritsDefault}
      triggerClassName="max-w-[min(60vw,360px)]"
      align="end"
      speed={session.speed ?? null}
      onSpeedChange={(speed) => {
        onPatch({ speed });
        // The latest choice is where the next new Session starts.
        void api.setFastModeDefault(speed === 'fast').catch(() => undefined);
      }}
      shortcutEnabled={shortcutEnabled}
      onReturnFocus={onReturnFocus}
    />
  );
};

export interface ChatHeaderBarProps {
  session: WorkbenchSession;
  agents: VibeAgentBrief[];
  defaultAgentName: string | null;
  // Applies to the local row first, then persists — never awaited by the header.
  onPatch: (changes: Partial<WorkbenchSession>) => void;
  onBack: () => void;
  // The EFFECTIVE mode (ChatPage passes ``showPageActive``): whether the page is
  // actually framed right now, which a read-only session is never.
  showPageMode: boolean;
  showPageBusy: boolean;
  onToggleShowPage: () => void;
  onPrepareShowPageLaunch: (sessionId: string) => Promise<boolean>;
  onShowPageVisibilityChange?: (payload: ShowPageLinkInfo) => void;
  onShareOpenChange?: (open: boolean) => void;
  annotation: AnnotationBridge;
  onAnnotateOpenChange?: (open: boolean) => void;
  // Read-only session: the title and the agent route render as static text — the
  // server refuses both edits (409 archived / 403 reserved) — and the Show Page action
  // cluster is withdrawn entirely (see showPageControlActions). The REASON, not a
  // boolean, because it also picks the badge: a runtime-owned row is not "Archived".
  readOnlyReason: SessionReadOnlyReason | null;
  writable?: boolean;
  showPageAccess?: ShowPageAccess | null;
  canOpenShowPage?: boolean;
  canManageShowPage?: boolean;
  canReadShowPageDetail?: boolean;
  canAnnotateShowPage?: boolean;
  canManageInstance?: boolean;
  canPinToDock?: boolean;
  // Shared session actions, rendered behind a ⋯ beside the title on desktop and
  // at the far right of the compact mobile bar. Empty (or absent) withdraws the
  // trigger — which is what a read-only session yields, since every one of those
  // writes is refused.
  sessionActions?: SessionActionDescriptor[];
  /** Open the in-conversation Find bar (avibe-bot/avibe#4238). */
  onOpenFind?: () => void;
  /** Open the Vibey Restore Points panel (desktop) or page (phone). */
  onOpenRestorePoints?: () => void;
  /** Open the Vibey Context Rewrite editor for this Session. */
  onOpenContextRewrite?: () => void;
  /** Stop what the Session is doing now, in whatever room. Given only while it works. */
  onStop?: () => void;
  /** Open the reset-conversation confirmation for a Bot's permanent Session. */
  onResetConversation?: () => void;
  /** Bring an ended partner topic back without writing (replaces End topic in ⋯). */
  onRestoreTopic?: () => void;
  restoringTopic?: boolean;
  // Lets the menu's Rename row focus the title field that already lives here.
  titleFieldRef?: React.Ref<TitleFieldHandle>;
  /** A topic with a partner: whose face stands before the title. */
  topicPartner?: { name: string; avatar: BotAvatarSpec | null } | null;
  /** True when a topic's partner has been removed from this instance. */
  partnerGone?: boolean;
}

// Exported for the read-only regression test (ChatArchivedReadOnly.test.tsx),
// which renders the header alone rather than mounting the whole page.
export const ChatHeaderBar = memo(function ChatHeaderBar({ session, agents, defaultAgentName, onPatch, onBack, showPageMode, showPageBusy, onToggleShowPage, onPrepareShowPageLaunch, onShowPageVisibilityChange, onShareOpenChange, annotation, onAnnotateOpenChange, readOnlyReason, writable = readOnlyReason === null, showPageAccess = null, canOpenShowPage = true, canManageShowPage = true, canReadShowPageDetail = writable, canAnnotateShowPage = writable, canManageInstance = false, canPinToDock = false, sessionActions, onOpenFind, onOpenRestorePoints, onOpenContextRewrite, onStop, onResetConversation, onRestoreTopic, restoringTopic = false, titleFieldRef, topicPartner = null, partnerGone = false }: ChatHeaderBarProps) {
  const { t } = useTranslation();
  // A Bot's conversation (docs/plans/bots.md D5) shows the Bot — avatar and display
  // name, on a phone also the switch to the other Bots (BotConversationTitle) — in
  // place of the editable title, with its profile and "Hide details" in the ⋯ menu.
  // Its id says it is a Bot's before the Bot list answers; until then the title stays static.
  const { botForSession, botForHandle, openProfile: openBotProfile, setHideDetails } = useBots();
  const { showToast } = useToast();
  const conversationBot = botForSession(session.id);
  const botConversation = isBotSessionId(session.id) || Boolean(conversationBot) || session.metadata?.kind === 'bot';
  const isBotTarget = Boolean(
    conversationBot
    || (botConversation
      && !session.project_id
      && (session.metadata?.kind === 'bot' || session.metadata?.kind === 'main')),
  );
  const windowChrome = useDesktopWindowChrome();
  const readOnly = !writable;
  const sessionReadOnly = readOnlyReason !== null;
  const showPageActions = showPageControlActions(sessionReadOnly && !isEndedTopic(session), showPageMode);
  const showLaunchControl = showPageActions.visualize && (showPageMode || canOpenShowPage);
  // Share lives ONLY while the page is framed (owner ruling 2026-08-17): the
  // chat header never carries it, for anyone — access-only managers reach it
  // from the framed view (or the app window title bar) instead.
  const showShareControl = showPageActions.share && canManageShowPage;
  // ``!readOnly`` twice over: useSessionActions already yields an empty list for a
  // read-only session, and the withdrawal is re-stated here so this header cannot
  // grow a ⋯ full of guaranteed-409 rows if a future caller passes actions anyway.
  // What the partner's main chat offers about the partner, every topic with it offers, but for what decides
  // how much of its work is shown: that stands in the main chat alone.
  const partner = session.visibility === 'topic'
    ? (partnerGone || session.person_id === null ? undefined : botForHandle(session.partner))
    : conversationBot;
  const botActions: SessionActionDescriptor[] = partner && writable
    ? [
        {
          id: 'profile',
          group: 'organize',
          icon: Pencil,
          label: t('bots.conversation.editProfile'),
          onSelect: () => openBotProfile({ kind: 'edit', handle: partner.handle }),
        },
        ...(conversationBot
          ? [
              {
                id: 'details' as const,
                group: 'organize' as const,
                icon: EyeOff,
                label: t('bots.conversation.hideDetails'),
                checked: conversationBot.hide_details,
                onSelect: () => {
                  void setHideDetails(conversationBot.handle, !conversationBot.hide_details).then((saved) => {
                    if (!saved) showToast(t('bots.conversation.hideDetailsFailed'), 'error');
                  });
                },
              },
            ]
          : []),
        ...(onResetConversation
          ? [
              {
                id: 'reset' as const,
                group: 'lifecycle' as const,
                icon: MessageSquarePlus,
                label: t('bots.conversation.reset'),
                danger: true,
                onSelect: onResetConversation,
              },
            ]
          : []),
      ]
    : [];
  const findActions: SessionActionDescriptor[] = onOpenFind && !showPageMode
    ? [
        {
          id: 'find',
          group: 'find',
          icon: Search,
          label: t('chat.find.menuAction'),
          hint: findInChatShortcutLabel(),
          onSelect: onOpenFind,
        },
      ]
    : [];
  const restorePointsActions: SessionActionDescriptor[] = onOpenRestorePoints && !showPageMode
    ? [
        {
          id: 'restorePoints',
          group: 'continue',
          icon: History,
          label: t('chat.restorePoints.menuAction'),
          onSelect: onOpenRestorePoints,
        },
      ]
    : [];
  const contextRewriteActions: SessionActionDescriptor[] = onOpenContextRewrite && !showPageMode
    ? [
        {
          id: 'contextRewrite',
          group: 'continue',
          icon: FilePenLine,
          label: t('chat.contextRewrite.menuAction'),
          onSelect: onOpenContextRewrite,
        },
      ]
    : [];
  // The one place a chat is stopped from: last, so nothing above it moves as work begins and ends.
  const stopActions: SessionActionDescriptor[] = onStop
    ? [{ id: 'stop', group: 'stop', icon: Square, label: t('chat.stopNow'), danger: true, onSelect: onStop }]
    : [];
  // An ended partner topic puts Bring back in place of End topic at the top of ⋯.
  const restoreTopicActions: SessionActionDescriptor[] = onRestoreTopic
    ? [
        {
          id: 'restore',
          group: 'end',
          icon: RotateCcw,
          label: t('chat.archived.restore'),
          mint: true,
          pending: restoringTopic,
          disabled: restoringTopic,
          onSelect: onRestoreTopic,
        },
      ]
    : [];
  const baseWritableActions = [...restoreTopicActions, ...botActions, ...(sessionActions ?? [])];
  const writableHeaderActions = writable
    ? [
        ...baseWritableActions.filter((action) => action.group !== 'lifecycle'),
        ...restorePointsActions,
        ...contextRewriteActions,
        ...baseWritableActions.filter((action) => action.group === 'lifecycle'),
        ...stopActions,
      ]
    : [];
  // Ending a topic is what its menu is opened for most, so it stands first.
  const headerSessionActions = [...findActions, ...writableHeaderActions]
    .sort((a, b) => Number(b.group === 'end') - Number(a.group === 'end'));
  const hasSessionActions = headerSessionActions.length > 0;
  // Compact also serves narrow desktop windows, which keep their session menu.
  const mobileDevice = isNativeShell() || isIosDevice()
    || (typeof navigator !== 'undefined' && /Android/i.test(navigator.userAgent));
  const showCompactSessionActions = hasSessionActions && !(mobileDevice && showPageMode);
  const defaultAgent = defaultAgentName ? agents.find((agent) => agent.name === defaultAgentName) : null;
  const sessionAgentLabel = sessionAgentDisplayName(session, agents, t('common.removedAssistant'));
  const header = (
    // A single compact row (ui/design: chat/header/title-hover): back button + click-to-edit
    // title and the session menu on the left, page controls on the right. The
    // live agent/model/effort picker sits in the composer's action row (see
    // ChatRoutePicker); a read-only session names its frozen route here. The bar
    // runs edge-to-edge (the page root cancels the shell padding) with a
    // hairline bottom border separating it from the scrolling transcript.
    // No project-id pill and no override banner — both were noise the user
    // flagged (regression feedback #1/#3).
    <div data-chat-header="" data-tauri-drag-region={desktopDragRegion()} className={clsx(
      'h-[calc(2.75rem+env(safe-area-inset-top))] shrink-0 border-b border-border bg-background/92 px-4 pt-[env(safe-area-inset-top)] backdrop-blur',
      'md:h-auto md:bg-chrome/70 md:px-8 md:py-2.5 md:pt-2.5',
      windowChrome && 'md:h-full',
    )}>
      <div data-tauri-drag-region={desktopDragRegion()} className={clsx(
        'mx-auto flex h-full w-full max-w-[1080px] items-center gap-3 md:h-auto',
        windowChrome && 'md:h-full',
      )}>
        <Button
          type="button"
          variant="outline"
          size="icon"
          onClick={onBack}
          aria-label={t('chat.back')}
          className="size-7 shrink-0"
        >
          <ArrowLeft className="size-3.5" />
        </Button>
        {topicPartner && (partner ? (
          // The way to its main chat, where its work stands.
          <Link
            to={botSessionPath(partner)}
            aria-label={topicPartner.name}
            title={t('bots.openConversation')}
            className="relative -mr-1 inline-grid shrink-0 rounded-full after:absolute after:-inset-1.5 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <BotAvatar avatar={topicPartner.avatar} name={topicPartner.name} size={28} />
          </Link>
        ) : (
          <span role="img" aria-label={topicPartner.name} title={topicPartner.name} className="-mr-1 inline-grid shrink-0">
            <BotAvatar avatar={topicPartner.avatar} name={topicPartner.name} size={28} />
          </span>
        ))}
        {conversationBot ? (
          <BotConversationTitle bot={conversationBot} />
        ) : (
          <TitleField
            key={session.id}
            ref={titleFieldRef}
            title={session.title}
            caption={topicPartner?.name}
            onCommit={(title) => onPatch({ title })}
            readOnly={readOnly || sessionReadOnly || botConversation}
          />
        )}
        {/* Desktop: the session menu belongs to the session's name, so it sits
            right after the title rather than among the page-level controls on
            the right. Mobile keeps its own trigger at the far right below. */}
        {hasSessionActions && (
          <ChatSessionActionMenu
            actions={headerSessionActions}
            label={t('workbench.sessionActions')}
            viewport="wide"
          />
        )}
        {!showPageMode && session.context_edited === true && (
          <Badge
            variant="warning"
            data-session-context-edited=""
            className="shrink-0 px-1.5 py-0 text-[10px] font-medium"
          >
            <Pencil className="size-2.5" aria-hidden="true" />
            {t('chat.contextEditedBadge')}
          </Badge>
        )}
        {/* Hidden while the Show Page is open so the view gets the full width.
            On a read-only session the route is frozen, so show it as static text
            plus a badge naming WHY; a live session picks its route in the
            composer instead. A runtime-owned
            row has no backend at all (``agent_backend`` is empty by design), so the
            agent name — which would fall back to the default agent's, naming a route
            this session will never run — is omitted there rather than invented. */}
        {!showPageMode && (readOnly || sessionReadOnly) && (!isBotTarget || readOnlyReason !== null) && (
          <div className="flex min-w-0 shrink-0 items-center gap-1.5">
            {readOnlyReason !== 'system' && !isBotTarget && !topicPartner && (
              <span className="truncate text-[12px] font-medium text-muted">
                {sessionAgentLabel || (defaultAgent ? agentDisplayLabel(defaultAgent, t('common.removedAssistant')) : t('newSession.defaultAgent'))}
              </span>
            )}
            {readOnlyReason && (
              <Badge variant="secondary" className="shrink-0 px-1.5 py-0 text-[10px] font-bold">
                {readOnlyReason === 'system' ? t('common.systemSession') : t(session.visibility === 'topic' ? 'archived.title' : 'common.archived')}
              </Badge>
            )}
          </div>
        )}
        {/* Chat hides the brand header, so mount the install nudge here too —
            IM-launched users often land straight in a chat. Renders only on iOS
            Safari + not-installed; null otherwise. Hidden below `sm` (640px) so
            phone-width headers keep the avatar, name, chevron/count, and page
            controls (the Share panel carries the Safari Add-to-Home-Screen
            instruction); `sm:contents` restores the flex item at wider widths
            with zero gap when InstallHint returns null (ui/design:
            chat/header/phone-safari-show-page). */}
        <div className="hidden sm:contents">
          <InstallHint />
        </div>
        {/* Right-aligned actions. The Show Page toggle swaps the chat surface for
            this session's Show Page (the header bar stays); first open initializes
            the page and puts the build request into the composer, unsent. It shows its label on desktop and stays
            icon-only on mobile. In Show Page mode a Share control sits beside the
            back-to-chat button. */}
        {/* In Show Page mode the order is: annotation control, launch/back, Share.
            Share exists only there — never on the plain chat header. */}
        {(showLaunchControl || showShareControl || showCompactSessionActions) && (
          <div className="ml-auto flex items-center gap-1.5">
            {showPageActions.annotate && canAnnotateShowPage && (
              <ShowPageAnnotateControl
                state={annotation.state}
                onEnable={annotation.enable}
                onDisable={annotation.disable}
                onSetMode={annotation.setMode}
                onPopoverOpenChange={onAnnotateOpenChange}
              />
            )}
            {showLaunchControl && (
              <ShowPageLaunchControl
                sessionId={session.id}
                title={session.title}
                showPageMode={showPageMode}
                busy={showPageBusy}
                onToggle={onToggleShowPage}
                onPrepareLaunch={onPrepareShowPageLaunch}
              />
            )}
            {showShareControl && (
              <ShowPageShareControl
                key={session.id}
                sessionId={session.id}
                showRoute={showPagePrivatePath(session.id)}
                initialAccess={showPageAccess}
                canReadDetail={canReadShowPageDetail}
                canManageInstance={canManageInstance}
                canPinToDock={canPinToDock}
                onPayloadChange={onShowPageVisibilityChange}
                onOpenChange={onShareOpenChange}
              />
            )}
            {showCompactSessionActions && (
              <ChatSessionActionMenu
                actions={headerSessionActions}
                label={t('workbench.sessionActions')}
                viewport="compact"
              />
            )}
          </div>
        )}
      </div>
    </div>
  );
  return windowChrome ? createPortal(header, windowChrome) : header;
});

interface TitleFieldProps {
  title: string | null;
  onCommit: (next: string | null) => void;
  /** Whom the chat is with, small under the title (a topic with a partner). */
  caption?: string;
  // Archived session: render the title as plain text, with no edit affordance.
  readOnly?: boolean;
}

const TitleField = forwardRef<TitleFieldHandle, TitleFieldProps>(({ title, caption, onCommit, readOnly }, ref) => {
  const { t } = useTranslation();
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(title ?? '');
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    setValue(title ?? '');
  }, [title]);

  useEffect(() => {
    if (editing) inputRef.current?.focus();
  }, [editing]);

  // The ⋯ menu's Rename row drives the header title the user already sees
  // instead of opening a second dialog for the same field. Inert while
  // read-only, where the title is static text with no input to focus.
  useImperativeHandle(
    ref,
    () => ({
      startEditing: () => {
        if (readOnly) return;
        setEditing(true);
        inputRef.current?.focus();
      },
    }),
    [readOnly],
  );

  const captioned = caption === undefined ? null : (
    <>
      <span className="max-w-full truncate text-sm font-semibold leading-tight text-foreground">{title || t('chat.untitled')}</span>
      <span className="max-w-full truncate text-xs font-normal leading-tight text-muted">{caption}</span>
    </>
  );

  if (readOnly) {
    if (captioned) return <span className="flex min-w-0 flex-1 flex-col items-start">{captioned}</span>;
    return (
      <span className="min-w-0 flex-1 truncate text-[16px] font-bold text-foreground">
        {title || t('chat.untitled')}
      </span>
    );
  }

  if (!editing) {
    // A hover surface, not a trailing pencil, says "click to rename": the session
    // menu sits right after the title, and a hidden pencil would hold a blank gap
    // between the two.
    return (
      <button
        type="button"
        onClick={() => setEditing(true)}
        className={clsx(
          '-mx-1.5 inline-flex min-w-0 truncate rounded-md px-1.5 py-0.5 text-left text-foreground transition-colors hover:bg-wash',
          captioned ? 'flex-col items-start' : 'items-center text-[16px] font-bold',
        )}
      >
        {captioned ?? <span className="truncate">{title || t('chat.untitled')}</span>}
      </button>
    );
  }

  const commit = (next: string) => {
    const trimmed = next.trim();
    if (trimmed === (title ?? '')) {
      setEditing(false);
      return;
    }
    onCommit(trimmed || null);
    setEditing(false);
  };

  return (
    <Input
      ref={inputRef}
      value={value}
      onChange={(e) => setValue(e.target.value)}
      onBlur={() => commit(value)}
      onKeyDown={(e) => {
        if (e.key === 'Enter') commit(value);
        if (e.key === 'Escape') {
          setValue(title ?? '');
          setEditing(false);
        }
      }}
      placeholder={t('chat.titlePlaceholder')}
      className="h-8 flex-1 px-2 text-[15px] font-bold"
    />
  );
});
TitleField.displayName = 'TitleField';
