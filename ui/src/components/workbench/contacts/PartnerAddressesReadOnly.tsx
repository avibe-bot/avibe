// Read-only 「邮箱」 section for managers and viewers (`pages-api.md`: "Addresses for managers
// and viewers"; scenes `mailbox-card` 1-3, `mailbox-who` 2). Driven strictly by
// `GET /api/bots/<handle>/card`'s `addresses` field—zero `/api/mail/*` requests, zero mutating controls.
import { useCallback, useId, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Copy, Share2 } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { PageSectionTitle } from '@/components/workbench/PageSectionTitle';
import { AddressText } from '@/components/workbench/letters/AddressText';
import { ShortAddressLine } from '@/components/workbench/letters/ShortAddressLine';
import { useCopyAddressFeedback } from '@/components/workbench/letters/usePartnerMailbox';
import type { BotCardAddress } from '@/lib/apiClient/types';
import { useIsMobile } from '@/lib/useIsMobile';
import { cn } from '@/lib/utils';
import { CARD_BUTTON } from './contactsPrimitives';

export interface PartnerAddressesReadOnlyProps {
  addresses: readonly BotCardAddress[];
}

export function PartnerAddressesReadOnly({ addresses }: PartnerAddressesReadOnlyProps) {
  const { t } = useTranslation();
  const headingId = useId();
  const isMobile = useIsMobile();
  const copyFeedback = useCopyAddressFeedback();
  const addressNodeRefs = useRef<Map<string, HTMLSpanElement>>(new Map());

  const primary = addresses.find((item) => item.writes_from) ?? addresses[0] ?? null;

  const handleSharePrimary = useCallback(
    async (address: string) => {
      if (isMobile && typeof navigator !== 'undefined' && typeof navigator.share === 'function') {
        try {
          await navigator.share({ text: address });
          return;
        } catch (err) {
          if (err instanceof DOMException && err.name === 'AbortError') return;
        }
      }
      await copyFeedback.copy(address, '__share__', addressNodeRefs.current.get(address) ?? null);
    },
    [copyFeedback, isMobile],
  );

  if (addresses.length === 0) return null;

  const liveText = copyFeedback.selectFallback
    ? t('letters.mailbox.card.selectToCopy')
    : copyFeedback.copiedKey
      ? t('letters.mailbox.card.addressCopied')
      : '';

  return (
    <section aria-labelledby={headingId} data-readonly-mailbox="" className="flex flex-col gap-1.5">
      <div id={headingId}>
        <PageSectionTitle title={t('letters.mailbox.sectionTitle')} />
      </div>

      <div className="card-rows divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
        {addresses.map((item) => {
          const isCopied = copyFeedback.copiedKey === item.address;
          return (
            <div key={item.address}>
              <div className="flex items-center gap-2 px-3.5 py-2.5 pr-2">
                <span className="flex min-w-0 flex-1 flex-wrap items-center gap-x-2 gap-y-0.5">
                  <span
                    ref={(node) => {
                      if (node) addressNodeRefs.current.set(item.address, node);
                      else addressNodeRefs.current.delete(item.address);
                    }}
                    className="min-w-0 font-mono text-sm font-semibold text-foreground [overflow-wrap:anywhere]"
                  >
                    <AddressText value={item.address} />
                  </span>
                  {item.writes_from && addresses.length > 1 ? (
                    <span className="shrink-0 text-xs text-muted">
                      {t('letters.mailbox.card.writesFrom')}
                    </span>
                  ) : null}
                </span>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  className={cn('size-8 shrink-0 text-muted hover:text-foreground', isCopied && 'text-mint-ink')}
                  aria-label={
                    isCopied
                      ? t('letters.mailbox.card.copiedAddressAria', { address: item.address })
                      : t('letters.mailbox.card.copyAddressAria', { address: item.address })
                  }
                  onClick={() =>
                    void copyFeedback.copy(
                      item.address,
                      item.address,
                      addressNodeRefs.current.get(item.address) ?? null,
                    )
                  }
                >
                  {isCopied ? <Check aria-hidden="true" className="size-4" /> : <Copy aria-hidden="true" className="size-4" />}
                </Button>
              </div>
              <ShortAddressLine address={item.address} feedback={copyFeedback} className="-mt-1 pb-1.5 pl-3.5 pr-2" />
            </div>
          );
        })}
      </div>

      {primary ? (
        <div className="flex flex-wrap items-center gap-2 pt-1">
          <Button
            type="button"
            variant="secondary"
            size="sm"
            className={CARD_BUTTON}
            onClick={() => void handleSharePrimary(primary.address)}
          >
            {copyFeedback.copiedKey === '__share__' ? (
              <Check aria-hidden="true" className="size-4 text-mint-ink" />
            ) : (
              <Share2 aria-hidden="true" className="size-4" />
            )}
            {t('letters.mailbox.card.shareAddress')}
          </Button>
        </div>
      ) : null}

      <p role="status" aria-live="polite" className={liveText ? 'px-1 text-xs text-muted' : 'sr-only'}>
        {liveText}
      </p>
    </section>
  );
}
