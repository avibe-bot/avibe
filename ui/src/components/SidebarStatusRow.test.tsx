/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { cleanup, render, screen } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it } from 'vitest';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { formatStartupRefusalMessage } from '@/lib/startupRefusal';
import type { RuntimeStatus } from '@/context/StatusContext';
import { RunningStatus, SidebarStatusNotice, SidebarStatusRow } from './SidebarStatusRow';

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

afterEach(() => {
  cleanup();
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
    expect(alert.textContent).toBe(
      "Not enough free disk space, so Avibe didn't start; nothing was changed. Free at least 2.2 GB on the disk that holds /Volumes/Data/Avibe/state, then choose Start.",
    );
    expect(alert.className).toContain('break-words');
    expect(alert.className).toContain('[overflow-wrap:anywhere]');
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
    expect(screen.getByRole('alert').textContent).toBe(
      "Not enough free disk space, so Avibe didn't start. Free at least 2.2 GB on the disk that holds /Volumes/Data/Avibe/state, then choose Start.",
    );
    cleanup();

    renderRow({ state: 'stopped', startup_refusal: refusal }, 'zh');
    expect(screen.getByText('已停止')).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toBe(
      '磁盘空间不够，Avibe 没有启动。请在 /Volumes/Data/Avibe/state 所在的磁盘上腾出至少 2.2 GB，然后点「启动」。',
    );
  });
});
