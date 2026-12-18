import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import { sanitizeAccountLabel } from '@/lib/platformIdentity';

/**
 * Quiet sub-line under a platform card title showing the connected workspace / bot.
 * Two-segment layout: the first segment shrinks first (`min-w-0 shrink truncate`)
 * with no trailing flex gap so `… · Bot` sits snug, while the second segment stays
 * intact up to its bounded width and leaves ~6rem for the first segment when both
 * are long.
 */
// ui/design: settings/platform-identity/connected-all, settings/platform-identity/long-names,
// settings/platform-identity/phone-connected, settings/platform-identity/phone-long-names
export function PlatformIdentityLine({
  first,
  second,
  className,
}: {
  first?: string;
  second?: string;
  className?: string;
}) {
  const { t } = useTranslation();
  const primary = sanitizeAccountLabel(first);
  const secondary = sanitizeAccountLabel(second);
  if (!primary && !secondary) return null;

  const fullText = [primary, secondary].filter(Boolean).join(t('devices.partSeparator'));

  if (!primary || !secondary) {
    return (
      <p
        title={fullText}
        data-testid="platform-identity-line"
        className={clsx('mt-0.5 truncate text-scope-meta text-muted', className)}
      >
        {fullText}
      </p>
    );
  }

  return (
    <p
      title={fullText}
      data-testid="platform-identity-line"
      className={clsx('mt-0.5 flex min-w-0 items-baseline text-scope-meta text-muted', className)}
    >
      <span data-testid="platform-identity-first" className="min-w-0 shrink truncate">
        {primary}
      </span>
      <span aria-hidden="true" className="shrink-0 px-0.5">
        {t('devices.dot')}
      </span>
      <span
        data-testid="platform-identity-second"
        className="min-w-0 max-w-[max(min(6rem,50%),calc(100%-6.75rem))] shrink-0 truncate"
      >
        {secondary}
      </span>
    </p>
  );
}
