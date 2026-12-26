/* @vitest-environment jsdom */
import { createInstance } from 'i18next';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import zh from '../../../i18n/zh.json';
import type { BotCardWait } from '@/lib/apiClient/types';
import { CardWaitRow } from './CardWaitRow';

const i18n = createInstance();
void i18n.use(initReactI18next).init({ lng: 'zh', resources: { zh: { translation: zh } }, interpolation: { escapeValue: false } });

const wait = (fields: Partial<BotCardWait>): BotCardWait => ({
  kind: 'task', id: 't 1', name: '发布前核对', owner: { session_id: 'ses_pm', title: '产品经理', handle: 'pm', deleted: false },
  lifecycle_state: 'waiting', health: 'healthy', consecutive_failures: 0, problem: false,
  next_run_at: null, waiting_since: null, finished_at: null, runtime: null, ...fields,
});
function Address() {
  const { pathname, search } = useLocation();
  return <output>{pathname + search}</output>;
}
const draw = (fields: Partial<BotCardWait>) => render(
  <I18nextProvider i18n={i18n}><MemoryRouter><CardWaitRow wait={wait(fields)} /><Address /></MemoryRouter></I18nextProvider>,
);

describe("what a partner waits for, on its card", () => {
  beforeEach(() => { vi.useFakeTimers(); vi.setSystemTime(new Date('2026-12-26T10:00:00')); });
  afterEach(() => { cleanup(); vi.useRealTimers(); });

  it('says when a Task comes next, not whose it is, and opens it', () => {
    draw({ next_run_at: new Date('2026-12-26T12:30:00').toISOString() });
    expect(screen.getByRole('button').textContent).toBe('发布前核对今天 12:30');
    fireEvent.click(screen.getByRole('button'));
    expect(screen.getByRole('status').textContent).toBe('/harness?task=t%201');
  });

  it('says how long a Watch has waited, and turns red when it keeps failing', () => {
    draw({ kind: 'watch', id: 'w1', name: '等 CI', waiting_since: new Date('2026-12-26T09:00:00').toISOString() });
    expect(screen.getByRole('button').textContent).toBe('等 CI已等 1 小时');
    cleanup();
    draw({ problem: true, consecutive_failures: 2 });
    expect(screen.getByText('连续失败').className).toContain('text-destructive-ink');
  });
});
