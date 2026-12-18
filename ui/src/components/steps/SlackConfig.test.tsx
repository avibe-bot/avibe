/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { act, cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({
  slackManifest: vi.fn(),
  slackAuthTest: vi.fn(),
}));
const authzState = vi.hoisted(() => ({
  capabilities: {
    is_instance_owner: true,
    can_manage_access_members: true,
    can_manage_instance: true,
  },
  provisional: false,
}));

vi.mock('../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => authzState,
}));

import { ToastProvider } from '../../context/ToastProvider';
import en from '../../i18n/en.json';
import { SlackConfig } from './SlackConfig';

const slackData = {
  slack: {
    has_bot_token: true,
    has_app_token: true,
  },
};

const renderSlackConfig = () => {
  const i18n = createInstance();
  void i18n.use(initReactI18next).init({
    lng: 'en',
    resources: { en: { translation: en } },
    interpolation: { escapeValue: false },
  });
  return render(
    <I18nextProvider i18n={i18n}>
      <ToastProvider>
        <SlackConfig data={slackData} onNext={vi.fn()} embedded onApply={vi.fn()} onCancel={vi.fn()} />
      </ToastProvider>
    </I18nextProvider>,
  );
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  authzState.provisional = false;
  authzState.capabilities = {
    is_instance_owner: true,
    can_manage_access_members: true,
    can_manage_instance: true,
  };
});

describe('SlackConfig Step 4 validation pill', () => {
  it('appends workspace and bot names from /api/slack/auth_test response for Owner', async () => {
    api.slackManifest.mockResolvedValue({ ok: true, manifest: '{}', manifest_compact: '{}' });
    api.slackAuthTest.mockResolvedValue({
      ok: true,
      response: { ok: true, team: 'Acme Labs', user: 'Avibe' },
    });

    renderSlackConfig();

    await userEvent.click(await screen.findByRole('button', { name: en.slackConfig.validateTokens }));

    const pill = await screen.findByTestId('slack-validation-pill');
    expect(pill.textContent).toBe(`${en.slackConfig.tokenValidated} · Acme Labs · Avibe`);
    expect(api.slackAuthTest).toHaveBeenCalledTimes(1);
  });

  it('keeps the plain validation pill when names are missing or viewer is not Owner', async () => {
    api.slackManifest.mockResolvedValue({ ok: true, manifest: '{}', manifest_compact: '{}' });
    api.slackAuthTest.mockResolvedValue({ ok: true, response: { ok: true } });

    const { unmount } = renderSlackConfig();
    await userEvent.click(await screen.findByRole('button', { name: en.slackConfig.validateTokens }));
    expect((await screen.findByTestId('slack-validation-pill')).textContent).toBe(en.slackConfig.tokenValidated);
    unmount();

    vi.clearAllMocks();
    authzState.capabilities = {
      is_instance_owner: false,
      can_manage_access_members: false,
      can_manage_instance: false,
    };
    api.slackManifest.mockResolvedValue({ ok: true, manifest: '{}', manifest_compact: '{}' });
    api.slackAuthTest.mockResolvedValue({
      ok: true,
      response: { ok: true, team: 'Secret Team', user: 'Secret Bot' },
    });

    renderSlackConfig();
    await userEvent.click(await screen.findByRole('button', { name: en.slackConfig.validateTokens }));
    const pill = await screen.findByTestId('slack-validation-pill');
    expect(pill.textContent).toBe(en.slackConfig.tokenValidated);
    expect(pill.textContent).not.toContain('Secret Team');
  });

  it('sanitizes and bounds untrusted Slack auth_test team and user strings as plain text', async () => {
    api.slackManifest.mockResolvedValue({ ok: true, manifest: '{}', manifest_compact: '{}' });
    api.slackAuthTest.mockResolvedValue({
      ok: true,
      response: {
        ok: true,
        team: '<b>Acme\nLabs</b>\u202E',
        user: 'B'.repeat(100),
      },
    });

    const { container } = renderSlackConfig();
    await userEvent.click(await screen.findByRole('button', { name: en.slackConfig.validateTokens }));

    const pill = await screen.findByTestId('slack-validation-pill');
    expect(pill.textContent).toBe(`${en.slackConfig.tokenValidated} · <b>Acme Labs</b> · ${'B'.repeat(80)}`);
    expect(container.querySelector('b')).toBeNull();
  });

  it('drops validated workspace and bot names when bot token is edited after or during validation', async () => {
    api.slackManifest.mockResolvedValue({ ok: true, manifest: '{}', manifest_compact: '{}' });
    api.slackAuthTest.mockResolvedValueOnce({
      ok: true,
      response: { ok: true, team: 'Workspace A', user: 'Bot A' },
    });

    renderSlackConfig();

    await userEvent.click(await screen.findByRole('button', { name: en.slackConfig.validateTokens }));
    expect((await screen.findByTestId('slack-validation-pill')).textContent).toBe(
      `${en.slackConfig.tokenValidated} · Workspace A · Bot A`,
    );

    // Open Step 2 and edit bot token: pill reverts to plain validated copy without stale Workspace A names.
    await userEvent.click(screen.getByText(en.slackConfig.step2Title));
    await userEvent.type(screen.getByPlaceholderText(en.slackConfig.botTokenPlaceholder), 'xoxb-second-workspace');
    expect(screen.getByTestId('slack-validation-pill').textContent).toBe(en.slackConfig.tokenValidated);

    // Start an in-flight test for the edited token, then edit again before it resolves.
    let resolveInFlight: ((value: unknown) => void) | null = null;
    api.slackAuthTest.mockImplementationOnce(
      () => new Promise((resolve) => { resolveInFlight = resolve; }),
    );
    await userEvent.click(screen.getByRole('button', { name: en.slackConfig.validateTokens }));
    await userEvent.click(screen.getByText(en.slackConfig.step2Title));
    await userEvent.type(screen.getByPlaceholderText(en.slackConfig.botTokenPlaceholder), '-edited');
    await act(async () => {
      resolveInFlight?.({
        ok: true,
        response: { ok: true, team: 'Workspace B', user: 'Bot B' },
      });
      await Promise.resolve();
    });

    const pill = await screen.findByTestId('slack-validation-pill');
    expect(pill.textContent).toBe(en.slackConfig.tokenValidated);
    expect(pill.textContent).not.toContain('Workspace B');
  });
});
