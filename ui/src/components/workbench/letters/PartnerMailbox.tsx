// The 「邮箱」 section on a partner's card in 通讯录 (`PartnerCardView.emailSlot`).
// Owner-only: renders nothing and makes zero requests unless `/api/session` carries `letters: true`.
import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Copy, Plus, Share2 } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { Skeleton, SkeletonShimmer } from '@/components/ui/skeleton';
import { CARD_BUTTON } from '@/components/workbench/contacts/contactsPrimitives';
import { PageSectionTitle } from '@/components/workbench/PageSectionTitle';
import { useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useIsMobile } from '@/lib/useIsMobile';
import { useLatestRef } from '@/lib/useLatestRef';
import { cn } from '@/lib/utils';

import {
  activeMailboxNames,
  addressHost,
  canReopenWithoutName,
  formatFullAddress,
  primaryMailboxName,
  recoverableMailboxNames,
} from './partnerMailboxApi';
import { AddressText } from './AddressText';
import { ShortAddressLine } from './ShortAddressLine';
import { AddNameSheet, CloseMailboxSheet, NameDetailSheet, OpenMailboxSheet } from './PartnerMailboxSheets';
import { notOpenedText, unreachedText } from './mailboxWaits';
import { useMountedRef } from './useLettersResource';
import { useCopyAddressFeedback, usePartnerMailbox } from './usePartnerMailbox';

export interface PartnerMailboxProps {
  /** Partner handle (e.g. `main`, `product`). */
  bot: string;
  /** Optional display name; falls back to `useBots()` and then `bot`. */
  partnerName?: string;
  /** Optional SPA navigator for settings links ("改名字", "去绑定"). */
  onNavigate?: (href: string) => void;
}

type ActiveSheet = { kind: 'open' } | { kind: 'add' } | { kind: 'detail'; name: string } | { kind: 'close' };

function PartnerMailboxBody({ bot, partnerName: explicitPartnerName, onNavigate }: PartnerMailboxProps) {
  const { t } = useTranslation();
  const sectionHeadingId = useId();
  const isMobile = useIsMobile();
  const isOwner = useInstanceAuthorization().capabilities.is_instance_owner;
  const { botForHandle, displayName } = useBots();
  const mailbox = usePartnerMailbox(bot);
  const copyFeedback = useCopyAddressFeedback();
  const mountedRef = useMountedRef();

  const [activeSheet, setActiveSheet] = useState<ActiveSheet | null>(null);
  const [reopening, setReopening] = useState(false);
  const [reopenError, setReopenError] = useState<{ message: string; fallback?: string; keep?: true } | null>(null);
  const [restoringName, setRestoringName] = useState<string | null>(null);
  const [restoreError, setRestoreError] = useState<{ message: string; fallback?: string } | null>(null);

  const addressNodeRefs = useRef<Map<string, HTMLSpanElement>>(new Map());
  const headingRef = useRef<HTMLDivElement | null>(null);
  const pendingFocusHeadingRef = useRef(false);

  const avibe = addressHost(mailbox.snapshot);
  const activeNames = useMemo(() => activeMailboxNames(mailbox.entry), [mailbox.entry]);
  const recoverableNames = useMemo(() => recoverableMailboxNames(mailbox.entry), [mailbox.entry]);
  // An address is shown only when it works: until avibe.bot knows it, it is no open mailbox.
  const opening = mailbox.registering && mailbox.entry?.open === true;
  // One that an earlier version has left like that does not open by itself any more. After a minute it says so, and why.
  const stuck = opening ? mailbox.snapshot?.waits : undefined;
  const isOpen = !opening && mailbox.entry?.open === true && activeNames.length > 0;

  // Clear transient card errors only when this partner's entry genuinely differs in content.
  const entrySignature = useMemo(() => JSON.stringify(mailbox.entry), [mailbox.entry]);
  const [prevEntrySignature, setPrevEntrySignature] = useState<string>(entrySignature);
  if (prevEntrySignature !== entrySignature) {
    setPrevEntrySignature(entrySignature);
    // Why it did not open stays until the next press: the entry changes with that very press, opened while he waited and taken back after.
    if (reopenError !== null && !reopenError.keep) setReopenError(null);
    if (restoreError !== null) setRestoreError(null);
  }

  const [prevIsOpen, setPrevIsOpen] = useState(isOpen);
  if (prevIsOpen !== isOpen) {
    setPrevIsOpen(isOpen);
    if (isOpen && reopenError !== null) setReopenError(null);
    if (!isOpen && activeSheet && activeSheet.kind !== 'open') setActiveSheet(null);
    else if (isOpen && activeSheet?.kind === 'open') setActiveSheet(null);
  }

  const detailName = activeSheet?.kind === 'detail' ? activeSheet.name : null;
  const selectedNameItem = useMemo(
    () => (detailName ? activeNames.find((item) => item.name === detailName) ?? null : null),
    [activeNames, detailName],
  );
  if (detailName !== null && selectedNameItem === null) setActiveSheet(null);

  const activeSheetRef = useLatestRef(activeSheet);
  const focusSectionHeading = useCallback(() => {
    const active = document.activeElement;
    if (activeSheetRef.current === null && (!active || active === document.body || !active.isConnected)) {
      headingRef.current?.focus();
      return;
    }
    pendingFocusHeadingRef.current = true;
  }, [activeSheetRef]);

  useEffect(() => {
    if (!pendingFocusHeadingRef.current || activeSheet !== null) return;
    pendingFocusHeadingRef.current = false;
    const active = document.activeElement;
    if (!active || active === document.body || !active.isConnected) headingRef.current?.focus();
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

  const handleSharePrimary = useCallback(
    async (address: string, nameKey: string) => {
      if (isMobile && typeof navigator !== 'undefined' && typeof navigator.share === 'function') {
        try {
          await navigator.share({ text: address });
          return;
        } catch (err) {
          if (err instanceof DOMException && err.name === 'AbortError') return;
        }
      }
      await copyFeedback.copy(address, '__share__', addressNodeRefs.current.get(nameKey) ?? null);
    },
    [copyFeedback, isMobile],
  );

  const visibleReopenError = reopenError
    ? reopenError.fallback && !mailbox.uncertainPending
      ? reopenError.fallback
      : reopenError.message
    : null;
  const visibleRestoreError = restoreError
    ? restoreError.fallback && !mailbox.uncertainPending
      ? restoreError.fallback
      : restoreError.message
    : null;

  const handleReopen = useCallback(async () => {
    if (reopening) return;
    setReopening(true);
    setReopenError(null);
    const result = await mailbox.reopenMailbox();
    if (!mountedRef.current) return;
    setReopening(false);
    if (result.ok) {
      focusSectionHeading();
    } else if (result.timedOut) {
      setReopenError({
        message: t('contacts.mailFriends.refusal.timedOut'),
        fallback: t('letters.mailbox.closed.reopenFailed'),
      });
    } else if (
      result.refusal.error === 'changed' ||
      (result.refusal.error === 'name_taken' && result.refusal.bot === bot)
    ) {
      setReopenError({ message: t('contacts.mailFriends.refusal.changed') });
    } else if (result.refusal.error === 'not_registered') {
      setReopenError({ message: notOpenedText(result.refusal.why, t), keep: true });
    } else if (result.refusal.error === 'not_paired') {
      setReopenError({ message: t('letters.mailbox.open.unpaired') });
    } else if (result.refusal.error === 'pair_again') {
      setReopenError({ message: t('letters.mailbox.open.pairAgain') });
    } else if (result.refusal.error === 'not_offered') {
      setReopenError({ message: t('letters.mailbox.open.notOffered') });
    } else {
      setReopenError({ message: t('letters.mailbox.closed.reopenFailed') });
    }
  }, [bot, focusSectionHeading, mailbox, mountedRef, reopening, t]);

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
      } else if (result.timedOut) {
        setRestoreError({
          message: t('contacts.mailFriends.refusal.timedOut'),
          fallback: t('letters.mailbox.card.restoreFailed'),
        });
      } else if (
        result.refusal.error === 'changed' ||
        (result.refusal.error === 'name_taken' && result.refusal.bot === bot)
      ) {
        setRestoreError({ message: t('contacts.mailFriends.refusal.changed') });
      } else {
        setRestoreError({ message: t('letters.mailbox.card.restoreFailed') });
      }
    },
    [bot, focusSectionHeading, mailbox, mountedRef, restoringName, t],
  );

  if (!mailbox.enabled || (mailbox.snapshot?.available === false && mailbox.snapshot.reason === 'not_offered')) return null;

  const heading = (
    <div id={sectionHeadingId} ref={headingRef} tabIndex={-1} className="rounded outline-none focus-visible:ring-2 focus-visible:ring-ring">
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
          <p data-mailbox-waits={stuck}>
            {stuck ? notOpenedText(stuck, t) : opening ? t('letters.mailbox.card.opening') : isPreviouslyClosed ? t('letters.mailbox.closed.body') : t('letters.mailbox.empty.body')}
          </p>
          {visibleReopenError ? <p role="alert" className="text-xs text-destructive-ink">{visibleReopenError}</p> : null}
          {opening && !reopening && (!stuck || stuck === 'other_computer') ? null : <Button
            type="button"
            variant="secondary"
            size="sm"
            className={cn(CARD_BUTTON, 'self-start')}
            disabled={reopening}
            onClick={() => (stuck || canDirectReopen ? void handleReopen() : setActiveSheet({ kind: 'open' }))}
          >
            {t(reopening ? 'letters.mailbox.open.submitting' : stuck ? 'letters.mailbox.open.tryAgain'
              : isPreviouslyClosed ? 'letters.mailbox.closed.reopenAction' : 'letters.mailbox.empty.openAction')}
          </Button>}
        </div>
        <OpenMailboxSheet
          open={activeSheet?.kind === 'open'}
          onOpenChange={(nextOpen) => { if (!nextOpen) setActiveSheet(null); }}
          bot={bot}
          partnerName={partnerName}
          snapshot={mailbox.snapshot}
          first={mailbox.isFirstMailbox}
          uncertainPending={mailbox.uncertainPending}
          resolveBotName={resolveBotName}
          suggestName={mailbox.suggestName}
          onSubmit={mailbox.openMailbox}
          onCompleted={focusSectionHeading}
          onNavigate={onNavigate}
          isOwner={isOwner}
        />
      </section>
    );
  }

  const primaryAddress = primary ? formatFullAddress(primary.name, avibe) : '';
  const liveText = copyFeedback.selectFallback
    ? t('letters.mailbox.card.selectToCopy')
    : copyFeedback.copiedKey
      ? t('letters.mailbox.card.addressCopied')
      : '';

  return (
    <section aria-labelledby={sectionHeadingId} className="flex flex-col gap-1.5">
      {heading}
      <div className="card-rows divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
        {activeNames.map((item) => {
          const fullAddress = formatFullAddress(item.name, avibe);
          const isCopied = copyFeedback.copiedKey === item.name;
          return (
            <div key={item.name}>
              <div className="flex items-center gap-2 pr-2">
                <button
                  type="button"
                  onClick={() => setActiveSheet({ kind: 'detail', name: item.name })}
                  className="flex min-w-0 flex-1 items-center rounded-tl-[inherit] px-3.5 py-2.5 text-left transition-colors hover:bg-surface-wash active:bg-surface-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                >
                  <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                    <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5">
                      <span
                        ref={(node) => {
                          if (node) addressNodeRefs.current.set(item.name, node);
                          else addressNodeRefs.current.delete(item.name);
                        }}
                        className="min-w-0 font-mono text-sm font-semibold text-foreground [overflow-wrap:anywhere]"
                      >
                        <AddressText value={fullAddress} />
                      </span>
                      {item.writes_from && activeNames.length > 1 ? <span className="shrink-0 text-xs text-muted">{t('letters.mailbox.card.writesFrom')}</span> : null}
                    </span>
                    {item.note ? <span className="break-words text-xs text-muted">{item.note}</span> : null}
                  </span>
                </button>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  className={cn('size-8 shrink-0 text-muted hover:text-foreground', isCopied && 'text-mint-ink')}
                  aria-label={isCopied ? t('letters.mailbox.card.copiedAddressAria', { address: fullAddress }) : t('letters.mailbox.card.copyAddressAria', { address: fullAddress })}
                  onClick={() => void copyFeedback.copy(fullAddress, item.name, addressNodeRefs.current.get(item.name) ?? null)}
                >
                  {isCopied ? <Check aria-hidden="true" className="size-4" /> : <Copy aria-hidden="true" className="size-4" />}
                </Button>
              </div>
              <ShortAddressLine address={fullAddress} feedback={copyFeedback} className="-mt-1 pb-1.5 pl-3.5 pr-2" />
            </div>
          );
        })}

        {recoverableNames.map((item) => {
          const fullAddress = formatFullAddress(item.name, avibe);
          return (
            <div key={`gone:${item.name}`} className="flex items-center gap-2 px-3.5 py-2.5">
              <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                <span className="min-w-0 font-mono text-sm font-semibold text-muted line-through [overflow-wrap:anywhere]"><AddressText value={fullAddress} /></span>
                <span className="text-xs text-muted">{t('letters.mailbox.card.deletedNote')}</span>
              </div>
              <Button type="button" variant="secondary" size="xs" className="shrink-0" disabled={restoringName !== null} onClick={() => void handleRestoreName(item.name)}>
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

      {mailbox.snapshot?.waits ? (
        <p data-mailbox-waits={mailbox.snapshot.waits} className="px-1 text-xs leading-relaxed text-foreground">
          {unreachedText(mailbox.snapshot.waits, t)}
        </p>
      ) : null}
      {visibleRestoreError ? <p role="alert" className="px-1 text-xs text-destructive-ink">{visibleRestoreError}</p> : null}
      <p className="px-1 pt-0.5 text-xs leading-relaxed text-muted">
        {t(
          mailbox.snapshot?.outside === 'open'
            ? 'letters.mailbox.card.outsideNote'
            : mailbox.snapshot?.strangers
              ? 'letters.mailbox.card.anyoneNote'
              : 'letters.mailbox.card.friendsOnlyNote',
        )}
      </p>
      {mailbox.snapshot?.outside === 'taken' ? (
        <p className="px-1 text-xs leading-relaxed text-muted">
          {t('letters.mailbox.card.takenNote', { avibe: mailbox.snapshot.avibe ?? '' })}
        </p>
      ) : null}
      <p role="status" aria-live="polite" className={copyFeedback.selectFallback ? 'px-1 text-xs text-muted' : 'sr-only'}>
        {liveText}
      </p>

      <div className="flex items-center gap-2 pt-1">
        {primary ? (
          <Button type="button" variant="secondary" size="sm" className={CARD_BUTTON} onClick={() => void handleSharePrimary(primaryAddress, primary.name)}>
            {copyFeedback.copiedKey === '__share__'
              ? <Check aria-hidden="true" className="size-4 text-mint-ink" />
              : <Share2 aria-hidden="true" className="size-4" />}
            <span>{copyFeedback.copiedKey === '__share__' ? t('letters.mailbox.card.addressCopied') : t('letters.mailbox.card.shareAddress')}</span>
          </Button>
        ) : null}
        <Button type="button" variant="ghost" size="sm" className={cn(CARD_BUTTON, 'ml-auto text-muted hover:text-foreground')} onClick={() => setActiveSheet({ kind: 'close' })}>
          {t('letters.mailbox.card.closeMailbox')}
        </Button>
      </div>

      <AddNameSheet
        open={activeSheet?.kind === 'add'}
        onOpenChange={(nextOpen) => { if (!nextOpen) setActiveSheet(null); }}
        bot={bot}
        partnerName={partnerName}
        snapshot={mailbox.snapshot}
        uncertainPending={mailbox.uncertainPending}
        resolveBotName={resolveBotName}
        onSubmit={mailbox.addName}
      />
      <NameDetailSheet
        open={activeSheet?.kind === 'detail' && selectedNameItem !== null}
        onOpenChange={(nextOpen) => { if (!nextOpen) setActiveSheet(null); }}
        avibe={avibe}
        item={selectedNameItem}
        activeCount={activeNames.length}
        outside={mailbox.snapshot?.outside === 'open'}
        uncertainPending={mailbox.uncertainPending}
        writesFromUncertain={mailbox.writesFromUncertain}
        onChangeName={mailbox.changeName}
        onDeleteName={mailbox.closeName}
        onRefresh={() => void mailbox.refresh()}
        onDeleted={focusSectionHeading}
      />
      <CloseMailboxSheet
        open={activeSheet?.kind === 'close'}
        onOpenChange={(nextOpen) => { if (!nextOpen) setActiveSheet(null); }}
        partnerName={partnerName}
        sentOpen={mailbox.entry?.sent_open}
        last={mailbox.isLastMailbox}
        outside={mailbox.snapshot?.outside === 'open'}
        uncertainPending={mailbox.uncertainPending}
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
