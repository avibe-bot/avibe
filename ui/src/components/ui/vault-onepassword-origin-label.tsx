import { Trans } from 'react-i18next';

import { clipOnePasswordApprovalTitle, type OnePasswordOriginSummary } from '@/lib/vaultOnePassword';

/**
 * Untrusted 1Password entry provenance shown beside a secret name on approval & request cards:
 * `1Password · VAULT · 「TITLE」` (`1Password · VAULT · “TITLE”`).
 * The vault stands first (its name in `<bdi>`) and is never cut (`shrink-0`); the title follows
 * in its own `<bdi>` element, wrapping onto additional lines and capped at 120 characters so a
 * spoofed or bidi title cannot forge or push away the real vault name.
 */
export function OnePasswordOriginLabel({ origin }: { origin: OnePasswordOriginSummary }) {
  const displayTitle = clipOnePasswordApprovalTitle(origin.title);
  return (
    <span className="inline-flex min-w-0 max-w-full flex-wrap items-baseline gap-x-1 text-xs text-muted">
      <span className="shrink-0 whitespace-nowrap">
        <Trans
          i18nKey="vaults.onepassword.approvalOriginPrefix"
          values={{ vault: origin.vaultTitle }}
          components={{ vault: <bdi /> }}
        />
      </span>
      <span className="min-w-0 break-words [overflow-wrap:anywhere]">
        <Trans
          i18nKey="vaults.onepassword.approvalOriginTitle"
          values={{ title: displayTitle }}
          components={{ title: <bdi /> }}
        />
      </span>
    </span>
  );
}
