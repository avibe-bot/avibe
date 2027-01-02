import React, { type CSSProperties } from 'react';
import { Link, NavLink, useLocation } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import { ChevronDown, Loader2, Mic, Send, X } from 'lucide-react';

import { Button } from './ui/button';
import { InstallHint } from './InstallHint';
import { DirectTag } from './DirectTag';
import { accountHeaderAvatarClassName, accountInitialFor } from './AccountAvatar';
import { BotFace } from './workbench/bots/BotFace';
import type { BotAvatar as BotAvatarSpec } from '../lib/bots';
import { useAuthAccount } from '../lib/useAuthAccount';
import { nativeShowAccount, nativeShowInstances } from '../lib/native';
import { useNativeInstanceName } from '../lib/useNativeInstanceName';
import logoImg from '../assets/logo.png';

// The mobile shell's chrome as views (props only), so AppShell keeps the data and
// design frames can draw them (ui/design/AGENTS.md).

const badgeLabel = (count: number) => (count > 99 ? '99+' : String(count));

export type ShellNavItem = {
  to?: string;
  label: string;
  icon: React.ComponentType<{ className?: string }>;
  match?: (pathname: string) => boolean;
  badge?: number;
  /** Things that wait to be done, shown quietly where `badge` shows nothing. */
  todo?: number;
  onClick?: () => void;
};

export const MobileNavLink: React.FC<{ item: ShellNavItem }> = ({ item }) => {
  const { t } = useTranslation();
  const location = useLocation();
  const active = item.match ? item.match(location.pathname) : location.pathname === item.to;
  const Icon = item.icon;

  // A tab answers a press like any control (docs/plans/web-ui-motion.md M8); an unselected tab's
  // colour step is the wash a selected one rests on.
  const className = clsx(
    'press flex min-w-0 flex-1 flex-col items-center justify-center gap-1 rounded-lg px-1 py-2 text-[10px] max-[359px]:px-0 max-[359px]:tracking-tight',
    active ? 'bg-mint/[0.08] text-mint-ink' : 'text-muted active:bg-mint/[0.08]'
  );
  const inner = (
    <>
      {/* Fixed-height icon slot so every tab's icon row is the same height and
          centers on one line — the workbench circle no longer protrudes above
          its siblings. */}
      <span className="relative flex h-7 items-center justify-center">
        <Icon className="size-4" />
        {item.badge ? (
          <span className="absolute -right-2 -top-1.5 min-w-[14px] rounded-full bg-mint px-1 text-center font-mono text-[9px] font-bold leading-[14px] text-primary-foreground">
            {badgeLabel(item.badge)}
          </span>
        ) : item.todo ? (
          // The unread pill's shape and place without its colour; a screen reader hears what the number counts.
          // ui/design: inbox/todo-count/phone-todos
          <span
            data-nav-todo-count=""
            className="absolute -right-2 -top-1.5 min-w-[14px] rounded-full border border-muted/60 bg-chrome px-1 text-center font-mono text-[9px] font-bold leading-[12px] text-foreground"
          >
            <span aria-hidden="true">{badgeLabel(item.todo)}</span>
            <span className="sr-only">{t('todo.waitingCount', { count: item.todo })}</span>
          </span>
        ) : null}
      </span>
      <span className="max-w-full truncate">{item.label}</span>
    </>
  );

  if (item.onClick) {
    return <button type="button" onClick={item.onClick} className={className}>{inner}</button>;
  }
  return <NavLink to={item.to ?? '#'} className={className}>{inner}</NavLink>;
};

export type CenterButton = { label: string; icon: React.ComponentType<{ className?: string }>; to?: string; onClick?: () => void };

/** Where a press on the center is (ui/design: mobile/main-bot-voice/*): resting, pressed (not
 *  yet a hold), recording, away (finger slid onto an arc target), armed (mouse off-box cancel),
 *  locked / interrupted (avatar is now Send), or released and settling. */
export type BotCenterPhase = 'idle' | 'pressed' | 'recording' | 'away' | 'armed' | 'locked' | 'interrupted' | 'settling';

/** The pointer handlers a press-and-hold puts on the center (`useHoldToTalk().bind`). */
export type BotCenterHold = Pick<
  React.DOMAttributes<HTMLButtonElement>,
  'onPointerDown' | 'onPointerMove' | 'onPointerUp' | 'onPointerCancel' | 'onLostPointerCapture' | 'onContextMenu' | 'onClick'
> & {
  style?: CSSProperties;
  /** The button itself, for the iOS App's own hold recognition (`useHoldToTalk().attachSurface`). */
  ref?: React.Ref<HTMLButtonElement>;
};

/** The main Bot in the middle of the bar (ui/design: mobile/workbench-tab/team): its
 *  avatar lifted above the bar's edge, its unread count, its running dot, its name. A
 *  tap opens its conversation; with `hold`, pressing and holding speaks to it. */
export type BotCenter = {
  avatar: BotAvatarSpec | null;
  name: string;
  /** The accessible name: what a tap does. */
  label: string;
  unread: number;
  running: boolean;
  onClick: () => void;
  phase?: BotCenterPhase;
  hold?: BotCenterHold;
  /** Ref attached to the circular avatar span so the 3-target arc centers on it. */
  avatarRef?: React.Ref<HTMLSpanElement>;
  /** VoiceOver / Switch Control action: starts a take already locked (all tap buttons). */
  onHandsFree?: () => void;
  /** Accessible label for the hands-free action. */
  handsFreeLabel?: string;
  /** Whether tapping the raised center avatar sends (locked, or interrupted with heard words). */
  canSend?: boolean;
  /** Hides the tab bar while the avatar's inline edit card owns the bottom of the screen. */
  hidden?: boolean;
};

export const MobileBotCenter: React.FC<BotCenter> = ({
  avatar,
  name,
  label,
  unread,
  running,
  onClick,
  phase = 'idle',
  hold,
  avatarRef,
  onHandsFree,
  handsFreeLabel,
  canSend = true,
}) => {
  const { t } = useTranslation();
  const voice = phase === 'recording' || phase === 'away' || phase === 'armed' || phase === 'locked' || phase === 'interrupted' || phase === 'settling';
  const sendMode = phase === 'locked' || (phase === 'interrupted' && canSend);
  const blockedSend = phase === 'interrupted' && !canSend;
  return (
    <div className="relative flex min-w-0 flex-1 items-stretch justify-center self-stretch">
      <button
        type="button"
        disabled={blockedSend}
        {...hold}
        // A press the hold answered (its tap opens the conversation) spends the click that follows;
        // any other click — the keyboard's, or a press the hold left alone — opens it here.
        onClick={(event) => {
          hold?.onClick?.(event);
          if (!event.defaultPrevented) onClick();
        }}
        aria-label={sendMode ? t('voice.send') : label}
        className="flex min-w-0 flex-1 flex-col items-center justify-between gap-1 self-stretch px-1 pb-2 text-2xs disabled:opacity-60"
      >
        {/* Lifted out of the row, so the bar keeps its height and the avatar rises above its edge by
            `--mobile-nav-center-rise` (past the bar's top padding and border), the room a sheet that
            ends at the bar keeps for it. The name stays level with the other tabs' labels below.
            The avatar fills the button to its ring: one circle, the Bot's face in it. A flex box,
            so the face sets its height alone: no line box (whose depth varies with the font)
            makes the ring taller than wide or the button taller than the tabs. */}
        <span
          ref={avatarRef}
          className={clsx(
            'relative flex -mt-[calc(var(--mobile-nav-center-rise)+0.5rem+1px)] rounded-full bg-surface transition',
            // At rest it is lit the way a selected Bot is (`.bot-avatar-selected`): a bright fine
            // edge and the theme's halo; the running dot says it is working.
            phase === 'idle' && 'bot-avatar-selected',
            phase === 'pressed' && 'scale-95 shadow-glow-md-mint ring-2 ring-mint',
            phase === 'recording' && 'scale-110 shadow-glow-xl-mint ring-4 ring-mint',
            phase === 'away' && 'scale-[1.02] opacity-70 ring-[3px] ring-border-strong',
            phase === 'armed' && 'scale-[1.02] opacity-70 ring-4 ring-destructive/70',
            phase === 'locked' && 'voice-avatar-breathe scale-[1.08] shadow-glow-md-mint ring-[3px] ring-mint',
            phase === 'interrupted' && 'scale-[1.08] shadow-glow-md-gold ring-[3px] ring-gold',
            phase === 'settling' && 'shadow-glow-lg-mint ring-2 ring-mint',
          )}
        >
          {phase === 'recording' && <span className="voice-ring-ping pointer-events-none absolute -inset-2 rounded-full border-2 border-mint/50" aria-hidden="true" />}
          <BotFace avatar={avatar} name={name} size={54} unread={voice ? 0 : unread} running={phase === 'idle' && running} dotWell="bg-chrome" />
          {phase === 'recording' && (
            <span className="absolute -bottom-1.5 -right-1.5 grid size-[22px] place-items-center rounded-full bg-mint text-primary-foreground">
              <Mic className="size-3" />
            </span>
          )}
          {phase === 'armed' && (
            <span className="absolute -bottom-1.5 -right-1.5 grid size-[22px] place-items-center rounded-full bg-destructive text-destructive-foreground">
              <X className="size-3" />
            </span>
          )}
          {sendMode && (
            <span className="absolute -bottom-1.5 -right-1.5 grid size-[22px] place-items-center rounded-full bg-mint text-primary-foreground">
              <Send className="size-3" />
            </span>
          )}
          {phase === 'settling' && (
            <span className="absolute -bottom-1.5 -right-1.5 grid size-[22px] place-items-center rounded-full bg-surface text-mint-ink">
              <Loader2 className="size-3.5 animate-spin" />
            </span>
          )}
        </span>
        <span className={clsx('max-w-full truncate font-semibold', running || voice ? 'text-mint-ink' : 'text-foreground')}>
          {sendMode ? t('voice.send') : name}
        </span>
      </button>
      {onHandsFree && phase === 'idle' && (
        <button
          type="button"
          onClick={onHandsFree}
          aria-label={handsFreeLabel ?? t('voice.recordHandsFreeTo', { name })}
          className="sr-only focus:not-sr-only focus:absolute focus:-top-10 focus:left-1/2 focus:-translate-x-1/2 focus:whitespace-nowrap focus:rounded-full focus:border focus:border-edge focus:bg-popover focus:px-3 focus:py-1 focus:text-xs focus:font-semibold focus:text-foreground focus:shadow-elevation-2"
        >
          {handsFreeLabel ?? t('voice.recordHandsFreeTo', { name })}
        </button>
      )}
    </div>
  );
};

// The bar is exactly `--mobile-nav-height` tall, so whatever sits above it starts at its edge; its
// bottom padding (`--mobile-nav-pad-bottom`) is the home indicator's inset where a phone has one
// (ui/design: home/home/e-native-phone).
// `data-mobile-tab-bar`: a sheet that ends at that edge draws the bar above itself (index.css).
const BAR = 'fixed inset-x-0 bottom-0 h-(--mobile-nav-height) border-t border-border bg-chrome/96 px-2 pt-2 pb-(--mobile-nav-pad-bottom) max-[359px]:px-1 backdrop-blur md:hidden';

// Workbench mobile tabs flank a raised center: the main Bot for the Owner, a
// new-session action for everyone else.
export const MobileTabBar: React.FC<{ items: ShellNavItem[]; center?: CenterButton; bot?: BotCenter }> = ({ items, center, bot }) => {
  // No center action means a plain even row of tabs.
  if (!center && !bot) {
    return (
      <nav data-mobile-tab-bar className={clsx(BAR, 'z-40')}>
        <div className="flex items-end justify-between gap-1 max-[359px]:gap-0">
          {items.map((item) => <MobileNavLink key={item.to ?? item.label} item={item} />)}
        </div>
      </nav>
    );
  }
  const half = Math.ceil(items.length / 2);
  const left = items.slice(0, half);
  const right = items.slice(half);
  // While the main Bot is held or locked, the bar rises above the take's shield, so the avatar stays bright.
  // While editing in the avatar card, the tab bar hides so the card sits above the keyboard/safe area.
  if (bot?.hidden) return null;
  const raised = bot?.phase !== undefined && bot.phase !== 'idle';
  const shieldSiblings = raised && bot?.phase !== 'pressed';
  return (
    <nav data-mobile-tab-bar className={clsx(BAR, raised ? 'z-50' : 'z-40')}>
      <div className="flex items-end justify-between gap-1 max-[359px]:gap-0">
        <div className={clsx('contents', shieldSiblings && '[&>*]:pointer-events-none [&>*]:opacity-35')} inert={shieldSiblings || undefined}>
          {left.map((item) => <MobileNavLink key={item.to ?? item.label} item={item} />)}
        </div>
        {bot ? <MobileBotCenter {...bot} /> : center && <NewSessionCenter center={center} />}
        <div className={clsx('contents', shieldSiblings && '[&>*]:pointer-events-none [&>*]:opacity-35')} inert={shieldSiblings || undefined}>
          {right.map((item) => <MobileNavLink key={item.to ?? item.label} item={item} />)}
        </div>
      </div>
    </nav>
  );
};

const NewSessionCenter: React.FC<{ center: CenterButton }> = ({ center }) => {
  const CenterIcon = center.icon;
  return (
    <div className="flex flex-1 justify-center">
      {center.onClick ? (
        <Button
          type="button"
          variant="brand"
          onClick={center.onClick}
          aria-label={center.label}
          data-testid="mobile-tab-bar-new-chat"
          className="size-12 -translate-y-1 rounded-full p-0"
        >
          <CenterIcon className="size-6" />
        </Button>
      ) : (
        <Button
          asChild
          variant="brand"
          className="size-12 -translate-y-1 rounded-full p-0"
        >
          <Link to={center.to ?? '/'} aria-label={center.label} data-testid="mobile-tab-bar-new-chat">
            <CenterIcon className="size-6" />
          </Link>
        </Button>
      )}
    </div>
  );
};

// The mobile brand header above every tabbed page: the logo home link, on iOS Safari
// the Add-to-Home-Screen nudge, and in the phone app the account avatar. 44px below the
// safe area, a native navigation bar's height and the chat header's, exactly one 44px
// touch target tall, with the page's 16px top inset below it, so the first section
// neither crowds the header nor floats far below it. The open tab names the page for
// assistive tech only; the tab bar shows it to everyone else
// (ui/design: home/home/e-native-phone).
const NativeHeaderAccountAction: React.FC = () => {
  const { t } = useTranslation();
  const { email } = useAuthAccount();
  const accountLabel = email
    ? t('appShell.accountMenuLabel', { email })
    : t('appShell.openMobileAccount');

  return (
    <button
      type="button"
      aria-label={accountLabel}
      title={accountLabel}
      onClick={() => void nativeShowAccount()}
      className="inline-flex size-11 shrink-0 items-center justify-center rounded-full transition hover:bg-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <span className={accountHeaderAvatarClassName} aria-hidden="true">
        {accountInitialFor(email)}
      </span>
    </button>
  );
};

// In the phone app with `instancePresentation`, the header names the instance it shows; the name
// opens the shell's instances sheet, and the avatar opens the sheet on the Account page
// (ui/design: mobile-app/switcher/b-home). Older shells keep "Avibe" and the avatar.
const NativeInstanceName: React.FC<{ name: string }> = ({ name }) => {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      aria-label={t('appShell.switchInstanceLabel', { name })}
      onClick={() => void nativeShowInstances()}
      className="flex min-w-0 items-center gap-2 rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <img
        src={logoImg}
        alt=""
        className="size-6 shrink-0 rounded-md border border-mint/30 bg-mint/[0.08] object-cover"
      />
      <span className="truncate text-sm font-semibold">{name}</span>
      <ChevronDown className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
    </button>
  );
};

export const MobileBrandHeader: React.FC<{
  title?: string | null;
  nativeAccountAction?: boolean;
}> = ({ title, nativeAccountAction = false }) => {
  const { t } = useTranslation();
  const instanceName = useNativeInstanceName();
  return (
    <header className="sticky top-0 z-40 flex h-[calc(2.75rem+env(safe-area-inset-top))] shrink-0 items-center justify-between gap-2 border-b border-border bg-background/92 px-4 pt-[env(safe-area-inset-top)] backdrop-blur md:hidden">
      {title && <h1 className="sr-only">{title}</h1>}
      <div className="flex min-w-0 items-center gap-2">
      {nativeAccountAction && instanceName ? <NativeInstanceName name={instanceName} /> : <Link
        to="/"
        className="flex min-w-0 items-center gap-2 rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <img
          src={logoImg}
          alt={t('appShell.logoAlt')}
          className="size-6 shrink-0 rounded-md border border-mint/30 bg-mint/[0.08] object-cover"
        />
        <span className="truncate text-[13px] font-semibold">{t('appShell.title')}</span>
      </Link>}
        <DirectTag />
      </div>
      {/* Right side: the Add-to-Home-Screen nudge (renders only on iOS Safari
          when not yet installed; null everywhere else). Version / language /
          theme / account live in the More tab. */}
      <div className="flex items-center gap-1.5">
        <InstallHint />
        {nativeAccountAction && <NativeHeaderAccountAction />}
      </div>
    </header>
  );
};
