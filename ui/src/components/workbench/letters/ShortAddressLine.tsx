import { useRef } from 'react';
import { Check, Copy } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';

import { AddressText } from './AddressText';
import { shortAddress } from './partnerMailboxApi';
import type { useCopyAddressFeedback } from './usePartnerMailbox';

/** Under a partner's own address, where it is there to be handed on: the short one, which is enough between Avibes, with a copy button of its own. Nothing where
 *  the address is short already, for there ordinary mail does not come in and nobody else shall try it. */
export function ShortAddressLine({ address, feedback, className }: {
  address: string;
  feedback: Pick<ReturnType<typeof useCopyAddressFeedback>, 'copy' | 'copiedKey'>;
  className?: string;
}) {
  const { t } = useTranslation();
  const node = useRef<HTMLSpanElement | null>(null);
  const short = shortAddress(address);
  if (!short) return null;
  const key = `short:${short}`;
  const copied = feedback.copiedKey === key;
  return (
    <div data-short-address={short} className={cn('flex items-center gap-2', className)}>
      <span className="flex min-w-0 flex-1 flex-wrap items-center gap-x-2 gap-y-0.5">
        <span ref={node} className="min-w-0 font-mono text-sm text-foreground [overflow-wrap:anywhere]">
          <AddressText value={short} />
        </span>
        <span className="text-xs text-muted">{t('letters.mailbox.card.shortIsEnough')}</span>
      </span>
      <Button
        type="button"
        variant="ghost"
        size="icon"
        className={cn('size-8 shrink-0 text-muted hover:text-foreground', copied && 'text-mint-ink')}
        aria-label={t(copied ? 'letters.mailbox.card.copiedAddressAria' : 'letters.mailbox.card.copyAddressAria', { address: short })}
        onClick={() => void feedback.copy(short, key, node.current)}
      >
        {copied ? <Check aria-hidden="true" className="size-4" /> : <Copy aria-hidden="true" className="size-4" />}
      </Button>
    </div>
  );
}
