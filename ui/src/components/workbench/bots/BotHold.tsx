import { Suspense, useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode, type RefObject } from 'react';
import { useNavigate } from 'react-router-dom';

import { useApi } from '../../../context/ApiContext';
import { useBotOrderHold, useBots } from '../../../context/BotsContext';
import { useInstanceAuthorization } from '../../../context/InstanceAuthorizationContext';
import { botSessionPath, type BotAvatar as BotAvatarSpec } from '@/lib/bots';
import { whenIdle } from '@/lib/chatPrefetch';
import { selectNothingWhileHeld } from '@/lib/fingerHold';
import { appRecordsEveryTake } from '@/lib/voiceRuntimeCore';
import { preloadableLazy } from '@/lib/preloadableLazy';
import { voiceConsentForPress } from '@/lib/voiceConsent';
import { loadVoiceContext, type VoiceContext } from '@/lib/voiceContext';
import { getLoadedVoiceRuntime, loadVoiceRuntime } from '@/lib/voiceRuntimeLoader';
import { ErrorBoundary } from '../../ui/error-boundary';
import type { HoldPointer } from '../../voice/ComposerHold';
import { MainBotVoiceToast, type HoldView } from '../../voice/MainBotVoice';
import { ApiError } from '../../../lib/apiClient/transport';
import { isCertainSendRefusal, isRetiredDuplicateReplay, noteCertainSendRefusal } from '../../../lib/voiceSendIdentity';
import { MOUSE_HOLD_GESTURE, useHoldToTalk } from '../../voice/useHoldToTalk';
import { BotHoldContext, type BotAvatarHold, type BotHoldValue, type HeldBot } from './BotHoldContext';

export const LazyBotHoldActiveLayer = preloadableLazy(() =>
  import('./BotHoldActiveLayer').then((m) => m.BotHoldActiveLayer),
);

// Hold a Bot's avatar to talk to it (docs/plans/bots.md D5): the hold-to-talk with 3-target arc
// (Lock up-left, Cancel straight up, Edit up-right) on the Bots strip, desktop and phone, the
// main Bot included. One hold serves every avatar, so the strip asks once whether voice is
// available and two avatars can never record at once. Edit turns the preview card into an
// editable text field in place with Send. A tap still opens the conversation and a right-click
// still opens the menu. After sending, the reader stays where they are; the toast's View opens it.

const AVATAR_HOLD_STYLE: CSSProperties = { WebkitTouchCallout: 'none', WebkitUserSelect: 'none', userSelect: 'none' };

type Target = { handle: string; pointer: HoldPointer };

type BindBotHold = (bot: { handle: string }) => BotAvatarHold;

const sameHeld = (a: HeldBot | null, b: HeldBot | null) =>
  a === b
  || (a !== null && b !== null
    && a.handle === b.handle
    && a.phase === b.phase
    && a.progress === b.progress
    && a.ringDurationMs === b.ringDurationMs
    && a.pointer === b.pointer
    && a.over === b.over);

/** One hold for every Bot avatar, its card, arc, edit card, and toast. Mounted once over the shell.
 *  Keeps a stable provider boundary around `children` so flipping `enabled` when an asynchronous
 *  non-owner roster arrives never remounts `AppShell`; only the sibling voice machinery mounts
 *  when the reader can both see Bots and chat (no `/api/asr/status` calls for read-only readers). */
export function BotHoldProvider({ children }: { children: ReactNode }) {
  const { enabled } = useBots();
  const { capabilities } = useInstanceAuthorization();
  const active = enabled && capabilities.can_chat;
  const bindImplRef = useRef<BindBotHold | null>(null);
  const [held, setHeld] = useState<HeldBot | null>(null);
  const updateHeld = useCallback((next: HeldBot | null) => {
    setHeld((prev) => (sameHeld(prev, next) ? prev : next));
  }, []);
  const bind = useCallback<BindBotHold>((bot) => ({
    onPointerDown: (event, onTap) => bindImplRef.current?.(bot).onPointerDown(event, onTap),
    onPointerMove: (event) => bindImplRef.current?.(bot).onPointerMove(event),
    onPointerUp: (event) => bindImplRef.current?.(bot).onPointerUp(event),
    onPointerCancel: (event) => bindImplRef.current?.(bot).onPointerCancel(event),
    onLostPointerCapture: (event) => bindImplRef.current?.(bot).onLostPointerCapture(event),
    onClick: (event) => bindImplRef.current?.(bot).onClick(event),
    onContextMenu: (event) => bindImplRef.current?.(bot).onContextMenu(event),
    style: AVATAR_HOLD_STYLE,
  }), []);
  const value = useMemo<BotHoldValue>(
    () => ({ held: active ? held : null, bind: active ? bind : undefined }),
    [active, held, bind],
  );

  return (
    <BotHoldContext.Provider value={value}>
      {children}
      {active && <ActiveBotHold bindImplRef={bindImplRef} onHeld={updateHeld} />}
    </BotHoldContext.Provider>
  );
}

/** The held avatar and its strip's row of avatars as they stand now: a strip's avatar carries
 *  `data-bot-hold-anchor`, its row `data-bot-strip-row`. */
function findAnchor(handle: string): { avatar: DOMRect; strip: DOMRect } | null {
  // A handle is lowercase ASCII letters, digits, and hyphens (bots.md D2): safe in the selector as is.
  const avatar = [...document.querySelectorAll<HTMLElement>(`[data-bot-hold-anchor="${handle}"]`)]
    .find((element) => element.getClientRects().length > 0);
  const strip = avatar?.closest('[data-bot-strip-row]');
  return avatar && strip ? { avatar: avatar.getBoundingClientRect(), strip: strip.getBoundingClientRect() } : null;
}

function ActiveBotHold({
  bindImplRef,
  onHeld,
}: {
  bindImplRef: React.RefObject<BindBotHold | null>;
  onHeld: (held: HeldBot | null) => void;
}) {
  const api = useApi();
  const navigate = useNavigate();
  const { enabled, botForHandle, displayName } = useBots();
  const botForHandleRef = useRef(botForHandle);
  useEffect(() => {
    botForHandleRef.current = botForHandle;
  }, [botForHandle]);
  const [target, setTarget] = useState<Target | null>(null);
  const targetRef = useRef<Target | null>(null);
  const tapRef = useRef<(() => void) | null>(null);
  const editInputRef = useRef<HTMLTextAreaElement | null>(null);
  const pendingFocusRef = useRef(false);
  const availableRef = useRef<boolean | null>(null);
  const prefetchedContextRef = useRef<{ sessionId: string; promise: Promise<VoiceContext> } | null>(null);
  const pendingPressRef = useRef<{ target: Target; onTap: () => void; prevTarget: Target | null } | null>(null);
  const previousTargetRef = useRef<Target | null>(null);
  const sendToBot = async (sessionId: string, text: string, metadata: Record<string, unknown>) => {
    try {
      await api.sendSessionMessage(sessionId, { text, metadata });
      return true;
    } catch (err) {
      const clientId = typeof metadata.client_message_id === 'string' ? metadata.client_message_id : undefined;
      if (clientId && err instanceof ApiError) {
        if (isRetiredDuplicateReplay(err.status, err.body)) return true;
        if (isCertainSendRefusal(err.status, err.body)) {
          noteCertainSendRefusal(clientId);
        }
      }
      return false;
    }
  };
  const hold = useHoldToTalk({
    send: async (text, metadata) => {
      const bot = botForHandle(targetRef.current?.handle);
      if (!bot) return false;
      return sendToBot(bot.session_id, text, metadata);
    },
    prepareSend: () => {
      // Capture handle synchronously before any FIFO queue wait, and re-check live roster at send
      // time via ref so a Bot removed while queued is never posted to.
      const handle = targetRef.current?.handle;
      return async (text, metadata) => {
        const bot = botForHandleRef.current(handle);
        if (!bot) return false;
        return sendToBot(bot.session_id, text, metadata);
      };
    },
    onPressAccepted: () => {
      const pending = pendingPressRef.current;
      if (!pending) return;
      prefetchedContextRef.current = null;
      previousTargetRef.current = pending.prevTarget;
      targetRef.current = pending.target;
      tapRef.current = pending.onTap;
      setTarget(pending.target);
    },
    onPressReattached: () => {
      // Press over a slow send ended as a tap/scroll/cancel before hold recognition: restore the
      // earlier send's Bot target so its retry card still names and retries the original Bot,
      // while leaving `tapRef` intact so a tap still opens the Bot that was tapped.
      const prev = previousTargetRef.current;
      previousTargetRef.current = null;
      if (!prev) return;
      targetRef.current = prev;
      setTarget(prev);
    },
    onTap: () => tapRef.current?.(),
    onRingStart: () => {
      if (availableRef.current === false || voiceConsentForPress() !== 'granted') return;
      const bot = botForHandle(targetRef.current?.handle);
      if (!bot) return;
      if (prefetchedContextRef.current?.sessionId === bot.session_id) return;
      const promise = loadVoiceContext(api.listSessionMessages, bot.session_id);
      void promise.catch(() => undefined);
      prefetchedContextRef.current = { sessionId: bot.session_id, promise };
    },
    arcAnchor: () => (targetRef.current ? findAnchor(targetRef.current.handle)?.avatar ?? null : null),
    inlineEdit: true,
    onEditStart: () => {
      pendingFocusRef.current = true;
      editInputRef.current?.focus({ preventScroll: true });
    },
    // The held Bot's own conversation: its last reply and what the user last said to it.
    context: () => {
      const bot = botForHandle(targetRef.current?.handle);
      if (!bot) return undefined;
      const prefetched = prefetchedContextRef.current;
      prefetchedContextRef.current = null;
      if (prefetched?.sessionId === bot.session_id) return prefetched.promise;
      return loadVoiceContext(api.listSessionMessages, bot.session_id);
    },
    // Kept on the device until sent; if it cannot be, it waits in that Bot's composer.
    keep: () => {
      const bot = botForHandle(targetRef.current?.handle);
      return bot ? { target: bot.session_id } : null;
    },
    gesture: (pointerType) => (pointerType === 'mouse' ? MOUSE_HOLD_GESTURE : {}),
    // The system taking the press (blur, background, a lost pointer) keeps what was heard, as the
    // composer's hold does: the card offers to send, edit, retry, or cancel.
    onSystemInterrupt: 'interrupt',
    holdSurface: 'bot_avatar',
  });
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
  // A Bot does not move under the avatar being held (D13), nor while its take waits on the reader.
  useBotOrderHold(hold.phase !== 'idle');
  useEffect(() => {
    availableRef.current = hold.available;
  }, [hold.available]);

  // Idle-prewarm AudioContext/AudioWorklet on desktop/Web (no getUserMedia / mic access) so
  // holding a Bot avatar on Home/Inbox does not cold-compile the worklet on first press.
  useEffect(() => {
    if (hold.available !== true || appRecordsEveryTake()) return;
    let cancelled = false;
    const cancelIdle = whenIdle(() => {
      if (cancelled) return;
      const loaded = getLoadedVoiceRuntime();
      if (loaded) {
        void loaded.prewarmVoiceCapture().catch(() => undefined);
      } else {
        void loadVoiceRuntime().then((runtime) => {
          if (!cancelled) void runtime.prewarmVoiceCapture().catch(() => undefined);
        }).catch(() => undefined);
      }
    });
    return () => {
      cancelled = true;
      cancelIdle();
    };
  }, [hold.available]);

  const { bind: gesture, phase, sendLocked } = hold;
  useEffect(() => {
    if (phase === 'idle') prefetchedContextRef.current = null;
  }, [phase]);
  const bind = useCallback((bot: { handle: string }): BotAvatarHold => ({
    onPointerDown: (event, onTap) => {
      // Offer the candidate target only if the hook actually accepts this press (`onPressAccepted`),
      // so refused presses (e.g. macOS Ctrl-click or another active capture) never redirect a
      // pending send or its retry card to another Bot.
      const candidate: Target = { handle: bot.handle, pointer: event.pointerType === 'mouse' ? 'mouse' : 'touch' };
      pendingPressRef.current = { target: candidate, onTap, prevTarget: targetRef.current };
      if (event.button === 0) selectNothingWhileHeld(event);
      try {
        gesture.onPointerDown(event);
      } finally {
        pendingPressRef.current = null;
      }
    },
    onPointerMove: gesture.onPointerMove,
    onPointerUp: gesture.onPointerUp,
    onPointerCancel: gesture.onPointerCancel,
    onLostPointerCapture: gesture.onLostPointerCapture,
    onClick: (event) => {
      gesture.onClick(event);
      if (event.defaultPrevented) return;
      // While locked or interrupted on this Bot's avatar, tapping the avatar sends instead of opening.
      if ((phase === 'locked' || phase === 'interrupted') && targetRef.current?.handle === bot.handle) {
        event.preventDefault();
        sendLocked?.();
      }
    },
    onContextMenu: gesture.onContextMenu,
    style: AVATAR_HOLD_STYLE,
  }), [gesture, phase, sendLocked]);

  useEffect(() => {
    bindImplRef.current = bind;
    return () => {
      bindImplRef.current = null;
    };
  }, [bindImplRef, bind]);

  const nextHeld = useMemo<HeldBot | null>(
    () => (enabled && target && phase !== 'idle'
      ? {
          handle: target.handle,
          phase,
          progress: hold.progress,
          ringDurationMs: hold.ringDurationMs,
          pointer: target.pointer,
          over: hold.over,
        }
      : null),
    [enabled, target, phase, hold.progress, hold.ringDurationMs, hold.over],
  );
  useEffect(() => {
    onHeld(nextHeld);
  }, [onHeld, nextHeld]);
  useEffect(() => () => onHeld(null), [onHeld]);

  const heldBot = target ? botForHandle(target.handle) : undefined;
  const face = heldBot ? { name: displayName(heldBot), avatar: heldBot.avatar } : null;
  // A take whose Bot is gone (removed while its take waited) has nowhere to go: it is discarded, so
  // the one hold every avatar shares is free again rather than waiting on a card nobody can see.
  const { discard } = hold;
  const orphaned = Boolean(target) && !heldBot && phase !== 'idle';
  useEffect(() => {
    if (orphaned) discard();
  }, [orphaned, discard]);
  if (!face || !target) return null;
  return (
    <>
      <BotHoldLayer hold={hold} bot={face} handle={target.handle} pointer={target.pointer} editInputRef={editInputRef} />
      <MainBotVoiceToast
        hold={hold}
        bot={face}
        placement="shell"
        onView={() => {
          if (heldBot) navigate(botSessionPath(heldBot));
        }}
      />
    </>
  );
}

/** The take's card, 3-target arc, or inline edit card anchored to the held Bot's strip avatar. */
export function BotHoldLayer({
  hold,
  bot,
  handle,
  pointer,
  editInputRef,
}: {
  hold: HoldView;
  bot: { name: string; avatar: BotAvatarSpec | null };
  handle: string;
  pointer: HoldPointer;
  editInputRef?: RefObject<HTMLTextAreaElement | null>;
}) {
  const { phase } = hold;
  useEffect(() => {
    if (phase === 'pressing') {
      void LazyBotHoldActiveLayer.preload().catch(() => undefined);
    }
  }, [phase]);
  const quiet = phase === 'interrupted' && hold.interruptReason === 'failed' && !hold.text.trim();
  if (phase === 'idle' || phase === 'pressing' || quiet) return null;
  return (
    <ErrorBoundary
      variant="inline"
      onError={() => {
        LazyBotHoldActiveLayer.reset();
        hold.discard();
      }}
      fallback={() => null}
    >
      <Suspense fallback={null}>
        <LazyBotHoldActiveLayer
          hold={hold}
          bot={bot}
          handle={handle}
          pointer={pointer}
          editInputRef={editInputRef}
        />
      </Suspense>
    </ErrorBoundary>
  );
}
