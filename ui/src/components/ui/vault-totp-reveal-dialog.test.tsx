// @vitest-environment jsdom
import { StrictMode } from 'react';
import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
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
    vi.useRealTimers();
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

  it('stops automatic 500ms refresh retries after a code-generation error until explicit Retry', async () => {
    vi.useFakeTimers();
    const nowSec = Math.floor(Date.now() / 1000);
    apiMock.generateVaultTotpCode
      .mockResolvedValueOnce({
        ok: true,
        name: 'GITHUB_LOGIN',
        field: 'totp',
        record: 'GITHUB_LOGIN.totp',
        code: '482910',
        period: 30,
        remaining_seconds: 1,
        expires_at_unix: nowSec + 1,
      })
      .mockResolvedValueOnce({
        ok: false,
        error: 'avault failed',
      });

    render(
      <I18nextProvider i18n={i18n}>
        <VaultTotpRevealDialog open onOpenChange={() => {}} secretName="GITHUB_LOGIN" field="totp" />
      </I18nextProvider>,
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(apiMock.generateVaultTotpCode).toHaveBeenCalledTimes(1);

    // Advance past expiry: triggers one refresh, which fails.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1600);
    });
    expect(apiMock.generateVaultTotpCode).toHaveBeenCalledTimes(2);

    // Further interval ticks must NOT fire automatic retries.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    expect(apiMock.generateVaultTotpCode).toHaveBeenCalledTimes(2);
  });

  it('renders accurate RFC 6238 live preview under React StrictMode double-effect invocation', async () => {
    vi.spyOn(Date, 'now').mockReturnValue(59_000);
    try {
      render(
        <StrictMode>
          <I18nextProvider i18n={i18n}>
            <TotpLivePreviewCard rawValue="otpauth://totp/GitHub:alex%40example.com?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ&issuer=GitHub&digits=8" />
          </I18nextProvider>
        </StrictMode>,
      );

      await waitFor(() => expect(screen.getByText(/Parsed · GitHub \(alex@example\.com\)/)).toBeTruthy());
      const copyBtn = screen.getByRole('button', { name: /Copy current 8-digit code/ });
      // RFC 6238 SHA1 test vector at T=59s is 94287082 (NOT an all-zero key code!).
      await waitFor(() => expect(copyBtn.textContent).toContain('9428 7082'));
      fireEvent.click(copyBtn);
      expect(navigator.clipboard.writeText).toHaveBeenCalledWith('94287082');
    } finally {
      vi.restoreAllMocks();
    }
  });

  it('shows specific role=alert error feedback for unsupported HOTP URIs', () => {
    render(
      <I18nextProvider i18n={i18n}>
        <TotpLivePreviewCard rawValue="otpauth://hotp/Test?secret=GEZDGNBVGY3TQOJQ" />
      </I18nextProvider>,
    );
    const alert = screen.getByRole('alert');
    expect(alert.textContent).toMatch(/HOTP/i);
  });
});
