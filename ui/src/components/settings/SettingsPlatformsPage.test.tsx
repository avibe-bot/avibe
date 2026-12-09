/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({
  getConfig: vi.fn(),
  mutateConfig: vi.fn(),
  getSystemCredentialsHealth: vi.fn(),
  getAvaultAuthorization: vi.fn(),
  authorizeAvault: vi.fn(),
}));
const authzState = vi.hoisted(() => ({
  capabilities: { can_manage_access_members: true, can_manage_instance: true },
}));

vi.mock('../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => authzState,
}));
vi.mock('./SettingsPageShell', () => ({
  SettingsPageShell: ({ children }: { children: React.ReactNode }) => children,
}));
vi.mock('./PlatformConfigEmbed', () => ({
  PlatformConfigEmbed: ({ platform }: { platform: string }) => <div data-testid={`embed-${platform}`} />,
}));

import { ToastProvider } from '../../context/ToastProvider';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { SettingsPlatformsPage } from './SettingsPlatformsPage';

const renderPage = () => {
  const i18n = createInstance();
  void i18n.use(initReactI18next).init({
    lng: 'en',
    resources: { en: { translation: en } },
    interpolation: { escapeValue: false },
  });
  return render(
    <I18nextProvider i18n={i18n}>
      <ToastProvider>
        <SettingsPlatformsPage />
      </ToastProvider>
    </I18nextProvider>,
  );
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  authzState.capabilities = { can_manage_access_members: true, can_manage_instance: true };
});

describe('config save whose restart the server refused', () => {
  it('says the change was saved but the service was not restarted', async () => {
    // WeChat is runnable once configured, so checking its tile enables it at once.
    const config = { platforms: { enabled: [] }, wechat: {} };
    api.getConfig.mockResolvedValue(config);
    // The /api/config answer when the hot reload failed and the fallback
    // restart was refused because the Avibe running here is not this desktop
    // Runtime's.
    api.mutateConfig.mockResolvedValue({
      ...config,
      platforms: { enabled: ['wechat'] },
      platform_runtime: {
        ok: false,
        hot_reconciled: false,
        restart_scheduled: false,
        restart_code: 'restart_refused',
        restart_error: "restart refused: the running service is not this desktop Runtime's (runtime_id_mismatch)",
      },
    });
    renderPage();

    await userEvent.click(await screen.findByRole('button', { name: /WeChat/ }));

    expect(api.mutateConfig).toHaveBeenCalledTimes(1);
    expect(await screen.findByText(en.settings.configRestartRefused)).toBeTruthy();
    expect(screen.queryByText(en.platform.restartedSuccess)).toBeNull();
  });
});

describe('per-platform credential health cards', () => {
  const twoPlatformConfig = {
    platforms: { enabled: ['slack', 'discord'] },
    slack: { has_bot_token: true },
    discord: { has_bot_token: true },
  };

  it('shows no extra notices when system credential health is ok', async () => {
    api.getConfig.mockResolvedValue(twoPlatformConfig);
    api.getSystemCredentialsHealth.mockResolvedValue({ state: 'ok', affected_platforms: [] });
    renderPage();

    expect(await screen.findAllByText(en.platform.validationSuccess)).toHaveLength(2);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('AUTH-SETUP-940 completes approval polling and clears the paused Slack notice once health recovers', async () => {
    vi.useFakeTimers();
    try {
      api.getConfig.mockResolvedValue(twoPlatformConfig);
      api.getSystemCredentialsHealth.mockResolvedValue({
        state: 'needs_mac_approval',
        affected_platforms: ['slack'],
      });
      api.authorizeAvault.mockResolvedValue({
        ok: true,
        required: true,
        detected_at: '2026-12-09T00:00:00Z',
        attempt: { id: 'a1', state: 'running', started_at: '2026-12-09T00:00:01Z' },
      });
      api.getAvaultAuthorization.mockResolvedValue({
        ok: true,
        required: false,
        detected_at: null,
        attempt: { id: 'a1', state: 'succeeded', started_at: '2026-12-09T00:00:01Z', finished_at: '2026-12-09T00:00:02Z', reason: 'authorized' },
      });

      renderPage();
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(screen.getByText(en.platform.credentialHealth.needsApprovalBody)).toBeTruthy();
      expect(screen.getAllByRole('alert')).toHaveLength(1);
      expect(screen.getAllByText(en.platform.validationSuccess)).toHaveLength(1);

      const approveButton = screen.getByRole('button', { name: en.platform.credentialHealth.approveAction }) as HTMLButtonElement;
      await act(async () => {
        fireEvent.click(approveButton);
        await Promise.resolve();
      });

      expect(api.authorizeAvault).toHaveBeenCalledTimes(1);
      expect(approveButton.disabled).toBe(true);

      // Simulate controller reconciliation restoring Slack health after authorization succeeds.
      api.getSystemCredentialsHealth.mockResolvedValue({ state: 'ok', affected_platforms: [] });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1500);
      });

      expect(api.getAvaultAuthorization).toHaveBeenCalled();
      expect(screen.queryByRole('alert')).toBeNull();
      expect(screen.getAllByText(en.platform.validationSuccess)).toHaveLength(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('surfaces actionable failure guidance when authorization finishes failed (immediate and polled)', async () => {
    vi.useFakeTimers();
    try {
      api.getConfig.mockResolvedValue(twoPlatformConfig);
      api.getSystemCredentialsHealth.mockResolvedValue({
        state: 'needs_mac_approval',
        affected_platforms: ['slack'],
      });
      api.authorizeAvault.mockResolvedValueOnce({
        ok: true,
        required: true,
        detected_at: '2026-12-09T00:00:00Z',
        login_session_state: 'stale_login_session',
        attempt: {
          id: 'a-stale',
          state: 'failed',
          started_at: '2026-12-09T00:00:01Z',
          finished_at: '2026-12-09T00:00:01Z',
          reason: 'stale_login_session',
        },
      });

      renderPage();
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      const approveButton = screen.getByRole('button', { name: en.platform.credentialHealth.approveAction }) as HTMLButtonElement;
      await act(async () => {
        fireEvent.click(approveButton);
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(screen.getByText(en.platform.credentialHealth.approvalFailed.stale_login_session)).toBeTruthy();
      expect(approveButton.disabled).toBe(false);

      // Next attempt starts running, then finishes failed via poll (e.g. timed_out).
      api.authorizeAvault.mockResolvedValueOnce({
        ok: true,
        required: true,
        detected_at: '2026-12-09T00:00:00Z',
        attempt: { id: 'a-timeout', state: 'running', started_at: '2026-12-09T00:01:00Z' },
      });
      api.getAvaultAuthorization.mockResolvedValueOnce({
        ok: true,
        required: true,
        detected_at: '2026-12-09T00:00:00Z',
        attempt: {
          id: 'a-timeout',
          state: 'failed',
          started_at: '2026-12-09T00:01:00Z',
          finished_at: '2026-12-09T00:11:00Z',
          reason: 'timed_out',
        },
      });

      await act(async () => {
        fireEvent.click(approveButton);
        await Promise.resolve();
      });
      expect(screen.queryByText(en.platform.credentialHealth.approvalFailed.stale_login_session)).toBeNull();
      expect(approveButton.disabled).toBe(true);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(1500);
      });
      expect(screen.getByText(en.platform.credentialHealth.approvalFailed.timed_out)).toBeTruthy();
      expect(approveButton.disabled).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows admin hint instead of Approve button for non-admin viewers', async () => {
    authzState.capabilities = { can_manage_access_members: false, can_manage_instance: false };
    api.getConfig.mockResolvedValue(twoPlatformConfig);
    api.getSystemCredentialsHealth.mockResolvedValue({
      state: 'needs_mac_approval',
      affected_platforms: ['slack'],
    });
    renderPage();

    expect(await screen.findByText(en.platform.credentialHealth.askAdminApproval)).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.platform.credentialHealth.approveAction })).toBeNull();
  });

  it('shows needs_reentry notice only on affected platform card and expands its form on click', async () => {
    api.getConfig.mockResolvedValue(twoPlatformConfig);
    api.getSystemCredentialsHealth.mockResolvedValue({
      state: 'needs_reentry',
      affected_platforms: ['discord'],
    });
    renderPage();

    expect(await screen.findByText(en.platform.credentialHealth.needsReentryBody)).toBeTruthy();
    expect(screen.getAllByRole('alert')).toHaveLength(1);
    expect(screen.queryByTestId('embed-discord')).toBeNull();

    await userEvent.click(screen.getByRole('button', { name: en.platform.credentialHealth.reenterAction }));
    await waitFor(() => expect(screen.getByTestId('embed-discord')).toBeTruthy());
  });

  it('keeps user-facing copy free of internal component names and retired role words in both EN and ZH', () => {
    const banned = /avault|envelope|信封|\bAAD\b|vibe doctor|~\/\.avibe|管理员/i;
    const collectStrings = (node: unknown): string[] => {
      if (typeof node === 'string') return [node];
      if (node && typeof node === 'object') return Object.values(node).flatMap(collectStrings);
      return [];
    };
    for (const bundle of [en.platform.credentialHealth, zh.platform.credentialHealth]) {
      const strings = collectStrings(bundle);
      expect(strings.length).toBeGreaterThan(7);
      for (const value of strings) {
        expect(value).not.toMatch(banned);
      }
    }
  });
});
