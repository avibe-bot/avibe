// Owner's correspondent check card (ui/design: mail/correspondent-check/*).
// Drawn in two surfaces — a Bot's chat and the Inbox pending requests list — from the shared
// MailChecksContext state so chat, composer bar, Inbox, and multiple windows always agree.
import { useId, type ReactNode } from 'react';
import { Loader2, MailCheck, MailQuestionMark, MailX } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { VaultRequestSessionLink } from '@/components/ui/vault-request-session-link';
import type { MailCheckAnswer, MailCheckCard } from '@/context/ApiContext';
import { useMailChecks, type MailCheckAnswerSnapshot, type MailCheckNoticeKind } from '@/context/MailChecksContext';
import { isMailCheckBlockRetentionExpired } from '@/lib/mailCheckPlacement';
import { pressBeganElsewhere } from '@/lib/pointerPressGuard';
import { cn } from '@/lib/utils';

const ADDR_SENTINEL = '\u0000MAIL_CHECK_ADDRESS\u0000';

const skins = {
  // The Vault request card of a chat (ui/design: vault/chat-requests/cards).
  chat: 'border-edge bg-surface px-3.5 py-3 shadow-elevation-0',
  // A row of the Inbox's pending requests (ui/design: inbox/approvals/*).
  inbox: 'border-gold/40 bg-gold/5 px-3.5 py-2.5 sm:px-4 sm:py-3',
};

const AddressText = ({ children }: { children: string }) => (
  <span className="break-all font-mono font-medium text-foreground">{children}</span>
);

function renderSentenceWithAddress(templateWithSentinel: string, address: string): ReactNode {
  const index = templateWithSentinel.indexOf(ADDR_SENTINEL);
  if (index < 0) return templateWithSentinel;
  return (
    <>
      {templateWithSentinel.slice(0, index)}
      <AddressText>{address}</AddressText>
      {templateWithSentinel.slice(index + ADDR_SENTINEL.length)}
    </>
  );
}

export interface MailCorrespondentCheckViewProps {
  check: MailCheckCard;
  surface?: 'chat' | 'inbox';
  busyAnswer?: MailCheckAnswer | null;
  notice?: MailCheckNoticeKind | null;
  nowMs?: number;
  onAnswer?: (snapshot: MailCheckAnswerSnapshot, choice: MailCheckAnswer) => void;
}

/**
 * Pure presentation of one correspondent check card. Captures the exact four fields on screen
 * (`instance_id`, `key_id`, `address`, `cause`) at click time so a card changing underneath the
 * user's finger cannot turn one click into an answer for the replacement question.
 */
export function MailCorrespondentCheckView({
  check,
  surface = 'chat',
  busyAnswer = null,
  notice = null,
  nowMs,
  onAnswer,
}: MailCorrespondentCheckViewProps) {
  const { t } = useTranslation();
  const titleId = useId();
  const bodyId = useId();
  const busy = busyAnswer !== null;
  const frame = cn('w-full rounded-xl border', skins[surface]);

  const questionId = `${check.instance_id}\0${check.key_id}\0${check.address}\0${check.cause}`;
  const pressTarget = (choice: MailCheckAnswer) => `${questionId}\0${choice}`;

  const submit = (event: { detail: number }, choice: MailCheckAnswer) => {
    if (busy || !onAnswer) return;
    if (pressBeganElsewhere(event, pressTarget(choice))) return;
    onAnswer(
      {
        instance_id: check.instance_id,
        key_id: check.key_id,
        address: check.address,
        cause: check.cause,
      },
      choice,
    );
  };

  if (check.state !== 'open') {
    const Icon = check.state === 'kept' ? MailCheck : MailX;
    const keptText =
      check.letters > 0
        ? t('mailCheck.kept', { count: check.letters })
        : t('mailCheck.keptZero');
    const showKeptLetters = check.letters > 0 && !isMailCheckBlockRetentionExpired(check.answered_at, nowMs);
    const blockedText = showKeptLetters
      ? t('mailCheck.blocked', { count: check.letters })
      : t('mailCheck.blockedZero');

    const settledSummary = check.state === 'kept' ? keptText : blockedText;

    return (
      <div
        role="region"
        aria-label={t('mailCheck.settledAria', { address: check.address, summary: settledSummary })}
        data-mail-check-state={check.state}
        className={cn(frame, 'flex flex-col gap-1 sm:flex-row sm:items-center sm:gap-3')}
      >
        <div className="flex min-w-0 flex-1 items-start gap-3 sm:items-center">
          <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-wash text-muted">
            <Icon className="size-4" aria-hidden="true" />
          </div>
          <div className="flex min-w-0 flex-1 flex-col gap-0.5">
            <span className="break-all font-mono text-sm font-semibold text-foreground sm:truncate">
              {check.address}
            </span>
            <span className="text-xs leading-relaxed text-muted">
              {check.state === 'kept' ? keptText : blockedText}
            </span>
          </div>
        </div>
        {check.state === 'blocked' ? (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            data-press-guard={pressTarget('allow_again')}
            disabled={busy}
            aria-busy={busyAnswer === 'allow_again'}
            aria-label={t('mailCheck.allowAgainAria', { address: check.address })}
            onClick={(event) => submit(event, 'allow_again')}
            className="-mr-1.5 shrink-0 self-end sm:mr-0 sm:self-center"
          >
            {busyAnswer === 'allow_again' ? <Loader2 className="size-3.5 animate-spin" aria-hidden="true" /> : null}
            {t('mailCheck.allowAgain')}
          </Button>
        ) : null}
      </div>
    );
  }

  const bodyKey = !check.can_confirm
    ? 'mailCheck.bodyReusedKey'
    : check.cause === 'moved'
      ? 'mailCheck.bodyMoved'
      : 'mailCheck.bodyKey';
  const bodyTemplate = t(bodyKey, { address: ADDR_SENTINEL });
  const waitingText =
    check.letters > 100
      ? t('mailCheck.waitingOver100')
      : check.letters > 0
        ? t('mailCheck.waiting', { count: check.letters })
        : undefined;

  return (
    <div
      role="region"
      aria-labelledby={titleId}
      aria-describedby={bodyId}
      data-mail-check-state="open"
      className={cn(frame, 'flex flex-col gap-2.5')}
    >
      {notice === 'changed' ? (
        <p role="alert" className="text-xs font-medium text-gold-ink">
          {t('mailCheck.changedNotice')}
        </p>
      ) : null}
      <div className="flex items-center gap-3">
        <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-gold/15 text-gold-ink">
          <MailQuestionMark className="size-4" aria-hidden="true" />
        </div>
        <span id={titleId} className="min-w-0 flex-1 text-sm font-semibold text-foreground">
          {t('mailCheck.title')}
        </span>
      </div>
      <p id={bodyId} className="text-sm leading-relaxed text-secondary-foreground sm:pl-12">
        {renderSentenceWithAddress(bodyTemplate, check.address)}
      </p>
      {notice === 'later' ? (
        <p role="alert" className="text-xs font-medium text-gold-ink sm:pl-12">
          {t('mailCheck.laterNotice')}
        </p>
      ) : null}
      <div className="flex flex-col gap-2.5 sm:flex-row sm:items-center sm:gap-4 sm:pl-12">
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-2 gap-y-1 text-sm text-foreground">
          {waitingText ? <span className="font-medium">{waitingText}</span> : null}
          {surface === 'inbox' && check.bot.session_id ? (
            <VaultRequestSessionLink
              session={{
                id: check.bot.session_id,
                label: check.bot.name || check.bot.handle,
                isWorkbench: true,
                isIdFallback: false,
              }}
              className="text-xs"
            />
          ) : null}
        </div>
        <div className={cn('shrink-0 gap-2', check.can_confirm ? 'grid grid-cols-2 sm:flex' : 'flex justify-end')}>
          {check.can_confirm ? (
            <Button
              type="button"
              variant="secondary"
              size="sm"
              data-press-guard={pressTarget('yes')}
              disabled={busy}
              aria-busy={busyAnswer === 'yes'}
              aria-label={t('mailCheck.yesAria', { address: check.address })}
              onClick={(event) => submit(event, 'yes')}
            >
              {busyAnswer === 'yes' ? <Loader2 className="size-3.5 animate-spin" aria-hidden="true" /> : null}
              {t('mailCheck.yes')}
            </Button>
          ) : null}
          <Button
            type="button"
            variant="secondary"
            size="sm"
            data-press-guard={pressTarget('no')}
            disabled={busy}
            aria-busy={busyAnswer === 'no'}
            aria-label={t('mailCheck.noAria', { address: check.address })}
            onClick={(event) => submit(event, 'no')}
          >
            {busyAnswer === 'no' ? <Loader2 className="size-3.5 animate-spin" aria-hidden="true" /> : null}
            {t('mailCheck.no')}
          </Button>
        </div>
      </div>
    </div>
  );
}

/** Connected card bound to the shared {@link MailChecksContext}. */
export function MailCorrespondentCheck({
  check,
  surface = 'chat',
  nowMs,
}: {
  check: MailCheckCard;
  surface?: 'chat' | 'inbox';
  nowMs?: number;
}) {
  const { pendingByInstance, noticeByInstance, answer } = useMailChecks();
  // Key on key_id + address + cause so if the question changes while a pointer or key is
  // held down on a button, the old button unmounts and cannot submit an answer for the next question.
  const questionKey = `${check.key_id}\0${check.address}\0${check.cause}`;
  return (
    <MailCorrespondentCheckView
      key={questionKey}
      check={check}
      surface={surface}
      busyAnswer={pendingByInstance[check.instance_id] ?? null}
      notice={noticeByInstance[check.instance_id] ?? null}
      nowMs={nowMs}
      onAnswer={(snapshot, choice) => {
        void answer(snapshot, choice);
      }}
    />
  );
}
