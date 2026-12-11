/* @vitest-environment jsdom */

import { act, cleanup, render } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { UserList } from './UserList';

const api = vi.hoisted(() => ({
  getConfig: vi.fn(),
  getSettings: vi.fn(),
  getUsers: vi.fn(),
  getBindCodes: vi.fn(),
}));

vi.mock('../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    capabilities: { can_manage_access_members: true },
  }),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

beforeEach(() => {
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
  api.getConfig.mockResolvedValue({ platform: 'slack', platforms: { enabled: [] } });
  api.getSettings.mockResolvedValue({ agent_catalog: { agents: [] } });
  api.getUsers.mockResolvedValue({ ok: true, users: {} });
});

afterEach(() => {
  vi.useRealTimers();
  cleanup();
  vi.clearAllMocks();
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
});

describe('UserList bind-code countdown timer', () => {
  it('does not start a 1s interval when there are no active expiring bind codes', async () => {
    vi.useFakeTimers();
    const intervalSpy = vi.spyOn(window, 'setInterval');
    api.getBindCodes.mockResolvedValue({
      ok: true,
      bind_codes: [
        {
          code: 'ONCE123',
          type: 'one_time',
          created_at: '2026-12-10T00:00:00Z',
          expires_at: null,
          is_active: true,
          used_by: [],
        },
      ],
    });

    const view = render(
      <MemoryRouter>
        <UserList />
      </MemoryRouter>,
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(intervalSpy).not.toHaveBeenCalled();
    view.unmount();
    intervalSpy.mockRestore();
  });

  it('runs the 1s countdown only while an active expiring code exists and the tab is visible', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-10T10:00:00Z'));
    const intervalSpy = vi.spyOn(window, 'setInterval');
    const clearSpy = vi.spyOn(window, 'clearInterval');
    api.getBindCodes.mockResolvedValue({
      ok: true,
      bind_codes: [
        {
          code: 'TEMP999',
          type: 'expiring',
          created_at: '2026-12-10T09:00:00Z',
          expires_at: '2026-12-10T10:05:00Z',
          is_active: true,
          used_by: [],
        },
      ],
    });

    const view = render(
      <MemoryRouter>
        <UserList />
      </MemoryRouter>,
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(intervalSpy).toHaveBeenCalledTimes(1);

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
    expect(clearSpy).toHaveBeenCalledTimes(1);

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    expect(intervalSpy).toHaveBeenCalledTimes(2);

    view.unmount();
    intervalSpy.mockRestore();
    clearSpy.mockRestore();
  });
});
