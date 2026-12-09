import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode, type RefObject } from 'react';
import { useNavigate } from 'react-router-dom';
import { RotateCcw, Send } from 'lucide-react';
import { clsx } from 'clsx';
import { useTranslation } from 'react-i18next';

import { useApi } from '../../../context/ApiContext';
import { useBotOrderHold, useBots } from '../../../context/BotsContext';
import { useInstanceAuthorization } from '../../../context/InstanceAuthorizationContext';
import { botSessionPath, type BotAvatar as BotAvatarSpec } from '@/lib/bots';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { useIosKeyboardInset } from '@/lib/useIosKeyboardInset';
import { loadVoiceContext } from '@/lib/voiceContext';
import { Button } from '../../ui/button';
import type { HoldPointer } from '../../voice/ComposerHold';
import { MainBotVoiceToast, type HoldView } from '../../voice/MainBotVoice';
import { MOUSE_HOLD_GESTURE, useHoldToTalk, type HoldOver } from '../../voice/useHoldToTalk';
import { fallbackVoiceArc, measureVoiceArc, viewportArcRoot } from '../../voice/voiceArc';
import { VoiceArcOverlay } from '../../voice/VoiceArcOverlay';
import { VoiceCard, VoiceEditCard } from '../../voice/VoiceCard';
import { BotFace } from './BotFace';
import { BotHoldContext, type BotAvatarHold, type BotHoldValue, type HeldBot } from './BotHoldContext';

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
  const [target, setTarget] = useState<Target | null>(null);
  const targetRef = useRef<Target | null>(null);
  const tapRef = useRef<(() => void) | null>(null);
  const editInputRef = useRef<HTMLTextAreaElement | null>(null);
  const pendingFocusRef = useRef(false);
  const hold = useHoldToTalk({
    send: async (text, metadata) => {
      const bot = botForHandle(targetRef.current?.handle);
      if (!bot) return false;
      await api.sendSessionMessage(bot.session_id, { text, metadata });
      return true;
    },
    onTap: () => tapRef.current?.(),
    arcAnchor: () => (targetRef.current ? findAnchor(targetRef.current.handle)?.avatar ?? null : null),
    inlineEdit: true,
    onEditStart: () => {
      pendingFocusRef.current = true;
      editInputRef.current?.focus({ preventScroll: true });
    },
    // The held Bot's own conversation: its last reply and what the user last said to it.
    context: () => {
      const bot = botForHandle(targetRef.current?.handle);
      return bot ? loadVoiceContext(api.listSessionMessages, bot.session_id) : undefined;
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

  const { bind: gesture, phase, sendLocked } = hold;
  const bind = useCallback((bot: { handle: string }): BotAvatarHold => ({
    onPointerDown: (event, onTap) => {
      // The press a hold may take decides who the take goes to; a press while a take is pending
      // (or with another button) leaves it as it is.
      if (phase === 'idle' && event.button === 0) {
        const next: Target = { handle: bot.handle, pointer: event.pointerType === 'mouse' ? 'mouse' : 'touch' };
        targetRef.current = next;
        tapRef.current = onTap;
        setTarget(next);
      }
      gesture.onPointerDown(event);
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
      ? { handle: target.handle, phase, progress: hold.progress, pointer: target.pointer, over: hold.over }
      : null),
    [enabled, target, phase, hold.progress, hold.over],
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

/** The held avatar and its strip's row of avatars as they stand now: a strip's avatar carries
 *  `data-bot-hold-anchor`, its row `data-bot-strip-row`. */
function findAnchor(handle: string): { avatar: DOMRect; strip: DOMRect } | null {
  // A handle is lowercase ASCII letters, digits, and hyphens (bots.md D2): safe in the selector as is.
  const avatar = [...document.querySelectorAll<HTMLElement>(`[data-bot-hold-anchor="${handle}"]`)]
    .find((element) => element.getClientRects().length > 0);
  const strip = avatar?.closest('[data-bot-strip-row]');
  return avatar && strip ? { avatar: avatar.getBoundingClientRect(), strip: strip.getBoundingClientRect() } : null;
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
  const { t } = useTranslation();
  const desktop = useIsDesktop();
  const editSurfaceRef = useRef<HTMLDivElement | null>(null);
  useIosKeyboardInset(editSurfaceRef);
  const { phase } = hold;
  const quiet = phase === 'interrupted' && hold.interruptReason === 'failed' && !hold.text.trim();
  if (phase === 'idle' || phase === 'pressing' || quiet) return null;

  const anchor = findAnchor(handle);
  if (phase === 'editing' || (phase === 'settling' && (hold.settleFor === 'edit' || hold.settleFor === 'edit-send'))) {
    const sending = phase === 'settling' && hold.settleFor === 'edit-send';
    const settling = phase === 'settling' && hold.settleFor === 'edit';
    if (desktop) {
      return (
        <>
          <div className="fixed inset-0 z-40 touch-none" aria-hidden="true" />
          <div
            style={{ top: Math.max(16, (anchor?.avatar.top ?? 96) - 8) }}
            className="fixed left-[calc(var(--app-sidebar-w)+1rem)] z-50 w-full max-w-md"
          >
            <VoiceEditCard
              to={{ name: bot.name, avatar: bot.avatar }}
              value={hold.editText ?? hold.text}
              onChange={(next) => hold.setEditText?.(next)}
              settling={settling}
              sending={sending}
              onCancel={() => (hold.cancelEdit ? hold.cancelEdit() : hold.discard())}
              onSend={() => hold.sendEdited?.()}
              inputRef={editInputRef}
            />
          </div>
        </>
      );
    }
    return (
      <>
        <div className="fixed inset-0 z-40 touch-none" aria-hidden="true" />
        <div ref={editSurfaceRef} className="pointer-events-none fixed inset-0 z-50 flex flex-col justify-end">
          <div
            className="pointer-events-auto mx-auto w-full max-w-[560px] px-5"
            style={{ paddingBottom: 'max(env(safe-area-inset-bottom, 0px), 12px)' }}
          >
            <VoiceEditCard
              to={{ name: bot.name, avatar: bot.avatar }}
              value={hold.editText ?? hold.text}
              onChange={(next) => hold.setEditText?.(next)}
              settling={settling}
              sending={sending}
              onCancel={() => (hold.cancelEdit ? hold.cancelEdit() : hold.discard())}
              onSend={() => hold.sendEdited?.()}
              inputRef={editInputRef}
            />
          </div>
        </div>
      </>
    );
  }

  const root = viewportArcRoot();
  const geo = hold.geo
    ?? (anchor ? measureVoiceArc(anchor.avatar, root, { wide: desktop }) : null)
    ?? fallbackVoiceArc('avatar', root);
  const over: HoldOver = hold.over ?? (phase === 'armed' ? (pointer === 'mouse' ? 'away' : 'cancel') : 'home');
  const heard = Boolean(`${hold.text}${hold.stash}`.trim());
  const card = (
    <VoiceCard
      to={{ name: bot.name, avatar: bot.avatar }}
      phase={phase}
      text={hold.text}
      stash={hold.stash}
      seconds={hold.seconds}
      reason={hold.interruptReason ?? 'dropped'}
      level={hold.level}
      liveUnavailable={hold.liveUnavailable}
      captureState={hold.captureState}
      onCancel={hold.cancelSettling}
      actions={
        phase === 'interrupted' && hold.canRetry ? (
          <Button type="button" variant="outline" size="sm" className="gap-1.5" onClick={hold.retry}>
            <RotateCcw className="size-3.5" />
            {t('voice.retry')}
          </Button>
        ) : undefined
      }
    />
  );

  const sendMode = phase === 'locked' || (phase === 'interrupted' && Boolean(hold.text.trim()));
  return (
    <>
      <VoiceArcOverlay
        geo={geo}
        phase={phase}
        over={over}
        pointer={pointer}
        seconds={hold.seconds}
        heard={heard}
        interruptReason={hold.interruptReason}
        card={card}
        onSend={hold.sendLocked ?? hold.sendInterrupted}
        onCancel={hold.cancelLocked ?? hold.discard}
        onEdit={hold.editLocked}
        dialogLabel={t('voice.to', { name: bot.name })}
      />
      {sendMode && (
        <button
          type="button"
          onClick={() => hold.sendLocked?.()}
          aria-label={t('voice.send')}
          style={{
            left: anchor ? anchor.avatar.left + anchor.avatar.width / 2 : geo.rootLeft + geo.px,
            top: anchor ? anchor.avatar.top + anchor.avatar.height / 2 : geo.rootBottom - geo.pb,
          }}
          className={clsx(
            'fixed z-50 flex -translate-x-1/2 -translate-y-1/2 items-center justify-center rounded-full bg-surface transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
            phase === 'locked'
              ? 'voice-avatar-breathe scale-[1.08] shadow-glow-xl-mint ring-[3px] ring-mint'
              : 'scale-[1.08] shadow-glow-md-gold ring-[3px] ring-gold',
          )}
        >
          <BotFace avatar={bot.avatar} name={bot.name} size={anchor ? Math.max(36, Math.round(anchor.avatar.width - 4)) : 40} />
          <span className="absolute -bottom-1.5 -right-1.5 grid size-[22px] place-items-center rounded-full bg-mint text-primary-foreground shadow-sm">
            <Send className="size-3" />
          </span>
        </button>
      )}
    </>
  );
}
