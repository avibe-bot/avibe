// SCRATCH (the 待办 lab), never merged. What a message shows of the two lists: a small sign in the line under its
// bubble, the two items in the bar a tap on the bubble brings, and the card with which a partner proposes to end
// a topic (it never ends one itself).
import type { ReactNode } from 'react';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Bookmark, CircleDashed } from 'lucide-react';
import clsx from 'clsx';

import type { WorkbenchMessage } from '../../../context/ApiContext';
import type { Passage } from '../../../lib/letters';
import { lightUp } from '../../../lib/lightUp';
import { useToast } from '../../../context/ToastContext';
import { Button } from '../../ui/button';
import { firstWords, todoStore, useTodos, WORDS } from './todoStore';

/** Whose chat a message stands in, for the row it becomes: the lab's directory, a server's knowledge in a real build. */
const places = new Map<string, { topic: string | null; partner: string }>();
const chats = new Map<string, string>();
export const todoPlaces = {
  set(sessionId: string, place: { topic: string | null; partner: string }) {
    places.set(sessionId, place);
  },
  of: (sessionId: string | null | undefined) => (sessionId ? places.get(sessionId) : undefined),
  /** In which chat a message stands: the bar over chosen words knows the message alone. */
  setMessage(messageId: string, sessionId: string) {
    chats.set(messageId, sessionId);
  },
  chatOf: (messageId: string | null | undefined) => (messageId ? chats.get(messageId) : undefined),
};

/** The words he chose light up once where they stand, when the chat has come to their message. */
export function lightWhenThere(messageId: string, words: string, passage: Passage | null) {
  let tries = 0;
  const look = () => {
    tries += 1;
    const row = document.querySelector(`[data-message-id="${CSS.escape(messageId)}"]`);
    const bubble = row?.querySelector<HTMLElement>('[data-message-bubble], [data-own-bubble]');
    if (bubble) {
      // After the page has come to rest on the message.
      window.setTimeout(() => lightUp(bubble, words, passage ?? undefined), 650);
      return;
    }
    if (tries < 30) window.setTimeout(look, 120);
  };
  window.setTimeout(look, 120);
}

/** In the line under a bubble: it waits in 待办 (both see that), he keeps it (only he sees that). */
export function TodoMarks({ messageId, className }: { messageId: string; className?: string }) {
  const { todos, kept } = useTodos();
  const todo = todos.find((each) => each.messageId === messageId && each.kind === 'message');
  const waits = Boolean(todo);
  const keeps = kept.some((each) => each.messageId === messageId);
  if (!waits && !keeps) return null;
  return (
    <span data-todo-marks="" className={clsx('inline-flex shrink-0 select-none items-center gap-2 whitespace-nowrap text-[11px] leading-none', className)}>
      {waits ? (
        // Once he has answered, the sign says so, until the partner strikes it.
        <span data-todo-mark="" className={clsx('inline-flex items-center gap-1', todo?.answeredAt ? 'text-muted' : 'font-medium text-foreground/80')}>
          <CircleDashed className="size-3 shrink-0" aria-hidden="true" />
          {todo?.answeredAt ? WORDS.answered : WORDS.add}
        </span>
      ) : null}
      {keeps ? (
        <span data-kept-mark="" role="img" aria-label={WORDS.kept} className="inline-flex text-muted">
          <Bookmark className="size-3 shrink-0 fill-current" aria-hidden="true" />
        </span>
      ) : null}
    </span>
  );
}

/** His own message has only the time under it: with a sign, the two stand in one line. */
export function WithTodoMarks({ messageId, children }: { messageId: string; children: ReactNode }) {
  const { todos, kept } = useTodos();
  const marked = todos.some((each) => each.messageId === messageId && each.kind === 'message') || kept.some((each) => each.messageId === messageId);
  if (!marked) return <>{children}</>;
  return (
    <div className="flex items-center gap-1.5">
      <TodoMarks messageId={messageId} className="pr-1" />
      {children}
    </div>
  );
}

/** The two items after 引用 and 复制 in the bar over a bubble. Each is on or off, and its word names the tap. */
export function TodoBarItems({ message, itemClass, onDone }: { message: WorkbenchMessage; itemClass: string; onDone: () => void }) {
  const waits = todoStore.of(message.id);
  const keeps = todoStore.keptOf(message.id);
  const place = todoPlaces.of(message.session_id);
  if (!place) return null;
  const text = message.text ?? '';
  return (
    <>
      <span className="h-5 w-px bg-border" />
      <Button
        variant="ghost"
        className={itemClass}
        aria-pressed={Boolean(waits)}
        data-bar-todo=""
        onClick={() => {
          if (waits) todoStore.cross(waits.id, 'you');
          else todoStore.add({ what: firstWords(text), sessionId: message.session_id ?? '', messageId: message.id, topic: place.topic, partner: place.partner });
          onDone();
        }}
      >
        <CircleDashed className={clsx('size-3.5', waits ? 'text-mint-ink' : 'text-muted')} />
        {/* The word says what the tap does: a message that waits is crossed out here as in the list. */}
        {waits ? WORDS.cross : WORDS.add}
      </Button>
      <span className="h-5 w-px bg-border" />
      <Button
        variant="ghost"
        className={itemClass}
        aria-pressed={Boolean(keeps)}
        data-bar-keep=""
        onClick={() => {
          todoStore.toggleKept({ messageId: message.id, sessionId: message.session_id ?? '', text: firstWords(text), partner: place.partner, topic: place.topic, at: message.created_at });
          onDone();
        }}
      >
        <Bookmark className={clsx('size-3.5', keeps ? 'fill-current text-mint-ink' : 'text-muted')} />
        {keeps ? WORDS.unkeep : WORDS.keep}
      </Button>
    </>
  );
}

/** A partner thinks the matter is done. It may say so; ending is his. Two answers of equal standing, the same button. */
export function EndTopicCard({ messageId }: { messageId: string }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { showToast } = useToast();
  const { endings } = useTodos();
  const answer = endings[messageId];
  return (
    <div data-end-topic-card="" className="flex max-w-full flex-col items-start gap-3 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0">
      <p className="text-sm leading-relaxed text-foreground">{WORDS.endCard}</p>
      {answer ? (
        <p role="status" className="text-xs leading-relaxed text-muted">
          {answer === 'end' ? WORDS.ended : WORDS.stays}
        </p>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="secondary"
            size="sm"
            data-end-topic="end"
            onClick={() => {
              todoStore.answerEnding(messageId, 'end');
              // As ending a topic from its menu does: it leaves at once, and can be taken back.
              showToast(t('topics.ended'), 'success', { label: t('common.undo'), onClick: () => todoStore.undoEnding(messageId) });
              window.setTimeout(() => navigate(-1), 350);
            }}
          >
            {WORDS.end}
          </Button>
          <Button type="button" variant="secondary" size="sm" data-end-topic="stay" onClick={() => todoStore.answerEnding(messageId, 'stay')}>
            {WORDS.stay}
          </Button>
        </div>
      )}
    </div>
  );
}
