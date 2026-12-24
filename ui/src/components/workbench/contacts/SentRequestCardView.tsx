// Pending outgoing friend request card (`spec-mailbox.md`: request-out 1-8).
import { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, ChevronLeft, Copy } from 'lucide-react';

import { Button } from '@/components/ui/button';
import type { LetterSentRequest } from '@/components/workbench/letters/friendsApi';
import type { FriendsActionResult } from '@/components/workbench/letters/useFriends';
import { useCopyAddressFeedback } from '@/components/workbench/letters/usePartnerMailbox';
import { cn } from '@/lib/utils';

import { ContactsGroup } from './contactsPrimitives';
import {
  formatFriendsRefusal,
  formatShortLocalDate,
  monogramInitial,
  resolveActorPartnerName,
} from './friendsModel';

export interface SentRequestCardViewProps {
  sent: LetterSentRequest | null;
  pending?: boolean;
  resolveBotName: (handle: string) => string;
  onWithdraw?: (id: string) => Promise<FriendsActionResult<void>>;
  onSendAgain?: (input: { id: string; confirmed?: boolean }) => Promise<FriendsActionResult<unknown>>;
  onBack?: () => void;
}

export function SentRequestCardView({
  sent,
  pending = false,
  resolveBotName,
  onWithdraw,
  onSendAgain,
  onBack,
}: SentRequestCardViewProps) {
  const { t, i18n } = useTranslation();
  const copyFeedback = useCopyAddressFeedback();
  const addressRef = useRef<HTMLSpanElement | null>(null);
  const [actionErrorState, setActionErrorState] = useState<{ id: string; message: string } | null>(null);
  const [confirmKeyChangedId, setConfirmKeyChangedId] = useState<string | null>(null);

  if (!sent) {
    return (
      <div className="flex w-full flex-col gap-5">
        {onBack ? <BackButton onBack={onBack} /> : null}
        <div className="rounded-xl border border-dashed border-border-strong px-4 py-5 text-sm leading-relaxed text-muted">
          {t('contacts.mailFriends.sent.notFound')}
        </div>
      </div>
    );
  }

  const displayName = sent.name?.trim() || sent.address;
  const monoTitle = !sent.name?.trim();
  const statusText =
    sent.state === 'no_answer'
      ? t('contacts.mailFriends.row.sentNoAnswer')
      : sent.state === 'held_back'
        ? t('contacts.mailFriends.row.sentHeldBack')
        : t('contacts.mailFriends.row.sentWaiting');

  const sentDate = formatShortLocalDate(sent.at, i18n.language) ?? sent.at;
  const byText =
    sent.by.kind === 'bot' && sent.by.bot
      ? t('contacts.mailFriends.sent.byBot', { bot: resolveActorPartnerName(sent.by, resolveBotName) })
      : t('contacts.mailFriends.sent.byOwner');
  const noteTrimmed = sent.note.trim();
  const requestSummary = noteTrimmed
    ? t('contacts.mailFriends.sent.summaryWithNote', { when: sentDate, by: byText, note: noteTrimmed })
    : t('contacts.mailFriends.sent.summaryPlain', { when: sentDate, by: byText });

  const isCopied = copyFeedback.copiedKey === sent.id;

  const actionError = actionErrorState?.id === sent.id ? actionErrorState.message : null;
  const confirmKeyChanged = confirmKeyChangedId === sent.id && sent.state === 'no_answer';

  const handleWithdraw = async () => {
    if (!onWithdraw || pending) return;
    const targetId = sent.id;
    setActionErrorState(null);
    setConfirmKeyChangedId(null);
    const res = await onWithdraw(targetId);
    if (!res.ok) {
      setActionErrorState({ id: targetId, message: formatFriendsRefusal(res.refusal, t, i18n.language) });
    }
  };

  const handleSendAgain = async (confirmed = false) => {
    if (!onSendAgain || pending) return;
    const targetId = sent.id;
    setActionErrorState(null);
    const res = await onSendAgain({ id: targetId, ...(confirmed ? { confirmed: true } : {}) });
    if (res.ok) {
      setConfirmKeyChangedId((cur) => (cur === targetId ? null : cur));
      return;
    }
    if (res.refusal.error === 'confirm') {
      setConfirmKeyChangedId(targetId);
      return;
    }
    setActionErrorState({ id: targetId, message: formatFriendsRefusal(res.refusal, t, i18n.language) });
  };

  return (
    <div className="flex w-full flex-col gap-5">
      {onBack ? <BackButton onBack={onBack} /> : null}

      <div className="flex items-center gap-3.5">
        <span
          aria-hidden="true"
          className="grid size-14 shrink-0 place-items-center rounded-full bg-field text-2xl font-semibold text-muted"
        >
          {monogramInitial(displayName)}
        </span>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <h2
            className={cn(
              'truncate font-bold leading-tight text-foreground',
              monoTitle ? 'font-mono text-lg' : 'text-xl',
            )}
          >
            {displayName}
          </h2>
          <span
            className={cn(
              'text-sm',
              sent.state === 'held_back' ? 'text-destructive-ink' : 'text-muted',
            )}
          >
            {statusText}
          </span>
        </div>
      </div>

      <ContactsGroup>
        <div className="flex items-center gap-3 px-3.5 py-2.5">
          <span className="w-20 shrink-0 text-xs text-muted">
            {t('contacts.mailFriends.card.addressLabel')}
          </span>
          <span
            ref={addressRef}
            className="min-w-0 flex-1 break-all font-mono text-sm leading-relaxed text-foreground"
          >
            {sent.address}
          </span>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className={cn('size-8 shrink-0 text-muted hover:text-foreground', isCopied && 'text-mint-ink')}
            aria-label={
              isCopied
                ? t('letters.mailbox.card.copiedAddressAria', { address: sent.address })
                : t('letters.mailbox.card.copyAddressAria', { address: sent.address })
            }
            onClick={() => void copyFeedback.copy(sent.address, sent.id, addressRef.current)}
          >
            {isCopied ? <Check aria-hidden="true" className="size-4" /> : <Copy aria-hidden="true" className="size-4" />}
          </Button>
        </div>

        <div className="flex items-start gap-3 px-3.5 py-2.5">
          <span className="w-20 shrink-0 pt-0.5 text-xs text-muted">
            {t('contacts.mailFriends.sent.requestLabel')}
          </span>
          <span className="min-w-0 flex-1 break-words text-sm leading-relaxed text-foreground">
            {requestSummary}
          </span>
        </div>
      </ContactsGroup>

      {sent.state === 'waiting' ? (
        <p className="px-1 text-sm leading-relaxed text-foreground">
          {t('contacts.mailFriends.sent.waitingNote')}
        </p>
      ) : sent.state === 'held_back' ? (
        <p className="px-1 text-sm leading-relaxed text-destructive-ink">
          {t('contacts.mailFriends.sent.heldBackNote')}
        </p>
      ) : null}

      {confirmKeyChanged ? (
        <div className="flex flex-col gap-2.5 rounded-xl border border-gold/40 bg-surface px-4 py-3.5 shadow-elevation-0">
          <p className="text-xs leading-relaxed text-gold-ink">
            {t('contacts.mailFriends.requests.confirmKeyChanged')}
          </p>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              variant="brand"
              size="xs"
              disabled={pending}
              onClick={() => void handleSendAgain(true)}
            >
              {t('contacts.mailFriends.requests.confirmSend')}
            </Button>
            <Button
              type="button"
              variant="secondary"
              size="xs"
              disabled={pending}
              onClick={() => setConfirmKeyChangedId(null)}
            >
              {t('common.cancel')}
            </Button>
          </div>
        </div>
      ) : null}

      <div className="flex flex-wrap gap-2">
        {sent.state === 'no_answer' && onSendAgain ? (
          <Button
            type="button"
            variant="brand"
            size="sm"
            disabled={pending}
            onClick={() => void handleSendAgain(false)}
          >
            {pending ? t('contacts.mailFriends.sent.sendingAgain') : t('contacts.mailFriends.sent.sendAgain')}
          </Button>
        ) : null}
        {onWithdraw ? (
          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={pending}
            onClick={() => void handleWithdraw()}
          >
            {pending ? t('contacts.mailFriends.sent.withdrawing') : t('contacts.mailFriends.sent.withdraw')}
          </Button>
        ) : null}
      </div>

      {actionError ? (
        <p role="alert" className="px-1 text-xs leading-relaxed text-destructive-ink">
          {actionError}
        </p>
      ) : null}
    </div>
  );
}

function BackButton({ onBack }: { onBack: () => void }) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      onClick={onBack}
      className="-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground"
    >
      <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
      <span>{t('contacts.title')}</span>
    </button>
  );
}
