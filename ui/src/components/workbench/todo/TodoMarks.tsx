// What a message shows of 待办 and 收藏: quiet signs under its bubble and the actions in its bar.
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';
import { Bookmark, CircleDashed, CircleDashedCheck } from 'lucide-react';
import clsx from 'clsx';

import type { WorkbenchMessage } from '../../../context/ApiContext';
import { seekTodo } from '../../../lib/inboxFilterMemory';
import { Button } from '../../ui/button';
import { useTodos, useTodosContext } from './TodosContext';
import { optimisticLineFromText } from './todoStore';

/** Shared paired icon for bubble bar and selection toolbar: dashed circle for 待办,
 *  dashed circle with an inner checkmark for 划掉 (matching size, stroke, and color). */
export function TodoActionIcon({ crossed }: { crossed: boolean }) {
  return crossed
    ? <CircleDashedCheck data-todo-icon="cross" className="size-3.5 text-mint-ink" aria-hidden="true" />
    : <CircleDashed data-todo-icon="add" className="size-3.5 text-muted" aria-hidden="true" />;
}

/** Room metadata a message belongs to, passed directly from ChatTranscript. */
export interface TodoChatPlace {
  sessionId: string;
  /** Partner handle when this room is a partner's main chat or topic; null in ordinary chats. */
  partner: string | null;
  /** Topic title in a partner topic; null in a main chat or ordinary chat. */
  topic: string | null;
  /** Chat title for ordinary sessions (used only as an optimistic preview until the server answers). */
  title: string | null;
  /** Agent backend for ordinary sessions (used for the optimistic row face). */
  agentBackend?: string | null;
  /** True when the room is read-only (ended/archived topic, system room, or viewer). */
  readOnly: boolean;
}

/** Under a bubble: waits in 待办 (shown to managers) and/or saved in 收藏 (shown only to this reader). */
export function TodoMarks({ messageId, className }: { messageId: string; className?: string }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { todos, keeps, todosStatus } = useTodos();
  const { canManageTodos } = useTodosContext();
  const showTodos = canManageTodos && todosStatus !== 'forbidden';
  const messageTodos = showTodos
    ? todos.filter((each) => each.message_id === messageId && each.kind === 'message')
    : [];
  // If any passage or whole-message to-do on this message still waits, show active 待办 first.
  const activeTodo = messageTodos.find((each) => !each.answered_at);
  const todo = activeTodo ?? messageTodos[0];
  const keepsMessage = keeps.some((each) => each.message_id === messageId);
  if (!todo && !keepsMessage) return null;

  const answeredLabel = todo?.answered_by?.kind === 'owner'
    ? t('todo.answeredByOwner')
    : todo?.answered_by?.kind === 'other'
      ? t('todo.answeredByOther')
      : todo?.answered_by?.kind === 'person'
        ? (todo.answered_by.name ? t('todo.answeredByPerson', { name: todo.answered_by.name }) : t('todo.answeredByOther'))
        : t('todo.answered');

  return (
    <span
      data-todo-marks=""
      className={clsx('inline-flex shrink-0 select-none items-center gap-2 whitespace-nowrap text-[11px] leading-none', className)}
    >
      {todo ? (
        // Opens the list with this row in sight (owner, 2027-01-02). The finger's share is larger than the words.
        <button
          type="button"
          data-todo-mark=""
          aria-label={t('todo.openList', { mark: todo.answered_at ? answeredLabel : t('todo.add') })}
          onClick={() => navigate('/inbox', { state: seekTodo(todo.id) })}
          className={clsx(
            'relative inline-flex cursor-pointer items-center gap-1 rounded-sm before:absolute before:-inset-x-1.5 before:-top-1 before:-bottom-2.5 before:content-[""] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
            todo.answered_at ? 'text-muted' : 'font-medium text-foreground/80',
          )}
        >
          <CircleDashed className="size-3 shrink-0" aria-hidden="true" />
          {todo.answered_at ? answeredLabel : t('todo.add')}
        </button>
      ) : null}
      {keepsMessage ? (
        <span data-kept-mark="" role="img" aria-label={t('todo.keptHeading')} className="inline-flex text-muted">
          <Bookmark className="size-3 shrink-0 fill-current" aria-hidden="true" />
        </span>
      ) : null}
    </span>
  );
}

/** His own message has only the time under it: with a sign, the two stand in one line. */
export function WithTodoMarks({ messageId, children }: { messageId: string; children: ReactNode }) {
  const { todos, keeps, todosStatus } = useTodos();
  const { canManageTodos } = useTodosContext();
  const showTodos = canManageTodos && todosStatus !== 'forbidden';
  const marked = (showTodos && todos.some((each) => each.message_id === messageId && each.kind === 'message'))
    || keeps.some((each) => each.message_id === messageId);
  if (!marked) return <>{children}</>;
  if (!children) return <TodoMarks messageId={messageId} />;
  return (
    <div className="flex items-center gap-1.5">
      <TodoMarks messageId={messageId} className="pr-1" />
      {children}
    </div>
  );
}

/** Actions after 引用 and 复制 in the bubble bar.
 *  待办 appears in every chat that is not read-only, for users who manage; 收藏 appears everywhere. */
export function TodoBarItems({
  message,
  place,
  itemClass,
  hasLeading = true,
  onDone,
}: {
  message: WorkbenchMessage;
  place?: TodoChatPlace | null;
  itemClass: string;
  hasLeading?: boolean;
  onDone: () => void;
}) {
  const { t } = useTranslation();
  const { todosStatus } = useTodos();
  const { store, canManageTodos, addTodo, strikeTodo, setKeep } = useTodosContext();
  if (!place) return null;

  const canTodo = Boolean(canManageTodos && todosStatus !== 'forbidden' && !place.readOnly);
  const waits = canTodo ? store.todoOfMessage(message.id) : undefined;
  const keeps = store.keepOfMessage(message.id);
  const text = message.text ?? '';

  return (
    <>
      {canTodo ? (
        <>
          {hasLeading ? <span className="h-5 w-px bg-border" /> : null}
          <Button
            variant="ghost"
            className={itemClass}
            data-bar-todo=""
            onClick={() => {
              if (waits) {
                strikeTodo(waits);
              } else {
                addTodo({
                  sessionId: place.sessionId,
                  messageId: message.id,
                  partner: place.partner,
                  topic: place.topic,
                  title: place.title,
                  agentBackend: place.agentBackend,
                  line: optimisticLineFromText(text),
                });
              }
              onDone();
            }}
          >
            <TodoActionIcon crossed={Boolean(waits)} />
            {waits ? t('todo.cross') : t('todo.add')}
          </Button>
        </>
      ) : null}
      {hasLeading || canTodo ? <span className="h-5 w-px bg-border" /> : null}
      <Button
        variant="ghost"
        className={itemClass}
        data-bar-keep=""
        onClick={() => {
          setKeep({
            sessionId: place.sessionId,
            messageId: message.id,
            kept: !keeps,
            optimistic: {
              partner: place.partner,
              topic: place.topic,
              title: place.title,
              agent_backend: place.agentBackend ?? null,
              line: optimisticLineFromText(text),
              at: new Date().toISOString(),
            },
          });
          onDone();
        }}
      >
        <Bookmark className={clsx('size-3.5', keeps ? 'fill-current text-mint-ink' : 'text-muted')} />
        {keeps ? t('todo.unkeep') : t('todo.keep')}
      </Button>
    </>
  );
}
