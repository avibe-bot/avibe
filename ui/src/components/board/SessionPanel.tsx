// One Session opened from its card on 现场 (plan §4.4; ui/design: board/board-shipped/panel-*).
// Desktop (`form="side"`): a panel of glass floating over the right edge of the board, not shifting
// the board; non-modal dialog named by the Session title; follows new content height on a spring.
// Phone (`form="sheet"`): the shipped bottom sheet (no blur on the moving sheet; blur on the scrim
// behind it), up to five-sixths of the viewport with scrolling body and 「去它的对话」 fixed at the foot.
// Read-only first cut: no 「问它一句」 composer field.
import * as React from 'react';
import * as DialogPrimitive from '@radix-ui/react-dialog';
import clsx from 'clsx';
import { ArrowUpRight, ChevronRight, MessageSquare, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { BotFace } from '@/components/workbench/bots/BotFace';
import type { TranslationKey } from '@/i18n/types';
import {
  DEFAULT_QUIET_FOLD,
  stepSpring,
  useSessionDispatches,
  type BoardPhase,
  type BoardUnderCode,
  type GlanceAskItem,
  type SessionDispatchRow,
} from '@/lib/board';
import type { BotAvatar } from '@/lib/bots';
import { useMotionPreference } from '@/lib/motion';
import { formatRelativeTime } from '@/lib/relativeTime';
import { useSheetDrag } from '@/lib/sheetDrag';

import { AskLine } from './AskLine';
import { PhaseDot, PhaseMark } from './PhaseDot';

const PHASE_LABEL_KEY: Record<BoardPhase, TranslationKey> = {
  stuck: 'live.phase.stuck',
  go: 'live.phase.go',
  wait: 'live.phase.wait',
  done: 'live.phase.done',
};

const PHASE_ORDER: Record<BoardPhase, number> = {
  stuck: 0,
  go: 1,
  wait: 2,
  done: 3,
};

const UNDER_CODE_TO_PHASE: Record<BoardUnderCode, BoardPhase> = {
  s: 'stuck',
  g: 'go',
  w: 'wait',
  d: 'done',
};

const ROW_DOTS_MAX_WIDTH_PX = 64;
const PANEL_HEIGHT_SPRING = {
  stiffness: 260,
  damping: 30,
  mass: 0.9,
  restDelta: 0.5,
  restSpeed: 2,
};

export interface SessionPanelSession {
  id: string;
  title: string;
  phase: BoardPhase;
  stateAt: string;
  line: string | null;
  waitsOn: string | null;
  hold: boolean;
}

export interface SessionPanelLane {
  /** Bot handle, or null for 「其他会话」 (no face). */
  bot: string | null;
  name: string;
  avatar: BotAvatar | null;
}

export interface SessionPanelParentLink {
  title: string;
  /** When set, the parent name in the header is a link button that opens it in the same panel. */
  onOpen?: () => void;
}

export interface OrderedDispatches {
  unfinished: SessionDispatchRow[];
  shownFinished: SessionDispatchRow[];
  allFinished: SessionDispatchRow[];
  /** Extra finished rows available locally in `rows` beyond the fold cap (unfoldable in place). */
  localOverflow: number;
  /** Total hidden finished count shown in 「还有 N」 (`localOverflow + finishedMore`). */
  totalOverflow: number;
}

/**
 * Orders dispatched Sessions as ruled: stuck, working, waiting (stopped for the reader first),
 * then finished (preserving server newest-first order), and folds finished rows at `fold` (default 5).
 */
export function orderAndFoldDispatches(
  rows: readonly SessionDispatchRow[],
  finishedMore: number,
  fold: number = DEFAULT_QUIET_FOLD,
): OrderedDispatches {
  const ordered = rows
    .map((row, index) => ({ row, index }))
    .sort(
      (a, b) =>
        PHASE_ORDER[a.row.state] - PHASE_ORDER[b.row.state] ||
        Number(b.row.blocked) - Number(a.row.blocked) ||
        a.index - b.index,
    )
    .map(({ row }) => row);

  const unfinished: SessionDispatchRow[] = [];
  const allFinished: SessionDispatchRow[] = [];
  for (const row of ordered) {
    if (row.state === 'done') allFinished.push(row);
    else unfinished.push(row);
  }

  const cap = Math.max(0, Math.floor(fold));
  const shownFinished = allFinished.slice(0, cap);
  const localOverflow = Math.max(0, allFinished.length - shownFinished.length);
  const serverMore = Math.max(0, Math.floor(finishedMore));

  return {
    unfinished,
    shownFinished,
    allFinished,
    localOverflow,
    totalOverflow: localOverflow + serverMore,
  };
}

/** Compact one-line dot preview on a dispatch row (at most 64 px, fading when cut). */
function PanelRowDots({
  under,
  underTotal,
  still,
}: {
  under: readonly BoardUnderCode[];
  underTotal: number;
  still: boolean;
}) {
  if (under.length === 0) return null;
  const groups: BoardPhase[][] = [];
  for (const code of under) {
    const phase = UNDER_CODE_TO_PHASE[code];
    const last = groups[groups.length - 1];
    if (last && last[0] === phase) last.push(phase);
    else groups.push([phase]);
  }
  // 6 px dot + 3 px gap inside a group + 10 px gap between groups.
  const dotCount = under.length;
  const estimatedWidth =
    dotCount * 6 + Math.max(0, dotCount - groups.length) * 3 + Math.max(0, groups.length - 1) * 10;
  const faded = underTotal > under.length || estimatedWidth > ROW_DOTS_MAX_WIDTH_PX;

  return (
    <span
      aria-hidden="true"
      data-live-row-dots=""
      className={clsx(
        'flex max-w-16 shrink-0 items-center gap-x-2.5 overflow-hidden',
        faded && 'mask-r-from-70%',
      )}
    >
      {groups.map((group, groupIndex) => (
        <span key={groupIndex} className="flex shrink-0 items-center gap-0.75">
          {group.map((phase, dotIndex) => (
            <PhaseDot key={dotIndex} phase={phase} still={still} />
          ))}
        </span>
      ))}
    </span>
  );
}

/** Smoothly springs the panel's height when switching Sessions or unfolding in place; leaves no inline height at rest. */
function usePanelSpringHeight(
  asideRef: React.RefObject<HTMLElement | null>,
  contentKey: string,
  enabled: boolean,
) {
  const prevHeightRef = React.useRef<number | null>(null);
  const rafRef = React.useRef<number | null>(null);

  React.useLayoutEffect(() => {
    const el = asideRef.current;
    if (!el) return undefined;

    if (rafRef.current !== null) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = null;
    }

    if (!enabled) {
      el.style.height = '';
      prevHeightRef.current = el.getBoundingClientRect().height || null;
      return undefined;
    }

    const fromHeight = prevHeightRef.current;
    el.style.height = '';
    const toHeight = el.getBoundingClientRect().height;
    prevHeightRef.current = toHeight > 0 ? toHeight : fromHeight;

    if (fromHeight === null || fromHeight <= 0 || toHeight <= 0 || Math.abs(toHeight - fromHeight) < 2) {
      return undefined;
    }

    let state = { value: fromHeight, velocity: 0 };
    let lastTime = performance.now();
    el.style.height = `${Math.round(fromHeight)}px`;

    const tick = (now: number) => {
      const dt = Math.min(0.05, Math.max(0.001, (now - lastTime) / 1000));
      lastTime = now;
      const step = stepSpring(state, toHeight, dt, PANEL_HEIGHT_SPRING);
      state = { value: step.value, velocity: step.velocity };
      if (step.done) {
        rafRef.current = null;
        el.style.height = '';
        prevHeightRef.current = el.getBoundingClientRect().height || toHeight;
        return;
      }
      el.style.height = `${Math.max(0, Math.round(state.value))}px`;
      rafRef.current = requestAnimationFrame(tick);
    };

    rafRef.current = requestAnimationFrame(tick);
    return () => {
      if (rafRef.current !== null) {
        cancelAnimationFrame(rafRef.current);
        rafRef.current = null;
      }
      el.style.height = '';
    };
  }, [asideRef, contentKey, enabled]);
}

export interface SessionPanelProps {
  session: SessionPanelSession;
  lane: SessionPanelLane;
  /** Optional dispatching Session shown in the header's first line (`Bot › parent`). */
  parent?: SessionPanelParentLink | null;
  /** Open asks belonging to this Session (`找你` section, rendered with `AskLine`). */
  asks?: readonly GlanceAskItem[];
  /** Whether the dispatches route responded with data (false on 404 -> no list section). */
  dispatchesAvailable?: boolean;
  /** Dispatched child Sessions returned by `GET /api/board/sessions/<id>/dispatches`. */
  dispatches?: readonly SessionDispatchRow[];
  /** Server-reported count of additional finished Sessions beyond the latest 5. */
  finishedMore?: number;
  /** Fold cap for finished rows in 「它派出的」 (defaults to 5). */
  fold?: number;
  form?: 'side' | 'sheet';
  still?: boolean;
  now?: number;
  onClose: () => void;
  onOpenDispatch?: (row: SessionDispatchRow) => void;
  onOpenAsk?: (ask: GlanceAskItem) => void;
  onOpenChat: (sessionId: string) => void;
  /** Optional ref to the dialog element (for focus handoff). */
  panelRef?: React.RefObject<HTMLElement | null>;
  /** Optional heading id override (used by Radix Dialog `Title` on phone sheet). */
  titleId?: string;
  className?: string;
}

/**
 * Props-only Session panel view (desktop `form="side"` or phone `form="sheet"`).
 * Section order matches plan §4.4 and the designer's final form:
 * 1. Header: Bot › dispatching Session link › close; title; state mark + name + 「它 {age}写的」
 * 2. Own words (在做, 停在哪) when present
 * 3. 「找你」 with its open ask line(s) when present
 * 4. 「它派出的」 list (unfinished first, 5 latest finished + 「还有 N」) when available & non-empty
 * 5. Footer: 「去它的对话」 button only (no 「问它一句」 field)
 */
export function SessionPanel({
  session,
  lane,
  parent = null,
  asks = [],
  dispatchesAvailable = false,
  dispatches = [],
  finishedMore = 0,
  fold = DEFAULT_QUIET_FOLD,
  form = 'side',
  still = false,
  now,
  onClose,
  onOpenDispatch,
  onOpenAsk,
  onOpenChat,
  panelRef: externalPanelRef,
  titleId: externalTitleId,
  className,
}: SessionPanelProps) {
  const { t } = useTranslation();
  const generatedTitleId = React.useId();
  const titleId = externalTitleId ?? generatedTitleId;
  const dispatchedHeadingId = React.useId();
  const internalRef = React.useRef<HTMLElement | null>(null);
  const asideRef = externalPanelRef ?? internalRef;
  const { reduced } = useMotionPreference();

  const [unfoldedForId, setUnfoldedForId] = React.useState<string | null>(null);
  const unfolded = unfoldedForId === session.id;

  const sheet = form === 'sheet';
  const isBot = lane.bot !== null;
  const laneName = isBot ? lane.name : lane.name || t('live.asks.others');
  const age = session.stateAt ? formatRelativeTime(session.stateAt, t, now) : null;

  const ordered = React.useMemo(
    () => orderAndFoldDispatches(dispatches, finishedMore, fold),
    [dispatches, finishedMore, fold],
  );
  const hasDispatchesSection =
    dispatchesAvailable && (dispatches.length > 0 || ordered.totalOverflow > 0);
  const visibleRows = React.useMemo(
    () =>
      unfolded
        ? [...ordered.unfinished, ...ordered.allFinished]
        : [...ordered.unfinished, ...ordered.shownFinished],
    [ordered, unfolded],
  );

  const hasWords = Boolean(session.line) || (session.phase === 'stuck' && Boolean(session.waitsOn));
  const hasAsks = asks.length > 0;
  const hasBody = hasWords || hasAsks || hasDispatchesSection;

  const springKey = `${session.id}:${visibleRows.length}:${unfolded ? '1' : '0'}:${hasDispatchesSection ? '1' : '0'}:${session.line ?? ''}`;
  usePanelSpringHeight(asideRef, springKey, !sheet && !reduced && !still);

  const handleKeyDown = (event: React.KeyboardEvent<HTMLElement>) => {
    if (sheet) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      onClose();
    }
  };

  return (
    <aside
      ref={asideRef}
      role={sheet ? undefined : 'dialog'}
      aria-modal={sheet ? undefined : 'false'}
      aria-labelledby={sheet ? undefined : titleId}
      tabIndex={sheet ? undefined : -1}
      data-live-panel={form}
      data-live-panel-session={session.id}
      onKeyDown={handleKeyDown}
      className={clsx(
        'relative flex flex-col overflow-hidden outline-none',
        sheet
          ? 'min-h-0 flex-1'
          : 'max-h-full w-full rounded-3xl bg-linear-to-b from-surface/80 to-surface/65 shadow-live-panel backdrop-blur-2xl backdrop-saturate-150',
        className,
      )}
    >
      <header className={clsx('flex shrink-0 flex-col gap-2 px-5.5 pb-4.5', sheet ? 'pt-4' : 'pt-5')}>
        <div className="flex min-w-0 items-center gap-2 text-scope-row text-muted">
          {isBot && <BotFace avatar={lane.avatar} name={laneName} size={20} />}
          <span
            className={clsx(
              'shrink-0 font-semibold',
              isBot ? 'text-foreground' : 'text-muted',
            )}
          >
            {laneName}
          </span>
          {parent && (
            <span className="flex min-w-0 items-center gap-1.5">
              <ChevronRight className="size-3 shrink-0" aria-hidden="true" />
              {parent.onOpen ? (
                <button
                  type="button"
                  data-live-panel-parent=""
                  onClick={parent.onOpen}
                  className="min-w-0 truncate rounded-sm text-left font-medium text-foreground underline decoration-border underline-offset-4 hover:decoration-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  {parent.title}
                </button>
              ) : (
                <span data-live-panel-parent="" className="truncate">
                  {parent.title}
                </span>
              )}
            </span>
          )}
          <button
            type="button"
            aria-label={t('live.panel.close')}
            data-live-panel-close=""
            onClick={onClose}
            className="press press-surface ml-auto -mr-1.5 inline-flex size-7 shrink-0 items-center justify-center rounded-lg text-muted hover:bg-wash hover:text-foreground active:bg-wash-press focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <X className="size-4" aria-hidden="true" />
          </button>
        </div>

        <h2
          id={titleId}
          data-live-panel-title=""
          className="text-xl font-bold tracking-tight text-foreground"
        >
          {session.title}
        </h2>

        <span className="flex items-center gap-2 text-scope-row">
          <PhaseMark
            phase={session.phase}
            hold={session.hold}
            sessionId={session.id}
            still={still}
          />
          <span className="font-semibold text-foreground">
            {t(PHASE_LABEL_KEY[session.phase])}
          </span>
          {age && (
            <span className="text-muted">· {t('live.panel.wrote', { age })}</span>
          )}
        </span>
      </header>

      {hasBody && (
        <div
          data-live-panel-body=""
          className={clsx(
            'flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain border-t border-border px-5.5 pt-4.5',
            hasDispatchesSection ? 'pb-0' : hasAsks ? 'pb-0' : 'pb-4.5',
          )}
        >
          {session.line && (
            <div className="flex flex-col gap-1">
              <span className="text-scope-meta font-medium text-muted">
                {t('live.panel.doing')}
              </span>
              <p className="text-pretty text-scope-lead leading-relaxed text-foreground">
                {session.line}
              </p>
            </div>
          )}

          {session.phase === 'stuck' && session.waitsOn && (
            <div className="flex flex-col gap-1">
              <span className="text-scope-meta font-medium text-muted">
                {t('live.panel.stuckAt')}
              </span>
              <p className="text-pretty text-scope-lead leading-relaxed text-foreground">
                {session.waitsOn}
              </p>
            </div>
          )}

          {hasAsks && (
            <div className="flex flex-col gap-1">
              <span className="text-scope-meta font-medium text-muted">
                {t('live.panel.finds')}
              </span>
              <div
                className={clsx(
                  '-mx-5.5 border-t border-border px-5.5 py-0.5',
                  hasDispatchesSection && 'border-b',
                )}
              >
                {asks.map((ask) => (
                  <AskLine key={ask.id} ask={ask} phone onOpen={onOpenAsk} />
                ))}
              </div>
            </div>
          )}

          {hasDispatchesSection && (
            <div className="flex flex-col gap-1">
              <span
                id={dispatchedHeadingId}
                className="text-scope-meta font-medium text-muted"
              >
                {t('live.panel.dispatched')}
              </span>
              <div className="-mx-5.5 flex flex-col">
                <ul
                  aria-labelledby={dispatchedHeadingId}
                  data-live-panel-dispatches=""
                  className="flex flex-col border-t border-border"
                >
                  {visibleRows.map((row) => {
                    const rowAge = row.state_at ? formatRelativeTime(row.state_at, t, now) : null;
                    const hasOverflowLine = ordered.localOverflow > 0 || ordered.totalOverflow > 0;
                    return (
                      <li
                        key={row.session_id}
                        className={clsx(
                          'border-b border-border',
                          !hasOverflowLine && 'last:border-b-0',
                        )}
                      >
                        <button
                          type="button"
                          data-live-dispatch-row={row.session_id}
                          onClick={() => onOpenDispatch?.(row)}
                          className="press press-surface flex w-full min-w-0 items-center gap-2 px-5.5 py-2.5 text-left hover:bg-wash active:bg-wash-press focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                        >
                          <PhaseMark
                            phase={row.state}
                            hold={row.blocked}
                            sessionId={row.session_id}
                            still={still}
                          />
                          <span
                            className={clsx(
                              'min-w-0 flex-1 truncate text-scope-row font-medium',
                              row.state === 'done' ? 'text-foreground/70' : 'text-foreground',
                            )}
                          >
                            {row.title}
                          </span>
                          {row.under.length > 0 && (
                            <PanelRowDots
                              under={row.under}
                              underTotal={row.under_total}
                              still={still}
                            />
                          )}
                          {rowAge && (
                            <span className="shrink-0 text-scope-meta tabular-nums text-muted">
                              {rowAge}
                            </span>
                          )}
                        </button>
                      </li>
                    );
                  })}
                </ul>
                {ordered.localOverflow > 0 ? (
                  <div className="flex items-center gap-3 px-5.5 py-2.5">
                    {unfolded && finishedMore > 0 && (
                      <span className="text-scope-meta text-muted">
                        {t('live.more', { n: finishedMore })}
                      </span>
                    )}
                    <button
                      type="button"
                      aria-expanded={unfolded}
                      data-live-panel-more=""
                      onClick={() => setUnfoldedForId(unfolded ? null : session.id)}
                      className="press press-surface self-start rounded-md text-left text-scope-meta text-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    >
                      {unfolded
                        ? t('live.collapse')
                        : t('live.more', { n: ordered.totalOverflow })}
                    </button>
                  </div>
                ) : ordered.totalOverflow > 0 ? (
                  <span
                    data-live-panel-more=""
                    className="px-5.5 py-2.5 text-scope-meta text-muted"
                  >
                    {t('live.more', { n: ordered.totalOverflow })}
                  </span>
                ) : null}
              </div>
            </div>
          )}
        </div>
      )}

      <footer className="shrink-0 border-t border-border px-5.5 py-4.5">
        <Button
          type="button"
          variant="secondary"
          size="sm"
          data-live-panel-to-chat=""
          onClick={() => onOpenChat(session.id)}
          className="w-full"
        >
          <MessageSquare className="size-4" aria-hidden="true" />
          {t('live.panel.toChat')}
          <ArrowUpRight className="size-3.5 text-muted" aria-hidden="true" />
        </Button>
      </footer>
    </aside>
  );
}

export interface SessionPanelContainerProps {
  /** Currently viewed Session, or null when the panel is closed (hook stays completely inert when null). */
  session: SessionPanelSession | null;
  lane: SessionPanelLane | null;
  parent?: SessionPanelParentLink | null;
  asks?: readonly GlanceAskItem[];
  form?: 'side' | 'sheet';
  enabled?: boolean;
  still?: boolean;
  now?: number;
  onClose: () => void;
  onOpenDispatch?: (row: SessionDispatchRow) => void;
  onOpenAsk?: (ask: GlanceAskItem) => void;
  onOpenChat: (sessionId: string) => void;
  /** Focus handoff on phone bottom sheet close. */
  onCloseAutoFocus?: (event: Event) => void;
  panelRef?: React.RefObject<HTMLElement | null>;
  className?: string;
}

/**
 * Stateful container wiring `useSessionDispatches(session?.id ?? null)` to `SessionPanel`,
 * rendering as the floating glass side panel on desktop or the shipped bottom sheet over a
 * blurred scrim on phone. Makes zero network reads while `session` is null.
 */
export function SessionPanelContainer({
  session,
  lane,
  parent = null,
  asks = [],
  form = 'side',
  enabled = true,
  still = false,
  now,
  onClose,
  onOpenDispatch,
  onOpenAsk,
  onOpenChat,
  onCloseAutoFocus,
  panelRef: externalPanelRef,
  className,
}: SessionPanelContainerProps) {
  const internalRef = React.useRef<HTMLElement | null>(null);
  const panelRef = externalPanelRef ?? internalRef;
  const sheetTitleId = React.useId();
  const sheetRef = React.useRef<HTMLDivElement | null>(null);
  const [sheetEl, setSheetEl] = React.useState<HTMLDivElement | null>(null);
  const setSheetNode = React.useCallback((node: HTMLDivElement | null) => {
    sheetRef.current = node;
    setSheetEl(node);
  }, []);
  const dispatches = useSessionDispatches(session?.id ?? null, { enabled });

  const open = session !== null && lane !== null;
  const isSheet = form === 'sheet';

  useSheetDrag(sheetEl, { enabled: isSheet && open, onDismiss: onClose });

  // On desktop, move focus into the non-modal dialog on open and when navigating to another Session inside it.
  const activeSessionId = session?.id ?? null;
  React.useEffect(() => {
    if (isSheet || !activeSessionId) return;
    panelRef.current?.focus({ preventScroll: true });
  }, [activeSessionId, isSheet, panelRef]);

  // Global Esc closes the desktop non-modal panel even when focus moved back to the board.
  React.useEffect(() => {
    if (isSheet || !open) return undefined;
    const onWindowKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented) return;
      event.preventDefault();
      onClose();
    };
    window.addEventListener('keydown', onWindowKeyDown);
    return () => window.removeEventListener('keydown', onWindowKeyDown);
  }, [isSheet, onClose, open]);

  if (!open) return null;

  const effectiveSession: SessionPanelSession = {
    ...session,
    line: dispatches.line ?? session.line,
  };

  if (isSheet) {
    return (
      <DialogPrimitive.Root
        open={open}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) onClose();
        }}
      >
        <DialogPrimitive.Portal>
          <DialogPrimitive.Overlay
            data-live-panel-scrim=""
            className="motion-scrim fixed inset-0 z-50 bg-background/70 backdrop-blur-sm"
          />
          <DialogPrimitive.Content
            ref={setSheetNode}
            onOpenAutoFocus={(event) => {
              event.preventDefault();
              sheetRef.current?.focus({ preventScroll: true });
            }}
            onCloseAutoFocus={onCloseAutoFocus}
            tabIndex={-1}
            aria-labelledby={sheetTitleId}
            aria-describedby={undefined}
            data-live-panel-sheet=""
            className={clsx(
              'motion-sheet fixed inset-x-0 bottom-0 z-50 flex max-h-5/6 flex-col overflow-hidden rounded-t-3xl border-t border-edge bg-popover pb-[env(safe-area-inset-bottom)] text-foreground shadow-elevation-3-up outline-none',
              className,
            )}
          >
            <DialogPrimitive.Title className="sr-only">
              {effectiveSession.title}
            </DialogPrimitive.Title>
            <span
              aria-hidden="true"
              className="mx-auto mt-2.5 h-1.5 w-10 shrink-0 rounded-full bg-border-strong"
            />
            <SessionPanel
              session={effectiveSession}
              lane={lane}
              parent={parent}
              asks={asks}
              dispatchesAvailable={dispatches.available}
              dispatches={dispatches.rows}
              finishedMore={dispatches.finishedMore}
              form="sheet"
              still={still}
              now={now}
              onClose={onClose}
              onOpenDispatch={onOpenDispatch}
              onOpenAsk={onOpenAsk}
              onOpenChat={onOpenChat}
              titleId={sheetTitleId}
            />
          </DialogPrimitive.Content>
        </DialogPrimitive.Portal>
      </DialogPrimitive.Root>
    );
  }

  return (
    <SessionPanel
      session={effectiveSession}
      lane={lane}
      parent={parent}
      asks={asks}
      dispatchesAvailable={dispatches.available}
      dispatches={dispatches.rows}
      finishedMore={dispatches.finishedMore}
      form="side"
      still={still}
      now={now}
      onClose={onClose}
      onOpenDispatch={onOpenDispatch}
      onOpenAsk={onOpenAsk}
      onOpenChat={onOpenChat}
      panelRef={panelRef}
      className={className}
    />
  );
}
