// One Session opened from its card on 现场 (plan §4.4; ui/design: board/board-shipped/panel-*).
// Desktop (`form="side"`): a panel of glass floating over the right edge of the board, not shifting
// the board; non-modal dialog named by the Session title; follows new content height on a spring.
// Phone (`form="sheet"`): the shipped bottom sheet (no blur on the moving sheet; blur on the scrim
// behind it), up to five-sixths of the viewport with scrolling body and 「去它的对话」 fixed at the foot.
// Read-only first cut: no 「问它一句」 composer field.
import * as React from 'react';
import { createPortal } from 'react-dom';
import * as DialogPrimitive from '@radix-ui/react-dialog';
import clsx from 'clsx';
import { ArrowUpRight, ChevronRight, MessageSquare, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { BotFace } from '@/components/workbench/bots/BotFace';
import type { TranslationKey } from '@/i18n/types';
import {
  DEFAULT_QUIET_FOLD,
  MAX_ROW_DOTS_RENDERED,
  orderAndFoldDispatches,
  sessionDisplayTitle,
  stepSpring,
  useSessionDispatches,
  type BoardPhase,
  type BoardUnderCounts,
  type BoardUnderLetter,
  type FromPhrase,
  type GlanceAskItem,
  type SessionDispatchRow,
  type SessionDispatchSelf,
} from '@/lib/board';
import type { BotAvatar } from '@/lib/bots';
import { useMotionPreference } from '@/lib/motion';
import { formatRelativeTime } from '@/lib/relativeTime';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { useSheetDrag } from '@/lib/sheetDrag';

import { AskLine } from './AskLine';
import { FromLine } from './FromLine';
import { formatUnderLabel, useSessionTitleWords } from './glanceHelpers';
import { PhaseDot, PhaseMark } from './PhaseDot';

const PHASE_LABEL_KEY: Record<BoardPhase, TranslationKey> = {
  stuck: 'live.phase.stuck',
  go: 'live.phase.go',
  wait: 'live.phase.wait',
  done: 'live.phase.done',
};

function underLetterToDot(letter: BoardUnderLetter): { phase: BoardPhase; hold: boolean } {
  switch (letter) {
    case 's':
      return { phase: 'stuck', hold: false };
    case 'g':
      return { phase: 'go', hold: false };
    case 'b':
      return { phase: 'wait', hold: true };
    case 'w':
      return { phase: 'wait', hold: false };
    case 'd':
      return { phase: 'done', hold: false };
  }
}

const ROW_DOTS_MAX_WIDTH_PX = 64;

/** The header's way back: a thin underline under the name, as one link. */
const PARENT_LINK =
  'press press-surface -mx-1 rounded-md px-1 py-0.5 text-left text-foreground underline decoration-border underline-offset-4 hover:bg-wash hover:decoration-foreground active:bg-wash-press focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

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
  /** Set when `title` is 「X 派出」: drawn on one line with only X cut. */
  titleFrom?: FromPhrase | null;
  /** Session state, or null when not yet known (draws no mark or phase label). */
  phase: BoardPhase | null;
  stateAt: string;
  line: string | null;
  /** When the Session wrote `line`; without it the state line shows the state's age, not 「写的」. */
  lineAt?: string | null;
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
  /** The parent is the lane Bot's own Session: the Bot's name itself is the link, said once. */
  isLane?: boolean;
  /** Set when `title` is 「X 派出」: drawn on one line with only X cut. */
  titleFrom?: FromPhrase | null;
}

/**
 * Compact one-line dot preview on a dispatch row (at most 64 px, fading when cut).
 * Renders only the dots that fit in 64 px (capped at `MAX_ROW_DOTS_RENDERED`), staggers working
 * dot pulses per row+index, and emits the same `sr-only` count summary as a card's dot row (`formatUnderLabel`).
 */
function PanelRowDots({
  rowSessionId,
  under,
  underTotal,
  underCounts,
  still,
}: {
  rowSessionId: string;
  under: readonly BoardUnderLetter[];
  underTotal: number;
  underCounts: BoardUnderCounts;
  still: boolean;
}) {
  const { t, i18n } = useTranslation();
  const isZh = (i18n.resolvedLanguage ?? i18n.language ?? '').toLowerCase().startsWith('zh');
  const srSummary = formatUnderLabel(underCounts, t, isZh);

  if (under.length === 0 && !srSummary) return null;

  // Render only enough dots to fill 64 px (+1 overflowing dot for the right-edge fade mask).
  const groups: { phase: BoardPhase; items: { index: number; hold: boolean }[] }[] = [];
  let width = 0;
  let renderedCount = 0;
  let prevPhase: BoardPhase | null = null;
  for (let i = 0; i < under.length && renderedCount < MAX_ROW_DOTS_RENDERED; i += 1) {
    const { phase, hold } = underLetterToDot(under[i]!);
    const step = prevPhase === null ? 6 : prevPhase === phase ? 9 : 16;
    if (renderedCount > 0 && width > ROW_DOTS_MAX_WIDTH_PX) break;
    width += step;
    renderedCount += 1;
    const last = groups[groups.length - 1];
    if (last && last.phase === phase) {
      last.items.push({ index: i, hold });
    } else {
      groups.push({ phase, items: [{ index: i, hold }] });
    }
    prevPhase = phase;
  }

  const faded =
    renderedCount < under.length ||
    underTotal > under.length ||
    width > ROW_DOTS_MAX_WIDTH_PX;

  return (
    <>
      {groups.length > 0 && (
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
              {group.items.map(({ index, hold }) => (
                <PhaseDot
                  key={index}
                  phase={group.phase}
                  hold={hold}
                  pulseKey={`${rowSessionId}:under:${index}`}
                  still={still}
                />
              ))}
            </span>
          ))}
        </span>
      )}
      {srSummary && (
        <span data-live-row-dots-sr="" className="sr-only">
          {srSummary}
        </span>
      )}
    </>
  );
}

/**
 * Smoothly springs the panel's height when switching Sessions or unfolding in place.
 * Always reads the live rendered height before clearing inline height so a second change
 * mid-spring starts seamlessly without jumping; leaves zero inline height at rest.
 */
function usePanelSpringHeight(
  containerRef: React.RefObject<HTMLElement | null>,
  contentKey: string,
  enabled: boolean,
) {
  const hasMountedRef = React.useRef(false);
  const lastLiveHeightRef = React.useRef<number | null>(null);
  const rafRef = React.useRef<number | null>(null);

  React.useLayoutEffect(() => {
    const el = containerRef.current;
    if (!el) return undefined;

    const inFlightHeight = rafRef.current !== null ? el.getBoundingClientRect().height : 0;
    if (rafRef.current !== null) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = null;
    }

    if (!enabled) {
      el.style.height = '';
      lastLiveHeightRef.current = el.getBoundingClientRect().height || null;
      hasMountedRef.current = true;
      return undefined;
    }

    const fromHeight = inFlightHeight > 0 ? inFlightHeight : lastLiveHeightRef.current;
    el.style.height = '';
    const toHeight = el.getBoundingClientRect().height;
    lastLiveHeightRef.current = toHeight > 0 ? toHeight : fromHeight;

    if (
      !hasMountedRef.current ||
      fromHeight === null ||
      fromHeight <= 0 ||
      toHeight <= 0 ||
      Math.abs(toHeight - fromHeight) < 2
    ) {
      hasMountedRef.current = true;
      return undefined;
    }

    hasMountedRef.current = true;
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
        lastLiveHeightRef.current = el.getBoundingClientRect().height || toHeight;
        return;
      }
      el.style.height = `${Math.max(0, Math.round(state.value))}px`;
      lastLiveHeightRef.current = state.value;
      rafRef.current = requestAnimationFrame(tick);
    };

    rafRef.current = requestAnimationFrame(tick);
    return () => {
      if (rafRef.current !== null) {
        lastLiveHeightRef.current = el.getBoundingClientRect().height || lastLiveHeightRef.current;
        cancelAnimationFrame(rafRef.current);
        rafRef.current = null;
      }
      el.style.height = '';
    };
  }, [containerRef, contentKey, enabled]);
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
  /** The server holds more dispatched Sessions than it sent. */
  truncated?: boolean;
  /** Fold cap for finished rows in 「它派出的」 (defaults to 5). */
  fold?: number;
  form?: 'side' | 'sheet';
  /** When true (phone sheet rendered inside Radix Dialog), wraps the visible h2 in DialogPrimitive.Title. */
  inDialog?: boolean;
  still?: boolean;
  now?: number;
  onClose: () => void;
  onOpenDispatch?: (row: SessionDispatchRow) => void;
  onOpenAsk?: (ask: GlanceAskItem) => void;
  onOpenChat: (sessionId: string) => void;
  /** Optional ref to the dialog element (for focus handoff). */
  panelRef?: React.RefObject<HTMLElement | null>;
  /** Optional heading id override. */
  titleId?: string;
  className?: string;
}

/**
 * Props-only Session panel view (desktop `form="side"` or phone `form="sheet"`).
 * Section order matches plan §4.4 and the designer's final form:
 * 1. Header: Bot › dispatching Session link › close; title; state mark + name + 「它 {age}写的」 (when state known)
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
  truncated = false,
  fold = DEFAULT_QUIET_FOLD,
  form = 'side',
  inDialog = false,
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
  const containerRef = externalPanelRef ?? internalRef;
  const { reduced } = useMotionPreference();

  const [unfoldedForId, setUnfoldedForId] = React.useState<string | null>(null);
  const unfolded = unfoldedForId === session.id;

  const sheet = form === 'sheet';
  const isBot = lane.bot !== null;
  const laneName = isBot ? lane.name : lane.name || t('live.asks.others');
  const titleWords = useSessionTitleWords();
  // The state line: the column's name and its age as the card shows it; when the Session wrote
  // its words and the feed says when, that age instead, as 「{age}写的」.
  const lineAge =
    session.line && session.lineAt ? formatRelativeTime(session.lineAt, t, now) : null;
  const stateAge = session.stateAt ? formatRelativeTime(session.stateAt, t, now) : null;

  const ordered = React.useMemo(
    () => orderAndFoldDispatches(dispatches, finishedMore, fold),
    [dispatches, finishedMore, fold],
  );
  // The server holds finished Sessions it did not send: said once, muted, never as a fold control.
  const earlierUnlisted = finishedMore > 0 || truncated;
  const hasDispatchesSection =
    dispatchesAvailable && (dispatches.length > 0 || earlierUnlisted);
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

  const springKey = `${session.id}:${visibleRows.length}:${unfolded ? '1' : '0'}:${hasDispatchesSection ? '1' : '0'}:${session.line ?? ''}:${session.phase ?? ''}`;
  usePanelSpringHeight(containerRef, springKey, !sheet && !reduced && !still);

  const handleKeyDown = (event: React.KeyboardEvent<HTMLElement>) => {
    if (sheet) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      onClose();
    }
  };

  const titleNode = (
    <h2
      id={titleId}
      data-live-panel-title=""
      className={clsx(
        'text-xl font-bold tracking-tight text-foreground',
        !session.titleFrom && 'line-clamp-2',
      )}
    >
      {session.titleFrom ? <FromLine phrase={session.titleFrom} /> : session.title}
    </h2>
  );

  const panelBody = (
    <>
      <header className={clsx('flex shrink-0 flex-col gap-2 px-5.5 pb-4.5', sheet ? 'pt-4' : 'pt-5')}>
        <div className="flex min-w-0 items-center gap-2 text-scope-row text-muted">
          {isBot && <BotFace avatar={lane.avatar} name={laneName} size={20} />}
          {parent?.isLane && parent.onOpen ? (
            <button
              type="button"
              data-live-panel-parent=""
              onClick={parent.onOpen}
              className={clsx(PARENT_LINK, 'shrink-0 font-semibold')}
            >
              {laneName}
            </button>
          ) : (
            <span
              className={clsx(
                'shrink-0 font-semibold',
                isBot ? 'text-foreground' : 'text-muted',
              )}
            >
              {laneName}
            </span>
          )}
          {parent && !parent.isLane && (
            <span className="flex min-w-0 items-center gap-1.5">
              <ChevronRight className="size-3 shrink-0" aria-hidden="true" />
              {parent.onOpen ? (
                <button
                  type="button"
                  data-live-panel-parent=""
                  onClick={parent.onOpen}
                  className={clsx(PARENT_LINK, 'min-w-0 truncate font-medium')}
                >
                  {parent.titleFrom ? <FromLine phrase={parent.titleFrom} /> : parent.title}
                </button>
              ) : (
                <span data-live-panel-parent="" className="min-w-0 truncate">
                  {parent.titleFrom ? <FromLine phrase={parent.titleFrom} /> : parent.title}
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

        {sheet && inDialog ? (
          <DialogPrimitive.Title asChild>{titleNode}</DialogPrimitive.Title>
        ) : (
          titleNode
        )}

        {session.phase !== null && (
          <span data-live-panel-state="" className="flex items-center gap-2 text-scope-row">
            <PhaseMark
              phase={session.phase}
              hold={session.hold}
              sessionId={session.id}
              still={still}
            />
            <span className="font-semibold text-foreground">
              {t(PHASE_LABEL_KEY[session.phase])}
            </span>
            {(lineAge || stateAge) && (
              <span
                data-live-panel-age=""
                className="text-muted before:mr-1.5 before:content-['·']"
              >
                {lineAge ? t('live.panel.wrote', { age: lineAge }) : stateAge}
              </span>
            )}
          </span>
        )}
      </header>

      {hasBody && (
        <div
          data-live-panel-body=""
          className={clsx(
            'flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain border-t border-border px-5.5 pt-4.5',
            hasDispatchesSection || hasAsks ? 'pb-0' : 'pb-4.5',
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
                    const hasOverflowLine = ordered.localOverflow > 0 || earlierUnlisted;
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
                            {/* Under 「它派出的」 of this Session, 「X 派出」 would echo the label: untitled word only. */}
                            {sessionDisplayTitle(row.title, null, titleWords).title}
                          </span>
                          {(row.under.length > 0 || row.under_total > 0) && (
                            <PanelRowDots
                              rowSessionId={row.session_id}
                              under={row.under}
                              underTotal={row.under_total}
                              underCounts={row.under_counts}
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
                  <div className="flex flex-col items-start gap-2.5 px-5.5 py-2.5">
                    {unfolded && earlierUnlisted && (
                      <span data-live-panel-unlisted="" className="text-scope-meta text-muted">
                        {t('live.asks.truncated')}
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
                        ? t('live.panel.showLess')
                        : t('live.more', { n: ordered.totalOverflow })}
                    </button>
                  </div>
                ) : earlierUnlisted ? (
                  <span
                    data-live-panel-unlisted=""
                    className="px-5.5 py-2.5 text-scope-meta text-muted"
                  >
                    {t('live.asks.truncated')}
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
    </>
  );

  if (sheet) {
    return (
      <div
        ref={containerRef as React.RefObject<HTMLDivElement | null>}
        data-live-panel="sheet"
        data-live-panel-session={session.id}
        className={clsx('relative flex min-h-0 flex-1 flex-col overflow-hidden outline-none', className)}
      >
        {panelBody}
      </div>
    );
  }

  return (
    <aside
      ref={containerRef}
      role="dialog"
      aria-modal="false"
      aria-labelledby={titleId}
      tabIndex={-1}
      data-live-panel="side"
      data-live-panel-session={session.id}
      onKeyDown={handleKeyDown}
      className={clsx(
        'flex max-h-full w-full flex-col overflow-hidden rounded-3xl shadow-live-panel outline-none',
        className ?? 'relative',
      )}
    >
      {/* Extend the blur layer past all four clipped edges so Chromium's backdrop-filter blur margin never leaves an unblurred strip inside the panel. */}
      <div
        aria-hidden="true"
        className="pointer-events-none absolute -inset-32 backdrop-blur-2xl backdrop-saturate-150"
      />
      <div
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 bg-linear-to-b from-surface/80 to-surface/65"
      />
      <div className="relative flex min-h-0 flex-1 flex-col">
        {panelBody}
      </div>
    </aside>
  );
}

interface SheetClosingSnapshot {
  session: SessionPanelSession;
  lane: SessionPanelLane;
  parent: SessionPanelParentLink | null;
  asks: readonly GlanceAskItem[];
  dispatchesAvailable: boolean;
  dispatches: readonly SessionDispatchRow[];
  finishedMore: number;
  truncated: boolean;
}

export interface SessionPanelContainerProps {
  /** Currently viewed Session, or null when the panel is closed (hook stays completely inert when null). */
  session: SessionPanelSession | null;
  lane: SessionPanelLane | null;
  parent?: SessionPanelParentLink | null;
  /** Optional parent resolver called when the dispatches route returns a `self` block with live ancestry. */
  resolveParentFromSelf?: (self: SessionDispatchSelf) => SessionPanelParentLink | null;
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
 * blurred scrim on phone (keeping `DialogPrimitive.Root` mounted so `.motion-sheet`/`.motion-scrim`
 * exit animations run cleanly on close). Makes zero network reads while `session` is null.
 */
const EMPTY_ASKS: readonly GlanceAskItem[] = [];

function isSameSheetSnapshot(
  a: SheetClosingSnapshot | null,
  b: SheetClosingSnapshot,
): boolean {
  if (!a) return false;
  return (
    a.session.id === b.session.id &&
    a.session.title === b.session.title &&
    a.session.phase === b.session.phase &&
    a.session.stateAt === b.session.stateAt &&
    a.session.line === b.session.line &&
    a.session.waitsOn === b.session.waitsOn &&
    a.session.hold === b.session.hold &&
    a.lane.bot === b.lane.bot &&
    a.lane.name === b.lane.name &&
    a.parent?.title === b.parent?.title &&
    a.parent?.isLane === b.parent?.isLane &&
    a.session.titleFrom === b.session.titleFrom &&
    a.parent?.titleFrom === b.parent?.titleFrom &&
    Boolean(a.parent?.onOpen) === Boolean(b.parent?.onOpen) &&
    a.asks === b.asks &&
    a.dispatchesAvailable === b.dispatchesAvailable &&
    a.dispatches === b.dispatches &&
    a.finishedMore === b.finishedMore &&
    a.truncated === b.truncated &&
    a.session.lineAt === b.session.lineAt
  );
}

export function SessionPanelContainer({
  session,
  lane,
  parent = null,
  resolveParentFromSelf,
  asks = EMPTY_ASKS,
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

  const routeSurfaceActive = useRouteSurfaceActive();
  const open = session !== null && lane !== null && routeSurfaceActive;
  const isSheet = form === 'sheet';
  const dispatches = useSessionDispatches(open ? session.id : null, { enabled });

  useSheetDrag(sheetEl, { enabled: isSheet && open, onDismiss: onClose });

  // On desktop, move focus into the non-modal dialog on open and when navigating to another Session inside it.
  const activeSessionId = open ? session.id : null;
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

  const effectiveSession = React.useMemo<SessionPanelSession | null>(() => {
    if (!open) return null;
    const self = dispatches.self;
    return {
      ...session,
      // A live record without a title keeps the display title the panel opened with.
      title: self?.title ?? session.title,
      titleFrom: self?.title ? null : session.titleFrom,
      phase: self?.state ?? session.phase,
      stateAt: self ? self.state_at : session.stateAt,
      hold: self ? self.blocked : session.hold,
      // When the live E6 `self` record is present, its `line` (including explicit `null`) is
      // authoritative; reserve `dispatches.line` / `session.line` fallback for responses without `self`.
      line: self ? self.line : (dispatches.line ?? session.line),
      lineAt: self ? self.line_at : dispatches.line ? null : (session.lineAt ?? null),
    };
  }, [dispatches.line, dispatches.self, open, session]);

  const effectiveParent = React.useMemo<SessionPanelParentLink | null>(() => {
    if (!open) return null;
    if (dispatches.self && resolveParentFromSelf) {
      return resolveParentFromSelf(dispatches.self);
    }
    return parent;
  }, [dispatches.self, open, parent, resolveParentFromSelf]);

  // Hold the last rendered sheet snapshot in state across closing so Radix Dialog can play its exit animation.
  const liveSheetSnapshot = React.useMemo<SheetClosingSnapshot | null>(() => {
    if (!isSheet || !open || !effectiveSession || !lane) return null;
    return {
      session: effectiveSession,
      lane,
      parent: effectiveParent,
      asks,
      dispatchesAvailable: dispatches.available,
      dispatches: dispatches.rows,
      finishedMore: dispatches.finishedMore,
      truncated: dispatches.truncated,
    };
  }, [
    asks,
    dispatches.available,
    dispatches.finishedMore,
    dispatches.rows,
    dispatches.truncated,
    effectiveParent,
    effectiveSession,
    isSheet,
    lane,
    open,
  ]);
  const [heldSheetSnapshot, setHeldSheetSnapshot] = React.useState<SheetClosingSnapshot | null>(
    null,
  );
  if (liveSheetSnapshot !== null && !isSameSheetSnapshot(heldSheetSnapshot, liveSheetSnapshot)) {
    setHeldSheetSnapshot(liveSheetSnapshot);
  }

  if (isSheet) {
    const snapshot = liveSheetSnapshot ?? heldSheetSnapshot;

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
            <span
              aria-hidden="true"
              className="mx-auto mt-2.5 h-1.5 w-10 shrink-0 rounded-full bg-border-strong"
            />
            {snapshot && (
              <SessionPanel
                session={snapshot.session}
                lane={snapshot.lane}
                parent={snapshot.parent}
                asks={snapshot.asks}
                dispatchesAvailable={snapshot.dispatchesAvailable}
                dispatches={snapshot.dispatches}
                finishedMore={snapshot.finishedMore}
                truncated={snapshot.truncated}
                form="sheet"
                inDialog
                still={still}
                now={now}
                onClose={onClose}
                onOpenDispatch={onOpenDispatch}
                onOpenAsk={onOpenAsk}
                onOpenChat={onOpenChat}
                titleId={sheetTitleId}
              />
            )}
          </DialogPrimitive.Content>
        </DialogPrimitive.Portal>
      </DialogPrimitive.Root>
    );
  }

  if (!open || !effectiveSession) return null;

  const sidePanel = (
    <SessionPanel
      session={effectiveSession}
      lane={lane}
      parent={effectiveParent}
      asks={asks}
      dispatchesAvailable={dispatches.available}
      dispatches={dispatches.rows}
      finishedMore={dispatches.finishedMore}
      truncated={dispatches.truncated}
      form="side"
      still={still}
      now={now}
      onClose={onClose}
      onOpenDispatch={onOpenDispatch}
      onOpenAsk={onOpenAsk}
      onOpenChat={onOpenChat}
      panelRef={panelRef}
      className={clsx(
        'fixed top-6 right-4 z-50 max-h-[calc(100dvh-3rem)] !w-104 max-w-[calc(100vw-2rem)] sm:right-8 sm:max-w-[calc(100vw-4rem)]',
        className,
      )}
    />
  );

  return typeof document !== 'undefined' ? createPortal(sidePanel, document.body) : sidePanel;
}
