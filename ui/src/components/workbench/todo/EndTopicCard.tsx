// Card for a partner's proposal to end a topic (`content.end_topic`).
// Belongs to the family of in-chat request cards (`VaultRequestCard` shell): mint tinted mark,
// question title, partner's one-sentence summary (`why`), and two buttons (`quick_replies[0|1]`).
// Neither button starts a Turn or draws a user bubble; decided, the card stays as what happened.
// ui/design: todo/ending/*
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { CircleCheck } from 'lucide-react';
import clsx from 'clsx';

import type { EndTopicContent, WorkbenchMessage } from '../../../context/ApiContext';
import { hasInAppBackEntry } from '../../../lib/navigationHistory';
import { formatLocalDayOrClockTime } from '../../../lib/relativeTime';
import { useLatestRef } from '../../../lib/useLatestRef';
import { Button } from '../../ui/button';
import { buttonVariants } from '../../ui/button-variants';
import { endTopicChoices } from './endTopic';
import { useTodosContext } from './TodosContext';

export function EndTopicCard({
  message,
  endTopic,
  readOnly,
  onRefreshMessages,
}: {
  message: WorkbenchMessage;
  endTopic: EndTopicContent;
  readOnly: boolean;
  onRefreshMessages?: () => void | Promise<void>;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  const { answerEnding, refreshTodos } = useTodosContext();
  const [submitting, setSubmitting] = useState(false);
  // Local settled fallback while waiting for `message.updated` after 200 or 409 already_handled.
  const [localDecision, setLocalDecision] = useState<{ ended: boolean; at: string } | null>(null);

  const mountedRef = useRef(true);
  const leaveTimerRef = useRef<number | null>(null);
  const pathnameRef = useLatestRef(location.pathname);
  const statusRef = useRef<HTMLSpanElement | null>(null);
  const endBtnRef = useRef<HTMLButtonElement | null>(null);
  const stayBtnRef = useRef<HTMLButtonElement | null>(null);
  const keyboardAnswerRef = useRef<'end' | 'stay' | null>(null);
  const prevDecidedRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (leaveTimerRef.current !== null) {
        window.clearTimeout(leaveTimerRef.current);
        leaveTimerRef.current = null;
      }
    };
  }, []);

  const choices = endTopicChoices(message.content);
  const yesLabel = choices?.[0] ?? t('todo.end');
  const noLabel = choices?.[1] ?? t('todo.stay');

  const decidedEnded = typeof endTopic.ended === 'boolean' ? endTopic.ended : localDecision?.ended;
  const decidedAt = endTopic.at ?? localDecision?.at;
  const isDecided = typeof decidedEnded === 'boolean';
  const timeStamp =
    decidedAt && !Number.isNaN(Date.parse(decidedAt)) ? formatLocalDayOrClockTime(decidedAt) : '';

  useLayoutEffect(() => {
    const wasDecided = prevDecidedRef.current;
    prevDecidedRef.current = isDecided;
    const keyboardAnswer = keyboardAnswerRef.current;
    if (!keyboardAnswer) return;
    if (!wasDecided && isDecided) {
      statusRef.current?.focus();
    } else if (wasDecided && !isDecided) {
      keyboardAnswerRef.current = null;
      // Restore focus to the button only if the user hasn't already moved focus elsewhere (e.g. composer).
      if (!document.activeElement || document.activeElement === document.body) {
        (keyboardAnswer === 'end' ? endBtnRef.current : stayBtnRef.current)?.focus();
      }
    }
  }, [isDecided]);

  const decide = async (answer: 'end' | 'stay', keyboard: boolean) => {
    if (submitting || readOnly || !message.session_id) return;
    const sessionId = message.session_id;
    const expectedPath = `/chat/${encodeURIComponent(sessionId)}`;
    const choice = answer === 'end' ? yesLabel : noLabel;
    keyboardAnswerRef.current = keyboard ? answer : null;
    setSubmitting(true);
    setLocalDecision({ ended: answer === 'end', at: new Date().toISOString() });
    const result = await answerEnding({
      sessionId,
      messageId: message.id,
      answer,
      choice,
      onEnded: () => {
        if (!mountedRef.current || pathnameRef.current !== expectedPath) return;
        if (leaveTimerRef.current !== null) window.clearTimeout(leaveTimerRef.current);
        leaveTimerRef.current = window.setTimeout(() => {
          leaveTimerRef.current = null;
          if (!mountedRef.current || pathnameRef.current !== expectedPath) return;
          if (hasInAppBackEntry(window.history.state)) navigate(-1);
          else navigate('/inbox');
        }, 350);
      },
    });
    if (!mountedRef.current) return;
    setSubmitting(false);
    if (!result || result.outcome === 'stale') {
      setLocalDecision(null);
      if (result?.outcome === 'stale') {
        void onRefreshMessages?.();
        refreshTodos();
      }
      return;
    }
    keyboardAnswerRef.current = null;
    if (result.outcome === 'already_handled' && result.choice) {
      setLocalDecision({ ended: result.choice === yesLabel, at: new Date().toISOString() });
    }
  };

  return (
    <div
      data-end-topic-card=""
      className="flex w-full max-w-xl self-stretch flex-wrap items-center gap-x-3 gap-y-2.5 rounded-xl border border-edge bg-surface px-3.5 py-3 shadow-elevation-0"
    >
      <div className="flex min-w-0 flex-1 basis-52 items-center gap-3">
        <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-mint/15 text-mint-ink">
          <CircleCheck className="size-4" aria-hidden="true" />
        </div>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="text-[12px] text-muted">{t('todo.endTopic')}</span>
          {endTopic.why ? (
            <bdi data-end-topic-sentence="" className="text-[13px] font-semibold leading-snug text-foreground">
              {endTopic.why}
            </bdi>
          ) : null}
        </div>
      </div>
      {/* One right-hand box for both asked and decided states: reserves the exact two-button width
          and h-9 height so the wrap decision and card shape stay identical at the moment of tap. */}
      <div className="ml-auto inline-grid shrink-0 items-center">
        {isDecided ? (
          <>
            <div
              aria-hidden="true"
              className="pointer-events-none invisible col-start-1 row-start-1 flex h-9 select-none items-center gap-1.5"
            >
              <span className={clsx(buttonVariants({ size: 'sm' }))}>{yesLabel}</span>
              <span className={clsx(buttonVariants({ variant: 'ghost', size: 'sm' }))}>{noLabel}</span>
            </div>
            <span
              ref={statusRef}
              role="status"
              tabIndex={-1}
              data-end-topic-answer={decidedEnded ? 'end' : 'stay'}
              className="col-start-1 row-start-1 inline-flex h-9 items-center justify-end gap-1 whitespace-nowrap rounded text-xs text-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <span>{decidedEnded ? t('todo.ended') : t('todo.stays')}</span>
              {timeStamp ? <span className="tabular-nums">{timeStamp}</span> : null}
            </span>
          </>
        ) : (
          <div className="col-start-1 row-start-1 flex h-9 items-center gap-1.5">
            <Button
              ref={endBtnRef}
              type="button"
              size="sm"
              disabled={submitting || readOnly}
              data-end-topic="end"
              onClick={(event) => void decide('end', event.detail === 0)}
            >
              {yesLabel}
            </Button>
            <Button
              ref={stayBtnRef}
              type="button"
              variant="ghost"
              size="sm"
              disabled={submitting || readOnly}
              className="text-muted"
              data-end-topic="stay"
              onClick={(event) => void decide('stay', event.detail === 0)}
            >
              {noLabel}
            </Button>
          </div>
        )}
      </div>
    </div>
  );
}
