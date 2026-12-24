// The 「邮箱」 section on a partner's card in 通讯录 (`PartnerCardView.emailSlot`).
// Owner-only: strictly hidden (renders nothing and makes zero requests) unless
// `/api/session` carries `letters: true` for the owner.
import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Copy, Plus, Share2 } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { Skeleton, SkeletonShimmer } from '@/components/ui/skeleton';
import { PageSectionTitle } from '@/components/workbench/PageSectionTitle';
import { useBots } from '@/context/BotsContext';
import { useIsMobile } from '@/lib/useIsMobile';
import { cn, copyTextToClipboard } from '@/lib/utils';

import {
  activeMailboxNames,
  canReopenWithoutName,
  formatFullAddress,
  primaryMailboxName,
  recoverableMailboxNames,
  selectElementText,
} from './partnerMailboxApi';
import {
  AddNameSheet,
  CloseMailboxSheet,
  NameDetailSheet,
  OpenMailboxSheet,
} from './PartnerMailboxSheets';
import { usePartnerMailbox } from './usePartnerMailbox';

const COPY_FEEDBACK_MS = 2000;

export interface PartnerMailboxProps {
  /** Partner handle (e.g. `main`, `product`). */
  bot: string;
  /** Optional display name; falls back to `useBots()` and then `bot`. */
  partnerName?: string;
  /** Optional SPA navigator for settings links ("改名字", "去配对"). */
  onNavigate?: (href: string) => void;
}

type ActiveSheet =
  | { kind: 'open' }
  | { kind: 'add' }
  | { kind: 'detail'; name: string }
  | { kind: 'close' };

function PartnerMailboxBody({
  bot,
  partnerName: explicitPartnerName,
  onNavigate,
}: PartnerMailboxProps) {
  const { t } = useTranslation();
  const sectionHeadingId = useId();
  const isMobile = useIsMobile();
  const { botForHandle, displayName } = useBots();

  const mailbox = usePartnerMailbox(bot);

  const [activeSheet, setActiveSheet] = useState<ActiveSheet | null>(null);
  const [reopening, setReopening] = useState(false);
  const [reopenError, setReopenError] = useState<string | null>(null);
  const [restoringName, setRestoringName] = useState<string | null>(null);
  const [restoreError, setRestoreError] = useState<string | null>(null);

  // Per-row copy feedback (2s checkmark) + always-mounted live region (sr-only for
  // ordinary copies so the card never jumps; visible only for manual-select fallback).
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [liveNotice, setLiveNotice] = useState<{ text: string; visible: boolean } | null>(null);
  const copyTimerRef = useRef<number | null>(null);
  const addressNodeRefs = useRef<Map<string, HTMLSpanElement>>(new Map());
  const headingRef = useRef<HTMLDivElement | null>(null);
  const pendingFocusHeadingRef = useRef(false);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  const avibe = mailbox.snapshot?.avibe ?? null;
  const activeNames = useMemo(() => activeMailboxNames(mailbox.entry), [mailbox.entry]);
  const recoverableNames = useMemo(() => recoverableMailboxNames(mailbox.entry), [mailbox.entry]);
  const isOpen = mailbox.entry?.open === true && activeNames.length > 0;

  // Clear transient card errors only when this partner's entry actually differs in
  // content (not merely because a re-read allocated a new object for the same entry).
  const entrySignature = useMemo(() => JSON.stringify(mailbox.entry), [mailbox.entry]);
  const [prevEntrySignature, setPrevEntrySignature] = useState<string>(entrySignature);
  if (prevEntrySignature !== entrySignature) {
    setPrevEntrySignature(entrySignature);
    if (reopenError !== null) setReopenError(null);
    if (restoreError !== null) setRestoreError(null);
  }

  const [prevIsOpen, setPrevIsOpen] = useState(isOpen);
  if (prevIsOpen !== isOpen) {
    setPrevIsOpen(isOpen);
    if (!isOpen && activeSheet && activeSheet.kind !== 'open') {
      setActiveSheet(null);
    } else if (isOpen && activeSheet?.kind === 'open') {
      setActiveSheet(null);
    }
  }

  const detailName = activeSheet?.kind === 'detail' ? activeSheet.name : null;
  const selectedNameItem = useMemo(
    () => (detailName ? activeNames.find((item) => item.name === detailName) ?? null : null),
    [activeNames, detailName],
  );
  if (detailName !== null && selectedNameItem === null) {
    setActiveSheet(null);
  }

  const focusSectionHeading = useCallback(() => {
    pendingFocusHeadingRef.current = true;
  }, []);

  // After a state transition removes the button that opened a sheet or triggered an
  // inline action (open, close, reopen, restore, delete), keep keyboard/SR focus on
  // the section heading rather than dropping it onto `document.body`.
  useEffect(() => {
    if (!pendingFocusHeadingRef.current || activeSheet !== null) return;
    pendingFocusHeadingRef.current = false;
    const active = document.activeElement;
    if (!active || active === document.body || !active.isConnected) {
      headingRef.current?.focus();
    }
  });

  const resolveBotName = useCallback(
    (handle: string): string => {
      if (handle === bot && explicitPartnerName) return explicitPartnerName;
      const found = botForHandle(handle);
      return found ? displayName(found) : handle;
    },
    [bot, botForHandle, displayName, explicitPartnerName],
  );

  const partnerName = resolveBotName(bot);

  const scheduleFeedbackClear = useCallback((clearNotice = false) => {
    if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    copyTimerRef.current = window.setTimeout(() => {
      if (!mountedRef.current) return;
      setCopiedKey(null);
      if (clearNotice) setLiveNotice(null);
      copyTimerRef.current = null;
    }, COPY_FEEDBACK_MS);
  }, []);

  const copyAddress = useCallback(
    async (address: string, feedbackKey: string, fallbackNameKey: string) => {
      const ok = await copyTextToClipboard(address);
      if (!mountedRef.current) return;
      if (ok) {
        setCopiedKey(feedbackKey);
        setLiveNotice({ text: t('letters.mailbox.card.addressCopied'), visible: false });
        scheduleFeedbackClear(true);
        return;
      }
      selectElementText(addressNodeRefs.current.get(fallbackNameKey) ?? null);
      setCopiedKey(null);
      setLiveNotice({ text: t('letters.mailbox.card.selectToCopy'), visible: true });
    },
    [scheduleFeedbackClear, t],
  );

  const handleSharePrimary = useCallback(
    async (address: string, nameKey: string) => {
      if (isMobile && typeof navigator !== 'undefined' && typeof navigator.share === 'function') {
        try {
          await navigator.share({ text: address });
          return;
        } catch (err) {
          if (err instanceof DOMException && err.name === 'AbortError') {
            return;
          }
          // Fall back to copying if Web Share fails unexpectedly.
        }
      }
      await copyAddress(address, '__share__', nameKey);
    },
    [copyAddress, isMobile],
  );

  const handleReopen = useCallback(async () => {
    if (reopening) return;
    setReopening(true);
    setReopenError(null);
    const result = await mailbox.reopenMailbox();
    if (!mountedRef.current) return;
    setReopening(false);
    if (result.ok) {
      focusSectionHeading();
    } else if (result.refusal.error === 'allow') {
      setReopenError(t('letters.mailbox.open.allowKeychain'));
    } else if (result.refusal.error === 'not_paired') {
      setReopenError(t('letters.mailbox.open.unpaired'));
    } else if (result.refusal.error === 'pair_again') {
      setReopenError(t('letters.mailbox.open.pairAgain'));
    } else if (result.refusal.error === 'not_offered') {
      setReopenError(t('letters.mailbox.open.notOffered'));
    } else {
      setReopenError(t('letters.mailbox.closed.reopenFailed'));
    }
  }, [focusSectionHeading, mailbox, reopening, t]);

  const handleRestoreName = useCallback(
    async (name: string) => {
      if (restoringName !== null) return;
      setRestoringName(name);
      setRestoreError(null);
      const result = await mailbox.restoreName(name);
      if (!mountedRef.current) return;
      setRestoringName(null);
      if (result.ok) {
        focusSectionHeading();
      } else {
        setRestoreError(t('letters.mailbox.card.restoreFailed'));
      }
    },
    [focusSectionHeading, mailbox, restoringName, t],
  );

  if (!mailbox.enabled) {
    return null;
  }

  const heading = (
    <div
      id={sectionHeadingId}
      ref={headingRef}
      tabIndex={-1}
      className="rounded outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <PageSectionTitle title={t('letters.mailbox.sectionTitle')} />
    </div>
  );

  if (mailbox.loading && mailbox.snapshot === null) {
    return (
      <section aria-labelledby={sectionHeadingId} className="flex flex-col gap-1.5">
        {heading}
        <SkeletonShimmer label={t('common.loading')}>
          <div className="flex flex-col gap-2.5 rounded-xl border border-edge bg-surface px-4 py-4 shadow-elevation-0">
            <Skeleton className="h-4 w-[76%] rounded" />
            <Skeleton className="h-3.5 w-[52%] rounded" />
          </div>
        </SkeletonShimmer>
      </section>
    );
  }

  if (mailbox.loadError && mailbox.snapshot === null) {
    return (
      <section aria-labelledby={sectionHeadingId} className="flex flex-col gap-1.5">
        {heading}
        <div className="flex items-center justify-between gap-3 rounded-xl border border-dashed border-border-strong px-4 py-3.5 text-sm text-muted">
          <span>{t('letters.mailbox.card.loadFailed')}</span>
          <Button type="button" variant="secondary" size="xs" onClick={() => void mailbox.refresh()}>
            {t('letters.mailbox.card.retry')}
          </Button>
        </div>
      </section>
    );
  }

  const isPreviouslyClosed = mailbox.entry !== null && !mailbox.entry.open && mailbox.entry.names.length > 0;
  const canDirectReopen = canReopenWithoutName(mailbox.entry);
  const primary = primaryMailboxName(mailbox.entry);

  if (!isOpen) {
    return (
      <section aria-labelledby={sectionHeadingId} className="flex flex-col gap-1.5">
        {heading}
        <div className="flex flex-col gap-3 rounded-xl border border-dashed border-border-strong px-4 py-4 text-sm leading-relaxed text-muted">
          <p>
            {isPreviouslyClosed
              ? t('letters.mailbox.closed.body')
              : t('letters.mailbox.empty.body')}
          </p>
          {reopenError ? (
            <p role="alert" className="text-xs text-destructive-ink">
              {reopenError}
            </p>
          ) : null}
          {canDirectReopen ? (
            <Button
              type="button"
              variant="secondary"
              size="sm"
              className="self-start"
              disabled={reopening}
              onClick={() => void handleReopen()}
            >
              {t('letters.mailbox.closed.reopenAction')}
            </Button>
          ) : (
            <Button
              type="button"
              variant="secondary"
              size="sm"
              className="self-start"
              onClick={() => setActiveSheet({ kind: 'open' })}
            >
              {isPreviouslyClosed
                ? t('letters.mailbox.closed.reopenAction')
                : t('letters.mailbox.empty.openAction')}
            </Button>
          )}
        </div>

        <OpenMailboxSheet
          open={activeSheet?.kind === 'open'}
          onOpenChange={(nextOpen) => {
            if (!nextOpen) setActiveSheet(null);
          }}
          bot={bot}
          partnerName={partnerName}
          snapshot={mailbox.snapshot}
          first={mailbox.isFirstMailbox}
          resolveBotName={resolveBotName}
          suggestName={mailbox.suggestName}
          onSubmit={mailbox.openMailbox}
          onCompleted={focusSectionHeading}
          onNavigate={onNavigate}
        />
      </section>
    );
  }

  const primaryAddress = primary ? formatFullAddress(primary.name, avibe) : '';

  return (
    <section aria-labelledby={sectionHeadingId} className="flex flex-col gap-1.5">
      {heading}

      <div className="divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
        {activeNames.map((item) => {
          const fullAddress = formatFullAddress(item.name, avibe);
          const isCopied = copiedKey === item.name;

          return (
            <div key={item.name} className="flex items-center gap-2 pr-2">
              <button
                type="button"
                onClick={() => setActiveSheet({ kind: 'detail', name: item.name })}
                className="flex min-w-0 flex-1 items-center px-3.5 py-2.5 text-left transition-colors hover:bg-surface-wash active:bg-surface-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
              >
                <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                  <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5">
                    <span
                      ref={(node) => {
                        if (node) addressNodeRefs.current.set(item.name, node);
                        else addressNodeRefs.current.delete(item.name);
                      }}
                      className="min-w-0 break-all font-mono text-sm font-semibold text-foreground"
                    >
                      {fullAddress}
                    </span>
                    {item.writes_from ? (
                      <span className="shrink-0 text-xs text-muted">
                        {t('letters.mailbox.card.writesFrom')}
                      </span>
                    ) : null}
                    {mailbox.registering ? (
                      <span className="shrink-0 text-xs text-muted">
                        {t('letters.mailbox.card.registering')}
                      </span>
                    ) : null}
                  </span>
                  {item.note ? (
                    <span className="break-words text-xs text-muted">{item.note}</span>
                  ) : null}
                </span>
              </button>

              <Button
                type="button"
                variant="ghost"
                size="icon"
                className={cn('size-8 shrink-0 text-muted hover:text-foreground', isCopied && 'text-mint-ink')}
                aria-label={
                  isCopied
                    ? t('letters.mailbox.card.copiedAddressAria', { address: fullAddress })
                    : t('letters.mailbox.card.copyAddressAria', { address: fullAddress })
                }
                onClick={() => void copyAddress(fullAddress, item.name, item.name)}
              >
                {isCopied ? <Check aria-hidden="true" className="size-4" /> : <Copy aria-hidden="true" className="size-4" />}
              </Button>
            </div>
          );
        })}

        {recoverableNames.map((item) => {
          const fullAddress = formatFullAddress(item.name, avibe);
          return (
            <div key={`gone:${item.name}`} className="flex items-center gap-2 px-3.5 py-2.5">
              <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                <span className="min-w-0 break-all font-mono text-sm font-semibold text-muted line-through">
                  {fullAddress}
                </span>
                <span className="text-xs text-muted">
                  {t('letters.mailbox.card.deletedNote')}
                </span>
              </div>
              <Button
                type="button"
                variant="secondary"
                size="xs"
                className="shrink-0"
                disabled={restoringName !== null}
                onClick={() => void handleRestoreName(item.name)}
              >
                {t('letters.mailbox.card.restore')}
              </Button>
            </div>
          );
        })}

        <button
          type="button"
          onClick={() => setActiveSheet({ kind: 'add' })}
          className="flex min-h-11 w-full items-center gap-2 px-3.5 py-2.5 text-left text-sm text-muted transition-colors hover:bg-surface-wash hover:text-foreground active:bg-surface-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
        >
          <Plus aria-hidden="true" className="size-4 shrink-0" />
          <span>{t('letters.mailbox.card.addName')}</span>
        </button>
      </div>

      {restoreError ? (
        <p role="alert" className="px-1 text-xs text-destructive-ink">
          {restoreError}
        </p>
      ) : null}

      <p className="px-1 pt-0.5 text-xs leading-relaxed text-muted">
        {t('letters.mailbox.card.friendsOnlyNote')}
      </p>

      <p
        role="status"
        aria-live="polite"
        className={liveNotice?.visible ? 'px-1 text-xs text-muted' : 'sr-only'}
      >
        {liveNotice?.text ?? ''}
      </p>

      <div className="flex items-center gap-2 pt-1">
        {primary ? (
          <Button
            type="button"
            variant="secondary"
            size="sm"
            onClick={() => void handleSharePrimary(primaryAddress, primary.name)}
          >
            {copiedKey === '__share__' ? (
              <Check aria-hidden="true" className="size-4 text-mint-ink" />
            ) : (
              <Share2 aria-hidden="true" className="size-4" />
            )}
            <span>
              {copiedKey === '__share__'
                ? t('letters.mailbox.card.addressCopied')
                : t('letters.mailbox.card.shareAddress')}
            </span>
          </Button>
        ) : null}

        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="ml-auto text-muted hover:text-foreground"
          onClick={() => setActiveSheet({ kind: 'close' })}
        >
          {t('letters.mailbox.card.closeMailbox')}
        </Button>
      </div>

      <AddNameSheet
        open={activeSheet?.kind === 'add'}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) setActiveSheet(null);
        }}
        bot={bot}
        partnerName={partnerName}
        snapshot={mailbox.snapshot}
        resolveBotName={resolveBotName}
        onSubmit={mailbox.addName}
      />
      <NameDetailSheet
        open={activeSheet?.kind === 'detail' && selectedNameItem !== null}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) setActiveSheet(null);
        }}
        avibe={avibe}
        item={selectedNameItem}
        activeCount={activeNames.length}
        onChangeName={mailbox.changeName}
        onDeleteName={mailbox.closeName}
        onDeleted={focusSectionHeading}
      />
      <CloseMailboxSheet
        open={activeSheet?.kind === 'close'}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) setActiveSheet(null);
        }}
        partnerName={partnerName}
        sentOpen={mailbox.entry?.sent_open}
        last={mailbox.isLastMailbox}
        onConfirm={mailbox.closeMailbox}
        onCompleted={focusSectionHeading}
      />
    </section>
  );
}

/** Keyed by `bot` so switching partner cards resets transient sheets/feedback with zero effects. */
export function PartnerMailbox(props: PartnerMailboxProps) {
  return <PartnerMailboxBody key={props.bot} {...props} />;
}
