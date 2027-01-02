import React, { useEffect, useMemo, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Plus } from 'lucide-react';

import { useApi } from '../context/ApiContext';
import { useBots } from '../context/BotsContext';
import { useInstanceAuthorization } from '../context/InstanceAuthorizationContext';
import { useToast } from '../context/ToastContext';
import { useWorkbenchInbox } from '../context/WorkbenchInboxContext';
import { usePendingVaultRequestsList } from '../context/PendingVaultRequestsContext';
import { usePendingDeviceRequestsList } from '../context/PendingDeviceRequestsContext';
import { mainBotStartsAtRecognition } from '../lib/appVoice';
import { MAIN_BOT_SESSION_ID, botSessionPath, type BotAvatar as BotAvatarSpec } from '../lib/bots';
import { selectNothingWhileHeld } from '../lib/fingerHold';
import { voiceConsentForPress } from '../lib/voiceConsent';
import { loadVoiceContext, type VoiceContext } from '../lib/voiceContext';
import { MobileTabBar, type BotCenterPhase, type ShellNavItem } from './MobileChrome';
import { useQuietTodoCount } from './workbench/todo/useQuietTodoCount';
import { MainBotHoldOverlay, MainBotVoiceToast } from './voice/MainBotVoice';
import { sendVoiceTakeMessage } from '../lib/voiceSendIdentity';
import { isAvatarEditing, useHoldToTalk, type HoldOver, type HoldPhase } from './voice/useHoldToTalk';

function useItemsWithLiveInboxBadge(items: ShellNavItem[]): ShellNavItem[] {
  const { t } = useTranslation();
  const needsLiveInboxBadge = items.some((item) => item.to === '/inbox' && item.badge === undefined);
  const inbox = useWorkbenchInbox({ feed: false });
  const { requests: pendingVaultRequests } = usePendingVaultRequestsList();
  const { requests: pendingDeviceRequests } = usePendingDeviceRequestsList();
  const liveBadge = needsLiveInboxBadge
    ? (inbox.badgeTotal ?? 0) + pendingVaultRequests.length + pendingDeviceRequests.length
    : 0;
  const { urgent: todo } = useQuietTodoCount({ badge: liveBadge, totalUnread: inbox.totalUnread ?? 0, unreadLoaded: inbox.unreadLoaded });
  const spokenName = todo > 0 ? t('workbench.inbox.navTodos', { count: todo }) : undefined;

  return useMemo(() => {
    if (!needsLiveInboxBadge) return items;
    return items.map((item) =>
      item.to === '/inbox' && item.badge === undefined
        ? { ...item, badge: liveBadge, todo, spokenName }
        : item,
    );
  }, [items, liveBadge, needsLiveInboxBadge, spokenName, todo]);
}

// The Workbench's phone tab bar and what sits in its middle. For everyone who can
// read the instance it is the main Bot: a tap opens its conversation, and pressing
// and holding speaks to it for those who can chat (ui/design: mobile/main-bot-voice/*);
// for a read-only person a hold does nothing.
// The main Bot's Session id is fixed, so the center is there from the first paint,
// with the main Bot's default name and mascot until the Bot list answers.
export const WorkbenchMobileTabBar: React.FC<{
  items: ShellNavItem[];
  /** Hides the bottom nav chrome (e.g. while the native keyboard is open) without unmounting an
   *  in-progress main-Bot voice or inline-edit flow. */
  barHidden?: boolean;
  /** Opens the new-session sheet; absent when this reader cannot start one. */
  onNewSession?: () => void;
}> = ({ items, barHidden = false, onNewSession }) => {
  const { t } = useTranslation();
  const { enabled, canManage, mainBot, mainBotUnavailable } = useBots();
  const { capabilities } = useInstanceAuthorization();
  const resolvedItems = useItemsWithLiveInboxBadge(items);
  if (enabled && !mainBotUnavailable && (canManage || mainBot !== null)) {
    return capabilities.can_chat
      ? <MainBotTabBar items={resolvedItems} barHidden={barHidden} />
      : <ReadOnlyMainBotTabBar items={resolvedItems} barHidden={barHidden} />;
  }
  if (barHidden) return null;
  return (
    <MobileTabBar
      items={resolvedItems}
      center={onNewSession ? { onClick: onNewSession, label: t('appShell.newSession'), icon: Plus } : undefined}
    />
  );
};

/** Read-only bar: the main Bot sits in the middle so a tap opens its conversation,
 *  with no hold-to-talk, no hands-free action, and no voice availability request. */
const ReadOnlyMainBotTabBar: React.FC<{ items: ShellNavItem[]; barHidden: boolean }> = ({ items, barHidden }) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { mainBot, displayName, statusBySession } = useBots();
  const { unreadBySession } = useWorkbenchInbox({ feed: false });
  if (barHidden) return null;
  const sessionId = mainBot?.session_id ?? MAIN_BOT_SESSION_ID;
  const name = mainBot ? displayName(mainBot) : t('bots.mainDefaultName');
  const avatar: BotAvatarSpec | null = mainBot ? mainBot.avatar : { kind: 'mascot' };
  const open = () => navigate(botSessionPath({ session_id: sessionId }));
  return (
    <MobileTabBar
      items={items}
      bot={{
        avatar,
        name,
        label: t('appShell.openMainBot', { name }),
        unread: unreadBySession[sessionId] ?? 0,
        running: statusBySession[sessionId] === 'running',
        onClick: open,
        phase: 'idle',
      }}
    />
  );
};

function centerPhase(phase: HoldPhase, progress: number, over: HoldOver | undefined): BotCenterPhase {
  if (phase === 'pressing') return progress <= 0 ? 'idle' : 'pressed';
  if (phase === 'starting' || phase === 'listening' || phase === 'recording') {
    return over && over !== 'home' ? 'away' : 'recording';
  }
  if (phase === 'armed') return over === 'away' ? 'armed' : 'away';
  if (phase === 'locked') return 'locked';
  if (phase === 'interrupted') return 'interrupted';
  if (phase === 'settling') return 'settling';
  return 'idle';
}

/** The Owner's bar: the main Bot in the middle, tap to open, hold to speak (with slide-to-Lock
 *  and slide-to-Edit). After a take the reader stays where they are; the toast's View opens it. */
const MainBotTabBar: React.FC<{ items: ShellNavItem[]; barHidden: boolean }> = ({ items, barHidden }) => {
  const { t } = useTranslation();
  const api = useApi();
  const { showToast } = useToast();
  const navigate = useNavigate();
  const { mainBot, displayName, statusBySession } = useBots();
  const { unreadBySession } = useWorkbenchInbox({ feed: false });
  const mainSessionId = mainBot?.session_id ?? MAIN_BOT_SESSION_ID;
  const name = mainBot ? displayName(mainBot) : t('bots.mainDefaultName');
  const avatar: BotAvatarSpec | null = mainBot ? mainBot.avatar : { kind: 'mascot' };
  const avatarRef = useRef<HTMLSpanElement | null>(null);
  const editInputRef = useRef<HTMLTextAreaElement | null>(null);
  const pendingFocusRef = useRef(false);
  const availableRef = useRef<boolean | null>(null);
  const prefetchedContextRef = useRef<{ sessionId: string; promise: Promise<VoiceContext> } | null>(null);
  const open = () => navigate(botSessionPath({ session_id: mainSessionId }));
  const hold = useHoldToTalk({
    send: (text, metadata) => sendVoiceTakeMessage(() => api.sendSessionMessage(mainSessionId, { text, metadata }), metadata),
    onTap: open,
    onUnsentAway: (kept) => showToast(t(kept ? 'voice.interrupted.sendFailed' : 'chat.queue.sendFailed'), 'error'),
    onRingStart: () => {
      if (availableRef.current === false || voiceConsentForPress() !== 'granted') return;
      if (prefetchedContextRef.current?.sessionId === mainSessionId) return;
      const promise = loadVoiceContext(api.listSessionMessages, mainSessionId);
      void promise.catch(() => undefined);
      prefetchedContextRef.current = { sessionId: mainSessionId, promise };
    },
    arcAnchor: () => avatarRef.current?.getBoundingClientRect() ?? null,
    inlineEdit: true,
    onEditStart: () => {
      pendingFocusRef.current = true;
      editInputRef.current?.focus({ preventScroll: true });
    },
    onSystemInterrupt: 'interrupt',
    context: () => {
      const prefetched = prefetchedContextRef.current;
      prefetchedContextRef.current = null;
      if (prefetched?.sessionId === mainSessionId) return prefetched.promise;
      return loadVoiceContext(api.listSessionMessages, mainSessionId);
    },
    // Kept on the device until sent; if it cannot be, it waits in the main Bot's composer.
    keep: () => ({ target: mainSessionId }),
    // A tap here is navigation: the instance may say that it opens no microphone (lib/appVoice).
    startsAtRecognition: mainBotStartsAtRecognition,
    holdSurface: 'main_bot_tab',
  });
  useEffect(() => {
    availableRef.current = hold.available;
  }, [hold.available]);
  useEffect(() => {
    if (hold.phase === 'idle') prefetchedContextRef.current = null;
  }, [hold.phase]);
  // iOS raises the keyboard only inside a user-activation event: retry focus on touchend / click.
  useEffect(() => {
    const retry = () => {
      if (!pendingFocusRef.current) return;
      pendingFocusRef.current = false;
      editInputRef.current?.focus({ preventScroll: true });
    };
    window.addEventListener('touchend', retry, true);
    window.addEventListener('click', retry, true);
    return () => {
      window.removeEventListener('touchend', retry, true);
      window.removeEventListener('click', retry, true);
    };
  }, []);
  const editing = isAvatarEditing(hold);
  const failedQuietly = hold.phase === 'interrupted' && hold.interruptReason === 'failed' && !hold.text.trim();
  const canSend = hold.phase === 'locked' || (hold.phase === 'interrupted' && Boolean(hold.text.trim()));
  const sendMode = canSend;
  const barPhase: BotCenterPhase = failedQuietly ? 'idle' : centerPhase(hold.phase, hold.progress, hold.over);
  return (
    <>
      <MobileTabBar
        items={items}
        bot={{
          avatar,
          name,
          label: t('appShell.openMainBot', { name }),
          unread: unreadBySession[mainSessionId] ?? 0,
          running: statusBySession[mainSessionId] === 'running',
          onClick: sendMode ? () => hold.sendLocked?.() : hold.phase === 'interrupted' && !failedQuietly ? () => undefined : open,
          phase: barPhase,
          canSend,
          avatarRef,
          hidden: editing || barHidden,
          onHandsFree: hold.available !== false ? () => void hold.startLocked?.() : undefined,
          handsFreeLabel: t('voice.recordHandsFreeTo', { name }),
          // The whole button is the hold's: the iOS App may recognise a hold on it itself.
          hold: {
            ...hold.bind,
            onPointerDown: (event) => {
              selectNothingWhileHeld(event);
              hold.bind.onPointerDown(event);
            },
            ref: hold.attachSurface,
          },
        }}
      />
      <MainBotHoldOverlay hold={hold} bot={{ name, avatar }} editInputRef={editInputRef} />
      <MainBotVoiceToast hold={hold} bot={{ name, avatar }} onView={open} />
    </>
  );
};
