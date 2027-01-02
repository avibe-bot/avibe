// The third tab of the Inbox (待办) and the personal saved list under search (收藏).
// Rows follow the shipped Inbox two-line surface (`ConversationRowBody`): first line what awaits
// or was saved, second line the topic or chat; 急 and 不急 as quiet words at line 1 end.
// ui/design: todo/states/*
import { useLayoutEffect, useMemo, useRef, useState, type MouseEvent, type ReactNode } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { BookmarkMinus, Check, ChevronRight, Ellipsis, RefreshCw } from 'lucide-react';
import clsx from 'clsx';

import type { KeepItem, StruckTodoItem, TodoHurry, TodoItem } from '../../../context/ApiContext';
import { useBots } from '../../../context/BotsContext';
import { CONVERSATION_ROW_SURFACE_CLASS } from '../../../lib/conversationRowSummary';
import { backendDisplayLabel } from '../../../lib/agentBackends';
import { formatRelativeTime } from '../../../lib/relativeTime';
import { BotAvatar } from '../../ui/bot-avatar';
import { Button } from '../../ui/button';
import { Dialog, DialogContent, DialogTitle } from '../../ui/dialog';
import { FlipList } from '../../ui/flip-list';
import { Popover, PopoverContent, PopoverTrigger } from '../../ui/popover';
import { ConversationRowBody } from '../ConversationRowContent';
import { ArchiveUnavailableNotice } from '../ArchiveUnavailableNotice';
import { selectNothingWhileHeld } from '../../../lib/fingerHold';
import { TopicFace } from '../topics/TopicFace';
import { TopicRowsSkeleton } from '../topics/TopicRowsSkeleton';
import { useRowLongPress } from '../topics/useRowLongPress';
import { useCardOpen } from '../useCardOpen';
import { useCardSwipe } from '../useCardSwipe';
import { lightWhenThere } from './lightWhenThere';
import { useTodos, useTodosContext } from './TodosContext';
import { answeredTodos, endingTodos, listedWaitingTodos, struckMessageTodos, waitingTodos } from './todoStore';

const PANEL_CLASS = 'overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0';

const hrefOf = (sessionId: string, messageId: string | null) =>
  `/chat/${encodeURIComponent(sessionId)}${messageId ? `?msg=${encodeURIComponent(messageId)}` : ''}`;

function useFinePointerFallback(): boolean {
  return useMemo(
    () => typeof window !== 'undefined'
      && typeof window.matchMedia === 'function'
      && window.matchMedia('(hover: hover) and (pointer: fine)').matches,
    [],
  );
}

/** 急 and 不急 as quiet words at the end of line 1; nothing for normal priority. */
export function HurryWord({ hurry }: { hurry?: TodoHurry }) {
  const { t } = useTranslation();
  if (hurry === 'urgent') {
    return (
      <span data-hurry="urgent" className="shrink-0 text-scope-meta font-semibold leading-5 text-gold-ink">
        {t('todo.urgent')}
      </span>
    );
  }
  if (hurry === 'later') {
    return (
      <span data-hurry="later" className="shrink-0 text-scope-meta leading-5 text-muted">
        {t('todo.later')}
      </span>
    );
  }
  return null;
}

/** Who speaks where a to-do or a saved message stands, and what its row calls the place: a topic, a partner, or an
 *  ordinary chat by its title. */
function useTodoWho(todo: Pick<TodoItem, 'partner' | 'topic' | 'title' | 'agent_backend'>) {
  const { t } = useTranslation();
  const { botForHandle, displayName } = useBots();
  const { topic = null, title, agent_backend: backend = null } = todo;
  const partner = todo.partner ?? null;
  const bot = partner === null ? undefined : botForHandle(partner);
  const chat = title?.trim() || t('workbench.untitledSession');
  const name = partner === null ? (backend ? backendDisplayLabel(backend) : chat) : bot ? displayName(bot) : partner;
  const face = (inList: boolean) => (partner === null
    ? <TopicFace topic={{ partner: null, agent_backend: backend }} size={24} />
    : <BotAvatar avatar={bot?.avatar ?? null} name={name} size={24} inList={inList} />);
  return { name, face, place: topic ?? (partner === null ? chat : name) };
}

/** Inline read-failure alert matching the shipped mail list (`LettersListView`). */
function ListLoadError({ message, onRetry }: { message: string; onRetry: () => void }) {
  const { t } = useTranslation();
  return (
    <div
      role="alert"
      data-todo-load-error=""
      className="flex items-center justify-between gap-2 rounded-lg border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-xs text-destructive-ink"
    >
      <span>{message}</span>
      <Button type="button" variant="ghost" size="xs" onClick={onRetry} className="h-6 px-2 text-xs">
        {t('common.retry')}
      </Button>
    </div>
  );
}

const SHEET_ROW = 'flex w-full items-center gap-3 rounded-lg px-3 py-3 text-left text-sm text-foreground transition hover:bg-wash active:bg-wash-press focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';
const POPOVER_ROW = 'flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-scope-sentence text-foreground transition hover:bg-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

/** What one can do with a thing that waits: set how urgent it is, or cross it off (or answer a topic ending). */
function TodoChoices({
  todo,
  sheet,
  onStrike,
  onAnswerEnding,
  onDone,
}: {
  todo: TodoItem;
  sheet: boolean;
  onStrike: (todo: TodoItem, keyboard: boolean) => void;
  onAnswerEnding?: (todo: TodoItem, answer: 'end' | 'stay', keyboard: boolean) => void;
  onDone: (keyboard: boolean) => void;
}) {
  const { t } = useTranslation();
  const { setTodoHurry, answerEnding } = useTodosContext();
  const row = sheet ? SHEET_ROW : POPOVER_ROW;
  if (todo.kind === 'ending') {
    return (
      <div role="group" aria-label={t('todo.endTopic')} className="flex flex-col">
        {(['end', 'stay'] as const).map((answer) => (
          <button
            key={answer}
            type="button"
            data-todo-ending-choice={answer}
            className={row}
            onClick={(event) => {
              if (onAnswerEnding) onAnswerEnding(todo, answer, event.detail === 0);
              else void answerEnding({ sessionId: todo.session_id, messageId: todo.message_id, answer });
              onDone(false);
            }}
          >
            <span className="min-w-0 flex-1 truncate">{answer === 'end' ? t('todo.end') : t('todo.stay')}</span>
          </button>
        ))}
      </div>
    );
  }
  const degrees: [TodoHurry, string][] = [
    ['urgent', t('todo.urgent')],
    [null, t('todo.plain')],
    ['later', t('todo.later')],
  ];
  return (
    <div className="flex flex-col">
      <div role="group" aria-label={t('todo.hurryTitle')} className="flex flex-col">
        {degrees.map(([hurry, label]) => {
          const on = (todo.hurry ?? null) === hurry;
          return (
            <button
              key={String(hurry)}
              type="button"
              aria-pressed={on}
              data-hurry-choice={String(hurry)}
              className={row}
              onClick={(event) => {
                setTodoHurry(todo, hurry);
                onDone(event.detail === 0);
              }}
            >
              <span className={clsx('min-w-0 flex-1 truncate', hurry === 'urgent' && 'text-gold-ink', hurry === 'later' && 'text-muted')}>
                {label}
              </span>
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
        onClick={(event) => {
          onStrike(todo, event.detail === 0);
          onDone(false);
        }}
      >
        <span className="min-w-0 flex-1 truncate">{t('todo.cross')}</span>
      </button>
    </div>
  );
}

function TodoRow({
  todo,
  finePointer,
  folded = false,
  onOpen,
  onStrike,
  onAnswerEnding,
}: {
  todo: TodoItem;
  finePointer: boolean;
  folded?: boolean;
  onOpen: (todo: TodoItem) => void;
  onStrike: (todo: TodoItem, keyboard: boolean) => void;
  onAnswerEnding?: (todo: TodoItem, answer: 'end' | 'stay', keyboard: boolean) => void;
}) {
  const { t } = useTranslation();
  const { name, face, place } = useTodoWho(todo);
  const [menu, setMenu] = useState<'sheet' | 'popover' | null>(null);
  const rowLinkRef = useRef<HTMLAnchorElement | null>(null);
  const restoreFocusOnCloseRef = useRef(true);
  const href = hrefOf(todo.session_id, todo.message_id);
  const opens = useCardOpen(href, () => onOpen(todo));
  const ending = todo.kind === 'ending';
  const swipe = useCardSwipe({
    end: finePointer ? null : { mode: 'commit', onCommit: () => onStrike(todo, false) },
  });
  const { row: swipeRow, sliderRef, actionRef, settling } = swipe;
  const longPress = useRowLongPress({
    onLongPress: () => setMenu('sheet'),
    pointer: 'touch',
    swipe,
  });
  const crossLabel = ending ? t('todo.stay') : t('todo.cross');
  const titleText = ending ? (folded ? place : t('todo.endOne', { topic: place })) : (todo.line || place);
  const answered = Boolean(todo.answered_at);
  const answeredLabel = todo.answered_by?.kind === 'owner'
    ? t('todo.answeredByOwner')
    : todo.answered_by?.kind === 'other'
      ? t('todo.answeredByOther')
      : todo.answered_by?.kind === 'person'
        ? (todo.answered_by.name ? t('todo.answeredByPerson', { name: todo.answered_by.name }) : t('todo.answeredByOther'))
        : t('todo.answered');

  const sheet = (
    <Dialog open={menu === 'sheet'} onOpenChange={(next) => (next ? undefined : setMenu(null))}>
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
          {face(false)}
          <span className="min-w-0 truncate">{ending ? t('todo.endOne', { topic: place }) : (todo.line || place)}</span>
        </DialogTitle>
        <TodoChoices todo={todo} sheet onStrike={onStrike} onAnswerEnding={onAnswerEnding} onDone={() => setMenu(null)} />
      </DialogContent>
    </Dialog>
  );

  const rowSurface = (
    <div
      data-flip-id={todo.id}
      {...swipeRow}
      onContextMenu={(event: MouseEvent<HTMLElement>) => {
        event.preventDefault();
        if (longPress.shouldIgnoreContextMenu()) return;
        if (menu === null) {
          restoreFocusOnCloseRef.current = true;
          setMenu(finePointer ? 'popover' : 'sheet');
        }
      }}
      className={clsx('relative', !finePointer && 'touch-pan-y touch-pinch-zoom')}
    >
      {(!finePointer || settling) && (
        <div ref={actionRef} aria-hidden="true" className="swipe-action pointer-events-none absolute inset-0 overflow-clip rounded-lg">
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
      <div
        ref={sliderRef}
        {...longPress.handlers}
        className="relative"
      >
        <article
          data-todo={todo.id}
          data-todo-kind={todo.kind ?? 'message'}
          data-todo-answered={answered ? '' : undefined}
          {...opens.card}
          className={clsx(
            'group/entry cursor-pointer select-none [-webkit-touch-callout:none]',
            CONVERSATION_ROW_SURFACE_CLASS,
            '[&:has(button:active)]:[--press-scale:1] has-[a:focus-visible]:ring-2 has-[a:focus-visible]:ring-ring',
          )}
        >
          <ConversationRowBody
            face={
              <span className={clsx('inline-flex', answered && 'opacity-60')}>
                {face(true)}
              </span>
            }
            title={(
              <Link
                ref={rowLinkRef}
                to={href}
                {...opens.link}
                draggable={false}
                className={clsx(
                  'min-w-0 flex-1 truncate text-scope-row leading-5 focus-visible:outline-none',
                  answered ? 'font-normal text-muted' : 'font-medium text-foreground',
                )}
              >
                {titleText}
              </Link>
            )}
            line1End={(
              <>
                <span
                  className={clsx(
                    'flex shrink-0 items-center',
                    finePointer && (menu === 'popover' ? 'hidden' : 'group-hover/entry:hidden group-focus-within/entry:hidden'),
                  )}
                >
                  {answered ? (
                    <span data-todo-answered-word="" className="shrink-0 text-scope-meta leading-5 text-muted">
                      {answeredLabel}
                    </span>
                  ) : folded ? null : (
                    <HurryWord hurry={todo.hurry} />
                  )}
                </span>
                {finePointer ? (
                  <PopoverTrigger asChild>
                    <button
                      type="button"
                      data-todo-menu=""
                      aria-label={t('todo.more')}
                      className={clsx(
                        'size-5 shrink-0 place-items-center rounded text-muted transition hover:bg-wash hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                        menu === 'popover' ? 'grid' : 'hidden group-hover/entry:grid group-focus-within/entry:grid',
                      )}
                    >
                      <Ellipsis className="size-3.5" />
                    </button>
                  </PopoverTrigger>
                ) : null}
              </>
            )}
            summary={ending ? (todo.note || name) : (todo.line ? place : '')}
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
                  onClick={(event) => onStrike(todo, event.detail === 0)}
                  className="sr-only pointer-events-none shrink-0 rounded text-scope-meta font-medium leading-4 text-foreground underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring group-hover/entry:not-sr-only group-hover/entry:pointer-events-auto group-hover/entry:whitespace-nowrap group-focus-within/entry:not-sr-only group-focus-within/entry:pointer-events-auto group-focus-within/entry:whitespace-nowrap"
                >
                  {crossLabel}
                </button>
              ) : null
            }
          />
        </article>
        {/* Keyboard and screen-reader access on touch screens (matches InboxRow). */}
        {!finePointer ? (
          <button
            type="button"
            data-todo-menu=""
            aria-label={t('todo.more')}
            onClick={() => setMenu('sheet')}
            className="sr-only pointer-events-none focus-visible:not-sr-only focus-visible:pointer-events-auto focus-visible:absolute focus-visible:right-1.5 focus-visible:top-1/2 focus-visible:z-10 focus-visible:inline-flex focus-visible:h-7 focus-visible:-translate-y-1/2 focus-visible:items-center focus-visible:rounded-md focus-visible:bg-surface focus-visible:px-2 focus-visible:text-scope-meta focus-visible:font-medium focus-visible:text-foreground focus-visible:shadow-elevation-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {t('todo.more')}
          </button>
        ) : null}
      </div>
    </div>
  );

  // Render PopoverContent and sheet as siblings of rowSurface (outside <article> and swipeRow)
  // so portaled React clicks never bubble to useCardOpen and sheet drags never reach useCardSwipe.
  return (
    <>
      {finePointer ? (
        <Popover
          open={menu === 'popover'}
          onOpenChange={(next) => {
            if (next) restoreFocusOnCloseRef.current = true;
            setMenu(next ? 'popover' : null);
          }}
        >
          {rowSurface}
          <PopoverContent
            align="end"
            className="w-40 p-1"
            onPointerDownOutside={() => {
              restoreFocusOnCloseRef.current = false;
            }}
            onCloseAutoFocus={(event) => {
              // The "More" trigger returns to display:none once closed; restore focus to the visible
              // row link only on keyboard close (Escape or keyboard choice) so pointer choices never
              // leave group-focus-within hiding the chosen priority and time.
              event.preventDefault();
              const restore = restoreFocusOnCloseRef.current;
              restoreFocusOnCloseRef.current = true;
              if (restore && rowLinkRef.current?.isConnected) {
                rowLinkRef.current.focus();
              }
            }}
          >
            <TodoChoices
              todo={todo}
              sheet={false}
              onStrike={onStrike}
              onAnswerEnding={onAnswerEnding}
              onDone={(keyboard) => {
                restoreFocusOnCloseRef.current = keyboard;
                setMenu(null);
              }}
            />
          </PopoverContent>
        </Popover>
      ) : (
        rowSurface
      )}
      {sheet}
    </>
  );
}

function CrossedRow({
  crossed,
  onOpen,
  onPutBack,
}: {
  crossed: StruckTodoItem;
  onOpen: (item: Pick<TodoItem, 'session_id' | 'message_id' | 'words'>) => void;
  onPutBack: (crossed: StruckTodoItem, keyboard: boolean) => void;
}) {
  const { t } = useTranslation();
  const { name, face } = useTodoWho(crossed);

  const ended = crossed.struck_by.kind === 'ended';
  const said =
    crossed.struck_by.kind === 'partner'
      ? t('todo.byPartner', { name })
      : crossed.struck_by.kind === 'owner'
        ? t('todo.byOwner')
        : crossed.struck_by.kind === 'other'
          ? t('todo.byOther')
          : crossed.struck_by.kind === 'person'
            ? (crossed.struck_by.name ? t('todo.byPartner', { name: crossed.struck_by.name }) : t('todo.byOther'))
            : ended
              ? t('todo.byEnding')
              : t('todo.byYou');
  // Another person, owner, or unnamed actor gives no reason; a partner's reason stands behind who crossed it off.
  const reasonLine =
    crossed.why && crossed.struck_by.kind !== 'person' && crossed.struck_by.kind !== 'owner' && crossed.struck_by.kind !== 'other'
      ? t('todo.crossedWithReason', { who: said, why: crossed.why })
      : said;

  const openable = Boolean(crossed.session_id && crossed.message_id);
  const href = openable ? hrefOf(crossed.session_id, crossed.message_id) : '';
  const opens = useCardOpen(href || '/inbox', () => {
    if (openable) onOpen(crossed);
  });

  const body = (
    <>
      <span className="opacity-60">
        {face(true)}
      </span>
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="flex min-w-0 items-center gap-2">
          {openable ? (
            <Link
              to={href}
              {...opens.link}
              draggable={false}
              className="min-w-0 flex-1 truncate text-scope-row leading-5 text-muted line-through decoration-muted/50 focus-visible:outline-none"
            >
              {crossed.line}
            </Link>
          ) : (
            <span className="min-w-0 flex-1 truncate text-scope-row leading-5 text-muted line-through decoration-muted/50">
              {crossed.line}
            </span>
          )}
          {/* Ended-topic rows have no 放回来: restoring the topic brings them back. */}
          {!ended ? (
            <button
              type="button"
              data-put-back=""
              onClick={(event) => onPutBack(crossed, event.detail === 0)}
              className="press shrink-0 rounded px-1 text-scope-meta font-semibold leading-5 text-mint-ink hover:bg-mint-soft focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {t('todo.putBack')}
            </button>
          ) : null}
        </span>
        <span className="flex min-w-0 items-baseline gap-4">
          <span data-crossed-why="" className="line-clamp-2 min-w-0 flex-1 text-scope-body leading-4 text-muted">
            {reasonLine}
          </span>
          <span className="shrink-0 text-scope-meta leading-4 text-muted tabular-nums">
            {formatRelativeTime(crossed.struck_at, t)}
          </span>
        </span>
      </span>
    </>
  );

  if (!openable) {
    return (
      <div
        data-crossed={crossed.id}
        className={clsx(CONVERSATION_ROW_SURFACE_CLASS, '[--press-scale:1] hover:bg-transparent active:bg-transparent')}
      >
        {body}
      </div>
    );
  }

  return (
    <article
      data-crossed={crossed.id}
      {...opens.card}
      className={clsx(
        'cursor-pointer',
        CONVERSATION_ROW_SURFACE_CLASS,
        '[&:has(button:active)]:[--press-scale:1] has-[a:focus-visible]:ring-2 has-[a:focus-visible]:ring-ring',
      )}
    >
      {body}
    </article>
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
      {open ? (
        <div className={PANEL_CLASS}>
          <div className="flex flex-col gap-0.5 px-2 py-2">{children}</div>
        </div>
      ) : null}
    </div>
  );
}

/** `onLeave` runs before the page is left, so the Inbox can note the place a person comes back to. */
function useOpenTodoItem(onLeave?: () => void) {
  const navigate = useNavigate();
  return (item: Pick<TodoItem, 'session_id' | 'message_id' | 'words'>) => {
    if (item.words && item.words.stands !== false && item.message_id) {
      lightWhenThere(item.message_id, item.words.text, { text: item.words.text, nth: item.words.nth });
    }
    onLeave?.();
    void navigate(hrefOf(item.session_id, item.message_id));
  };
}

/** Counted waiting rows (waiting message to-dos + a lone topic-ending proposal; no pale rows,
 *  no folded 2+ endings, no crossed-off fold), reused under Unread when caught up. */
export function TodoWaitingList({ finePointer, onLeave }: { finePointer: boolean; onLeave?: () => void }) {
  const { todos } = useTodos();
  const { strikeTodo, answerEnding } = useTodosContext();
  const rootRef = useRef<HTMLDivElement | null>(null);
  const leavingTodoRef = useRef<{ id: string; next: string[] } | null>(null);
  const rows = useMemo(() => listedWaitingTodos(todos), [todos]);
  const open = useOpenTodoItem(onLeave);
  const flipIds = useMemo(() => rows.map((each) => each.id), [rows]);

  useLayoutEffect(() => {
    const leaving = leavingTodoRef.current;
    if (!leaving || flipIds.includes(leaving.id)) return;
    leavingTodoRef.current = null;
    const root = rootRef.current;
    const byId = root
      ? new Map(
          Array.from(root.querySelectorAll<HTMLElement>('[data-todo]:not([data-flip-ghost] *)'))
            .map((el) => [el.dataset.todo, el]),
        )
      : new Map<string | undefined, HTMLElement>();
    const nextId = leaving.next.find((id) => byId.has(id));
    const target = (nextId ? byId.get(nextId)?.querySelector<HTMLElement>('a[href]') : null)
      ?? document.querySelector<HTMLElement>('[data-inbox-filter="unread"]');
    target?.focus();
  }, [flipIds]);

  const recordLeaving = (todo: TodoItem, keyboard: boolean) => {
    if (keyboard) {
      const idx = flipIds.indexOf(todo.id);
      const next = idx >= 0 ? [...flipIds.slice(idx + 1), ...flipIds.slice(0, idx).reverse()] : [];
      if (next.length === 0) {
        // InboxPage unmounts TodoWaitingList on the same update the last listed row leaves.
        leavingTodoRef.current = null;
        document.querySelector<HTMLElement>('[data-inbox-filter="unread"]')?.focus();
      } else {
        leavingTodoRef.current = { id: todo.id, next };
      }
    } else {
      leavingTodoRef.current = null;
    }
  };

  const handleStrike = (todo: TodoItem, keyboard: boolean) => {
    recordLeaving(todo, keyboard);
    if (todo.kind === 'ending') {
      void answerEnding({ sessionId: todo.session_id, messageId: todo.message_id, answer: 'stay' });
    } else {
      strikeTodo(todo);
    }
  };

  const handleAnswerEnding = (todo: TodoItem, answer: 'end' | 'stay', keyboard: boolean) => {
    recordLeaving(todo, keyboard);
    void answerEnding({ sessionId: todo.session_id, messageId: todo.message_id, answer });
  };

  if (rows.length === 0) return null;
  return (
    <div ref={rootRef} className={PANEL_CLASS}>
      <FlipList ids={flipIds} group="todo-unread" className="flex flex-col gap-0.5 px-2 py-2">
        {rows.map((todo) => (
          <TodoRow
            key={todo.id}
            todo={todo}
            finePointer={finePointer}
            onOpen={open}
            onStrike={handleStrike}
            onAnswerEnding={handleAnswerEnding}
          />
        ))}
      </FlipList>
    </div>
  );
}

export function TodoTab({ finePointer, onLeave }: { finePointer: boolean; onLeave?: () => void }) {
  const { t } = useTranslation();
  const { todos, struckToday, todosStatus, todosLoadedOnce, todosRefreshFailed, todosArchiveUnavailable } = useTodos();
  const { refreshTodos, strikeTodo, putBackTodo, answerEnding } = useTodosContext();
  const rootRef = useRef<HTMLDivElement | null>(null);
  const leavingTodoRef = useRef<{ id: string; next: string[] } | null>(null);
  const leavingCrossedRef = useRef<{ id: string; next: string[] } | null>(null);

  const crossed = useMemo(() => struckMessageTodos(struckToday), [struckToday]);
  const rows = useMemo(() => waitingTodos(todos), [todos]);
  const pale = useMemo(() => answeredTodos(todos), [todos]);
  const proposals = useMemo(() => endingTodos(todos), [todos]);
  const single = proposals.length === 1 ? proposals[0] : null;
  const open = useOpenTodoItem(onLeave);

  const flipIds = useMemo(
    () => [...rows.map((each) => each.id), ...(single ? [single.id] : []), ...pale.map((each) => each.id)],
    [rows, single, pale],
  );
  // Full drawn order including folded ending proposals, so keyboard removal from either the main
  // list or the endings fold moves focus to the nearest surviving row (even if 2 -> 1 promotes the
  // remaining proposal into the main list).
  const allTodoIds = useMemo(
    () => [
      ...rows.map((each) => each.id),
      ...(single ? [single.id] : []),
      ...pale.map((each) => each.id),
      ...(proposals.length > 1 ? proposals.map((each) => each.id) : []),
    ],
    [rows, single, pale, proposals],
  );

  const recordLeavingTodo = (todo: TodoItem, keyboard: boolean) => {
    if (keyboard) {
      const idx = allTodoIds.indexOf(todo.id);
      leavingTodoRef.current = {
        id: todo.id,
        next: idx >= 0 ? [...allTodoIds.slice(idx + 1), ...allTodoIds.slice(0, idx).reverse()] : [],
      };
    } else {
      leavingTodoRef.current = null;
    }
  };

  const handleStrike = (todo: TodoItem, keyboard: boolean) => {
    recordLeavingTodo(todo, keyboard);
    if (todo.kind === 'ending') {
      void answerEnding({ sessionId: todo.session_id, messageId: todo.message_id, answer: 'stay' });
    } else {
      strikeTodo(todo);
    }
  };

  const handleAnswerEnding = (todo: TodoItem, answer: 'end' | 'stay', keyboard: boolean) => {
    recordLeavingTodo(todo, keyboard);
    void answerEnding({ sessionId: todo.session_id, messageId: todo.message_id, answer });
  };

  const handlePutBack = (item: StruckTodoItem, keyboard: boolean) => {
    if (keyboard) {
      const crossedIds = crossed.map((each) => each.id);
      const idx = crossedIds.indexOf(item.id);
      leavingCrossedRef.current = {
        id: item.id,
        next: idx >= 0 ? [...crossedIds.slice(idx + 1), ...crossedIds.slice(0, idx).reverse()] : [],
      };
    } else {
      leavingCrossedRef.current = null;
    }
    putBackTodo(item);
  };

  useLayoutEffect(() => {
    const leaving = leavingTodoRef.current;
    if (!leaving || allTodoIds.includes(leaving.id)) return;
    leavingTodoRef.current = null;
    const root = rootRef.current;
    if (!root) return;
    const byId = new Map(
      Array.from(root.querySelectorAll<HTMLElement>('[data-todo]:not([data-flip-ghost] *)'))
        .map((el) => [el.dataset.todo, el]),
    );
    const nextId = leaving.next.find((id) => byId.has(id));
    const target = (nextId ? byId.get(nextId)?.querySelector<HTMLElement>('a[href]') : null)
      ?? root.querySelector<HTMLElement>('[data-folded="endings"] > button')
      ?? root.querySelector<HTMLElement>('[data-folded="crossed"] > button')
      ?? document.querySelector<HTMLElement>('[data-inbox-filter="todo"]');
    target?.focus();
  }, [allTodoIds]);

  useLayoutEffect(() => {
    const leaving = leavingCrossedRef.current;
    if (!leaving || crossed.some((each) => each.id === leaving.id)) return;
    leavingCrossedRef.current = null;
    const root = rootRef.current;
    if (!root) return;
    const byId = new Map(
      Array.from(root.querySelectorAll<HTMLElement>('[data-crossed]'))
        .map((el) => [el.dataset.crossed, el]),
    );
    const nextId = leaving.next.find((id) => byId.has(id));
    const nextEl = nextId ? byId.get(nextId) : null;
    const target = nextEl?.querySelector<HTMLElement>('a[href], [data-put-back]')
      ?? root.querySelector<HTMLElement>('[data-folded="crossed"] > button')
      ?? root.querySelector<HTMLElement>('[data-todo]:not([data-flip-ghost] *) a[href]')
      ?? document.querySelector<HTMLElement>('[data-inbox-filter="todo"]');
    target?.focus();
  }, [crossed]);

  // First load: Inbox's own skeleton rows; failed initial load never looks empty.
  if (!todosLoadedOnce && (todosStatus === 'idle' || todosStatus === 'loading')) {
    return (
      <div data-todo-tab="" className={PANEL_CLASS}>
        <div className="px-2 py-2">
          <TopicRowsSkeleton rows={5} />
        </div>
      </div>
    );
  }

  if (!todosLoadedOnce && todosStatus === 'failed') {
    // Match InboxPage's centered dashed failure block for Unread/All (one page, one form).
    return (
      <div
        role="alert"
        data-todo-tab=""
        data-todo-load-error=""
        className="flex flex-col items-center gap-3 rounded-2xl border border-dashed border-border bg-surface px-6 py-8 text-center sm:py-16"
      >
        <div className="text-[13px] text-muted">{t('todo.loadError')}</div>
        <Button type="button" variant="outline" size="sm" onClick={refreshTodos}>
          <RefreshCw className="size-3.5" />
          {t('common.retry')}
        </Button>
      </div>
    );
  }

  return (
    <div ref={rootRef} data-todo-tab="" className="flex flex-col gap-3">
      {todosRefreshFailed ? <ListLoadError message={t('todo.loadError')} onRetry={refreshTodos} /> : null}
      <ArchiveUnavailableNotice summary={todosArchiveUnavailable} />
      {rows.length === 0 && !single && pale.length === 0 ? (
        // Not beside the line that it could not be read: then nobody knows that all is done.
        todosRefreshFailed ? null : (
          <p data-inbox-empty="" className="px-4 py-16 text-center text-scope-lead text-muted">
            {t('todo.empty')}
          </p>
        )
      ) : (
        <div className={PANEL_CLASS}>
          <FlipList ids={flipIds} group="todo" className="flex flex-col gap-0.5 px-2 py-2">
            {rows.map((todo) => (
              <TodoRow key={todo.id} todo={todo} finePointer={finePointer} onOpen={open} onStrike={handleStrike} onAnswerEnding={handleAnswerEnding} />
            ))}
            {single ? <TodoRow key={single.id} todo={single} finePointer={finePointer} onOpen={open} onStrike={handleStrike} onAnswerEnding={handleAnswerEnding} /> : null}
            {pale.map((todo) => (
              <TodoRow key={todo.id} todo={todo} finePointer={finePointer} onOpen={open} onStrike={handleStrike} onAnswerEnding={handleAnswerEnding} />
            ))}
          </FlipList>
        </div>
      )}
      {proposals.length > 1 ? (
        <Folded name="endings" label={t('todo.endings', { count: proposals.length })}>
          {proposals.map((todo) => (
            <TodoRow key={todo.id} todo={todo} finePointer={finePointer} folded onOpen={open} onStrike={handleStrike} onAnswerEnding={handleAnswerEnding} />
          ))}
        </Folded>
      ) : null}
      {crossed.length > 0 ? (
        <Folded name="crossed" label={t('todo.crossedToday')} count={crossed.length}>
          {crossed.map((each) => (
            <CrossedRow key={each.id} crossed={each} onOpen={open} onPutBack={handlePutBack} />
          ))}
        </Folded>
      ) : null}
    </div>
  );
}

function KeptRow({
  keep,
  finePointer,
  selected = false,
  onOpen,
  onUnkeep,
}: {
  keep: KeepItem;
  finePointer: boolean;
  selected?: boolean;
  onOpen: (keep: KeepItem) => void;
  onUnkeep: (keep: KeepItem, keyboard: boolean) => void;
}) {
  const { t } = useTranslation();
  const { botForHandle, botForSession, displayName } = useBots();
  const sessionId = keep.session_id || null;
  const isMissing = Boolean(keep.not_found || !sessionId);
  const partnerBot = keep.partner ? botForHandle(keep.partner) : (sessionId ? botForSession(sessionId) : undefined);
  const partnerName = partnerBot ? displayName(partnerBot) : keep.partner ?? '';
  const summary = keep.topic ?? (partnerName || (keep.line ? (keep.title || '') : ''));
  const href = sessionId ? hrefOf(sessionId, keep.message_id) : '';
  const opens = useCardOpen(href, () => {
    if (!isMissing) onOpen(keep);
  });
  const canUnkeep = Boolean(sessionId && !keep.not_found);
  const { row: swipeRow, sliderRef, actionRef, settling } = useCardSwipe({
    end: finePointer || !canUnkeep ? null : { mode: 'commit', onCommit: () => onUnkeep(keep, false) },
  });
  const unkeepLabel = t('todo.unkeep');
  const displayLine = isMissing
    ? t('todo.keptNotFound')
    : (keep.line || keep.title || t('workbench.untitledSession'));

  const face = partnerBot ? (
    <BotAvatar avatar={partnerBot.avatar} name={partnerName} size={24} inList />
  ) : keep.partner ? (
    <BotAvatar avatar={null} name={keep.partner} size={24} inList />
  ) : (
    <TopicFace topic={{ partner: null, agent_backend: keep.agent_backend ?? null }} size={24} />
  );

  return (
    <div
      data-flip-id={keep.id}
      {...(canUnkeep ? swipeRow : {})}
      className={clsx('relative', !finePointer && 'touch-pan-y touch-pinch-zoom')}
    >
      {canUnkeep && (!finePointer || settling) && (
        <div ref={actionRef} aria-hidden="true" className="swipe-action pointer-events-none absolute inset-0 overflow-clip rounded-lg">
          <div
            data-swipe-side="end"
            className="swipe-action-face absolute inset-y-0 -right-2 flex w-full items-center justify-start rounded-lg [transform:translateX(100%)]"
          >
            <div className="flex w-16 flex-col items-center gap-0.5 whitespace-nowrap text-scope-meta font-semibold">
              <BookmarkMinus className="size-4.5" />
              {unkeepLabel}
            </div>
          </div>
        </div>
      )}
      <div ref={sliderRef} className="relative">
        <article
          data-kept={keep.id}
          data-kept-message={keep.message_id}
          data-kept-not-found={isMissing ? '' : undefined}
          data-kept-archive-unavailable={keep.archive_unavailable ? '' : undefined}
          aria-current={selected ? 'true' : undefined}
          {...(isMissing ? {} : opens.card)}
          className={clsx(
            'group/entry select-none [-webkit-touch-callout:none]',
            !isMissing && 'cursor-pointer',
            CONVERSATION_ROW_SURFACE_CLASS,
            isMissing && '[--press-scale:1] hover:bg-transparent active:bg-transparent',
            selected && 'bg-wash',
            '[&:has(button:active)]:[--press-scale:1] has-[a:focus-visible]:ring-2 has-[a:focus-visible]:ring-ring',
          )}
        >
          <ConversationRowBody
            face={face}
            title={
              isMissing ? (
                <span className="min-w-0 flex-1 truncate text-scope-row font-medium leading-5 text-muted">
                  {displayLine}
                </span>
              ) : (
                <Link
                  to={href}
                  {...opens.link}
                  draggable={false}
                  className="min-w-0 flex-1 truncate text-scope-row font-medium leading-5 text-foreground focus-visible:outline-none"
                >
                  {displayLine}
                </Link>
              )
            }
            summary={summary}
            time={(
              <span
                data-kept-time=""
                className={clsx(
                  'shrink-0 text-scope-meta leading-4 text-muted tabular-nums',
                  finePointer && canUnkeep && 'group-hover/entry:hidden group-focus-within/entry:hidden',
                )}
              >
                {formatRelativeTime(keep.at, t)}
              </span>
            )}
            line2End={
              finePointer && canUnkeep ? (
                <button
                  type="button"
                  data-kept-unkeep=""
                  onClick={(event) => onUnkeep(keep, event.detail === 0)}
                  className="sr-only pointer-events-none shrink-0 rounded text-scope-meta font-medium leading-4 text-foreground underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring group-hover/entry:not-sr-only group-hover/entry:pointer-events-auto group-hover/entry:whitespace-nowrap group-focus-within/entry:not-sr-only group-focus-within/entry:pointer-events-auto group-focus-within/entry:whitespace-nowrap"
                >
                  {unkeepLabel}
                </button>
              ) : null
            }
          />
        </article>
        {!finePointer && canUnkeep ? (
          <button
            type="button"
            data-kept-unkeep=""
            onClick={(event) => onUnkeep(keep, event.detail === 0)}
            className="sr-only pointer-events-none focus-visible:not-sr-only focus-visible:pointer-events-auto focus-visible:absolute focus-visible:right-1.5 focus-visible:top-1/2 focus-visible:z-10 focus-visible:inline-flex focus-visible:h-7 focus-visible:-translate-y-1/2 focus-visible:items-center focus-visible:rounded-md focus-visible:bg-surface focus-visible:px-2 focus-visible:text-scope-meta focus-visible:font-medium focus-visible:text-foreground focus-visible:shadow-elevation-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {unkeepLabel}
          </button>
        ) : null}
      </div>
    </div>
  );
}

/** 收藏: personal saved messages shown under an empty search box.
 *  Swipe left on touch or click Unsave on desktop to take one back (with Undo toast). */
export function KeptList({
  finePointer: finePointerProp,
  selectedId,
  onOpen,
  onFocusSearch,
}: {
  finePointer?: boolean;
  selectedId?: string;
  onOpen?: () => void;
  onFocusSearch?: () => void;
} = {}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const detectedFinePointer = useFinePointerFallback();
  const finePointer = finePointerProp ?? detectedFinePointer;
  const { keeps, keepsStatus, keepsLoadedOnce, keepsRefreshFailed, keepsArchiveUnavailable } = useTodos();
  const { unkeepWithUndo, refreshKeeps } = useTodosContext();
  const sectionRef = useRef<HTMLElement | null>(null);
  const leavingKeepRef = useRef<{ id: string; next: string[]; fallback: HTMLElement | null } | null>(null);

  useLayoutEffect(() => {
    const leaving = leavingKeepRef.current;
    if (!leaving || keeps.some((each) => each.id === leaving.id)) return;
    leavingKeepRef.current = null;
    const section = sectionRef.current;
    const byId = section
      ? new Map(
          Array.from(section.querySelectorAll<HTMLElement>('[data-kept]:not([data-flip-ghost] *)'))
            .map((el) => [el.dataset.kept, el]),
        )
      : new Map<string | undefined, HTMLElement>();
    const nextId = leaving.next.find((id) => byId.has(id));
    if (nextId) {
      byId.get(nextId)?.querySelector<HTMLElement>('a[href]')?.focus();
    } else if (onFocusSearch) {
      onFocusSearch();
    } else if (leaving.fallback?.isConnected) {
      leaving.fallback.focus();
    }
  }, [keeps, onFocusSearch]);

  // First read in progress: draw nothing (no heading, no skeleton).
  if (!keepsLoadedOnce && (keepsStatus === 'idle' || keepsStatus === 'loading')) return null;

  // First read failed: draw heading + inline retry alert so saved items never look gone.
  if (!keepsLoadedOnce && keepsStatus === 'failed') {
    return (
      <section ref={sectionRef} data-kept-list="" className="flex flex-col gap-1.5 pt-2">
        <h2 className="px-2.5 text-[12px] font-semibold text-muted">{t('todo.keptHeading')}</h2>
        <ListLoadError message={t('todo.keepLoadError')} onRetry={refreshKeeps} />
      </section>
    );
  }

  // Loaded and empty (and no refresh failure or archive notice): heading goes away with the last row.
  if (keeps.length === 0 && !keepsRefreshFailed && !keepsArchiveUnavailable?.affected_session_ids?.length) return null;

  const open = (keep: KeepItem) => {
    if (keep.not_found || !keep.session_id) return;
    if (keep.words && keep.words.stands !== false) {
      lightWhenThere(keep.message_id, keep.words.text, { text: keep.words.text, nth: keep.words.nth });
    }
    void navigate(hrefOf(keep.session_id, keep.message_id));
    onOpen?.();
  };

  const handleUnkeep = (keep: KeepItem, keyboard: boolean) => {
    if (keyboard) {
      const keepIds = keeps.map((each) => each.id);
      const idx = keepIds.indexOf(keep.id);
      const next = idx >= 0 ? [...keepIds.slice(idx + 1), ...keepIds.slice(0, idx).reverse()] : [];
      const section = sectionRef.current;
      const fallback = section?.closest('[role="dialog"]')?.querySelector<HTMLElement>('input')
        ?? section?.parentElement?.querySelector<HTMLElement>('input')
        ?? document.querySelector<HTMLElement>('main input, input[type="search"], input');
      if (next.length === 0) {
        // SearchPage and SearchPalette unmount KeptList on the same update the last item leaves,
        // so focus the search input synchronously before unkeepWithUndo unmounts this component.
        leavingKeepRef.current = null;
        if (onFocusSearch) onFocusSearch();
        else fallback?.focus();
      } else {
        leavingKeepRef.current = {
          id: keep.id,
          next,
          fallback: fallback ?? null,
        };
      }
    } else {
      leavingKeepRef.current = null;
    }
    unkeepWithUndo(keep);
  };

  return (
    <section ref={sectionRef} data-kept-list="" onPointerDown={selectNothingWhileHeld} className="flex flex-col gap-1.5 pt-2">
      <h2 className="px-2.5 text-[12px] font-semibold text-muted">{t('todo.keptHeading')}</h2>
      {keepsRefreshFailed ? <ListLoadError message={t('todo.keepLoadError')} onRetry={refreshKeeps} /> : null}
      <ArchiveUnavailableNotice summary={keepsArchiveUnavailable} />
      {keeps.length > 0 ? (
        <div className={PANEL_CLASS}>
          <FlipList ids={keeps.map((each) => each.id)} group="kept" className="flex flex-col gap-0.5 px-2 py-2">
            {keeps.map((each) => (
              <KeptRow key={each.id} keep={each} finePointer={finePointer} selected={selectedId === each.id} onOpen={open} onUnkeep={handleUnkeep} />
            ))}
          </FlipList>
        </div>
      ) : null}
    </section>
  );
}
