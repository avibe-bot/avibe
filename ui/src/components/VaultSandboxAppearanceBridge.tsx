import { useLayoutEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { useTheme } from '../context/ThemeContext';
import {
  normalizeVaultSandboxLocale,
  notifyVaultSandboxAppearance,
  setVaultSandboxAppearance,
  type VaultSandboxAppearance,
} from '../lib/vaultSandboxAppearance';

export function VaultSandboxAppearanceBridge() {
  const { resolvedTheme } = useTheme();
  const { i18n } = useTranslation();

  useLayoutEffect(() => {
    const appearance: VaultSandboxAppearance = {
      locale: normalizeVaultSandboxLocale(i18n.language),
      theme: resolvedTheme,
    };
    setVaultSandboxAppearance(appearance);
    notifyVaultSandboxAppearance(appearance);
  }, [i18n.language, resolvedTheme]);

  return null;
}
