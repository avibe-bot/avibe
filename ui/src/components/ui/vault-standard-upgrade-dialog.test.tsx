// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import zh from '@/i18n/zh.json';
import { VaultStandardUpgradeDialog } from './vault-standard-upgrade-dialog';
import { readDesktopVaultHandoff, readVaultBrowserStep, withoutVaultBrowserStep } from '@/lib/vaultBrowserHandoff';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, params?: Record<string, unknown>) => {
      const parts = key.split('.');
      let cur: unknown = zh;
      for (const part of parts) {
        cur = (cur as Record<string, unknown> | undefined)?.[part];
      }
      if (typeof cur !== 'string') return key;
      return params ? cur.replace(/\{\{(\w+)\}\}/g, (_, k) => String(params[k] ?? '')) : cur;
    },
  }),
}));

afterEach(() => {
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

  it('surfaces incomplete WAL cleanup warning and invokes retry handler', () => {
    const onRetryCleanup = vi.fn();
    const onClose = vi.fn();
    render(
      <VaultStandardUpgradeDialog
        open
        secretName="BUSY_WAL_SECRET"
        fieldCount={1}
        cleanupIncomplete
        onConfirm={vi.fn()}
        onRetryCleanup={onRetryCleanup}
        onClose={onClose}
      />,
    );
    expect(screen.getByRole('alert').textContent).toContain('BUSY_WAL_SECRET');
    expect(screen.getByRole('alert').textContent).toContain('尚未清理完毕');
    fireEvent.click(screen.getByRole('button', { name: '重试清理' }));
    expect(onRetryCleanup).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: '关闭' }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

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
});
