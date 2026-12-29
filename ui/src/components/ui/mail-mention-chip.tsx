import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { cn } from '../../lib/utils';
import { badgeVariants, inlineMentionChipClassName } from './badge-variants';

export type MailMentionChipProps = {
  address: string;
  /** Owner-only display name; omitted for non-owner readers so the chip shows the address alone. */
  displayName?: string | null;
  fallback?: ReactNode;
  className?: string;
};

/** An `@<mail:address>` mention rendered with the same mint chip styling as other `@` mentions. */
export const MailMentionChip: React.FC<MailMentionChipProps> = ({
  address,
  displayName,
  fallback,
  className,
}) => {
  const { t } = useTranslation();
  const trimmedAddress = address.trim();
  const trimmedName = displayName?.trim() || '';
  const shown = trimmedName || trimmedAddress;
  const translated = shown ? t('bots.mentionName', { name: shown }) : null;
  const displayNode =
    fallback ?? (translated && translated !== 'bots.mentionName' ? translated : shown);

  return (
    <span
      className={cn(
        badgeVariants({ variant: 'success' }),
        inlineMentionChipClassName,
        className,
      )}
      title={trimmedAddress || undefined}
      data-mail-mention={trimmedAddress}
    >
      <span className="min-w-0 truncate">{displayNode}</span>
    </span>
  );
};
