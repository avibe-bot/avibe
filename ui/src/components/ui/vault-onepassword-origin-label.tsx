import { Trans } from 'react-i18next';

import { clipOnePasswordApprovalTitle, type OnePasswordOriginSummary } from '@/lib/vaultOnePassword';

/**
 * Untrusted 1Password entry provenance shown beside a secret name on approval & request cards:
 * `1Password · VAULT · 「TITLE」` (`1Password · VAULT · “TITLE”`).
 * The vault stands first in its own `<bdi>` and wraps cleanly across lines without ever being cut;
 * the title follows inline in its own `<bdi>`, capped at 120 characters so a spoofed or bidi title
 * cannot forge or push away the real vault name.
 */
export function OnePasswordOriginLabel({ origin }: { origin: OnePasswordOriginSummary }) {
  const displayTitle = clipOnePasswordApprovalTitle(origin.title);
  return (
    <span className="min-w-0 max-w-full break-words [overflow-wrap:anywhere] text-xs text-muted">
      <span className="mr-1">
        <Trans
          i18nKey="vaults.onepassword.approvalOriginPrefix"
          values={{ vault: origin.vaultTitle }}
          components={{ vault: <bdi /> }}
        />
      </span>
      <Trans
        i18nKey="vaults.onepassword.approvalOriginTitle"
        values={{ title: displayTitle }}
        components={{ title: <bdi /> }}
      />
    </span>
  );
}
