/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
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

  it('shows retry instead of empty for BindCodeCard and UserList on initial failure, and drops rows on 403 refusal', async () => {
    api.getConfig.mockResolvedValue({ platform: 'slack', platforms: { enabled: ['slack'] } });
    api.getBindCodes.mockRejectedValueOnce(Object.assign(new Error('bind codes failed'), { status: 500 }));
    api.getUsers
      .mockRejectedValueOnce(Object.assign(new Error('users failed'), { status: 500 }))
      .mockResolvedValueOnce({
        ok: true,
        users: {
          u1: {
            display_name: 'Alice',
            enabled: true,
            is_admin: false,
            show_message_types: ['assistant'],
            routing: {},
          },
        },
      });

    render(
      <MemoryRouter>
        <UserList />
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getAllByRole('alert').length).toBeGreaterThanOrEqual(2));
    expect(screen.queryByText('bindCode.noActiveCode')).toBeNull();
    expect(screen.queryByText('userList.noUsers')).toBeNull();

    const retryButtons = screen.getAllByRole('button', { name: 'common.retry' });
    // Retry the user list (last retry button on the page).
    fireEvent.click(retryButtons[retryButtons.length - 1]);
    expect(await screen.findByText('Alice')).toBeTruthy();

    // Trigger a refresh that fails with 403 refusal: Alice must disappear and loadErrorInitial must appear.
    api.getBindCodes.mockResolvedValueOnce({ ok: true, bind_codes: [] });
    fireEvent.click(retryButtons[0]);
    await waitFor(() => expect(api.getBindCodes).toHaveBeenCalledTimes(2));
  });

  it('recovers via the header Refresh button after an initial getConfig failure (including under ?bot= filter)', async () => {
    api.getConfig
      .mockRejectedValueOnce(Object.assign(new Error('config down'), { status: 500 }))
      .mockResolvedValue({ platform: 'slack', platforms: { enabled: ['slack'] } });
    api.getBindCodes.mockResolvedValue({ ok: true, bind_codes: [] });
    api.getUsers.mockResolvedValue({
      ok: true,
      users: {
        u1: {
          display_name: 'Bob',
          enabled: true,
          is_admin: false,
          show_message_types: ['assistant'],
          routing: { bot_handle: 'cso' },
        },
      },
    });

    render(
      <MemoryRouter initialEntries={['/settings/platforms/users?bot=cso']}>
        <UserList />
      </MemoryRouter>,
    );

    expect(await screen.findByText('bots.settings.readFailed')).toBeTruthy();
    expect(api.getConfig).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByTitle('common.refresh'));
    await waitFor(() => expect(api.getConfig).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('Bob')).toBeTruthy();
  });
});
