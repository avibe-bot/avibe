// 现场, opened: a four-column situation board (卡住 · 推进中 · 等待中 · 今天完成).
// Lanes are Bots, a card is a Session; nothing is dragged, created, or prioritized here.
// Matches ui/design: board/board-shipped/* and docs/plans/2026-12-20-live-board.md (§4.2, §4.3, §6, §8, §9).
// Both themes come from tokens (`live-raised`, `shadow-live-*`); nothing here branches on the theme.
// Props-only views; data fetching and Inbox wiring live in `LivePage.tsx`.
import * as React from 'react';
import clsx from 'clsx';
import { ChevronRight, CornerDownRight } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link, useInRouterContext } from 'react-router-dom';

import { BotFace } from '@/components/workbench/bots/BotFace';
import type { TranslationKey } from '@/i18n/types';
import {
  BOARD_PHASES,
  boardPhaseSignature,
  buildBoardPhaseMap,
  foldBoardColumn,
  formatAskCount,
  fromPhrase,
  isQuietPhase,
  useArrivalCue,
  type BoardCard,
  type BoardLane,
  type BoardPhase,
} from '@/lib/board';
import { useMotionPreference } from '@/lib/motion';
import { formatRelativeTime } from '@/lib/relativeTime';

import { BoardPhaseTravel } from './BoardPhaseTravel';
import { DotRow } from './DotRow';
import { FromLine } from './FromLine';
import { HandleWords } from './Glance';
import { useSessionTitleWords } from './glanceHelpers';
import { PhaseDot, PhaseMark } from './PhaseDot';

/** What a Bot has waiting on the reader, as a count on its board lane head (matches kit name). */
export function Asks({
  n,
  truncated = false,
  className,
}: {
  n: number;
  truncated?: boolean;
  className?: string;
}) {
  const { t } = useTranslation();
  if (n === 0) return null;
  return (
    <span
      className={clsx(
        'inline-flex shrink-0 items-center gap-0.5 whitespace-nowrap text-scope-row font-semibold text-foreground',
        className,
      )}
    >
      {t('live.asks', { n: formatAskCount(n, truncated) })}
      <ChevronRight className="size-3.5 text-muted" />
    </span>
  );
}

const GRID = 'grid grid-cols-4 gap-x-3.5';
/** A lane, the phone's strip, and the column heads are the same glass; only still floating layers blur (§9). */
const GLASS = 'relative bg-linear-to-b from-surface/60 to-surface/35';
const LANE_LOOK = 'bg-linear-to-b from-surface/60 to-surface/35 shadow-live-lane';
const FLOAT_LOOK = 'bg-linear-to-b from-surface/60 to-surface/40 shadow-live-float';
const FLOAT = `${FLOAT_LOOK} backdrop-blur-xl backdrop-saturate-150`;

const PHASE_LABEL_KEY: Record<BoardPhase, TranslationKey> = {
  stuck: 'live.phase.stuck',
  go: 'live.phase.go',
  wait: 'live.phase.wait',
  done: 'live.phase.done',
};

function countTone(n: number, phase: BoardPhase): string {
  if (n === 0) return 'text-muted/40';
  return isQuietPhase(phase) ? 'text-muted' : 'text-foreground';
}

export interface SessionCardProps {
  session: BoardCard;
  /** True in the two quiet columns (`wait`, `done`): compact two-line card (or title alone if no self-description). */
  dense?: boolean;
  /** Mint outline marking the card whose Session panel is currently open. */
  selected?: boolean;
  /** When true, renders as a button opening the Session panel (supports Enter and Space). */
  opensPanel?: boolean;
  /** Render working dots still at full opacity (for static captures). */
  still?: boolean;
  /** Reference epoch (ms) for relative card age. */
  now?: number;
  /** Optional click handler; when provided, plain clicks invoke it instead of default anchor navigation. */
  onOpen?: (sessionId: string, triggerEl?: HTMLElement | null) => void;
  className?: string;
}

/**
 * One Session on the board: opens its Session panel when `opensPanel` is true (button with Enter/Space),
 * or links directly to its chat (`/chat/<sessionId>`).
 * Full card (`stuck`, `go`) shows mark, title (at most two lines), optional age/「找你」,
 * optional self-description (`line`), stuck-on reason in ink, and optional 「X 派出」.
 * Dense card (`wait`, `done`) shows mark, title, optional 「找你」, and optional 「等 X」 / `line`.
 * A Session without `line` (and without `waitsOn` / `parent`) renders its title alone.
 */
export function SessionCard({
  session,
  dense = false,
  selected = false,
  opensPanel = false,
  still = false,
  now,
  onOpen,
  className,
}: SessionCardProps) {
  const { t } = useTranslation();
  const titleWords = useSessionTitleWords();
  const inRouter = useInRouterContext();
  const href = `/chat/${encodeURIComponent(session.id)}`;

  const handleLinkClick = (event: React.MouseEvent<HTMLAnchorElement>) => {
    if (!onOpen) return;
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) {
      return;
    }
    event.preventDefault();
    onOpen(session.id);
  };

  const handleButtonClick = (event: React.MouseEvent<HTMLButtonElement>) => {
    onOpen?.(session.id, event.currentTarget);
  };

  const finds = session.hasAsk ? (
    <span className="shrink-0 text-scope-meta font-semibold text-foreground">
      {t('live.card.finds')}
    </span>
  ) : null;
  const showFrom = session.risen === true && Boolean(session.parent) && !session.titleFrom;
  const fromLine = showFrom ? <FromLine phrase={fromPhrase(session.parent!, titleWords)} /> : null;
  const titleText = session.titleFrom ? <FromLine phrase={session.titleFrom} /> : session.title;
  const hasUnder = Boolean(session.under && session.under.length > 0);
  const underRow = hasUnder ? (
    <div className="pl-4 pt-1 pb-0.5">
      <DotRow
        under={session.under!}
        counts={session.underCounts}
        total={session.underTotal}
        sessionId={session.id}
        still={still}
      />
    </div>
  ) : null;

  let cardClassName: string;
  let content: React.ReactNode;

  if (dense) {
    const subtitle = showFrom
      ? fromLine
      : session.phase === 'wait' && session.waitsOn
        ? t('live.card.waitFor', { what: session.waitsOn })
        : session.line;
    cardClassName = clsx(
      'group/card press press-surface flex flex-col gap-px rounded-xl border px-3 pb-2 pt-1.75 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
      selected
        ? 'border-mint/60 bg-live-raised/90 shadow-live-card-open hover:bg-live-raised active:bg-live-raised'
        : session.hold
          ? 'border-live-raised/95 bg-live-raised/90 shadow-live-card hover:bg-live-raised active:bg-live-raised'
          : 'border-surface/80 bg-linear-to-b from-surface/45 to-surface/25 shadow-live-card-quiet hover:from-surface/65 hover:to-surface/40 active:from-surface/70 active:to-surface/45',
      className,
    );
    content = (
      <>
        <div className="flex min-w-0 items-center gap-2">
          <PhaseMark phase={session.phase} hold={session.hold} sessionId={session.id} still={still} />
          <span
            data-live-card-title=""
            className={clsx(
              'min-w-0 flex-1 truncate text-scope-row',
              session.hold ? 'font-semibold' : 'font-medium',
              session.phase === 'done' ? 'text-foreground/70' : 'text-foreground',
            )}
          >
            {titleText}
          </span>
          {finds}
        </div>
        {subtitle && <span className="truncate pl-4 text-scope-meta text-muted">{subtitle}</span>}
        {underRow}
      </>
    );
  } else {
    const age = session.stateAt ? formatRelativeTime(session.stateAt, t, now) : null;
    cardClassName = clsx(
      'group/card press press-surface flex flex-col gap-1 rounded-xl border bg-live-raised/90 px-3.25 pb-2.75 pt-2.5 text-left hover:bg-live-raised active:bg-live-raised focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
      selected ? 'border-mint/60 shadow-live-card-open' : 'border-live-raised/95 shadow-live-card',
      className,
    );
    content = (
      <>
        <div className="flex min-w-0 items-start gap-2">
          <PhaseMark
            phase={session.phase}
            hold={session.hold}
            sessionId={session.id}
            still={still}
            className="mt-1.5"
          />
          <span
            data-live-card-title=""
            className={clsx(
              'min-w-0 flex-1 text-scope-lead font-semibold leading-5 text-foreground',
              // 「X 派出」 as the title is one line, X cut; a title of its own takes two.
              !session.titleFrom && 'line-clamp-2',
            )}
          >
            {titleText}
          </span>
          {(finds || age) && (
            <span className="flex h-5 max-w-[40%] min-w-0 shrink items-center gap-1.5 text-scope-meta tabular-nums text-muted">
              {finds}
              {age && <span className="min-w-0 truncate">{age}</span>}
            </span>
          )}
        </div>
        {session.line && (
          <p className="line-clamp-2 text-pretty text-scope-row leading-snug text-muted">
            {session.line}
          </p>
        )}
        {session.phase === 'stuck' && session.waitsOn && (
          <p className="text-pretty text-scope-row font-semibold leading-snug text-foreground">
            {t('live.card.stuckOn', { what: session.waitsOn })}
          </p>
        )}
        {showFrom && (
          <span className="flex min-w-0 items-center gap-1 text-scope-meta text-muted">
            <CornerDownRight className="size-3 shrink-0" />
            {fromLine}
          </span>
        )}
        {underRow}
      </>
    );
  }

  const commonDataProps = {
    'data-live-session': session.id,
    'data-live-card': session.id,
    'data-live-m': `card:${session.id}`,
    'data-live-travel-id': `card:${session.id}`,
    'data-phase': session.hold ? 'blocked' : session.phase,
    'data-selected': selected ? 'true' : undefined,
    className: cardClassName,
  };

  if (opensPanel) {
    return (
      <button
        type="button"
        aria-haspopup="dialog"
        aria-expanded={selected}
        onClick={handleButtonClick}
        {...commonDataProps}
      >
        {content}
      </button>
    );
  }

  if (inRouter) {
    return (
      <Link to={href} onClick={handleLinkClick} {...commonDataProps}>
        {content}
      </Link>
    );
  }

  return (
    <a href={href} onClick={handleLinkClick} {...commonDataProps}>
      {content}
    </a>
  );
}

interface ColumnHeadProps {
  phase: BoardPhase;
  n: number;
  /** The feed left cards out of this column: the count carries a plus. */
  cut?: boolean;
  counts: boolean;
}

/**
 * One column's head in the desktop floating capsule: count, static state mark, and column name.
 * Without `counts` (e.g. a short Matter board), shows the mark and name alone.
 */
function ColumnHead({ phase, n, cut = false, counts }: ColumnHeadProps) {
  const { t } = useTranslation();
  if (!counts) {
    return (
      <span
        data-live-count={phase}
        className={clsx(
          'flex items-center gap-1.75 text-scope-row',
          n === 0 ? 'font-medium text-muted/60' : 'font-semibold text-foreground',
        )}
      >
        <span data-live-m={`mk:${phase}`} className="inline-flex shrink-0">
          <PhaseMark phase={phase} still className={clsx(n === 0 && 'opacity-35')} />
        </span>
        <span data-live-m={`w:${phase}`} className="inline-block">
          {t(PHASE_LABEL_KEY[phase])}
        </span>
      </span>
    );
  }
  return (
    <div data-live-count={phase} className="flex items-baseline gap-3">
      <span
        data-live-m={`n:${phase}`}
        data-live-ms=""
        className={clsx(
          'inline-block text-scope-title font-bold tabular-nums leading-none tracking-tight',
          countTone(n, phase),
        )}
      >
        {formatAskCount(n, cut)}
      </span>
      <span className="flex items-center gap-1.75 text-scope-row font-medium text-muted">
        <span data-live-m={`mk:${phase}`} className="inline-flex shrink-0">
          <PhaseMark phase={phase} still />
        </span>
        <span data-live-m={`w:${phase}`} className="inline-block">
          {t(PHASE_LABEL_KEY[phase])}
        </span>
      </span>
    </div>
  );
}

interface LaneAsksButtonProps extends Omit<React.ButtonHTMLAttributes<HTMLButtonElement>, 'children'> {
  n: number;
  truncated?: boolean;
  botHandle: string;
}

const LaneAsksButton = React.forwardRef<HTMLButtonElement, LaneAsksButtonProps>(
  function LaneAsksButton({ n, truncated = false, botHandle, className, ...props }, ref) {
    return (
      <button
        ref={ref}
        type="button"
        data-board-asks={botHandle}
        data-live-bot-asks={botHandle}
        data-live-m={`asks:${botHandle}`}
        data-live-late=""
        {...props}
        className={clsx(
          'press press-surface ml-auto -mr-1.5 inline-flex shrink-0 items-center rounded-md px-1.5 py-0.5 hover:bg-wash active:bg-wash-press focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
          className,
        )}
      >
        <Asks n={n} truncated={truncated} />
      </button>
    );
  },
);

export interface LaneHeadProps {
  lane: BoardLane;
  compact?: boolean;
  asks?: boolean;
  keepListMounted?: boolean;
  onOpenList?: (botHandle: string | null, triggerEl?: HTMLButtonElement | null) => void;
  renderAsks?: (lane: BoardLane, trigger: React.ReactElement) => React.ReactNode;
}

/**
 * A lane's head: Bot avatar, name, optional sentence (desktop), and 「N 件找你」
 * opening that lane's 找你 list. The last lane, 「其他会话」, has no face and no sentence:
 * on desktop an empty 28 px spacer aligns its name with the Bots' names; compact/phone sits at the left edge.
 */
export function LaneHead({
  lane,
  compact = false,
  asks = true,
  keepListMounted = false,
  onOpenList,
  renderAsks,
}: LaneHeadProps) {
  const { t } = useTranslation();
  const isBot = lane.bot !== null;
  const displayName = isBot ? lane.name : lane.name || t('live.asks.others');
  const asksTrigger =
    asks && lane.askCount > 0 ? (
      <LaneAsksButton
        n={lane.askCount}
        truncated={lane.asksTruncated}
        botHandle={lane.key}
        onClick={
          renderAsks
            ? undefined
            : (event) => onOpenList?.(lane.bot, event.currentTarget)
        }
      />
    ) : asks && keepListMounted && renderAsks ? (
      <span aria-hidden="true" className="ml-auto block size-0" />
    ) : null;

  return (
    <div className={clsx('flex min-w-0 items-center', compact ? 'gap-2' : 'gap-2.75')}>
      {isBot ? (
        <span
          data-live-bot-face={lane.key}
          data-live-m={`face:${lane.key}`}
          data-live-ms=""
          className="inline-flex shrink-0"
        >
          <BotFace avatar={lane.avatar} name={displayName} size={compact ? 24 : 28} />
        </span>
      ) : !compact ? (
        <span aria-hidden="true" className="size-7 shrink-0" />
      ) : null}
      {compact ? (
        <span className="flex min-w-0 flex-1">
          <b
            data-live-bot-name={lane.key}
            data-live-m={`name:${lane.key}`}
            data-live-ms=""
            className={clsx(
              'truncate text-scope-row font-semibold tracking-tight',
              isBot ? 'text-foreground' : 'text-muted',
            )}
          >
            {displayName}
          </b>
        </span>
      ) : (
        <b
          data-live-bot-name={lane.key}
          data-live-m={`name:${lane.key}`}
          data-live-ms=""
          className={clsx(
            'max-w-48 shrink truncate tracking-tight',
            isBot
              ? 'text-base font-bold text-foreground'
              : 'text-scope-lead font-semibold text-muted',
          )}
        >
          {displayName}
        </b>
      )}
      {!compact && lane.sentence !== null && (
        <span
          data-live-bot-sentence={lane.key}
          data-live-m={`say:${lane.key}`}
          className="min-w-0 flex-1 truncate text-scope-row text-muted"
        >
          {lane.sentence}
        </span>
      )}
      {asksTrigger && (renderAsks ? renderAsks(lane, asksTrigger) : asksTrigger)}
    </div>
  );
}

export interface BoardProps {
  lanes: readonly BoardLane[];
  counts: Record<BoardPhase, number>;
  /** Columns the feed left cards out of: their count carries the plus (「13+」). */
  countsCut?: Partial<Record<BoardPhase, boolean>>;
  selected?: string;
  /** When true, cards render as buttons opening the Session panel instead of chat links. */
  opensPanel?: boolean;
  /** Per-lane column card cap before 「还有 N」 (default 5). */
  fold?: number;
  asks?: boolean;
  showCounts?: boolean;
  /** True while the board is open at rest (gates the arrival cue when a card changes column). */
  active?: boolean;
  still?: boolean;
  now?: number;
  onOpenSession?: (sessionId: string, triggerEl?: HTMLElement | null) => void;
  onOpenList?: (botHandle: string | null, triggerEl?: HTMLButtonElement | null) => void;
  openListBotHandle?: string | null;
  renderAsks?: (lane: BoardLane, trigger: React.ReactElement) => React.ReactNode;
  className?: string;
}

/**
 * Desktop four-column board: one floating glass capsule of column heads above one sheet of
 * glass per Bot. Every column shows at most `fold` (5) cards per lane (keeping stopped/ask cards
 * visible), then 「还有 N」 to unfold in place.
 */
export function Board({
  lanes,
  counts,
  countsCut,
  selected,
  opensPanel = false,
  fold,
  asks = true,
  showCounts = true,
  active = true,
  still = false,
  now,
  onOpenSession,
  onOpenList,
  openListBotHandle = null,
  renderAsks,
  className,
}: BoardProps) {
  const { t } = useTranslation();
  const boardRef = React.useRef<HTMLDivElement>(null);
  const headRef = React.useRef<HTMLDivElement>(null);
  const lanesRef = React.useRef<HTMLDivElement>(null);
  const { reduced } = useMotionPreference();
  useArrivalCue(boardRef, lanes, { active, still, reduced });
  const [unfolded, setUnfolded] = React.useState<ReadonlySet<string>>(() => new Set());
  const travelSignature = React.useMemo(() => boardPhaseSignature(lanes), [lanes]);
  const travelPhases = React.useMemo(() => buildBoardPhaseMap(lanes), [lanes]);

  // C9 ruling (d): fade scrolled lanes out behind the sticky column-count capsule's upper half
  // using a mask on the scrolling lanes wrapper so nothing peeks above the capsule or round its ends
  // (no solid band; zero mask at rest at scroll 0 or during morph).
  React.useEffect(() => {
    const lanesEl = lanesRef.current;
    const headEl = headRef.current;
    if (!lanesEl || !headEl || !active) {
      if (lanesEl) {
        lanesEl.style.maskImage = '';
        lanesEl.style.webkitMaskImage = '';
        lanesEl.style.maskRepeat = '';
        lanesEl.style.webkitMaskRepeat = '';
        lanesEl.style.maskSize = '';
        lanesEl.style.webkitMaskSize = '';
        lanesEl.style.maskPosition = '';
        lanesEl.style.webkitMaskPosition = '';
        if (lanesEl.style.length === 0 && lanesEl.hasAttribute('style')) {
          lanesEl.removeAttribute('style');
        }
      }
      return undefined;
    }

    const clearMask = () => {
      if (!lanesEl.style.maskImage && !lanesEl.style.webkitMaskImage) return;
      lanesEl.style.maskImage = '';
      lanesEl.style.webkitMaskImage = '';
      lanesEl.style.maskRepeat = '';
      lanesEl.style.webkitMaskRepeat = '';
      lanesEl.style.maskSize = '';
      lanesEl.style.webkitMaskSize = '';
      lanesEl.style.maskPosition = '';
      lanesEl.style.webkitMaskPosition = '';
      if (lanesEl.style.length === 0 && lanesEl.hasAttribute('style')) {
        lanesEl.removeAttribute('style');
      }
    };

    const syncMask = () => {
      if (lanesEl.closest('[data-live-page][data-state="morph"]')) {
        clearMask();
        return;
      }
      const headRect = headEl.getBoundingClientRect();
      const lanesRect = lanesEl.getBoundingClientRect();
      if (headRect.height <= 0 || lanesRect.height <= 0) {
        clearMask();
        return;
      }
      const fadeStartVp = Math.max(0, headRect.top + 6);
      const fadeEndVp = Math.max(fadeStartVp + 1, headRect.top + headRect.height * 0.55);
      if (lanesRect.top >= fadeEndVp) {
        clearMask();
        return;
      }
      const offset = Math.max(0, Math.round(-lanesRect.top));
      const cutStart = Math.max(0, Math.round(fadeStartVp - Math.max(0, lanesRect.top)));
      const cutEnd = Math.max(cutStart + 1, Math.round(fadeEndVp - Math.max(0, lanesRect.top)));
      const gradient = `linear-gradient(to bottom, transparent 0px, transparent ${cutStart}px, black ${cutEnd}px, black 100%)`;
      lanesEl.style.maskImage = gradient;
      lanesEl.style.webkitMaskImage = gradient;
      lanesEl.style.maskRepeat = 'no-repeat';
      lanesEl.style.webkitMaskRepeat = 'no-repeat';
      lanesEl.style.maskSize = '100% 100%';
      lanesEl.style.webkitMaskSize = '100% 100%';
      lanesEl.style.maskPosition = `0px ${offset}px`;
      lanesEl.style.webkitMaskPosition = `0px ${offset}px`;
    };

    syncMask();
    window.addEventListener('scroll', syncMask, { passive: true });
    window.addEventListener('resize', syncMask, { passive: true });
    return () => {
      window.removeEventListener('scroll', syncMask);
      window.removeEventListener('resize', syncMask);
      clearMask();
    };
  }, [active]);

  const toggleUnfold = React.useCallback((key: string) => {
    setUnfolded((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);

  return (
    <BoardPhaseTravel
      signature={travelSignature}
      phases={travelPhases}
      active={active}
      still={still}
      className={className}
    >
      <div ref={boardRef} data-live-board="desktop" className="flex flex-col gap-3">
      <div
        ref={headRef}
        data-live-head=""
        data-live-plate="head"
        data-live-look={FLOAT_LOOK}
        className={clsx(
          FLOAT,
          GRID,
          'sticky top-3 z-10 -mx-2 rounded-3xl px-6.5',
          showCounts ? 'pb-3.5 pt-3.25' : 'py-3.5',
        )}
      >
        {BOARD_PHASES.map((phase) => (
          <ColumnHead
            key={phase}
            phase={phase}
            n={counts[phase]}
            cut={countsCut?.[phase] === true}
            counts={showCounts}
          />
        ))}
      </div>
      <div ref={lanesRef} data-live-lanes="" className="flex flex-col gap-3">
      {lanes.map((lane) => {
        const laneName = lane.bot === null ? lane.name || t('live.asks.others') : lane.name;
        const hasSessions = BOARD_PHASES.some((phase) => lane.columns[phase].sessions.length > 0);
        return (
          <section
            key={lane.key}
            aria-label={laneName}
            data-live-bot={lane.key}
            data-live-plate={`bot:${lane.key}`}
            data-live-look={LANE_LOOK}
            className={clsx(
              GLASS,
              'flex flex-col gap-3 rounded-3xl px-4.5 shadow-live-lane',
              hasSessions ? 'pb-4 pt-3.25' : 'py-3.25',
            )}
          >
            <LaneHead
              lane={lane}
              asks={asks}
              keepListMounted={openListBotHandle !== null && openListBotHandle === lane.key}
              onOpenList={onOpenList}
              renderAsks={renderAsks}
            />
            {hasSessions && (
              <div className={GRID}>
                {BOARD_PHASES.map((phase) => {
                  const column = lane.columns[phase];
                  const { shown, overflowCount } =
                    fold === undefined
                      ? column
                      : foldBoardColumn(column.sessions, phase, fold);
                  const foldKey = `${lane.key}:${phase}`;
                  const isUnfolded = overflowCount > 0 && unfolded.has(foldKey);
                  const visibleCards = isUnfolded ? column.sessions : shown;
                  return (
                    <div
                      key={phase}
                      data-live-column={phase}
                      className="flex min-w-0 flex-col gap-1.75"
                    >
                      {visibleCards.map((session) => (
                        <SessionCard
                          key={session.id}
                          session={session}
                          dense={column.quiet}
                          selected={session.id === selected}
                          opensPanel={opensPanel}
                          still={still}
                          now={now}
                          onOpen={onOpenSession}
                        />
                      ))}
                      {overflowCount > 0 && (
                        <button
                          type="button"
                          aria-expanded={isUnfolded}
                          data-board-more={foldKey}
                          data-live-more={foldKey}
                          data-live-m={`more:${lane.key}:${phase}`}
                          data-live-travel-id={`more:${lane.key}:${phase}`}
                          onClick={() => toggleUnfold(foldKey)}
                          className="press press-surface self-start rounded-md px-3.25 pt-px text-left text-scope-meta text-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        >
                          {isUnfolded ? t('live.collapse') : t('live.more', { n: overflowCount })}
                        </button>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </section>
        );
      })}
      </div>
      </div>
    </BoardPhaseTravel>
  );
}

export interface HandlePillProps {
  onClick?: () => void;
  className?: string;
}

/**
 * The floating glass pill at the bottom centre of the opened board (`136 × 44`, 「收起」).
 */
export function HandlePill({ onClick, className }: HandlePillProps) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      data-live-handle="open"
      data-live-plate="foot"
      data-live-look={FLOAT_LOOK}
      aria-expanded={true}
      aria-label={t('live.collapse')}
      onClick={onClick}
      className={clsx(
        FLOAT,
        'group/handle press press-surface grid h-11 w-34 cursor-grab touch-none select-none place-items-center rounded-full focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
        className,
      )}
    >
      <HandleWords open />
    </button>
  );
}

export function PageTitle({
  bots,
  sessions,
  cut = false,
  phone = false,
}: {
  bots: number;
  /** Cards on the board: the sum of the four column heads. */
  sessions: number;
  /** The feed left cards out: the count carries a plus. */
  cut?: boolean;
  phone?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <header className={clsx('flex items-baseline gap-2.5', phone && 'px-5.5 pb-3 pt-4')}>
      <h1
        tabIndex={-1}
        data-live-title=""
        className="text-3xl font-bold tracking-tight text-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <span data-live-m="title" data-live-ms="" className="inline-block">
          {t('live.title')}
        </span>
      </h1>
      <span data-live-m="in" data-live-late="" className="text-scope-lead text-muted">
        {t('live.count', { bots, sessions: formatAskCount(sessions, cut) })}
      </span>
    </header>
  );
}

export interface StripProps {
  lanes: readonly BoardLane[];
  counts: Record<BoardPhase, number>;
  /** Columns the feed left cards out of: their count carries the plus (「13+」). */
  countsCut?: Partial<Record<BoardPhase, boolean>>;
  picked: BoardPhase;
  showCounts?: boolean;
  still?: boolean;
  onPick?: (phase: BoardPhase) => void;
  className?: string;
}

/**
 * Phone sticky strip: the whole board as four counts with per-Bot dot rows; the picked
 * column is the raised cell. Tapping a cell smoothly scrolls the phone board to that column.
 */
export function Strip({
  lanes,
  counts,
  countsCut,
  picked,
  showCounts = true,
  still = false,
  onPick,
  className,
}: StripProps) {
  const { t, i18n } = useTranslation();
  const isZh = (i18n.resolvedLanguage ?? i18n.language ?? '').toLowerCase().startsWith('zh');

  return (
    <div
      data-live-head=""
      data-live-plate="head"
      data-live-look={FLOAT_LOOK}
      className={clsx(
        FLOAT,
        'z-10 grid grid-cols-4 gap-0.75 rounded-3xl px-1.5 pb-2 pt-1.5',
        className,
      )}
    >
      {BOARD_PHASES.map((phase) => {
        const n = counts[phase];
        const on = picked === phase;
        return (
          <button
            key={phase}
            type="button"
            data-live-count={phase}
            data-picked={on ? 'true' : undefined}
            data-live-mbg={on ? '' : undefined}
            aria-current={on ? 'true' : undefined}
            onClick={() => onPick?.(phase)}
            className={clsx(
              'press press-surface flex min-w-0 flex-col gap-1.25 rounded-2xl pb-2.25 pt-2 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
              isZh ? 'px-2' : 'px-1.25',
              on
                ? 'bg-linear-to-b from-live-raised to-live-raised/75 shadow-live-cell'
                : 'hover:bg-surface/40 active:bg-surface/55',
            )}
          >
            {showCounts && (
              <span
                data-live-m={`n:${phase}`}
                data-live-ms=""
                className={clsx(
                  'inline-block w-fit text-2xl font-bold tabular-nums leading-none tracking-tight',
                  countTone(n, phase),
                )}
              >
                {formatAskCount(n, countsCut?.[phase] === true)}
              </span>
            )}
            <span
              data-live-strip-label=""
              className={clsx(
                'overflow-hidden whitespace-nowrap text-scope-meta',
                on ? 'font-semibold text-foreground' : 'text-muted',
              )}
            >
              <span data-live-m={`w:${phase}`} className="inline-block">
                {t(PHASE_LABEL_KEY[phase])}
              </span>
            </span>
            {lanes.length <= 4 ? (
              <span className="flex flex-col gap-1">
                {lanes.map((lane) => (
                  <span key={lane.key} className="flex min-h-1.5 flex-wrap gap-0.75">
                    {lane.columns[phase].sessions.map((session) => (
                      <i
                        key={session.id}
                        data-live-m={`dot:${session.id}`}
                        data-live-travel-id={`dot:${session.id}`}
                        className="inline-flex shrink-0 not-italic"
                      >
                        <PhaseDot
                          phase={phase}
                          hold={session.hold}
                          sessionId={session.id}
                          still={still}
                        />
                      </i>
                    ))}
                  </span>
                ))}
              </span>
            ) : (
              <span
                data-live-strip-field={phase}
                className="flex max-h-6 flex-wrap content-start gap-0.75 overflow-hidden"
              >
                {lanes.flatMap((lane) =>
                  lane.columns[phase].sessions.map((session) => (
                    <i
                      key={session.id}
                      data-live-m={`dot:${session.id}`}
                      data-live-travel-id={`dot:${session.id}`}
                      className="inline-flex shrink-0 not-italic"
                    >
                      <PhaseDot
                        phase={phase}
                        hold={session.hold}
                        sessionId={session.id}
                        still={still}
                      />
                    </i>
                  )),
                )}
              </span>
            )}
          </button>
        );
      })}
    </div>
  );
}

export interface BoardPhoneProps {
  lanes: readonly BoardLane[];
  counts: Record<BoardPhase, number>;
  /** Columns the feed left cards out of: their count carries the plus (「13+」). */
  countsCut?: Partial<Record<BoardPhase, boolean>>;
  botCount: number;
  totalSessions: number;
  /** The feed left cards out: the title's count carries a plus. */
  totalCut?: boolean;
  firstNonEmptyPhase: BoardPhase;
  /** True when the phone board is open; closing returns it to `firstNonEmptyPhase`. */
  open?: boolean;
  /** Optional explicit starting/forced column (used by tests and static captures). */
  picked?: BoardPhase;
  /** Per-lane column card cap before 「还有 N」 (default 5). */
  fold?: number;
  selected?: string;
  /** When true, cards render as buttons opening the Session panel instead of chat links. */
  opensPanel?: boolean;
  embedded?: boolean;
  asks?: boolean;
  showCounts?: boolean;
  still?: boolean;
  now?: number;
  onOpenSession?: (sessionId: string, triggerEl?: HTMLElement | null) => void;
  onOpenList?: (botHandle: string | null, triggerEl?: HTMLButtonElement | null) => void;
  renderAsks?: (lane: BoardLane, trigger: React.ReactElement) => React.ReactNode;
  onCollapse?: () => void;
  className?: string;
}

const SCROLL_PADDING_LEFT = 16;

/**
 * Opened phone board (plan §4.3 & §8):
 * - Sticky `Strip` on top; one column at 85% width (`basis-live-column`) with native scroll-snap
 *   and the next column peeking on the right (`last:mr-live-peek`).
 * - Lands synchronously on `firstNonEmptyPhase` before the first frame and returns there when closed.
 * - An empty column displays 「这一列现在没有会话」 only when it is the active column in front;
 *   as a peeking next column it remains blank.
 */
export function BoardPhone({
  lanes,
  counts,
  countsCut,
  botCount,
  totalSessions,
  totalCut = false,
  firstNonEmptyPhase,
  open = true,
  picked: pickedOverride,
  fold,
  selected,
  opensPanel = false,
  embedded = false,
  asks = true,
  showCounts = true,
  still = false,
  now,
  onOpenSession,
  onOpenList,
  renderAsks,
  onCollapse,
  className,
}: BoardPhoneProps) {
  const { t } = useTranslation();
  const phoneBoardRef = React.useRef<HTMLDivElement>(null);
  const verticalRef = React.useRef<HTMLDivElement>(null);
  const scrollerRef = React.useRef<HTMLDivElement>(null);
  const { reduced } = useMotionPreference();
  useArrivalCue(phoneBoardRef, lanes, { active: open, still, reduced });
  const [unfolded, setUnfolded] = React.useState<ReadonlySet<string>>(() => new Set());
  const toggleUnfold = React.useCallback((key: string) => {
    setUnfolded((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);
  const travelSignature = React.useMemo(() => boardPhaseSignature(lanes), [lanes]);
  const travelPhases = React.useMemo(() => buildBoardPhaseMap(lanes), [lanes]);
  const [prevOpen, setPrevOpen] = React.useState(open);
  const [activePhase, setActivePhase] = React.useState<BoardPhase | null>(() =>
    open ? (pickedOverride ?? firstNonEmptyPhase) : null,
  );
  const [snapPhase, setSnapPhase] = React.useState<BoardPhase>(
    pickedOverride ?? firstNonEmptyPhase,
  );
  if (prevOpen !== open) {
    const landing = pickedOverride ?? firstNonEmptyPhase;
    setPrevOpen(open);
    setActivePhase(open ? landing : null);
    setSnapPhase(landing);
  }
  const picked = pickedOverride ?? (open ? (activePhase ?? firstNonEmptyPhase) : firstNonEmptyPhase);
  const syncTarget = pickedOverride ?? (open ? snapPhase : firstNonEmptyPhase);

  const placeAtPhase = React.useCallback((phase: BoardPhase, smooth: boolean) => {
    const el = scrollerRef.current;
    if (!el) return;
    const index = BOARD_PHASES.indexOf(phase);
    const col = el.children[index] as HTMLElement | undefined;
    if (!col) return;
    const left = Math.max(0, col.offsetLeft - SCROLL_PADDING_LEFT);
    const prefersReduced =
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (smooth && !prefersReduced && typeof el.scrollTo === 'function') {
      el.scrollTo({ left, behavior: 'smooth' });
    } else {
      el.scrollLeft = left;
    }
  }, []);

  // Place synchronously before paint on open, close, explicit `picked` override, or while closed
  // when `firstNonEmptyPhase` shifts. While already open, live feed updates preserve the user's
  // current column and horizontal scroll position.
  React.useLayoutEffect(() => {
    placeAtPhase(syncTarget, false);
    if (!open && verticalRef.current) {
      verticalRef.current.scrollTop = 0;
    }
  }, [open, syncTarget, placeAtPhase]);

  const handlePick = React.useCallback(
    (phase: BoardPhase) => {
      setActivePhase(phase);
      placeAtPhase(phase, true);
    },
    [placeAtPhase],
  );

  const handleScroll = React.useCallback(() => {
    if (!open) return;
    const el = scrollerRef.current;
    if (!el) return;
    const cols = Array.from(el.children) as HTMLElement[];
    if (cols.length === 0) return;
    let best = 0;
    let bestDist = Math.abs(cols[0].offsetLeft - SCROLL_PADDING_LEFT - el.scrollLeft);
    for (let i = 1; i < cols.length; i += 1) {
      const dist = Math.abs(cols[i].offsetLeft - SCROLL_PADDING_LEFT - el.scrollLeft);
      if (dist < bestDist) {
        best = i;
        bestDist = dist;
      }
    }
    const nextPhase = BOARD_PHASES[best];
    if (nextPhase) setActivePhase(nextPhase);
  }, [open]);

  const columnsStrip = (
    <div
      ref={scrollerRef}
      data-live-scroller=""
      onScroll={handleScroll}
      className={clsx(
        'flex snap-x snap-mandatory gap-2.5 overflow-x-auto scroll-pl-4 px-4 pt-3.5 [scrollbar-width:none] [-webkit-overflow-scrolling:touch] [&::-webkit-scrollbar]:hidden',
        embedded ? 'pb-4' : 'pb-37.5',
      )}
    >
      {BOARD_PHASES.map((phase) => {
        const front = picked === phase;
        const hasSessions = lanes.some((lane) => lane.columns[phase].sessions.length > 0);
        // Phone compact heads stand in a column only where that lane has a card there.
        // A lane with asks and no card in any column today gets its compact head ONCE, at its own
        // place in 等待中 (`wait`), preserving summary/board lane order so names never cross.
        const entries = lanes
          .map((lane) => ({
            lane,
            sessions: lane.columns[phase].sessions,
            hasAnyCardToday: BOARD_PHASES.some((p) => lane.columns[p].sessions.length > 0),
          }))
          .filter(
            ({ lane, sessions, hasAnyCardToday }) =>
              sessions.length > 0 || (phase === 'wait' && asks && lane.askCount > 0 && !hasAnyCardToday),
          );
        return (
          <div
            key={phase}
            data-live-column={phase}
            data-live-mcol=""
            className="flex min-w-0 max-w-md shrink-0 grow-0 basis-live-column snap-start flex-col gap-4 last:mr-live-peek"
          >
            {!hasSessions && front && (
              <p data-live-m="in" className="px-1 py-4.5 text-scope-row text-muted">
                {t('live.empty')}
              </p>
            )}
            {entries.map(({ lane, sessions }) => {
              const laneName = lane.bot === null ? lane.name || t('live.asks.others') : lane.name;
              const askOnly = sessions.length === 0;
              const column = lane.columns[phase];
              const { shown, overflowCount } =
                fold === undefined
                  ? column
                  : foldBoardColumn(column.sessions, phase, fold);
              const foldKey = `${lane.key}:${phase}`;
              const isUnfolded = overflowCount > 0 && unfolded.has(foldKey);
              const visibleCards = isUnfolded ? column.sessions : shown;
              return (
                <section
                  key={lane.key}
                  aria-label={laneName}
                  data-live-bot={lane.key}
                  data-live-platehint={`bot:${lane.key}`}
                  data-live-asks-only={askOnly ? 'true' : undefined}
                  className="flex flex-col gap-2"
                >
                  <div
                    data-live-travel-id={`grouphead:${phase}:${lane.key}`}
                    className="px-0.5 pb-0.5"
                  >
                    <LaneHead
                      lane={lane}
                      compact
                      asks={asks}
                      onOpenList={onOpenList}
                    />
                  </div>
                  {visibleCards.map((session) => (
                    <SessionCard
                      key={session.id}
                      session={session}
                      dense={isQuietPhase(phase)}
                      selected={session.id === selected}
                      opensPanel={opensPanel}
                      still={still}
                      now={now}
                      onOpen={onOpenSession}
                    />
                  ))}
                  {overflowCount > 0 && (
                    <button
                      type="button"
                      aria-expanded={isUnfolded}
                      data-board-more={foldKey}
                      data-live-more={foldKey}
                      data-live-m={`more:${lane.key}:${phase}`}
                      data-live-travel-id={`more:${lane.key}:${phase}`}
                      onClick={() => toggleUnfold(foldKey)}
                      className="press press-surface relative self-start rounded-md px-3.25 pt-px text-left text-scope-meta text-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring before:absolute before:-inset-x-1 before:-inset-y-2 before:content-['']"
                    >
                      {isUnfolded ? t('live.collapse') : t('live.more', { n: overflowCount })}
                    </button>
                  )}
                </section>
              );
            })}
          </div>
        );
      })}
    </div>
  );

  const asksSheets =
    asks && renderAsks
      ? lanes.map((lane) => (
          <React.Fragment key={lane.key}>
            {renderAsks(lane, <span aria-hidden="true" className="hidden" />)}
          </React.Fragment>
        ))
      : null;

  if (embedded) {
    return (
      <BoardPhaseTravel
        signature={travelSignature}
        phases={travelPhases}
        active={open}
        still={still}
        className={clsx('relative flex flex-col', className)}
      >
        <div ref={phoneBoardRef} data-live-board="phone" className="relative flex flex-col">
          <Strip
            lanes={lanes}
            counts={counts}
            countsCut={countsCut}
            picked={picked}
            showCounts={showCounts}
            still={still}
            onPick={handlePick}
            className="sticky top-2 mx-2.5"
          />
          {columnsStrip}
          {asksSheets}
        </div>
      </BoardPhaseTravel>
    );
  }

  return (
    <BoardPhaseTravel
      signature={travelSignature}
      phases={travelPhases}
      active={open}
      still={still}
      className={clsx('relative flex h-full flex-col', className)}
    >
      <div ref={phoneBoardRef} data-live-board="phone" className="relative flex h-full flex-col">
        <div
          ref={verticalRef}
          className="flex min-h-0 flex-1 flex-col overflow-y-auto overscroll-contain pt-[env(safe-area-inset-top)]"
        >
          <PageTitle bots={botCount} sessions={totalSessions} cut={totalCut} phone />
          <Strip
            lanes={lanes}
            counts={counts}
            countsCut={countsCut}
            picked={picked}
            showCounts={showCounts}
            still={still}
            onPick={handlePick}
            className="sticky top-2 mx-2.5"
          />
          {columnsStrip}
        </div>
        <HandlePill
          onClick={onCollapse}
          className="absolute bottom-[calc(0.875rem+env(safe-area-inset-bottom))] left-1/2 z-20 -translate-x-1/2"
        />
        {asksSheets}
      </div>
    </BoardPhaseTravel>
  );
}
