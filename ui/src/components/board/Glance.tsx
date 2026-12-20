// 现场, the closed summary at the top of the Inbox (form 新 1; ui/design: board/glance-shipped/*).
// One sheet of glass: head 「现场」 (plus 「没有事找你」 when nothing wants a reply), one strip per
// Bot (face, name, optional sentence, wordless dots in column order 卡住 / 推进中 / 等待中 / 今天完成,
// up to two most pressing asks, and the 「还有 N 件」 tail opening that Bot's 找你 list).
// The foot handle (展开) renders ONLY when `onExpand` is supplied (board expansion lands in PR C).
// Props-only view; no network reads or effects.
import * as React from 'react';
import clsx from 'clsx';
import { ChevronRight } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { BotFace } from '@/components/workbench/bots/BotFace';
import {
  buildGlancePhaseMap,
  chevronPath,
  glancePhaseSignature,
  type GlanceAskItem,
  type GlanceDotColumn,
  type GlanceLane,
} from '@/lib/board';

import { AskLine } from './AskLine';
import { BoardPhaseTravel } from './BoardPhaseTravel';
import {
  formatAskTail,
  formatDotFieldLabel,
  GLANCE_LINE_ROW,
  glanceMarkColumn,
} from './glanceHelpers';
import { PhaseDot } from './PhaseDot';

const HEAD_LOOK = 'bg-linear-to-b from-surface/90 to-surface/70';
const HEAD_ONLY_LOOK = 'bg-linear-to-b from-surface/90 to-surface/70 shadow-live-foot';
const STRIP_LOOK = 'bg-linear-to-b from-surface/65 to-surface/55 shadow-live-strip';
const BOTTOM_STRIP_LOOK = 'bg-linear-to-b from-surface/65 to-surface/55 shadow-live-foot';
const FOOT_LOOK = 'bg-linear-to-b from-surface/60 to-surface/50 shadow-live-foot';
const STRIP = `relative ${STRIP_LOOK}`;
const BOTTOM_STRIP = `relative ${BOTTOM_STRIP_LOOK}`;

/** The handle arrow and words: 「展开」 when closed, 「收起」 when open; arrow flattens mid-flight (plan §6). */
export function HandleWords({ open: opened }: { open: boolean }) {
  const { t } = useTranslation();
  return (
    <span
      data-live-m="handle"
      className="pointer-events-none inline-flex items-center gap-1.5 text-scope-row font-semibold leading-none text-foreground"
    >
      <svg
        data-live-handle-chev=""
        width={18}
        height={18}
        viewBox="0 0 18 18"
        fill="none"
        stroke="currentColor"
        strokeWidth={2.2}
        strokeLinecap="round"
        strokeLinejoin="round"
        aria-hidden="true"
        className="size-4.5 shrink-0 text-muted transition-colors group-hover/handle:text-foreground"
      >
        <path d={chevronPath(opened ? -1 : 1)} />
      </svg>
      <span className="inline-grid">
        <span
          data-live-handle-word="expand"
          aria-hidden={opened || undefined}
          className={clsx('col-start-1 row-start-1 whitespace-nowrap', opened && 'opacity-0')}
        >
          {t('live.expand')}
        </span>
        <span
          data-live-handle-word="collapse"
          aria-hidden={!opened || undefined}
          className={clsx('col-start-1 row-start-1 whitespace-nowrap', !opened && 'opacity-0')}
        >
          {t('live.collapse')}
        </span>
      </span>
    </span>
  );
}

/** A Bot's Sessions as one row of wordless dots in column order (卡住, 推进中, 等待中, 今天完成),
 *  with one concise screen-reader summary label on the enclosing `role="img"` element. */
function DotField({
  botId,
  columns,
  phone,
  still,
}: {
  botId: string;
  columns: readonly GlanceDotColumn[];
  phone: boolean;
  still: boolean;
}) {
  const { t, i18n } = useTranslation();
  if (columns.length === 0) return null;
  const isZh = (i18n.resolvedLanguage ?? i18n.language ?? '').toLowerCase().startsWith('zh');
  const label = formatDotFieldLabel(columns, t, isZh);

  return (
    <span
      role="img"
      aria-label={label}
      data-glance-dots=""
      className={clsx('flex min-w-0 flex-wrap items-center gap-y-1', phone ? 'gap-x-2' : 'gap-x-2.5')}
    >
      {columns.map((column) => (
        <span key={column.phase} data-dot-column={column.phase} className="flex flex-wrap items-center gap-0.75">
          {column.dots.map((dot) => (
            <i
              key={dot.sessionId}
              data-live-m={`dot:${dot.sessionId}`}
              data-live-travel-id={`dot:${dot.sessionId}`}
              data-live-dot-bot={botId}
              data-live-dot-phase={dot.phase}
              className="inline-flex shrink-0 not-italic"
            >
              <PhaseDot
                phase={dot.phase}
                hold={dot.hold}
                sessionId={dot.sessionId}
                still={still}
              />
            </i>
          ))}
        </span>
      ))}
    </span>
  );
}

interface TailButtonProps extends Omit<React.ButtonHTMLAttributes<HTMLButtonElement>, 'children'> {
  text: string;
  phone: boolean;
  botHandle: string;
}

const TailButton = React.forwardRef<HTMLButtonElement, TailButtonProps>(function TailButton(
  { text, phone, botHandle, className, ...props },
  ref,
) {
  return (
    <button
      ref={ref}
      type="button"
      data-glance-tail={botHandle}
      data-live-m={`tail:${botHandle}`}
      {...props}
      className={clsx(
        GLANCE_LINE_ROW,
        phone && "relative before:absolute before:inset-x-0 before:-inset-y-0.75 before:content-['']",
        className,
      )}
    >
      <span className={glanceMarkColumn(phone)} />
      <span className="min-w-0 flex-1 text-scope-row font-semibold text-muted underline-offset-[3px] group-hover/line:text-foreground group-hover/line:underline">
        {text}
      </span>
      <ChevronRight className="ml-2 size-4 shrink-0 text-muted transition-colors group-hover/line:text-foreground" />
    </button>
  );
});

export interface GlanceProps {
  lanes: readonly GlanceLane[];
  /** True when no ask wants a reply -> head shows 「没有事找你」 at its right end. */
  allClear: boolean;
  phone?: boolean;
  /** True while the summary is visible at rest (gates live dot column-change travel). */
  active?: boolean;
  /** Render working dots still at full opacity (used by static design captures). */
  still?: boolean;
  onOpenAsk?: (ask: GlanceAskItem) => void;
  /** Fallback click handler for a lane's tail when `renderTail` is not provided. */
  onOpenList?: (botHandle: string | null) => void;
  /** Bot handle whose 找你 list popover/sheet is currently open (keeps the popover mounted if the tail clears while open). */
  openListBotHandle?: string | null;
  /** Wrap each Bot's tail button (e.g. inside `AsksListPopover` as its trigger). */
  renderTail?: (lane: GlanceLane, trigger: React.ReactElement) => React.ReactNode;
  /** Optional board expansion hook (PR C). No foot handle is rendered when omitted. */
  onExpand?: () => void;
  className?: string;
}

function BotStrip({
  lane,
  phone,
  still,
  isSheetBottom,
  keepListMounted,
  onOpenAsk,
  onOpenList,
  renderTail,
}: {
  lane: GlanceLane;
  phone: boolean;
  still: boolean;
  isSheetBottom: boolean;
  keepListMounted: boolean;
  onOpenAsk?: (ask: GlanceAskItem) => void;
  onOpenList?: (botHandle: string | null) => void;
  renderTail?: (lane: GlanceLane, trigger: React.ReactElement) => React.ReactNode;
}) {
  const { t } = useTranslation();
  const isBot = lane.handle !== null;
  const displayName = isBot ? lane.name : lane.name || t('live.asks.others');
  const tailText = formatAskTail(lane.tail, t);
  const below = lane.topAsks.length > 0 || tailText !== null;
  // The last lane, 其他会话 (Sessions in no Bot's lane), has no face and no sentence: on desktop an
  // empty 30 px spacer aligns its name with the Bots' names; on phone the name sits at the left edge.
  const face = isBot ? (
    <span
      data-live-bot-face={lane.id}
      data-live-m={`face:${lane.id}`}
      data-live-ms=""
      className="inline-flex shrink-0"
    >
      <BotFace avatar={lane.avatar} name={displayName} size={phone ? 36 : 30} />
    </span>
  ) : !phone ? (
    <span aria-hidden="true" className="size-7.5 shrink-0" />
  ) : null;
  const name = (
    <b
      data-live-bot-name={lane.id}
      data-live-m={`name:${lane.id}`}
      data-live-ms=""
      className={clsx(
        'truncate tracking-tight',
        isBot ? 'font-bold text-foreground' : 'font-semibold text-muted',
        isBot
          ? phone
            ? 'text-lg'
            : 'max-w-48 text-base'
          : clsx('text-scope-lead', !phone && 'max-w-48'),
      )}
    >
      {displayName}
    </b>
  );

  // When the user clears the final ask while the list popover/sheet is open, keep a tail-height
  // anchor (non-hidden) so the popover does not jump ~40 px while the Undo footer is visible.
  const tailTrigger =
    tailText !== null ? (
      <TailButton
        text={tailText}
        phone={phone}
        botHandle={lane.id}
        onClick={renderTail ? undefined : () => onOpenList?.(lane.handle)}
      />
    ) : keepListMounted && renderTail ? (
      <div data-glance-tail-anchor={lane.id} className="h-10 w-full" />
    ) : null;

  return (
    <div
      role="group"
      aria-label={displayName}
      data-glance-bot={lane.id}
      data-live-bot={lane.id}
      data-live-plate={`bot:${lane.id}`}
      data-live-look={isSheetBottom ? BOTTOM_STRIP_LOOK : STRIP_LOOK}
      className={clsx(
        isSheetBottom ? BOTTOM_STRIP : STRIP,
        isSheetBottom && 'rounded-b-3xl',
        'flex flex-col',
        phone ? 'px-5.5 pt-4' : 'px-6 pt-4 @[700px]:px-9',
        below ? 'pb-2' : phone ? 'pb-3.5' : 'pb-4',
      )}
    >
      {phone ? (
        <>
          <div className="flex items-center gap-3">
            {face}
            <span className="flex min-w-0 flex-1">{name}</span>
          </div>
          {lane.sentence !== null && (
            <p
              data-live-bot-sentence={lane.id}
              data-live-m={`say:${lane.id}`}
              className="line-clamp-2 pt-1.75 text-scope-lead text-muted"
            >
              {lane.sentence}
            </p>
          )}
          {lane.columns.length > 0 && (
            <div className="pt-2.75">
              <DotField botId={lane.id} columns={lane.columns} phone still={still} />
            </div>
          )}
        </>
      ) : (
        // Container-responsive desktop layout: at full sheet width (>= 700 px) one row with a fixed
        // 284 px dot column aligned across Bots; at narrower md viewports with the sidebar open,
        // the name keeps its width and the dot row drops cleanly below it so the name never collapses.
        <div className="flex flex-col @[700px]:flex-row @[700px]:items-center">
          <div className="flex min-w-0 flex-1 items-center">
            <div className="flex shrink-0 items-center gap-3">
              {face}
              {name}
            </div>
            {lane.sentence !== null && (
              <p
                data-live-bot-sentence={lane.id}
                data-live-m={`say:${lane.id}`}
                className="ml-3.5 min-w-0 flex-1 truncate text-scope-row text-muted @[700px]:mr-7"
              >
                {lane.sentence}
              </p>
            )}
          </div>
          {lane.columns.length > 0 ? (
            <span className="flex pl-10.5 pt-2 @[700px]:w-71 @[700px]:shrink-0 @[700px]:pl-0 @[700px]:pt-0">
              <DotField botId={lane.id} columns={lane.columns} phone={false} still={still} />
            </span>
          ) : (
            <span
              aria-hidden="true"
              className="hidden @[700px]:flex @[700px]:w-71 @[700px]:shrink-0"
            />
          )}
        </div>
      )}

      {(below || tailTrigger !== null) && (
        <div className={clsx('flex flex-col', below && (phone ? 'pt-2.5' : 'pt-1.5'))}>
          {lane.topAsks.map((ask) => (
            <AskLine key={ask.id} ask={ask} phone={phone} onOpen={onOpenAsk} />
          ))}
          {tailTrigger && (renderTail ? renderTail(lane, tailTrigger) : tailTrigger)}
        </div>
      )}
    </div>
  );
}

/**
 * Closed summary of 现场 (form 新 1): one sheet of glass at the top of the Inbox.
 */
export function Glance({
  lanes,
  allClear,
  phone = false,
  active = true,
  still = false,
  onOpenAsk,
  onOpenList,
  openListBotHandle = null,
  renderTail,
  onExpand,
  className,
}: GlanceProps) {
  const { t } = useTranslation();
  const headingId = React.useId();
  const hasHandle = Boolean(onExpand);
  const headOnly = lanes.length === 0 && !hasHandle;
  const travelSignature = React.useMemo(() => glancePhaseSignature(lanes), [lanes]);
  const travelPhases = React.useMemo(() => buildGlancePhaseMap(lanes), [lanes]);

  return (
    <BoardPhaseTravel
      signature={travelSignature}
      phases={travelPhases}
      active={active}
      still={still}
      className="w-full"
    >
      <section
        data-glance=""
        data-live-plate="sheet"
        data-live-look="shadow-live-sheet"
        aria-labelledby={headingId}
        className={clsx('@container flex flex-col overflow-hidden rounded-3xl shadow-live-sheet', className)}
      >
      <div
        data-live-head=""
        data-live-plate="head"
        data-live-look={headOnly ? HEAD_ONLY_LOOK : HEAD_LOOK}
        className={clsx(
          'relative rounded-t-3xl',
          HEAD_LOOK,
          headOnly && 'rounded-b-3xl shadow-live-foot',
          phone ? 'px-5.5 pb-3 pt-4.5' : 'px-6 pb-3.5 pt-5 @[700px]:px-9',
        )}
      >
        <span
          data-live-plate-sheen=""
          aria-hidden="true"
          className="pointer-events-none absolute inset-0 rounded-[inherit] bg-linear-to-br from-surface/75 to-transparent to-30%"
        />
        <div className="relative flex items-center justify-between gap-4">
          <h2
            id={headingId}
            className={clsx(
              'text-2xl font-bold tracking-tight text-foreground',
              phone ? 'leading-7' : 'leading-7.5',
            )}
          >
            <span data-live-m="title" data-live-ms="" className="inline-block">
              {t('live.title')}
            </span>
          </h2>
          {allClear && (
            <span data-live-m="out" className="whitespace-nowrap text-scope-row text-muted">
              {t('live.clear')}
            </span>
          )}
        </div>
      </div>

      {lanes.map((lane, index) => (
        <BotStrip
          key={lane.id}
          lane={lane}
          phone={phone}
          still={still}
          isSheetBottom={!hasHandle && index === lanes.length - 1}
          keepListMounted={openListBotHandle !== null && openListBotHandle === lane.id}
          onOpenAsk={onOpenAsk}
          onOpenList={onOpenList}
          renderTail={renderTail}
        />
      ))}

      {onExpand && (
        <button
          type="button"
          data-glance-handle=""
          data-live-handle="closed"
          data-live-plate="foot"
          data-live-look={FOOT_LOOK}
          onClick={onExpand}
          aria-expanded={false}
          aria-label={t('live.expand')}
          className={clsx(
            'group/handle press press-surface relative grid w-full cursor-grab touch-none select-none place-items-center rounded-b-3xl focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
            FOOT_LOOK,
            phone ? 'h-12' : 'h-11.5',
          )}
        >
          <HandleWords open={false} />
        </button>
      )}
      </section>
    </BoardPhaseTravel>
  );
}
