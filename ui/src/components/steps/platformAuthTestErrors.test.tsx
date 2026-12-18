/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({
  slackManifest: vi.fn(),
  slackAuthTest: vi.fn(),
  discordAuthTest: vi.fn(),
  discordGuilds: vi.fn(),
  telegramAuthTest: vi.fn(),
  larkAuthTest: vi.fn(),
  larkTempWsStart: vi.fn(),
  larkTempWsStop: vi.fn(),
}));

vi.mock('../../context/ApiContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../context/ApiContext')>();
  return { ...actual, useApi: () => api };
});
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    capabilities: {
      is_instance_owner: true,
      can_manage_access_members: true,
      can_manage_instance: true,
    },
    provisional: false,
  }),
}));

import { ApiError } from '../../context/ApiContext';
import { ToastProvider } from '../../context/ToastProvider';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { DiscordConfig } from './DiscordConfig';
import { LarkConfig } from './LarkConfig';
import { SlackConfig } from './SlackConfig';
import { TelegramConfig } from './TelegramConfig';

type Locale = 'zh' | 'en';
const bundles = { zh, en } as const;

const ERROR_CASES: Array<[string, (bundle: typeof en) => string]> = [
  ['unauthorized', (b) => b.platform.validationErrors.invalidCredentials],
  ['invalid_auth', (b) => b.platform.validationErrors.invalidCredentials],
  ['not_authed', (b) => b.platform.validationErrors.invalidCredentials],
  ['token_revoked', (b) => b.platform.validationErrors.tokenExpiredOrRevoked],
  ['token_expired', (b) => b.platform.validationErrors.tokenExpiredOrRevoked],
  ['missing_scope', (b) => b.platform.validationErrors.missingScope],
  ['invalid_proxy', (b) => b.platform.validationErrors.invalidProxy],
  ['network', (b) => b.platform.validationErrors.network],
  ['invalid_response', (b) => b.platform.validationErrors.invalidResponse],
  ['provider_error', (b) => b.platform.validationErrors.failed],
  ['unexpected_raw_code_999', (b) => b.platform.validationErrors.failed],
  ['constructor', (b) => b.platform.validationErrors.failed],
  ['', (b) => b.platform.validationErrors.failed],
];

const renderWithI18n = (node: React.ReactElement, lng: Locale) => {
  const i18n = createInstance();
  void i18n.use(initReactI18next).init({
    lng,
    resources: { zh: { translation: zh }, en: { translation: en } },
    interpolation: { escapeValue: false },
  });
  return render(
    <I18nextProvider i18n={i18n}>
      <ToastProvider>{node}</ToastProvider>
    </I18nextProvider>,
  );
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const PLATFORMS = [
  {
    name: 'SlackConfig',
    mockMethod: () => api.slackAuthTest,
    buttonLabel: (b: typeof en) => b.slackConfig.validateTokens,
    render: (lng: Locale) => {
      api.slackManifest.mockResolvedValue({ ok: true, manifest: '{}', manifest_compact: '{}' });
      return renderWithI18n(
        <SlackConfig
          data={{ slack: { has_bot_token: true, has_app_token: true } }}
          onNext={vi.fn()}
          embedded
          onApply={vi.fn()}
          onCancel={vi.fn()}
        />,
        lng,
      );
    },
  },
  {
    name: 'DiscordConfig',
    mockMethod: () => api.discordAuthTest,
    buttonLabel: (b: typeof en) => b.discordConfig.validateToken,
    render: (lng: Locale) =>
      renderWithI18n(
        <DiscordConfig
          data={{ discord: { has_bot_token: true } }}
          onNext={vi.fn()}
          embedded
          onApply={vi.fn()}
          onCancel={vi.fn()}
        />,
        lng,
      ),
  },
  {
    name: 'TelegramConfig',
    mockMethod: () => api.telegramAuthTest,
    buttonLabel: (b: typeof en) => b.telegramConfig.validateToken,
    openStep: async (b: typeof en) => {
      await userEvent.click(screen.getByText(b.telegramConfig.step2Title));
    },
    render: (lng: Locale) =>
      renderWithI18n(
        <TelegramConfig
          data={{ telegram: { has_bot_token: true } }}
          onNext={vi.fn()}
          embedded
          onApply={vi.fn()}
          onCancel={vi.fn()}
        />,
        lng,
      ),
  },
  {
    name: 'LarkConfig',
    mockMethod: () => api.larkAuthTest,
    buttonLabel: (b: typeof en) => b.larkConfig.validateCredentials,
    render: (lng: Locale) => {
      api.larkTempWsStop.mockResolvedValue({ ok: true });
      return renderWithI18n(
        <LarkConfig
          data={{ lark: { app_id: 'cli_a123', has_app_secret: true, domain: 'feishu' } }}
          onNext={vi.fn()}
          embedded
          onApply={vi.fn()}
          onCancel={vi.fn()}
        />,
        lng,
      );
    },
  },
] as const;

describe('platform auth_test error code localization', () => {
  for (const platform of PLATFORMS) {
    describe(platform.name, () => {
      it.each(ERROR_CASES)('renders localized zh + en copy for %j without exposing the raw code', async (code, pickExpected) => {
        for (const lng of ['zh', 'en'] as const) {
          platform.mockMethod().mockResolvedValueOnce({ ok: false, error: code });
          platform.render(lng);
          const bundle = bundles[lng];
          if ('openStep' in platform) {
            await platform.openStep(bundle);
          }
          await userEvent.click(await screen.findByRole('button', { name: platform.buttonLabel(bundle) }));
          const expected = pickExpected(bundle);
          const messageEl = await screen.findByText(expected);
          expect(messageEl.textContent).toBe(expected);
          if (code && (lng === 'zh' || code !== 'network')) {
            expect(messageEl.textContent).not.toContain(code);
          }
          cleanup();
        }
      });

      it('shows the service-unreachable message when the Avibe request rejects', async () => {
        for (const lng of ['zh', 'en'] as const) {
          platform.mockMethod().mockRejectedValueOnce(new Error('raw transport boom'));
          platform.render(lng);
          const bundle = bundles[lng];
          if ('openStep' in platform) {
            await platform.openStep(bundle);
          }
          await userEvent.click(await screen.findByRole('button', { name: platform.buttonLabel(bundle) }));
          const messageEl = await screen.findByText(bundle.platform.validationErrors.serviceUnavailable);
          expect(messageEl.textContent).toBe(bundle.platform.validationErrors.serviceUnavailable);
          expect(screen.queryByText(/raw transport boom|Request failed/i)).toBeNull();
          cleanup();
        }
      });

      it('maps rejected 403 ApiError to invalid credentials rather than service unreachable', async () => {
        platform.mockMethod().mockRejectedValueOnce(new ApiError('Forbidden', 403, 'instance_access_forbidden'));
        platform.render('en');
        if ('openStep' in platform) {
          await platform.openStep(en);
        }
        await userEvent.click(await screen.findByRole('button', { name: platform.buttonLabel(en) }));
        expect(await screen.findByText(en.platform.validationErrors.invalidCredentials)).toBeTruthy();
        expect(screen.queryByText(/instance_access_forbidden/i)).toBeNull();
      });
    });
  }
});
