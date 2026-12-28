// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type { OpencodeProvider } from '@/context/ApiContext';

import { OpencodeProviderConfig } from './OpencodeProviderConfig';
import { providerOauthSignedIn } from './opencodeProviderAuth';

const mocks = vi.hoisted(() => ({
  getOpencodeProviders: vi.fn(),
  deleteOpencodeProviderAuth: vi.fn(),
  deleteOpencodeCustomProvider: vi.fn(),
  setPermissionAllowed: vi.fn(),
  showToast: vi.fn(),
}));

vi.mock('@/context/ApiContext', () => ({ useApi: () => mocks }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => mocks }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock('../shared/useBackendRuntime', () => ({
  useBackendRuntime: () => ({ loaded: true, enabled: true, cliStatus: 'ok' }),
}));
vi.mock('../shared/useOpencodePermission', () => ({ useOpencodePermission: () => mocks }));
vi.mock('../models/useModelHubCapability', () => ({ useModelHubCapability: () => false }));
vi.mock('../shared/BackendRuntimeCard', () => ({ BackendRuntimeCard: () => null }));
vi.mock('./BackendConnectionForm', () => ({ BackendConnectionForm: () => null }));
vi.mock('../OpencodeProviderTestPanel', () => ({ OpencodeProviderTestPanel: () => null }));

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

const baseProvider: OpencodeProvider = {
  id: 'openai',
  name: 'OpenAI',
  description: '',
  configured: false,
  oauth_available: true,
  local: false,
  models: [],
};

describe('providerOauthSignedIn', () => {
  // Regression: an API-key save marks the provider ``configured``, and the
  // in-card OAuth panel used to render "OAuth credentials stored" off that
  // flag alone. The panel must only report signed-in for a stored OAuth
  // entry — property: signed-in follows the active auth type, never the
  // configured badge.
  it('is false for a provider configured with an API key', () => {
    expect(
      providerOauthSignedIn({
        ...baseProvider,
        configured: true,
        has_auth: true,
        active_auth_type: 'api',
        api_key_masked: 'sk-9d68•••8819',
      }),
    ).toBe(false);
  });

  it('is true only while the active auth type is oauth', () => {
    expect(
      providerOauthSignedIn({
        ...baseProvider,
        configured: true,
        has_auth: true,
        active_auth_type: 'oauth',
      }),
    ).toBe(true);
  });

  it('is false when no auth type is reported (unconfigured, local, or custom)', () => {
    expect(providerOauthSignedIn({ ...baseProvider })).toBe(false);
    expect(
      providerOauthSignedIn({
        ...baseProvider,
        configured: true,
        local: true,
        oauth_available: false,
      }),
    ).toBe(false);
    expect(
      providerOauthSignedIn({
        ...baseProvider,
        configured: true,
        custom: true,
        oauth_available: false,
        active_auth_type: null,
      }),
    ).toBe(false);
  });
});

describe('OpencodeProviderConfig destructive action buttons', () => {
  it('disables the clicked destructive button while its own request is in flight', async () => {
    const customProvider: OpencodeProvider = {
      id: 'my-relay',
      name: 'My Relay',
      description: '',
      configured: true,
      has_auth: true,
      active_auth_type: 'api',
      api_key_masked: 'sk-1234•••9999',
      custom: true,
      local: false,
      oauth_available: false,
      models: [],
    };
    mocks.getOpencodeProviders.mockResolvedValue({
      ok: true,
      permission_allowed: true,
      providers: [customProvider],
    });

    let resolveRemoveAuth: ((value: { ok: boolean }) => void) | undefined;
    let resolveDeleteProvider: ((value: { ok: boolean }) => void) | undefined;
    mocks.deleteOpencodeProviderAuth.mockImplementation(
      () => new Promise((resolve) => { resolveRemoveAuth = resolve; }),
    );
    mocks.deleteOpencodeCustomProvider.mockImplementation(
      () => new Promise((resolve) => { resolveDeleteProvider = resolve; }),
    );
    vi.spyOn(window, 'confirm').mockReturnValue(true);

    render(<OpencodeProviderConfig />);
    fireEvent.click(await screen.findByRole('button', { name: /My Relay/ }));

    const removeAuthButton = screen.getByRole('button', { name: 'settings.backends.opencodeProviderRemove' });
    const deleteProviderButton = screen.getByRole('button', { name: 'settings.backends.opencodeCustomProviderRemove' });

    fireEvent.click(removeAuthButton);
    await waitFor(() => expect(mocks.deleteOpencodeProviderAuth).toHaveBeenCalledWith('my-relay'));
    expect((removeAuthButton as HTMLButtonElement).disabled).toBe(true);
    expect(removeAuthButton.querySelector('.animate-spin')).not.toBeNull();
    expect(deleteProviderButton.querySelector('.animate-spin')).toBeNull();
    resolveRemoveAuth?.({ ok: true });
    await waitFor(() => expect((removeAuthButton as HTMLButtonElement).disabled).toBe(false));

    fireEvent.click(deleteProviderButton);
    await waitFor(() => expect(mocks.deleteOpencodeCustomProvider).toHaveBeenCalledWith('my-relay'));
    expect((deleteProviderButton as HTMLButtonElement).disabled).toBe(true);
    expect(deleteProviderButton.querySelector('.animate-spin')).not.toBeNull();
    expect(removeAuthButton.querySelector('.animate-spin')).toBeNull();
    resolveDeleteProvider?.({ ok: true });
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'settings.backends.opencodeCustomProviderRemove' })).toBeNull(),
    );
  });

  it('shows an error toast when removing auth or deleting a custom provider fails', async () => {
    const customProvider: OpencodeProvider = {
      id: 'my-relay',
      name: 'My Relay',
      description: '',
      configured: true,
      has_auth: true,
      active_auth_type: 'api',
      api_key_masked: 'sk-1234•••9999',
      custom: true,
      local: false,
      oauth_available: false,
      models: [],
    };
    mocks.getOpencodeProviders.mockResolvedValue({
      ok: true,
      permission_allowed: true,
      providers: [customProvider],
    });
    const refusal = 'Your OpenCode configuration uses opencode.jsonc.';
    mocks.deleteOpencodeProviderAuth.mockResolvedValue({ ok: false, message: refusal });
    mocks.deleteOpencodeCustomProvider.mockResolvedValue({ ok: false, message: refusal });
    vi.spyOn(window, 'confirm').mockReturnValue(true);

    render(<OpencodeProviderConfig />);
    fireEvent.click(await screen.findByRole('button', { name: /My Relay/ }));

    const removeAuthButton = screen.getByRole('button', { name: 'settings.backends.opencodeProviderRemove' });
    const deleteProviderButton = screen.getByRole('button', { name: 'settings.backends.opencodeCustomProviderRemove' });

    fireEvent.click(removeAuthButton);
    await waitFor(() => expect(mocks.showToast).toHaveBeenCalledWith(refusal, 'error'));
    expect((removeAuthButton as HTMLButtonElement).disabled).toBe(false);

    mocks.showToast.mockClear();
    fireEvent.click(deleteProviderButton);
    await waitFor(() => expect(mocks.showToast).toHaveBeenCalledWith(refusal, 'error'));
    expect((deleteProviderButton as HTMLButtonElement).disabled).toBe(false);
  });
});
