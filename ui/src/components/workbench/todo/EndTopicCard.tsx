// Card for a partner's proposal to end a topic (`content.end_topic`).
// Belongs to the family of in-chat request cards (`VaultRequestCard` shell): mint tinted mark,
// question title, partner's one-sentence summary (`why`), and two buttons (`quick_replies[0|1]`).
// Neither button starts a Turn or draws a user bubble; decided, the card stays as what happened.
// ui/design: todo/ending/*
import { useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { CircleCheck } from 'lucide-react';

import type { EndTopicContent, WorkbenchMessage } from '../../../context/ApiContext';
import { Button } from '../../ui/button';
import { endTopicChoices } from './endTopic';
import { useTodosContext } from './TodosContext';

function formatHour(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  return `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`;
}

export function EndTopicCard({
  message,
  endTopic,
  readOnly,
}: {
  message: WorkbenchMessage;
  endTopic: EndTopicContent;
  readOnly: boolean;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  const { answerEnding } = useTodosContext();
  const [submitting, setSubmitting] = useState(false);
  // Local settled fallback while waiting for `message.updated` after 200 or 409 already_handled.
  const [localDecision, setLocalDecision] = useState<{ ended: boolean; at: string } | null>(null);

  const choices = endTopicChoices(message.content);
  const yesLabel = choices?.[0] ?? t('todo.end');
  const noLabel = choices?.[1] ?? t('todo.stay');

  const decidedEnded = typeof endTopic.ended === 'boolean' ? endTopic.ended : localDecision?.ended;
  const decidedAt = endTopic.at ?? localDecision?.at;
  const isDecided = typeof decidedEnded === 'boolean';
  const timeStamp = decidedAt ? formatHour(decidedAt) : '';

  const decide = async (answer: 'end' | 'stay') => {
    if (submitting || readOnly || !message.session_id) return;
    const choice = answer === 'end' ? yesLabel : noLabel;
    setSubmitting(true);
    setLocalDecision({ ended: answer === 'end', at: new Date().toISOString() });
    const result = await answerEnding({
      sessionId: message.session_id,
      messageId: message.id,
      answer,
      choice,
      onEnded: () => {
        window.setTimeout(() => {
          if (location.key !== 'default') navigate(-1);
          else navigate('/inbox');
        }, 350);
      },
    });
    setSubmitting(false);
    if (!result) {
      setLocalDecision(null);
      return;
    }
    if (result.outcome === 'already_handled' && result.choice) {
      setLocalDecision({ ended: result.choice === yesLabel, at: new Date().toISOString() });
    }
  };

  return (
    <div
      data-end-topic-card=""
      className="flex w-full max-w-xl flex-wrap items-center gap-x-3 gap-y-2.5 rounded-xl border border-edge bg-surface px-3.5 py-3 shadow-elevation-0"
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
      {isDecided ? (
        <span
          role="status"
          data-end-topic-answer={decidedEnded ? 'end' : 'stay'}
          className="ml-auto inline-flex shrink-0 items-center gap-1 text-xs text-muted"
        >
          <span>{decidedEnded ? t('todo.ended') : t('todo.stays')}</span>
          {timeStamp ? <span className="tabular-nums">{timeStamp}</span> : null}
        </span>
      ) : (
        <div className="ml-auto flex shrink-0 items-center gap-1.5">
          <Button
            type="button"
            size="sm"
            disabled={submitting || readOnly}
            data-end-topic="end"
            onClick={() => void decide('end')}
          >
            {yesLabel}
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={submitting || readOnly}
            className="text-muted"
            data-end-topic="stay"
            onClick={() => void decide('stay')}
          >
            {noLabel}
          </Button>
        </div>
      )}
    </div>
  );
}
