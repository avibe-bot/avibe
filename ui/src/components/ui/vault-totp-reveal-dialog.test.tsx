// @vitest-environment jsdom
import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import i18n from '@/i18n';
import { VaultTotpRevealDialog, TotpLivePreviewCard } from './vault-totp-reveal-dialog';

const apiMock = {
  generateVaultTotpCode: vi.fn(),
};

vi.mock('@/context/ApiContext', () => ({
  useApi: () => apiMock,
}));

vi.mock('./avault-authorization-notice', () => ({
  AvaultAuthorizationNotice: () => <div data-testid="avault-auth-notice">Authorize avault</div>,
}));

describe('VaultTotpRevealDialog & TotpLivePreviewCard', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
      configurable: true,
    });
    void i18n.changeLanguage('en');
  });

  afterEach(() => {
    cleanup();
  });

  it('fetches live TOTP code on open, formats digits, and copies unspaced digits synchronously', async () => {
    const expires = Math.floor(Date.now() / 1000) + 22;
    apiMock.generateVaultTotpCode.mockResolvedValueOnce({
      ok: true,
      name: 'GITHUB_LOGIN',
      field: 'totp',
      record: 'GITHUB_LOGIN.totp',
      code: '482910',
      period: 30,
      remaining_seconds: 22,
      expires_at_unix: expires,
    });

    render(
      <I18nextProvider i18n={i18n}>
        <VaultTotpRevealDialog open onOpenChange={() => {}} secretName="GITHUB_LOGIN" field="totp" />
      </I18nextProvider>,
    );

    await waitFor(() => expect(screen.getByText('482 910')).toBeTruthy());
    expect(apiMock.generateVaultTotpCode).toHaveBeenCalledWith('GITHUB_LOGIN', { field: 'totp' });

    fireEvent.click(screen.getByRole('button', { name: /Copy code/ }));
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith('482910');
  });

  it('renders click-to-copy live preview for otpauth://totp URI on the creation form', async () => {
    render(
      <I18nextProvider i18n={i18n}>
        <TotpLivePreviewCard rawValue="otpauth://totp/GitHub:alex%40example.com?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ&issuer=GitHub" />
      </I18nextProvider>,
    );

    await waitFor(() => expect(screen.getByText(/Parsed · GitHub \(alex@example\.com\)/)).toBeTruthy());
    const copyBtn = screen.getByRole('button', { name: /Copy current 6-digit code/ });
    await waitFor(() => expect(copyBtn.textContent).toMatch(/\d{3} \d{3}/));
    fireEvent.click(copyBtn);
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith(expect.stringMatching(/^\d{6}$/));
  });
});
