/** @vitest-environment jsdom */

// A quota cut ends the Turn, not the work: the notice says the Session continues by
// itself, and 「不用继续」 / "Don't continue" cancels that (docs/plans/quota-auto-continue.md, Q4).
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import type { WorkbenchMessage } from '../../context/ApiContext';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { MessageRow } from './ChatPage';
import { QuotaContinuationCancel } from './QuotaContinuationCancel';

const apiFetch = vi.hoisted(() => vi.fn());
const showToast = vi.hoisted(() => vi.fn());
vi.mock('../../lib/apiFetch', () => ({ apiFetch }));
vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast }) }));

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'zh',
  resources: { en: { translation: en }, zh: { translation: zh } },
  interpolation: { escapeValue: false },
});

// The shapes the backend serves (Q4a): opaque ids, ISO 8601 instants, reset_at only when trusted.
const CANCEL_ROUTE = '/api/sessions/ses_q/quota-continuations/~quota_del_1/cancel';
const pending = {
  id: '~quota_del_1', state: 'pending', cut_turn_id: 'turn-cut', source: 'Claude',
  since: '2026-12-21T13:00:00+00:00', reset_at: '2026-12-22T04:26:00+00:00',
};
const json = (status: number, body: Record<string, unknown>) => new Response(JSON.stringify(body), { status });
const CANCELED = () => json(200, { ok: true, status: 'canceled' });

// The line is the notice's own text, rendered by the server in the person's language.
const NOTICE_TEXT = {
  zh: 'Claude 额度已用完，预计 12 月 22 日 12:26 恢复，届时自动继续。',
  en: 'Claude quota used up. Expected back Dec 22, 12:26; this Session continues by itself then.',
} as const;

const notice = (content: Record<string, unknown>, text: string = NOTICE_TEXT.zh): WorkbenchMessage => ({
  id: 'msg_cut', session_id: 'ses_q', type: 'notify', author: 'agent', source: 'agent',
  text, content, created_at: '2026-12-21T12:00:00Z',
  metadata: { event: 'backend_failure', failure_id: 'turn:turn-cut', turn_id: 'turn-cut' },
}) as unknown as WorkbenchMessage;

const wrap = (ui: React.ReactNode) => (
  <I18nextProvider i18n={i18n}>
    <MemoryRouter>{ui}</MemoryRouter>
  </I18nextProvider>
);

beforeEach(async () => {
  await i18n.changeLanguage('zh');
  // Reads other parts of a notice row make (failure details) find nothing.
  apiFetch.mockResolvedValue(new Response('{}', { status: 404 }));
});

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  showToast.mockReset();
});

const cancelCalls = () => apiFetch.mock.calls.filter(([url]) => url === CANCEL_ROUTE);

describe('QuotaContinuationCancel', () => {
  it.each([
    ['zh', '不用继续'],
    ['en', "Don't continue"],
  ] as const)('offers a labelled button in %s while the continuation is pending', async (lng, label) => {
    await i18n.changeLanguage(lng);
    render(wrap(<QuotaContinuationCancel message={notice({ quota_continuation: pending }, NOTICE_TEXT[lng])} />));
    const button = screen.getByRole('button', { name: label });
    expect(button.tagName).toBe('BUTTON');
    expect((button as HTMLButtonElement).disabled).toBe(false);
  });

  it.each([
    ['absent', {}],
    ['canceled', { quota_continuation: { ...pending, state: 'canceled' } }],
    ['consumed', { quota_continuation: { ...pending, state: 'consumed' } }],
  ])('offers nothing when the continuation is %s', (_case, content) => {
    render(wrap(<QuotaContinuationCancel message={notice(content)} />));
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('offers nothing in a read-only transcript', () => {
    render(wrap(<QuotaContinuationCancel message={notice({ quota_continuation: pending })} readOnly />));
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('cancels once, disabled while in flight, and leaves the restored text to the server', async () => {
    let answer!: (response: Response) => void;
    apiFetch.mockReturnValueOnce(new Promise<Response>((resolve) => { answer = resolve; }));
    const { rerender } = render(wrap(<QuotaContinuationCancel message={notice({ quota_continuation: pending })} />));
    const button = screen.getByRole('button', { name: '不用继续' });
    fireEvent.click(button);
    fireEvent.click(button);
    expect(apiFetch).toHaveBeenCalledExactlyOnceWith(CANCEL_ROUTE, { method: 'POST' });
    expect((button as HTMLButtonElement).disabled).toBe(true);
    expect(button.getAttribute('aria-busy')).toBe('true');
    await act(async () => { answer(CANCELED()); });
    expect(screen.queryByRole('button')).toBeNull();
    expect(showToast).not.toHaveBeenCalled();
    // Until the server's restored row arrives, the same pending row keeps no button.
    rerender(wrap(<QuotaContinuationCancel message={notice({ quota_continuation: pending })} />));
    expect(screen.queryByRole('button')).toBeNull();
    rerender(wrap(<QuotaContinuationCancel message={notice({}, '模型额度已用完。')} />));
    expect(screen.queryByRole('button')).toBeNull();
  });

  it.each([
    [409, { ok: false, code: 'stale_quota_continuation' }],
    [404, { ok: false, code: 'quota_auto_continue_disabled' }],
  ])('drops the button quietly on %s: nothing is left to cancel', async (status, body) => {
    apiFetch.mockResolvedValueOnce(json(status, body));
    render(wrap(<QuotaContinuationCancel message={notice({ quota_continuation: pending })} />));
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '不用继续' })); });
    expect(screen.queryByRole('button')).toBeNull();
    expect(showToast).not.toHaveBeenCalled();
  });

  it.each([
    [403, { ok: false, error: 'instance_access_forbidden', required_role: 'editor' }],
    [503, { ok: false, code: 'internal_unavailable' }],
  ])('keeps the button and toasts the generic failure on %s', async (status, body) => {
    apiFetch.mockResolvedValueOnce(json(status, body));
    render(wrap(<QuotaContinuationCancel message={notice({ quota_continuation: pending })} />));
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '不用继续' })); });
    expect(showToast).toHaveBeenCalledExactlyOnceWith(zh.errorBoundary.title, 'warning');
    const button = screen.getByRole('button', { name: '不用继续' });
    expect((button as HTMLButtonElement).disabled).toBe(false);
    apiFetch.mockResolvedValueOnce(CANCELED());
    await act(async () => { fireEvent.click(button); });
    expect(cancelCalls()).toHaveLength(2);
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('keeps the button and toasts when the request cannot be sent', async () => {
    apiFetch.mockRejectedValueOnce(new TypeError('offline'));
    render(wrap(<QuotaContinuationCancel message={notice({ quota_continuation: pending })} />));
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '不用继续' })); });
    expect(showToast).toHaveBeenCalledExactlyOnceWith(zh.errorBoundary.title, 'warning');
    expect(screen.getByRole('button', { name: '不用继续' })).toBeTruthy();
  });
});

describe('the quota notice row', () => {
  const row = (message: WorkbenchMessage) => wrap(
    <MessageRow message={message} messageFontSize={13} onFailureRetry={vi.fn().mockResolvedValue(true)} />,
  );

  it('offers only 「不用继续」 while the continuation is pending, and Retry again once it is not', () => {
    const { rerender } = render(row(notice({ quota_continuation: pending })));
    expect(screen.getByText(NOTICE_TEXT.zh, { exact: false })).toBeTruthy();
    expect(screen.getByRole('button', { name: '不用继续' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: zh.common.retry })).toBeNull();
    // The server's restored notice after a cancel: today's sentence, no continuation.
    rerender(row(notice({}, '模型额度已用完。')));
    expect(screen.queryByRole('button', { name: '不用继续' })).toBeNull();
    expect(screen.getByRole('button', { name: zh.common.retry })).toBeTruthy();
  });
});
