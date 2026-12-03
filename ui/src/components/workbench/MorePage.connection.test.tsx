/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import type { RuntimeStatus } from '@/context/StatusContext';
import { MoreConnectionSection } from './MorePage';

const api = vi.hoisted(() => ({ getConfig: vi.fn() }));
const statusContext = vi.hoisted(() => ({
  status: { state: 'stopped' } as RuntimeStatus,
  health: true,
  refreshStatus: vi.fn(),
  control: vi.fn(),
  controlPending: null as string | null,
}));
const authorization = vi.hoisted(() => ({
  capabilities: { can_manage_instance: true },
}));

vi.mock('../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../../context/StatusContext', () => ({ useStatus: () => statusContext }));
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => authorization,
}));
vi.mock('../VersionBadge', () => ({ VersionBadge: () => <span data-testid="version-badge">v3.2.11</span> }));

const renderSection = (lng: 'en' | 'zh' = 'en') => {
  const i18n = createInstance();
  void i18n.use(initReactI18next).init({
    lng,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
    initImmediate: false,
  });
  return render(
    <I18nextProvider i18n={i18n}>
      <MoreConnectionSection />
    </I18nextProvider>,
  );
};

afterEach(() => {
  cleanup();
  statusContext.status = { state: 'stopped' };
  statusContext.controlPending = null;
  authorization.capabilities = { can_manage_instance: true };
  vi.clearAllMocks();
});

describe('MoreConnectionSection startup refusal', () => {
  const refusal = {
    kind: 'insufficient_disk_space' as const,
    need_bytes: 2_100_000_001,
    path: '/Volumes/Data/Avibe/state',
    nothing_changed: true,
  };

  it('renders unchanged when startup_refusal is absent', async () => {
    api.getConfig.mockResolvedValue({});
    const { container } = renderSection('en');

    expect(await screen.findByText('Stopped')).toBeTruthy();
    expect(container.querySelector('[data-startup-refusal]')).toBeNull();
    expect(screen.queryByRole('button', { name: en.common.start })).toBeNull();
  });

  it('shows the refusal sentence and Start button in the phone drawer and disables while pending', async () => {
    api.getConfig.mockResolvedValue({});
    statusContext.status = { state: 'stopped', startup_refusal: refusal };

    let resolveStart: (() => void) | null = null;
    statusContext.control.mockImplementation(
      () => new Promise<void>((resolve) => { resolveStart = resolve; }),
    );
    renderSection('zh');

    const alert = await screen.findByRole('alert');
    expect(alert.querySelector('p')?.textContent).toBe(
      '磁盘空间不够，Avibe 没有启动，数据没有改动。请在 /Volumes/Data/Avibe/state 所在的磁盘上腾出至少 2.2 GB，然后点「启动」。',
    );
    const startButton = screen.getByRole('button', { name: zh.common.start }) as HTMLButtonElement;
    expect(startButton.disabled).toBe(false);

    await userEvent.click(startButton);
    expect(statusContext.control).toHaveBeenCalledWith('start');
    expect(startButton.disabled).toBe(true);
    expect(startButton.getAttribute('aria-busy')).toBe('true');

    resolveStart?.();
    await waitFor(() => expect(startButton.disabled).toBe(false));
  });
});
