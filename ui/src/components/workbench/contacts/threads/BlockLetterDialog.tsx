// 「拉黑」 on a stranger's letter (ui/design: abilities/mail-threads/*-block*): it asks once, and the same question
// offers to report the letter to the Avibe team. Nothing is ticked for him, and reporting has no button of its own.
// The block goes first. Where only the report did not get through, trying again reports and nothing else: the same
// letter again is the same report.
import { useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { Checkbox } from '@/components/ui/checkbox';
import { ConfirmDialog } from '@/components/ui/confirm-dialog';
import { useToast } from '@/context/ToastContext';

import type { FriendsActionResult } from '../../letters/useFriends';
import { useMountedRef } from '../../letters/useLettersResource';
import { formatFriendsRefusal } from '../friendsModel';

/** `unsent`, `usedUp`: he is blocked already, and the report is not sent. Of `usedUp` there is no more today. */
export type BlockLetterStep = 'ask' | 'unsent' | 'usedUp';

/** Whom the block takes: one address, or the whole Avibe (`blocksWholeAvibe`). Never the name alone: a stranger
 *  chooses that himself, and may choose one of a friend. */
export type BlockedWho = { address: string } | { avibe: string };

export interface BlockLetterDialogViewProps {
  open: boolean;
  who: BlockedWho;
  step: BlockLetterStep;
  /** The box is ticked. */
  report: boolean;
  /** Why the block itself did not get through. */
  error?: string | null;
  onReport: (next: boolean) => void;
  onConfirm: () => void | Promise<void>;
  onClose: () => void;
}

export function BlockLetterDialogView({ open, who, step, report, error = null, onReport, onConfirm, onClose }: BlockLetterDialogViewProps) {
  const { t } = useTranslation();
  const labelId = useId();
  const sendsId = useId();
  const onOpenChange = (next: boolean) => {
    if (!next) onClose();
  };
  if (step === 'usedUp') {
    return (
      <ConfirmDialog
        open={open}
        onOpenChange={onOpenChange}
        title={t('contacts.mailFriends.strangers.blocking.usedUp')}
        description={t('contacts.mailFriends.strangers.blocking.usedUpWhy')}
        cancelLabel={t('common.close')}
      />
    );
  }
  if (step === 'unsent') {
    return (
      <ConfirmDialog
        open={open}
        onOpenChange={onOpenChange}
        onConfirm={onConfirm}
        title={t('contacts.mailFriends.strangers.blocking.unsent')}
        confirmLabel={t('contacts.mailFriends.strangers.blocking.tryAgain')}
        cancelLabel={t('common.close')}
      />
    );
  }
  return (
    <ConfirmDialog
      open={open}
      onOpenChange={onOpenChange}
      onConfirm={onConfirm}
      destructive
      title={
        'avibe' in who
          ? t('contacts.mailFriends.strangers.blocking.titleWhole', { avibe: who.avibe })
          : t('contacts.mailFriends.strangers.blocking.title', { who: who.address })
      }
      description={t('contacts.mailFriends.strangers.blocking.text')}
      confirmLabel={t(report ? 'contacts.mailFriends.strangers.blocking.andReport' : 'contacts.mailFriends.strangers.block')}
    >
      <button
        type="button"
        role="checkbox"
        aria-checked={report}
        aria-labelledby={labelId}
        aria-describedby={sendsId}
        onClick={() => onReport(!report)}
        className="-mx-2 flex min-w-0 items-start gap-3 rounded-lg px-2 py-2 text-left transition-colors hover:bg-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <Checkbox presentational checked={report} className="mt-px" />
        <span className="flex min-w-0 flex-1 flex-col gap-1">
          <span id={labelId} className="text-sm font-medium text-foreground">
            {t('contacts.mailFriends.strangers.blocking.report')}
          </span>
          <span id={sendsId} className="text-xs leading-relaxed text-muted">
            {t('contacts.mailFriends.strangers.blocking.reportSends')}
          </span>
        </span>
      </button>
      {error ? (
        <p role="alert" className="text-xs leading-relaxed text-destructive-ink">
          {error}
        </p>
      ) : null}
    </ConfirmDialog>
  );
}

export interface BlockLetterDialogProps {
  open: boolean;
  who: BlockedWho;
  /** The letter lies in Junk because he is blocked: also when the answer to the block was lost. */
  blocked: boolean;
  onBlock: () => Promise<FriendsActionResult<void>>;
  onReport: () => Promise<FriendsActionResult<void>>;
  /** `blocked`: the block stands, whatever became of the report. */
  onClose: (blocked: boolean) => void;
}

/** Mount one per question (`key`): what was ticked for one letter never stands ticked for another. */
export function BlockLetterDialog({ open, who, blocked, onBlock, onReport, onClose }: BlockLetterDialogProps) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const mounted = useMountedRef();
  const [report, setReport] = useState(false);
  const [step, setStep] = useState<BlockLetterStep>('ask');
  const [error, setError] = useState<string | null>(null);
  // Two taps before the page draws again are one answer, and one step back.
  const running = useRef(false);
  const closed = useRef(false);
  const close = (stands: boolean) => {
    if (closed.current) return;
    closed.current = true;
    onClose(stands);
  };

  const answer = async () => {
    if (step === 'ask' && !blocked) {
      setError(null);
      const done = await onBlock();
      if (!done.ok) {
        setError(formatFriendsRefusal(done.refusal, t, { context: 'block', timedOut: done.timedOut }));
        return;
      }
    }
    if (report) {
      const sent = await onReport();
      if (!sent.ok) {
        const usedUp = sent.refusal.error === 'limit';
        setStep(usedUp ? 'usedUp' : 'unsent');
        // He has left the page meanwhile: said all the same.
        if (!mounted.current) {
          showToast(
            usedUp
              ? `${t('contacts.mailFriends.strangers.blocking.usedUp')} ${t('contacts.mailFriends.strangers.blocking.usedUpWhy')}`
              : t('contacts.mailFriends.strangers.blocking.unsent'),
            'warning',
          );
        }
        return;
      }
    }
    showToast(t(report ? 'contacts.mailFriends.strangers.blocking.doneReported' : 'contacts.mailFriends.strangers.blocking.done'), 'success');
    if (mounted.current) close(true);
  };
  const confirm = async () => {
    if (running.current || closed.current) return;
    running.current = true;
    await answer().finally(() => { running.current = false; });
  };

  return (
    <BlockLetterDialogView
      open={open}
      who={who}
      step={step}
      report={report}
      error={blocked ? null : error}
      onReport={setReport}
      onConfirm={confirm}
      onClose={() => close(step !== 'ask')}
    />
  );
}
