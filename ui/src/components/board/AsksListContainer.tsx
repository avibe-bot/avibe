// Container and responsive surfaces for the 找你 list (ui/design: board/asks-list/*).
// Inert (renders nothing, makes zero requests) when `enabled` is false (the default).
import * as React from 'react';
import * as DialogPrimitive from '@radix-ui/react-dialog';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';

import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { useBots } from '@/context/BotsContext';
import {
  buildAskOpenNavigation,
  scopeAsksResult,
  useAsks,
  useWhiteboardEnabled,
  type EnvelopeRow,
  type UseAsksResult,
} from '@/lib/board';
import { useSheetDrag } from '@/lib/sheetDrag';
import { useIsMobile } from '@/lib/useIsMobile';

import { AsksList, type AsksListBot } from './AsksList';

export interface AsksListContainerProps {
  /** Scope to one Bot's open asks, `null` for 其他会话 (no Bot's lane), or omit (`undefined`) for all asks. */
  botHandle?: string | null;
  /** Defaults to false (inert) until caller passes the experimental `session-whiteboard` switch. */
  enabled?: boolean;
  /** Override mobile layout detection (used by design frames and tests). */
  phone?: boolean;
  /** Share an existing `useAsks` instance from a parent (e.g. summary strip + popover). */
  asksState?: UseAsksResult;
  /** Called right before navigating to a row's chat message (e.g. to close the popover/sheet). */
  onAfterOpen?: () => void;
  /** Called right before route navigation so an open board can mark history-restore closes. */
  onBeforeNavigate?: () => void;
  /** Optional navigation handler overriding default `navigate` (e.g. to unwind open panel history). */
  onNavigate?: (to: string, options?: { replace?: boolean; state?: unknown }) => void;
  /** Replace the current history entry when opening an ask (used while an open board owns an extra Inbox entry). */
  replaceNavigation?: boolean;
  className?: string;
}

function useResolvedBot(botHandle: string | null | undefined): {
  bot: AsksListBot | null;
  botNameFor: (handle: string | null) => string | null;
} {
  const { t } = useTranslation();
  const { botForHandle, displayName } = useBots();

  const botNameFor = React.useCallback(
    (handle: string | null): string | null => {
      if (!handle) return null;
      const found = botForHandle(handle);
      return found ? displayName(found) : handle;
    },
    [botForHandle, displayName],
  );

  const bot = React.useMemo<AsksListBot | null>(() => {
    if (botHandle === undefined) return null;
    if (botHandle === null) {
      return { handle: null, name: t('live.asks.others'), avatar: null };
    }
    const found = botForHandle(botHandle);
    if (!found) return { handle: botHandle, name: botHandle, avatar: null };
    return {
      handle: found.handle,
      name: displayName(found),
      avatar: found.avatar,
    };
  }, [botForHandle, botHandle, displayName, t]);

  return { bot, botNameFor };
}

export function AsksListContainer({
  botHandle,
  enabled,
  phone: phoneOverride,
  asksState,
  onAfterOpen,
  onBeforeNavigate,
  onNavigate,
  replaceNavigation = false,
  className,
}: AsksListContainerProps) {
  const whiteboardEnabled = useWhiteboardEnabled();
  const active = enabled ?? whiteboardEnabled;
  const isMobile = useIsMobile();
  const phone = phoneOverride ?? isMobile;
  const navigate = useNavigate();
  const ownAsks = useAsks({ botHandle, enabled: active && !asksState });
  const asks = React.useMemo(
    () => (asksState ? scopeAsksResult(asksState, botHandle) : ownAsks),
    [asksState, botHandle, ownAsks],
  );
  const { bot, botNameFor } = useResolvedBot(botHandle);

  const handleOpen = React.useCallback(
    (row: EnvelopeRow) => {
      const nav = buildAskOpenNavigation(row, asks.openRow, { replace: replaceNavigation });
      onAfterOpen?.();
      if (onNavigate) {
        onNavigate(nav.to, nav.options);
        return;
      }
      onBeforeNavigate?.();
      navigate(nav.to, nav.options);
    },
    [asks, navigate, onAfterOpen, onBeforeNavigate, onNavigate, replaceNavigation],
  );

  if (!active || !asks.enabled) return null;

  return (
    <AsksList
      groups={asks.groups}
      bot={bot}
      botNameFor={botNameFor}
      lastDismissed={asks.lastDismissed}
      actionError={asks.actionError}
      truncated={asks.truncated}
      phone={phone}
      exitingIds={asks.exitingIds}
      onOpen={handleOpen}
      onAnswer={(id, choice) => {
        void asks.answer(id, choice);
      }}
      onDismiss={(id) => {
        void asks.dismiss(id);
      }}
      onUndo={() => {
        void asks.undo();
      }}
      className={className}
    />
  );
}

export interface AsksListPopoverProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Trigger element rendered via `asChild` on both desktop Popover and phone bottom sheet. */
  trigger: React.ReactNode;
  botHandle?: string | null;
  /** Defaults to false (inert) until caller passes the experimental `session-whiteboard` switch. */
  enabled?: boolean;
  /** Override mobile sheet vs desktop popover presentation (defaults to `useIsMobile()`). */
  phone?: boolean;
  asksState?: UseAsksResult;
  align?: 'start' | 'center' | 'end';
  sideOffset?: number;
  /** Optional focus-restoration hook when the popover/sheet closes. */
  onCloseAutoFocus?: (event: Event) => void;
  /** Called right before route navigation so an open board can mark history-restore closes. */
  onBeforeNavigate?: () => void;
  /** Optional navigation handler overriding default `navigate` (e.g. to unwind open panel history). */
  onNavigate?: (to: string, options?: { replace?: boolean; state?: unknown }) => void;
  /** Replace the current history entry when opening an ask row. */
  replaceNavigation?: boolean;
  className?: string;
}

/**
 * Responsive 找你 list surface:
 * - Desktop (`md+`): shipped `Popover` anchored under what opened it.
 * - Phone (`< md`): shipped bottom sheet over the scrim with drag-to-dismiss and safe-area clearance.
 * Clears the undo footer when closed. Renders nothing when `enabled` is false.
 */
export function AsksListPopover({
  open,
  onOpenChange,
  trigger,
  botHandle,
  enabled,
  phone: phoneOverride,
  asksState,
  align = 'end',
  sideOffset = 6,
  onCloseAutoFocus,
  onBeforeNavigate,
  onNavigate,
  replaceNavigation = false,
  className,
}: AsksListPopoverProps) {
  const { t } = useTranslation();
  const whiteboardEnabled = useWhiteboardEnabled();
  const active = enabled ?? whiteboardEnabled;
  const isMobileViewport = useIsMobile();
  const isMobile = phoneOverride ?? isMobileViewport;
  const ownAsks = useAsks({ botHandle, enabled: active && !asksState });
  const asks = React.useMemo(
    () => (asksState ? scopeAsksResult(asksState, botHandle) : ownAsks),
    [asksState, botHandle, ownAsks],
  );
  const { bot } = useResolvedBot(botHandle);

  const contentRef = React.useRef<HTMLDivElement | null>(null);
  const [sheet, setSheet] = React.useState<HTMLDivElement | null>(null);
  const setSheetRef = React.useCallback((node: HTMLDivElement | null) => {
    contentRef.current = node;
    setSheet(node);
  }, []);

  const handleOpenChange = React.useCallback(
    (nextOpen: boolean) => {
      if (!nextOpen) asks.clearUndo();
      onOpenChange(nextOpen);
    },
    [asks, onOpenChange],
  );

  const closeSheet = React.useCallback(() => handleOpenChange(false), [handleOpenChange]);
  useSheetDrag(sheet, { enabled: isMobile && open, onDismiss: closeSheet });

  if (!active || !asks.enabled) return null;

  const accessibleTitle = bot ? t('live.asks.of', { name: bot.name }) : t('live.asks.title');
  const content = (
    <AsksListContainer
      botHandle={botHandle}
      enabled={active}
      phone={isMobile}
      asksState={asks}
      onAfterOpen={closeSheet}
      onBeforeNavigate={onBeforeNavigate}
      onNavigate={onNavigate}
      replaceNavigation={replaceNavigation}
    />
  );

  if (!isMobile) {
    return (
      <Popover open={open} onOpenChange={handleOpenChange}>
        <PopoverTrigger asChild>{trigger}</PopoverTrigger>
        <PopoverContent
          align={align}
          sideOffset={sideOffset}
          aria-label={accessibleTitle}
          onCloseAutoFocus={onCloseAutoFocus}
          className={clsx(
            'flex max-h-[min(680px,calc(100dvh-96px))] w-xl max-w-[calc(100vw-2rem)] flex-col overflow-hidden rounded-2xl p-0 text-foreground',
            className,
          )}
        >
          {content}
        </PopoverContent>
      </Popover>
    );
  }

  return (
    <DialogPrimitive.Root open={open} onOpenChange={handleOpenChange}>
      <DialogPrimitive.Trigger asChild>{trigger}</DialogPrimitive.Trigger>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Overlay className="motion-scrim fixed inset-0 z-50 bg-background/70 backdrop-blur-sm" />
        <DialogPrimitive.Content
          ref={setSheetRef}
          onOpenAutoFocus={(event) => {
            event.preventDefault();
            contentRef.current?.focus();
          }}
          onCloseAutoFocus={onCloseAutoFocus}
          tabIndex={-1}
          aria-describedby={undefined}
          className={clsx(
            'motion-sheet fixed inset-x-0 bottom-0 z-50 flex max-h-5/6 flex-col overflow-hidden rounded-t-3xl border-t border-edge bg-popover pb-[env(safe-area-inset-bottom)] text-foreground shadow-elevation-3-up outline-none',
            className,
          )}
        >
          <span
            aria-hidden="true"
            className="mx-auto mt-2.5 h-1.5 w-10 shrink-0 rounded-full bg-border-strong"
          />
          <DialogPrimitive.Title className="sr-only">{accessibleTitle}</DialogPrimitive.Title>
          {content}
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}

export interface AsksListMountProps {
  /** Scope to one Bot's asks, `null` for 其他会话, or omit (`undefined`) for all asks. */
  botHandle?: string | null;
  /** Defaults to false (inert) until caller passes the experimental `session-whiteboard` switch. */
  enabled?: boolean;
  /** Presentation shell for standalone/page-level mounting and design frames. */
  surface?: 'popover' | 'sheet' | 'inline';
  className?: string;
}

/**
 * Page-level mount for the 找你 list (one Bot via `botHandle`, `null` for 其他会话, or all asks).
 * Renders nothing when `enabled` is false.
 */
export function AsksListMount({
  botHandle,
  enabled,
  surface = 'popover',
  className,
}: AsksListMountProps) {
  const whiteboardEnabled = useWhiteboardEnabled();
  const active = enabled ?? whiteboardEnabled;
  const asks = useAsks({ botHandle, enabled: active });
  if (!active || !asks.enabled) return null;

  if (surface === 'inline') {
    return <AsksListContainer botHandle={botHandle} enabled={active} asksState={asks} className={className} />;
  }

  if (surface === 'sheet') {
    return (
      <div className="absolute inset-0 z-50 flex items-end bg-background/70 backdrop-blur-sm">
        <div
          className={clsx(
            'flex max-h-5/6 w-full flex-col overflow-hidden rounded-t-3xl border-t border-edge bg-popover pb-[max(1.5rem,env(safe-area-inset-bottom))] text-foreground shadow-elevation-3-up',
            className,
          )}
        >
          <span
            aria-hidden="true"
            className="mx-auto mt-2.5 h-1.5 w-10 shrink-0 rounded-full bg-border-strong"
          />
          <AsksListContainer botHandle={botHandle} enabled={active} phone asksState={asks} />
        </div>
      </div>
    );
  }

  return (
    <div
      className={clsx(
        'flex max-h-[min(740px,calc(100dvh-6rem))] w-xl max-w-[calc(100vw-2rem)] flex-col overflow-hidden rounded-2xl border border-edge bg-popover text-foreground shadow-elevation-2',
        className,
      )}
    >
      <AsksListContainer botHandle={botHandle} enabled={active} phone={false} asksState={asks} />
    </div>
  );
}
