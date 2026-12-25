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
  getPlatformConnectedAccounts: vi.fn(),
  getAvaultAuthorization: vi.fn(),
  authorizeAvault: vi.fn(),
}));
const authzState = vi.hoisted(() => ({
  remote: false,
  instanceKind: null as string | null,
  instanceRole: 'owner' as string | null,
  readerPrincipal: 'local' as string | null,
  provisional: false,
  capabilities: {
    is_instance_owner: true,
    can_manage_access_members: true,
    can_manage_instance: true,
  },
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
import { formatPlatformIdentity, sanitizeAccountLabel } from '../../lib/platformIdentity';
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
  authzState.remote = false;
  authzState.instanceKind = null;
  authzState.instanceRole = 'owner';
  authzState.readerPrincipal = 'local';
  authzState.provisional = false;
  authzState.capabilities = {
    is_instance_owner: true,
    can_manage_access_members: true,
    can_manage_instance: true,
  };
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
    authzState.capabilities = {
      is_instance_owner: false,
      can_manage_access_members: false,
      can_manage_instance: false,
    };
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

  it('uses platform_state and platform_affected independently when remote_access is worse', async () => {
    api.getSystemCredentialsHealth.mockResolvedValue({
      state: 'needs_mac_approval',
      affected_platforms: [],
      remote_access: 'needs_mac_approval',
      platform_state: 'needs_reentry',
      platform_affected: ['discord'],
    });
    renderPage({ can_manage_instance: true, can_manage_access_members: true });

    expect(await screen.findByText(en.platform.credentialHealth.needsReentryBody)).toBeTruthy();
    expect(screen.queryByText(en.platform.credentialHealth.needsApprovalBody)).toBeNull();
  });

  it('shows no platform warning when only remote_access needs Mac approval', async () => {
    api.getSystemCredentialsHealth.mockResolvedValue({
      state: 'needs_mac_approval',
      affected_platforms: [],
      remote_access: 'needs_mac_approval',
      platform_state: 'ok',
      platform_affected: [],
    });
    renderPage({ can_manage_instance: true, can_manage_access_members: true });

    await screen.findAllByText('Slack');
    expect(screen.queryByText(en.platform.credentialHealth.needsApprovalBody)).toBeNull();
    expect(screen.queryByText(en.platform.credentialHealth.needsReentryBody)).toBeNull();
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

describe('platform connected-account identity sub-line', () => {
  const verifiedAt = '2026-12-18T07:43:00+00:00';
  const allFiveConfig = {
    platforms: { enabled: ['slack', 'discord', 'telegram', 'lark', 'wechat'] },
    slack: { has_bot_token: true },
    discord: { has_bot_token: true },
    telegram: { has_bot_token: true },
    lark: { has_app_id: true, has_app_secret: true },
    wechat: { has_bot_token: true },
  };

  it('replaces each connected platform description with its runtime account name for Owner', async () => {
    api.getConfig.mockResolvedValue(allFiveConfig);
    api.getSystemCredentialsHealth.mockResolvedValue({ state: 'ok', affected_platforms: [] });
    api.getPlatformConnectedAccounts.mockResolvedValue({
      slack: { platform: 'slack', workspace_name: 'Acme Labs', bot_name: 'Avibe', verified_at: verifiedAt },
      discord: { platform: 'discord', bot_username: 'AvibeDiscord', verified_at: verifiedAt },
      telegram: { platform: 'telegram', bot_username: 'avibe_demo_bot', bot_name: 'AvibeTG', verified_at: verifiedAt },
      lark: { platform: 'lark', bot_name: 'Acme Feishu App', verified_at: verifiedAt },
      wechat: { platform: 'wechat', bot_name: 'Alex Liu', verified_at: verifiedAt },
    });

    renderPage();

    expect(await screen.findByText('Acme Labs')).toBeTruthy();
    expect(screen.getByText('Avibe')).toBeTruthy();
    expect(screen.getByText('AvibeDiscord')).toBeTruthy();
    expect(screen.getByText('@avibe_demo_bot')).toBeTruthy();
    expect(screen.getByText('AvibeTG')).toBeTruthy();
    expect(screen.getByText('Acme Feishu App')).toBeTruthy();
    expect(screen.getByText('Alex Liu')).toBeTruthy();

    // Descriptions are replaced on the same sub-line (not stacked alongside them).
    expect(screen.queryByText(en.platform.slack.desc)).toBeNull();
    expect(screen.queryByText(en.platform.discord.desc)).toBeNull();
    expect(screen.queryByText(en.platform.telegram.desc)).toBeNull();
    expect(screen.queryByText(en.platform.lark.desc)).toBeNull();
    expect(screen.queryByText(en.platform.wechat.desc)).toBeNull();
  });

  it('keeps static descriptions when names are absent, paused, or viewer is a Member', async () => {
    api.getConfig.mockResolvedValue(allFiveConfig);
    api.getSystemCredentialsHealth.mockResolvedValue({
      state: 'needs_reentry',
      affected_platforms: ['discord'],
    });
    api.getPlatformConnectedAccounts.mockResolvedValue({
      slack: { platform: 'slack', workspace_name: 'Acme Labs', bot_name: 'Avibe', verified_at: verifiedAt },
      discord: { platform: 'discord', bot_username: 'StaleDiscordBot', verified_at: verifiedAt },
    });

    const { unmount } = renderPage();

    expect(await screen.findByText('Acme Labs')).toBeTruthy();
    // Discord is paused (needs_reentry), so its stale name is suppressed and its description stays.
    expect(screen.queryByText('StaleDiscordBot')).toBeNull();
    expect(screen.getByText(en.platform.discord.desc)).toBeTruthy();
    // Platforms without entries keep their static descriptions.
    expect(screen.getByText(en.platform.telegram.desc)).toBeTruthy();
    expect(screen.getByText(en.platform.lark.desc)).toBeTruthy();
    expect(screen.getByText(en.platform.wechat.desc)).toBeTruthy();
    unmount();

    // Non-Owner (Member) never fetches and always sees shipped static descriptions.
    vi.clearAllMocks();
    authzState.instanceRole = 'member';
    authzState.capabilities = {
      is_instance_owner: false,
      can_manage_access_members: false,
      can_manage_instance: false,
    };
    api.getConfig.mockResolvedValue(allFiveConfig);
    api.getSystemCredentialsHealth.mockResolvedValue({ state: 'ok', affected_platforms: [] });
    api.getPlatformConnectedAccounts.mockResolvedValue({
      slack: { platform: 'slack', workspace_name: 'Secret Workspace', bot_name: 'Avibe', verified_at: verifiedAt },
    });

    renderPage();

    expect(await screen.findByText(en.platform.slack.desc)).toBeTruthy();
    expect(api.getPlatformConnectedAccounts).not.toHaveBeenCalled();
    expect(screen.queryByText('Secret Workspace')).toBeNull();
  });

  it('replaces all entries on refresh and clears names on fetch error or identity switch', async () => {
    vi.useFakeTimers();
    try {
      api.getConfig.mockResolvedValue({
        platforms: { enabled: ['slack', 'discord'] },
        slack: { has_bot_token: true },
        discord: { has_bot_token: true },
      });
      api.getSystemCredentialsHealth.mockResolvedValue({ state: 'ok', affected_platforms: [] });
      api.getPlatformConnectedAccounts.mockResolvedValueOnce({
        slack: { platform: 'slack', workspace_name: 'Acme Labs', bot_name: 'Avibe', verified_at: verifiedAt },
        discord: { platform: 'discord', bot_username: 'DiscordBot', verified_at: verifiedAt },
      });

      const view = renderPage();
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(screen.getByText('Acme Labs')).toBeTruthy();
      expect(screen.getByText('DiscordBot')).toBeTruthy();

      // Next poll omits Discord (disconnected): Discord reverts to static description.
      api.getPlatformConnectedAccounts.mockResolvedValueOnce({
        slack: { platform: 'slack', workspace_name: 'Acme Labs', bot_name: 'Avibe', verified_at: verifiedAt },
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(15_000);
      });
      expect(screen.getByText('Acme Labs')).toBeTruthy();
      expect(screen.queryByText('DiscordBot')).toBeNull();
      expect(screen.getByText(en.platform.discord.desc)).toBeTruthy();

      // Next poll rejects: clears state rather than retaining stale names.
      api.getPlatformConnectedAccounts.mockRejectedValueOnce(new Error('network down'));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(15_000);
      });
      expect(screen.queryByText('Acme Labs')).toBeNull();
      expect(screen.getByText(en.platform.slack.desc)).toBeTruthy();

      // Reload a name, then switch to another principal: clears synchronously on rerender.
      api.getPlatformConnectedAccounts.mockResolvedValueOnce({
        slack: { platform: 'slack', workspace_name: 'Workspace A', bot_name: 'Bot A', verified_at: verifiedAt },
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(15_000);
      });
      expect(screen.getByText('Workspace A')).toBeTruthy();

      let resolveSecond: ((value: Record<string, unknown>) => void) | null = null;
      api.getPlatformConnectedAccounts.mockImplementationOnce(
        () => new Promise((resolve) => { resolveSecond = resolve; }),
      );
      authzState.readerPrincipal = 'remote:other-owner';
      const i18n = createInstance();
      void i18n.use(initReactI18next).init({
        lng: 'en',
        resources: { en: { translation: en } },
        interpolation: { escapeValue: false },
      });
      view.rerender(
        <I18nextProvider i18n={i18n}>
          <ToastProvider>
            <SettingsPlatformsPage />
          </ToastProvider>
        </I18nextProvider>,
      );

      expect(screen.queryByText('Workspace A')).toBeNull();
      expect(screen.getByText(en.platform.slack.desc)).toBeTruthy();
      resolveSecond?.({});
    } finally {
      vi.useRealTimers();
    }
  });

  it('applies snug first-shrink truncation classes, nowrap status badges, and bounded plain-text sanitization', async () => {
    const longWorkspace = `${'A'.repeat(120)}\n<img src=x onerror=alert(1)>\u202E`;
    api.getConfig.mockResolvedValue({
      platforms: { enabled: ['slack'] },
      slack: { has_bot_token: true },
    });
    api.getSystemCredentialsHealth.mockResolvedValue({ state: 'ok', affected_platforms: [] });
    api.getPlatformConnectedAccounts.mockResolvedValue({
      slack: {
        platform: 'slack',
        workspace_name: longWorkspace,
        bot_name: 'Avibe 助手',
        verified_at: verifiedAt,
      },
    });

    const { container } = renderPage();

    const first = await screen.findByTestId('platform-identity-first');
    const second = screen.getByTestId('platform-identity-second');

    // First segment shrinks first without a min-w-24 trailing gap; second keeps ~6rem floor bound.
    expect(first.className).toContain('min-w-0');
    expect(first.className).toContain('shrink');
    expect(first.className).toContain('truncate');
    expect(first.className).not.toContain('min-w-24');
    expect(second.className).toContain('min-w-0');
    expect(second.className).toContain('shrink-0');
    expect(second.className).toContain('truncate');
    expect(second.className).toContain('6rem');

    // Untrusted text is bounded to 80 chars and never injected as HTML.
    expect(Array.from(first.textContent || '')).toHaveLength(80);
    expect(container.querySelector('img')).toBeNull();

    // Validation badge stays single-line while its row allows wrapping on phone.
    const validationBadge = screen.getByText(en.platform.validationSuccess);
    expect(validationBadge.className).toContain('whitespace-nowrap');
    expect(validationBadge.parentElement?.className).toContain('flex-wrap');
  });

  it('formats platform identities and strips control/bidi characters', () => {
    expect(sanitizeAccountLabel('Acme\n\tLabs\u200B\u202E')).toBe('Acme Labs');
    expect(
      formatPlatformIdentity('lark', {
        platform: 'lark',
        workspace_name: 'Acme App',
        bot_name: 'Avibe',
        verified_at: verifiedAt,
      }),
    ).toEqual({ first: 'Acme App', second: 'Avibe' });
    expect(
      formatPlatformIdentity('lark', {
        platform: 'lark',
        workspace_name: 'Acme App',
        bot_name: 'Acme App',
        verified_at: verifiedAt,
      }),
    ).toEqual({ first: 'Acme App' });
    expect(
      formatPlatformIdentity('slack', {
        platform: 'slack',
        workspace_name: 'Avibe',
        bot_name: 'avibe',
        verified_at: verifiedAt,
      }),
    ).toEqual({ first: 'Avibe' });
    expect(
      formatPlatformIdentity('telegram', {
        platform: 'telegram',
        bot_username: '@@demo_bot',
        bot_name: 'Avibe',
        verified_at: verifiedAt,
      }),
    ).toEqual({ first: '@demo_bot', second: 'Avibe' });
  });
});
