/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { formatStartupRefusalMessage } from '@/lib/startupRefusal';
import { useStatus, type RuntimeStatus } from '@/context/StatusContext';
import { StatusProvider } from '@/context/StatusProvider';
import { ServiceStartButton } from './ServiceStartButton';
import { RunningStatus, SidebarStatusNotice, SidebarStatusRow } from './SidebarStatusRow';
import { ChatOfflineNotice } from './workbench/ChatOfflineState';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));

const makeI18n = (lng: 'en' | 'zh') => {
  const i18n = createInstance();
  void i18n.use(initReactI18next).init({
    lng,
    resources: {
      en: { translation: en },
      zh: { translation: zh },
    },
    interpolation: { escapeValue: false },
    initImmediate: false,
  });
  return i18n;
};

const renderRow = (status: RuntimeStatus, lng: 'en' | 'zh' = 'en') => {
  const i18n = makeI18n(lng);
  const running = status.state === 'running';
  const refusalMessage = formatStartupRefusalMessage(status, i18n.t.bind(i18n));
  return render(
    <I18nextProvider i18n={i18n}>
      <SidebarStatusRow
        status={<RunningStatus running={running} />}
        version={<span>v3.2.11</span>}
        notice={refusalMessage ? <SidebarStatusNotice message={refusalMessage} /> : undefined}
      />
    </I18nextProvider>,
  );
};

const LiveSidebarAndSettingsStart = () => {
  const { status } = useStatus();
  const running = status.state === 'running';
  const i18n = makeI18n('en');
  const refusalMessage = formatStartupRefusalMessage(status, i18n.t.bind(i18n));
  return (
    <I18nextProvider i18n={i18n}>
      <div data-testid="sidebar-surface">
        <SidebarStatusRow
          status={<RunningStatus running={running} />}
          version={<span>v3.2.11</span>}
          notice={
            refusalMessage ? (
              <SidebarStatusNotice message={refusalMessage} action={<ServiceStartButton />} />
            ) : undefined
          }
        />
      </div>
      <div data-testid="settings-surface">
        {!running && <ServiceStartButton />}
      </div>
    </I18nextProvider>
  );
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe('SidebarStatusRow startup refusal', () => {
  it('renders identically to today when startup_refusal is absent', () => {
    const stopped = renderRow({ state: 'stopped' }, 'en');
    const htmlWithoutNotice = stopped.container.innerHTML;
    expect(stopped.container.firstElementChild?.hasAttribute('data-sidebar-status-row')).toBe(true);
    expect(stopped.container.querySelector('[data-sidebar-status-group]')).toBeNull();
    expect(stopped.container.querySelector('[data-startup-refusal]')).toBeNull();
    cleanup();

    const baseline = render(
      <I18nextProvider i18n={makeI18n('en')}>
        <SidebarStatusRow status={<RunningStatus running={false} />} version={<span>v3.2.11</span>} />
      </I18nextProvider>,
    );
    expect(htmlWithoutNotice).toBe(baseline.container.innerHTML);
  });

  it('shows the exact English refusal under Stopped without replacing the status row', () => {
    const { container } = renderRow(
      {
        state: 'stopped',
        startup_refusal: {
          kind: 'insufficient_disk_space',
          need_bytes: 2_100_000_001,
          path: '/Volumes/Data/Avibe/state',
          nothing_changed: true,
        },
      },
      'en',
    );

    expect(screen.getByText('Stopped')).toBeTruthy();
    expect(screen.getByText('v3.2.11')).toBeTruthy();
    const alert = screen.getByRole('alert');
    const text = alert.querySelector('p')!;
    expect(text.textContent).toBe(
      "Not enough free disk space, so Avibe didn't start; nothing was changed. Free at least 2.2 GB on the disk that holds /Volumes/Data/Avibe/state, then choose Start.",
    );
    expect(text.className).toContain('break-words');
    expect(text.className).toContain('[overflow-wrap:anywhere]');
    expect(container.querySelector('[data-sidebar-status-row]')?.className).toContain('h-8');
  });

  it('omits nothing-was-changed when nothing_changed is false in English and Chinese', () => {
    const refusal = {
      kind: 'insufficient_disk_space' as const,
      need_bytes: 2_100_000_001,
      path: '/Volumes/Data/Avibe/state',
      nothing_changed: false,
    };

    renderRow({ state: 'stopped', startup_refusal: refusal }, 'en');
    expect(screen.getByRole('alert').querySelector('p')?.textContent).toBe(
      "Not enough free disk space, so Avibe didn't start. Free at least 2.2 GB on the disk that holds /Volumes/Data/Avibe/state, then choose Start.",
    );
    cleanup();

    renderRow({ state: 'stopped', startup_refusal: refusal }, 'zh');
    expect(screen.getByText('已停止')).toBeTruthy();
    expect(screen.getByRole('alert').querySelector('p')?.textContent).toBe(
      '磁盘空间不够，Avibe 没有启动。请在 /Volumes/Data/Avibe/state 所在的磁盘上腾出至少 2.2 GB，然后点「启动」。',
    );
  });

  it('shares the Start action and pending/error state between the sidebar box and Settings', async () => {
    const refusal = {
      kind: 'insufficient_disk_space' as const,
      need_bytes: 2_100_000_001,
      path: '/Volumes/Data/Avibe/state',
      nothing_changed: true,
    };
    vi.spyOn(globalThis, 'fetch').mockImplementation(
      async () => new Response(JSON.stringify({ state: 'stopped', startup_refusal: refusal }), { status: 200 }),
    );
    vi.spyOn(console, 'error').mockImplementation(() => {});

    let resolveControl: ((response: Response) => void) | null = null;
    apiFetch.mockImplementation(
      () => new Promise<Response>((resolve) => { resolveControl = resolve; }),
    );

    render(
      <StatusProvider>
        <LiveSidebarAndSettingsStart />
      </StatusProvider>,
    );

    const sidebarButton = (await waitFor(() => {
      const btn = screen.getByTestId('sidebar-surface').querySelector('button');
      expect(btn).toBeTruthy();
      return btn!;
    })) as HTMLButtonElement;
    const settingsButton = screen.getByTestId('settings-surface').querySelector('button') as HTMLButtonElement;

    // Idle state: both enabled, neither busy.
    expect(sidebarButton.disabled).toBe(false);
    expect(settingsButton.disabled).toBe(false);
    expect(sidebarButton.getAttribute('aria-busy')).toBeNull();

    // Click Start in the sidebar box -> calls POST /api/control { action: 'start' } and disables BOTH buttons.
    await userEvent.click(sidebarButton);
    expect(apiFetch).toHaveBeenCalledTimes(1);
    expect(apiFetch).toHaveBeenCalledWith(
      '/api/control',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ action: 'start' }),
      }),
    );
    expect(sidebarButton.disabled).toBe(true);
    expect(settingsButton.disabled).toBe(true);
    expect(sidebarButton.getAttribute('aria-busy')).toBe('true');
    expect(settingsButton.getAttribute('aria-busy')).toBe('true');
    expect(sidebarButton.querySelector('.animate-spin')).toBeTruthy();
    expect(settingsButton.querySelector('.animate-spin')).toBeTruthy();

    // Reject with still-insufficient disk space -> both buttons re-enable and updated refusal remains shown.
    await act(async () => {
      resolveControl?.(
        new Response(
          JSON.stringify({
            ok: false,
            code: 'insufficient_disk_space',
            status: {
              state: 'stopped',
              startup_refusal: { ...refusal, need_bytes: 1_500_000_001 },
            },
          }),
          { status: 507 },
        ),
      );
    });

    await waitFor(() => {
      expect(sidebarButton.disabled).toBe(false);
      expect(settingsButton.disabled).toBe(false);
    });
    expect(sidebarButton.getAttribute('aria-busy')).toBeNull();
    expect(sidebarButton.querySelector('.animate-spin')).toBeNull();
    expect(screen.getByRole('alert').querySelector('p')?.textContent).toContain('1.6 GB');
  });
});

describe('database_migrating neutral UI state', () => {
  it('shows Starting and the shared sentence in en and zh for SidebarStatusRow and ChatOfflineNotice', () => {
    const enI18n = makeI18n('en');
    render(
      <I18nextProvider i18n={enI18n}>
        <SidebarStatusRow
          status={<RunningStatus running={false} starting />}
          version={<span>v3.2.12</span>}
          notice={<SidebarStatusNotice tone="neutral" message={enI18n.t('common.databaseMigrating')} />}
        />
        <ChatOfflineNotice migrating />
      </I18nextProvider>,
    );
    expect(screen.getByText(en.common.starting)).toBeTruthy();
    expect(screen.queryByText(en.common.stopped)).toBeNull();
    expect(screen.queryByText(en.chat.offline.notice)).toBeNull();
    expect(screen.getAllByText(en.common.databaseMigrating)).toHaveLength(2);
    cleanup();

    const zhI18n = makeI18n('zh');
    render(
      <I18nextProvider i18n={zhI18n}>
        <SidebarStatusRow
          status={<RunningStatus running={false} starting />}
          version={<span>v3.2.12</span>}
          notice={<SidebarStatusNotice tone="neutral" message={zhI18n.t('common.databaseMigrating')} />}
        />
        <ChatOfflineNotice migrating />
      </I18nextProvider>,
    );
    expect(screen.getByText(zh.common.starting)).toBeTruthy();
    expect(screen.queryByText(zh.common.stopped)).toBeNull();
    expect(screen.queryByText(zh.chat.offline.notice)).toBeNull();
    expect(screen.getAllByText(zh.common.databaseMigrating)).toHaveLength(2);
  });
});

it('cuts a long status on the Web and keeps the version whole', () => {
  const { container } = renderRow({ state: 'running' }, 'en');
  expect(container.querySelector('[data-sidebar-status-row]')!.firstElementChild!.classList.contains('min-w-0')).toBe(true);
  expect(container.querySelector('[data-version-trigger]')!.classList.contains('shrink-0')).toBe(true);
});
