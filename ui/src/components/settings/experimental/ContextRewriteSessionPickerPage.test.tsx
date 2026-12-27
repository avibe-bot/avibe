/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const settingGet = vi.hoisted(() => vi.fn());
const listSessions = vi.hoisted(() => vi.fn());

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock('@/context/BotsContext', () => ({
  useBots: () => ({ botForSession: () => undefined, displayName: () => '' }),
}));
vi.mock('../SettingsPageShell', () => ({
  SettingsPageShell: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}));
vi.mock('./contextRewriteApi', () => ({
  contextRewriteSettingApi: { get: settingGet },
}));
vi.mock('./sourceFilterApi', () => ({
  sourceFilterApi: { listSessions },
}));

import { ContextRewriteSessionPickerPage } from './ContextRewriteSessionPickerPage';

const sessionRow = {
  id: 'ses_1',
  title: 'Release prep',
  kind: 'session',
  selectable: true,
  agent_status: 'idle',
  scope_label: 'avibe',
  platform: 'avibe',
  agent_name: 'vibey',
};

beforeEach(() => {
  settingGet.mockReset();
  listSessions.mockReset();
});

afterEach(cleanup);

describe('ContextRewriteSessionPickerPage load errors and refusal handling', () => {
  it('shows setting loadFailed instead of featureOff, suppresses pickerEmpty on list failure, keeps rows on 500 refresh, and drops them on 403', async () => {
    settingGet
      .mockRejectedValueOnce(Object.assign(new Error('boom'), { status: 500 }))
      .mockResolvedValueOnce({ enabled: true });
    listSessions
      .mockRejectedValueOnce(Object.assign(new Error('list down'), { status: 500 }))
      .mockResolvedValueOnce({ sessions: [sessionRow], next_page: null })
      .mockRejectedValueOnce(Object.assign(new Error('transient'), { status: 503 }))
      .mockRejectedValueOnce(Object.assign(new Error('forbidden'), { status: 403 }));

    render(
      <MemoryRouter>
        <ContextRewriteSessionPickerPage />
      </MemoryRouter>,
    );

    const settingAlert = await screen.findByRole('alert');
    expect(settingAlert.textContent).toContain('settings.experimental.contextRewrite.loadFailed');
    expect(screen.queryByText('settings.experimental.contextRewrite.errors.featureOff')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    await waitFor(() =>
      expect(screen.getByRole('alert').textContent).toContain('settings.experimental.contextRewrite.errors.unavailable'),
    );
    expect(screen.queryByText('settings.experimental.contextRewrite.pickerEmpty')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    expect(await screen.findByText('Release prep')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'settings.experimental.contextRewrite.refresh' }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('waits.loadError'));
    expect(screen.getByText('Release prep')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'settings.experimental.contextRewrite.refresh' }));
    await waitFor(() =>
      expect(screen.getByRole('alert').textContent).toContain('settings.experimental.contextRewrite.errors.unavailable'),
    );
    expect(screen.queryByText('Release prep')).toBeNull();
  });
});
