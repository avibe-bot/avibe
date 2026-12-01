import { withCopy } from '@/i18n/surfaceCopy';
import { lazyPage } from '@/lib/lazyPage';

/** The approval dialog (and its protected-vault cryptography), fetched when a pending request card
 *  or bar first needs it (docs/plans/web-ui-first-load.md): the chat's first screen draws the
 *  request cards, not the modal approval workflow. */
export const LazyVaultApprovalDialog = lazyPage(() =>
  withCopy('vaults', () => import('./vault-approval-dialog')).then((module) => module.VaultApprovalDialog),
);
