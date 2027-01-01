import { useTranslation } from 'react-i18next';

import { HintLine } from './vault-key-builder-parts';

/**
 * The signing-key builder of the Add dialog on the protected tier (ui/design: vault/solana/create-protected).
 * The key is born inside the sandbox when the secret is created, so there is nothing to choose here:
 * one line says when the address appears, and the ⓘ says where the key lives.
 */
export const VaultProtectedKeyFields: React.FC = () => {
  const { t } = useTranslation();
  return <HintLine text={t('vaults.dialog.signingCreateHint')} info={t('vaults.dialog.protectedKeyInfo')} />;
};
