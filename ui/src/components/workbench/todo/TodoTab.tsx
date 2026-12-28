// SCRATCH (the 待办 lab), never merged. The third tab of the Inbox: what waits for him, in the row the other two
// tabs have. First line what he is to do, second the topic; 急 and 不急 as quiet words where a count stands
// elsewhere. A swipe to the left crosses a thing out, a long press changes how much it hurries, and what was
// crossed out today stays at hand at the foot, folded.
import { useEffect, useMemo, useRef, useState, type MouseEvent, type PointerEvent, type ReactNode } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Check, ChevronRight, Ellipsis } from 'lucide-react';
import clsx from 'clsx';

import { useBots } from '../../../context/BotsContext';
import { CONVERSATION_ROW_SURFACE_CLASS } from '../../../lib/conversationRowSummary';
import { formatRelativeTime } from '../../../lib/relativeTime';
import { BotAvatar } from '../../ui/bot-avatar';
import { Dialog, DialogContent, DialogTitle } from '../../ui/dialog';
import { FlipList } from '../../ui/flip-list';
import { Popover, PopoverContent, PopoverTrigger } from '../../ui/popover';
import { ConversationRowBody } from '../ConversationRowContent';
import { swallowClickAfterLongPress } from '../topics/longPressGuard';
import { TOPIC_LONG_PRESS_MS } from '../topics/topicMenuTypes';
import { useCardOpen } from '../useCardOpen';
import { useCardSwipe } from '../useCardSwipe';
import { lightWhenThere } from './TodoMarks';
import { answeredOnes, endings, todoStore, useTodos, waiting, WORDS, type Crossed, type Hurry, type HurryForm, type Todo } from './todoStore';

const PANEL_CLASS = 'overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0';
const hrefOf = (todo: Todo) =>
  `/chat/${encodeURIComponent(todo.sessionId)}${todo.messageId ? `?msg=${encodeURIComponent(todo.messageId)}` : ''}`;

/** Something made up for the walk-through says so. */
export function StagedLabel() {
  return (
    <span data-staged="" className="shrink-0 rounded bg-foreground px-1 py-0.5 text-[10px] font-medium leading-none text-background">
      {WORDS.staged}
    </span>
  );
}

/** 急 and 不急 at the end of the first line; nothing for what is in between. */
export function HurryWord({ hurry, form }: { hurry: Hurry; form: HurryForm }) {
  if (hurry === 'urgent') {
    return form === 'chip' ? (
      <span data-hurry="urgent" className="shrink-0 rounded border border-gold/35 bg-gold/10 px-1.5 py-0.5 text-scope-badge font-medium leading-none text-gold-ink">
        {WORDS.urgent}
      </span>
    ) : (
      <span data-hurry="urgent" className="shrink-0 text-scope-meta font-semibold leading-5 text-gold-ink">
        {WORDS.urgent}
      </span>
    );
  }
  if (hurry === 'later') {
    return (
      <span data-hurry="later" className="shrink-0 text-scope-meta leading-5 text-muted">
        {WORDS.later}
      </span>
    );
  }
  return null;
}

function useWho(todo: Todo) {
  const { botForHandle, displayName } = useBots();
  const bot = botForHandle(todo.partner);
  const name = bot ? displayName(bot) : todo.partner;
  return { bot, name, place: todo.topic ?? name };
}

/** A long press of a finger, as on a topic's row: it gives way to a scroll or a swipe. */
function useLongPress(onLong: () => void) {
  const timer = useRef<number | null>(null);
  const start = useRef<{ x: number; y: number } | null>(null);
  const clear = () => {
    if (timer.current !== null) window.clearTimeout(timer.current);
    timer.current = null;
    start.current = null;
  };
  useEffect(() => clear, []);
  return {
    onPointerDown: (event: PointerEvent<HTMLElement>) => {
      if (event.pointerType !== 'touch') return;
      start.current = { x: event.clientX, y: event.clientY };
      timer.current = window.setTimeout(() => {
        timer.current = null;
        swallowClickAfterLongPress();
        onLong();
      }, TOPIC_LONG_PRESS_MS);
    },
    onPointerMove: (event: PointerEvent<HTMLElement>) => {
      const from = start.current;
      if (from && Math.hypot(event.clientX - from.x, event.clientY - from.y) > 8) clear();
    },
    clear,
  };
}

const SHEET_ROW = 'flex w-full items-center gap-3 rounded-lg px-3 py-3 text-left text-sm text-foreground transition hover:bg-wash active:bg-wash-press focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';
const POPOVER_ROW = 'flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-scope-sentence text-foreground transition hover:bg-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

/** What one can do with a thing that waits: say how much it hurries, or cross it out. */
function TodoChoices({ todo, sheet, onDone }: { todo: Todo; sheet: boolean; onDone: () => void }) {
  const row = sheet ? SHEET_ROW : POPOVER_ROW;
  const degrees: [Hurry, string][] = [['urgent', WORDS.urgent], [null, WORDS.plain], ['later', WORDS.later]];
  if (todo.kind === 'ending') {
    return (
      <div role="group" aria-label={WORDS.endTopic} className="flex flex-col">
        {(['end', 'stay'] as const).map((answer) => (
          <button
            key={answer}
            type="button"
            className={row}
            onClick={() => {
              if (todo.messageId) todoStore.answerEnding(todo.messageId, answer);
              onDone();
            }}
          >
            <span className="min-w-0 flex-1 truncate">{answer === 'end' ? WORDS.end : WORDS.stay}</span>
          </button>
        ))}
      </div>
    );
  }
  return (
    <div className="flex flex-col">
      <div role="radiogroup" aria-label={WORDS.hurryTitle} className="flex flex-col">
        {degrees.map(([hurry, label]) => {
          const on = todo.hurry === hurry;
          return (
            <button
              key={String(hurry)}
              type="button"
              role="radio"
              aria-checked={on}
              data-hurry-choice={String(hurry)}
              className={row}
              onClick={() => {
                todoStore.setHurry(todo.id, hurry);
                onDone();
              }}
            >
              <span className={clsx('min-w-0 flex-1 truncate', hurry === 'urgent' && 'text-gold-ink', hurry === 'later' && 'text-muted')}>{label}</span>
              {on ? <Check className={clsx(sheet ? 'size-4.5' : 'size-3.5', 'shrink-0 text-mint-ink')} aria-hidden="true" /> : null}
            </button>
          );
        })}
      </div>
      <div aria-hidden="true" className="my-1 h-px shrink-0 bg-border" />
      <button
        type="button"
        data-todo-cross=""
        className={row}
        onClick={() => {
          todoStore.cross(todo.id, 'you');
          onDone();
        }}
      >
        <span className="min-w-0 flex-1 truncate">{WORDS.cross}</span>
      </button>
    </div>
  );
}

/** `folded`: a row under 「N 个话题可以结束」. The line above asks the question once; the row names the topic and who proposes. */
function TodoRow({ todo, form, finePointer, folded, onOpen }: { todo: Todo; form: HurryForm; finePointer: boolean; folded?: boolean; onOpen: (todo: Todo) => void }) {
  const { t } = useTranslation();
  const { bot, name, place } = useWho(todo);
  const [menu, setMenu] = useState<'sheet' | 'popover' | null>(null);
  const href = hrefOf(todo);
  const opens = useCardOpen(href, () => onOpen(todo));
  const ending = todo.kind === 'ending';
  const { row: swipeRow, sliderRef, actionRef, settling, cancel } = useCardSwipe({
    end: finePointer ? null : { mode: 'commit', onCommit: () => (ending && todo.messageId ? todoStore.answerEnding(todo.messageId, 'stay') : todoStore.cross(todo.id, 'you')) },
  });
  const long = useLongPress(() => {
    cancel();
    setMenu('sheet');
  });
  const crossLabel = ending ? WORDS.stay : WORDS.cross;
  // He has answered it: it stays until somebody strikes it, pale, and says so where 急 stands.
  const answered = Boolean(todo.answeredAt);
  const sheet = <Dialog open={menu === 'sheet'} onOpenChange={(next) => (next ? undefined : setMenu(null))}>
    <DialogContent
      className="max-w-sm gap-1 outline-none max-md:px-3 max-md:pt-3"
      aria-describedby={undefined}
      closeLabel={t('common.close')}
      onOpenAutoFocus={(event) => {
        if (document.activeElement?.matches(':focus-visible')) return;
        event.preventDefault();
        (event.currentTarget as HTMLElement).focus();
      }}
    >
      <DialogTitle className="flex items-center gap-2.5 pl-3 pr-9 pb-1.5 text-sm font-semibold">
        <BotAvatar avatar={bot?.avatar ?? null} name={name} size={24} />
        <span className="min-w-0 truncate">{ending ? WORDS.endOne(place) : todo.what}</span>
      </DialogTitle>
      <TodoChoices todo={todo} sheet onDone={() => setMenu(null)} />
    </DialogContent>
  </Dialog>;

  return (
    <div
      data-flip-id={todo.id}
      {...swipeRow}
      onPointerDown={(event: PointerEvent<HTMLElement>) => {
        swipeRow.onPointerDown(event);
        long.onPointerDown(event);
      }}
      onPointerMove={(event: PointerEvent<HTMLElement>) => {
        swipeRow.onPointerMove(event);
        long.onPointerMove(event);
      }}
      onPointerUp={(event: PointerEvent<HTMLElement>) => {
        swipeRow.onPointerUp(event);
        long.clear();
      }}
      onPointerCancel={(event: PointerEvent<HTMLElement>) => {
        swipeRow.onPointerCancel(event);
        long.clear();
      }}
      onContextMenu={(event: MouseEvent<HTMLElement>) => {
        event.preventDefault();
        if (menu === null) setMenu(finePointer ? 'popover' : 'sheet');
      }}
      className={clsx('relative', !finePointer && 'touch-pan-y touch-pinch-zoom')}
    >
      {(!finePointer || settling) && (
        <div ref={actionRef} aria-hidden="true" className="swipe-action pointer-events-none absolute inset-0 overflow-hidden rounded-lg">
          <div
            data-swipe-side="end"
            className="swipe-action-face absolute inset-y-0 -right-2 flex w-full items-center justify-start rounded-lg [transform:translateX(100%)]"
          >
            <div className="flex w-16 flex-col items-center gap-0.5 whitespace-nowrap text-scope-meta font-semibold">
              <Check className="size-4.5" />
              {crossLabel}
            </div>
          </div>
        </div>
      )}
      <div ref={sliderRef} className="relative">
        <article
          data-todo={todo.id}
          data-todo-kind={todo.kind}
          data-todo-answered={answered ? '' : undefined}
          {...opens.card}
          className={clsx(
            'group/entry cursor-pointer select-none [-webkit-touch-callout:none]',
            CONVERSATION_ROW_SURFACE_CLASS,
            '[&:has(button:active)]:[--press-scale:1] has-[a:focus-visible]:ring-2 has-[a:focus-visible]:ring-ring',
          )}
        >
          <ConversationRowBody
            face={<span className={clsx('inline-flex', answered && 'opacity-60')}><BotAvatar avatar={bot?.avatar ?? null} name={name} size={24} inList /></span>}
            title={(
              <Link
                to={href}
                {...opens.link}
                draggable={false}
                className={clsx('min-w-0 flex-1 truncate text-scope-row leading-5 focus-visible:outline-none', answered ? 'font-normal text-muted' : 'font-medium text-foreground')}
              >
                {/* A proposal to end a topic names its topic: alone in the list it asks, under the fold's line the line asks. */}
                {ending ? (folded ? place : WORDS.endOne(place)) : todo.what}
              </Link>
            )}
            line1End={(
              <>
                {todo.staged ? <StagedLabel /> : null}
                {/* Under the pointer the ⋯ takes the word's place, as it takes the count's on a topic's row. */}
                <span className={clsx('flex shrink-0 items-center', finePointer && (menu === 'popover' ? 'hidden' : 'group-hover/entry:hidden group-focus-within/entry:hidden'))}>
                  {answered ? (
                    <span data-todo-answered-word="" className="shrink-0 text-scope-meta leading-5 text-muted">{WORDS.answered}</span>
                  ) : folded ? null : (
                    <HurryWord hurry={todo.hurry} form={form} />
                  )}
                </span>
                {finePointer ? (
                  <Popover open={menu === 'popover'} onOpenChange={(next) => setMenu(next ? 'popover' : null)}>
                    <PopoverTrigger asChild>
                      <button
                        type="button"
                        data-todo-menu=""
                        aria-label={WORDS.more}
                        className={clsx(
                          'size-5 shrink-0 place-items-center rounded text-muted transition hover:bg-wash hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                          menu === 'popover' ? 'grid' : 'hidden group-hover/entry:grid group-focus-within/entry:grid',
                        )}
                      >
                        <Ellipsis className="size-3.5" />
                      </button>
                    </PopoverTrigger>
                    <PopoverContent align="end" className="w-40 p-1">
                      <TodoChoices todo={todo} sheet={false} onDone={() => setMenu(null)} />
                    </PopoverContent>
                  </Popover>
                ) : null}
              </>
            )}
            summary={ending ? todo.note || name : place}
            time={(
              <span
                data-todo-time=""
                className={clsx(
                  'shrink-0 text-scope-meta leading-4 text-muted tabular-nums',
                  finePointer && 'group-hover/entry:hidden group-focus-within/entry:hidden',
                )}
              >
                {formatRelativeTime(todo.at, t)}
              </span>
            )}
            line2End={
              finePointer ? (
                <button
                  type="button"
                  data-todo-cross=""
                  onClick={() => (ending && todo.messageId ? todoStore.answerEnding(todo.messageId, 'stay') : todoStore.cross(todo.id, 'you'))}
                  className="sr-only pointer-events-none shrink-0 rounded text-scope-meta font-medium leading-4 text-foreground underline-offset-2 hover:underline focus-visible:outline-none group-hover/entry:not-sr-only group-hover/entry:pointer-events-auto group-focus-within/entry:not-sr-only group-focus-within/entry:pointer-events-auto"
                >
                  {crossLabel}
                </button>
              ) : null
            }
          />
        </article>
      </div>
      {sheet}
    </div>
  );
}

const whoCrossed = (crossed: Crossed, name: string) =>
  crossed.crossedBy === 'partner'
    ? WORDS.byPartner(name)
    : crossed.crossedBy === 'ended'
        ? WORDS.byEnding
        : WORDS.byYou;

function CrossedRow({ crossed }: { crossed: Crossed }) {
  const { t } = useTranslation();
  const { bot, name } = useWho(crossed);
  const said = whoCrossed(crossed, name);
  return (
    <div data-crossed={crossed.id} className={clsx(CONVERSATION_ROW_SURFACE_CLASS, '[--press-scale:1] hover:bg-transparent active:bg-transparent')}>
      <span className="opacity-60"><BotAvatar avatar={bot?.avatar ?? null} name={name} size={24} inList /></span>
      {/* The row of the list above, with one difference: who and why is read whole, on two lines if it must. */}
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="flex min-w-0 items-center gap-2">
          <span className="min-w-0 flex-1 truncate text-scope-row leading-5 text-muted line-through decoration-muted/50">
            {crossed.what}
          </span>
          <button
            type="button"
            data-put-back=""
            onClick={() => todoStore.putBack(crossed.id)}
            className="press shrink-0 rounded px-1 text-scope-meta font-semibold leading-5 text-mint-ink hover:bg-mint-soft focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {WORDS.putBack}
          </button>
        </span>
        <span className="flex min-w-0 items-baseline gap-4">
          <span data-crossed-why="" className="line-clamp-2 min-w-0 flex-1 text-scope-body leading-4 text-muted">
            {crossed.why ? `${said}：${crossed.why}` : said}
          </span>
          <span className="shrink-0 text-scope-meta leading-4 text-muted tabular-nums">{formatRelativeTime(crossed.crossedAt, t)}</span>
        </span>
      </span>
    </div>
  );
}

/** A line under the list that opens in place: what stands behind it is not what he came for. */
function Folded({ name, label, count, children }: { name: string; label: string; count?: number; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <div data-folded={name} className="flex flex-col gap-1.5">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((was) => !was)}
        className="press flex h-8 items-center gap-1.5 self-start rounded-md px-1 text-scope-body font-medium text-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <ChevronRight className={clsx('size-3.5 shrink-0 transition-transform', open && 'rotate-90')} aria-hidden="true" />
        {label}
        {count !== undefined ? <span className="tabular-nums">{count}</span> : null}
      </button>
      {open ? <div className={PANEL_CLASS}><div className="flex flex-col gap-0.5 px-2 py-2">{children}</div></div> : null}
    </div>
  );
}

export function TodoTab({ finePointer }: { finePointer: boolean }) {
  const navigate = useNavigate();
  const { todos, crossed: everyCrossed, form } = useTodos();
  // An answered proposal to end a topic was no thing to do: it is not among what was crossed out.
  const crossed = useMemo(() => everyCrossed.filter((each) => each.kind !== 'ending'), [everyCrossed]);
  const rows = useMemo(() => waiting(todos), [todos]);
  const pale = useMemo(() => answeredOnes(todos), [todos]);
  const proposals = useMemo(() => endings(todos), [todos]);
  const open = (todo: Todo) => {
    // Words he chose light up once where they stand.
    if (todo.words && todo.messageId) lightWhenThere(todo.messageId, todo.words.text, todo.words.passage);
    void navigate(hrefOf(todo));
  };
  const ids = useMemo(() => rows.map((each) => each.id), [rows]);
  // One proposal is a row like any other, last; several fold into one line, so that they never push down what waits.
  const single = proposals.length === 1 ? proposals[0] : null;
  return (
    <div data-todo-tab="" className="flex flex-col gap-3">
      {rows.length === 0 && !single && pale.length === 0 ? (
        <p data-inbox-empty="" className="px-4 py-16 text-center text-scope-lead text-muted">
          {WORDS.empty}
        </p>
      ) : (
        <div className={PANEL_CLASS}>
          <FlipList ids={[...ids, ...(single ? [single.id] : []), ...pale.map((each) => each.id)]} group="todo" className="flex flex-col gap-0.5 px-2 py-2">
            {rows.map((todo) => (
              <TodoRow key={todo.id} todo={todo} form={form} finePointer={finePointer} onOpen={open} />
            ))}
            {single ? <TodoRow key={single.id} todo={single} form={form} finePointer={finePointer} onOpen={open} /> : null}
            {/* What he answered sinks below all that still waits. It is not struck: only he or the partner strikes. */}
            {pale.map((todo) => (
              <TodoRow key={todo.id} todo={todo} form={form} finePointer={finePointer} onOpen={open} />
            ))}
          </FlipList>
        </div>
      )}
      {proposals.length > 1 ? (
        <Folded name="endings" label={WORDS.endings(proposals.length)}>
          {proposals.map((todo) => (
            <TodoRow key={todo.id} todo={todo} form={form} finePointer={finePointer} folded onOpen={open} />
          ))}
        </Folded>
      ) : null}
      {crossed.length > 0 ? (
        <Folded name="crossed" label={WORDS.crossedToday} count={crossed.length}>
          {crossed.map((each) => (
            <CrossedRow key={each.id} crossed={each} />
          ))}
        </Folded>
      ) : null}
    </div>
  );
}

/** 收藏: what he keeps to find it again, where he looks for things. His alone. A tap goes to the message. */
export function KeptList() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { botForHandle, displayName } = useBots();
  const { kept } = useTodos();
  if (kept.length === 0) return null;
  return (
    <section data-kept-list="" className="flex flex-col gap-1.5 pt-2">
      <h2 className="px-2.5 text-[12px] font-semibold text-muted">{WORDS.kept}</h2>
      <div className={PANEL_CLASS}>
        <div className="flex flex-col gap-0.5 px-2 py-2">
          {kept.map((each) => {
            const bot = each.partner ? botForHandle(each.partner) : undefined;
            const name = bot ? displayName(bot) : each.partner ?? '';
            return (
              <button
                key={`${each.messageId}:${each.words?.text ?? ''}`}
                type="button"
                data-kept={each.messageId}
                onClick={() => {
                  // Words he chose light up once where they stand.
                  if (each.words) lightWhenThere(each.messageId, each.words.text, each.words.passage);
                  void navigate(`/chat/${encodeURIComponent(each.sessionId)}?msg=${encodeURIComponent(each.messageId)}`);
                }}
                className={clsx(CONVERSATION_ROW_SURFACE_CLASS, 'w-full')}
              >
                <ConversationRowBody
                  face={<BotAvatar avatar={bot?.avatar ?? null} name={name} size={24} inList />}
                  title={<span className="min-w-0 flex-1 truncate text-scope-row font-medium leading-5 text-foreground">{each.text}</span>}
                  summary={each.topic ?? name}
                  time={<span className="shrink-0 text-scope-meta leading-4 text-muted tabular-nums">{formatRelativeTime(each.at, t)}</span>}
                />
              </button>
            );
          })}
        </div>
      </div>
    </section>
  );
}
