// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { VaultStandardUpgradeDialog } from './vault-standard-upgrade-dialog';
import { readDesktopVaultHandoff, readVaultBrowserStep, withoutVaultBrowserStep } from '@/lib/vaultBrowserHandoff';

let activeCatalog: Record<string, unknown> = zh;

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, params?: Record<string, unknown>) => {
      const parts = key.split('.');
      let cur: unknown = activeCatalog;
      for (const part of parts) {
        cur = (cur as Record<string, unknown> | undefined)?.[part];
      }
      if (typeof cur !== 'string') return key;
      return params ? cur.replace(/\{\{(\w+)\}\}/g, (_, k) => String(params[k] ?? '')) : cur;
    },
  }),
}));

afterEach(() => {
  activeCatalog = zh;
  cleanup();
});

describe('VaultStandardUpgradeDialog and Desktop ?upgrade handoff', () => {
  it('renders the exact two-sentence disclosure once with header, chips, and buttons (no extra boilerplate)', () => {
    const onConfirm = vi.fn();
    const onClose = vi.fn();
    render(
      <VaultStandardUpgradeDialog
        open
        secretName="AWS_DEPLOY"
        fieldCount={2}
        hasTotp
        tags={['skill:deploy-aws', 'prod']}
        onConfirm={onConfirm}
        onClose={onClose}
      />,
    );

    expect(screen.getByText('AWS_DEPLOY')).toBeTruthy();
    expect(screen.getByText('2 个字段 · 标准档 → 保护档')).toBeTruthy();
    expect(screen.getByText('含 2FA 种子')).toBeTruthy();
    expect(screen.getByText('skill:deploy-aws')).toBeTruthy();
    expect(screen.getByText('prod')).toBeTruthy();
    expect(screen.getByText(zh.vaults.standardUpgrade.irreversibleNote)).toBeTruthy();
    expect(screen.getByText(zh.vaults.standardUpgrade.backupNote)).toBeTruthy();
    // Must not auto-invoke confirm before user clicks.
    expect(onConfirm).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: '改为保护档' }));
    expect(onConfirm).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('shows setup hint when needsSetup is true and error alert on failure', () => {
    render(
      <VaultStandardUpgradeDialog
        open
        secretName="STRIPE_KEY"
        fieldCount={1}
        needsSetup
        error="新保护档副本校验未通过，密钥仍为标准档且可正常使用。"
        onConfirm={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByText('标准档 → 保护档')).toBeTruthy();
    expect(screen.getByText(zh.vaults.standardUpgrade.setupHint)).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toContain('仍为标准档');
  });

  it.each([
    {
      lang: 'zh' as const,
      catalog: zh,
      expectedStatus: '已改为保护档。旧的标准档密文在后台清除。',
      expectedDone: '完成',
    },
    {
      lang: 'en' as const,
      catalog: en,
      expectedStatus: 'Moved to Protected. The old Standard ciphertext is being cleared in the background.',
      expectedDone: 'Done',
    },
  ])(
    'renders calm ordinary-success end state in $lang when background WAL cleanup is pending (single Done button, no Retry or restart copy)',
    ({ catalog, expectedStatus, expectedDone }) => {
      activeCatalog = catalog;
      const onClose = vi.fn();
      const onConfirm = vi.fn();
      render(
        <VaultStandardUpgradeDialog
          open
          secretName="AWS_DEPLOY"
          fieldCount={2}
          walCleanupPending
          onConfirm={onConfirm}
          onClose={onClose}
        />,
      );

      const status = screen.getByRole('status');
      expect(status.textContent).toBe(expectedStatus);
      expect(screen.queryByRole('alert')).toBeNull();
      expect(document.body.textContent ?? '').not.toMatch(/restart|重启|重试清理|Retry cleanup/i);

      const doneButton = screen.getByRole('button', { name: expectedDone });
      expect(doneButton).toBeTruthy();
      expect(screen.queryByRole('button', { name: /retry|重试/i })).toBeNull();
      expect(screen.queryByRole('button', { name: /cancel|取消/i })).toBeNull();

      fireEvent.click(doneButton);
      expect(onClose).toHaveBeenCalledTimes(1);
      expect(onConfirm).not.toHaveBeenCalled();
    },
  );

  it('parses and strips ?upgrade=<name>&from=desktop handoff params cleanly', () => {
    const params = new URLSearchParams('upgrade=AWS_DEPLOY&from=desktop&session=ses_abc123');
    expect(readVaultBrowserStep(params)).toEqual({ kind: 'upgrade', secretName: 'AWS_DEPLOY' });
    expect(readDesktopVaultHandoff(params)).toEqual({
      step: { kind: 'upgrade', secretName: 'AWS_DEPLOY' },
      session: 'ses_abc123',
    });
    const stripped = withoutVaultBrowserStep(params);
    expect(stripped.get('upgrade')).toBeNull();
    expect(stripped.get('from')).toBeNull();
    expect(stripped.get('session')).toBeNull();
  });

  it('renders the exact locked two-sentence wallet disclosure on Step 1 and Step 2 verification prompt on Step 2', () => {
    const onConfirm = vi.fn();
    const onClose = vi.fn();
    const { rerender } = render(
      <VaultStandardUpgradeDialog
        open
        secretName="MAIN_WALLET"
        secretKind="keypair"
        isWallet
        accountCount={3}
        fieldCount={1}
        step={1}
        onConfirm={onConfirm}
        onClose={onClose}
      />,
    );
    expect(screen.getByText('钱包（3 个账户） · 标准档 → 保护档')).toBeTruthy();
    expect(screen.getByText(zh.vaults.standardUpgrade.walletIrreversibleNote)).toBeTruthy();
    expect(screen.getByText(zh.vaults.standardUpgrade.walletBackupNote)).toBeTruthy();
    expect(screen.queryByText(zh.vaults.standardUpgrade.irreversibleNote)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '改为保护档' }));
    expect(onConfirm).toHaveBeenCalledTimes(1);

    rerender(
      <VaultStandardUpgradeDialog
        open
        secretName="MAIN_WALLET"
        secretKind="keypair"
        isWallet
        accountCount={3}
        fieldCount={1}
        step={2}
        onConfirm={onConfirm}
        onClose={onClose}
      />,
    );
    expect(screen.getByText(zh.vaults.standardUpgrade.step2Prompt)).toBeTruthy();
    expect(screen.getByText(zh.vaults.standardUpgrade.step2StillStandard)).toBeTruthy();
    expect(screen.getByText(zh.vaults.standardUpgrade.step2Badge)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: zh.vaults.standardUpgrade.step2Confirm }));
    expect(onConfirm).toHaveBeenCalledTimes(2);
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('uses single-key (non-wallet) disclosure and cleanup wording when isWallet is false', () => {
    const { rerender } = render(
      <VaultStandardUpgradeDialog
        open
        secretName="ETH_HOT_KEY"
        secretKind="keypair"
        isWallet={false}
        fieldCount={0}
        step={1}
        onConfirm={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByText('签名密钥 · 标准档 → 保护档')).toBeTruthy();
    expect(screen.getByText(zh.vaults.standardUpgrade.step1Badge)).toBeTruthy();
    expect(screen.getByText(zh.vaults.standardUpgrade.keyIrreversibleNote)).toBeTruthy();
    expect(screen.getByText(zh.vaults.standardUpgrade.keyBackupNote)).toBeTruthy();
    expect(screen.queryByText(zh.vaults.standardUpgrade.walletIrreversibleNote)).toBeNull();

    rerender(
      <VaultStandardUpgradeDialog
        open
        secretName="ETH_HOT_KEY"
        secretKind="keypair"
        isWallet={false}
        fieldCount={0}
        walCleanupPending
        onConfirm={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByRole('status').textContent).toBe(zh.vaults.standardUpgrade.walCleanupPending);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('button', { name: zh.common.done })).toBeTruthy();
  });
});
