/** @vitest-environment jsdom */

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({
  getSystemCredentialsHealth: vi.fn(),
}));

vi.mock('@/context/ApiContext', () => ({ useApi: () => api }));

import i18n from '../../i18n';
import en from '../../i18n/en.json';
import { RemoteAccessStorageDiagnostics } from './SettingsDiagnosticsPage';

describe('RemoteAccessStorageDiagnostics', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('en');
    api.getSystemCredentialsHealth.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('renders only when remote_access_storage is plain_headless', async () => {
    api.getSystemCredentialsHealth.mockResolvedValue({
      state: 'ok',
      affected_platforms: [],
      remote_access: 'ok',
      remote_access_storage: 'plain_headless',
    });

    const first = render(<RemoteAccessStorageDiagnostics />);
    expect(await screen.findByText(en.settings.remoteAccessStorage.title)).toBeTruthy();
    expect(screen.getByText(en.settings.remoteAccessStorage.description)).toBeTruthy();
    first.unmount();

    api.getSystemCredentialsHealth.mockResolvedValue({
      state: 'ok',
      affected_platforms: [],
      remote_access: 'ok',
      remote_access_storage: 'sealed',
    });
    const second = render(<RemoteAccessStorageDiagnostics />);
    await Promise.resolve();
    expect(screen.queryByText(en.settings.remoteAccessStorage.description)).toBeNull();
    second.unmount();
  });
});
