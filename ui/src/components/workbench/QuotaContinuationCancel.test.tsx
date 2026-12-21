/** @vitest-environment jsdom */

// A quota cut ends the Turn, not the work: the notice says the Session continues by
// itself, and 「不用继续」 / "Don't continue" cancels that (docs/plans/quota-auto-continue.md, Q4).
import { useCallback, useState } from 'react';
import { flushSync } from 'react-dom';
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

// The shapes the backend serves (Q4a): opaque ids, ISO 8601 instants, reset_at only when trusted,
// and no field at all once nothing is pending.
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
const RESTORED_TEXT = 'Claude 额度已用完，预计 12 月 22 日 12:26 恢复。';

const notice = (
  content: Record<string, unknown>,
  text: string = NOTICE_TEXT.zh,
  metadata: Record<string, unknown> = {},
): WorkbenchMessage => ({
  id: 'msg_cut', session_id: 'ses_q', type: 'notify', author: 'agent', source: 'agent',
  text, content: { text, ...content }, created_at: '2026-12-21T12:00:00Z',
  metadata: { event: 'backend_failure', failure_id: 'turn:turn-cut', turn_id: 'turn-cut', ...metadata },
}) as unknown as WorkbenchMessage;
const pendingNotice = (metadata: Record<string, unknown> = {}) =>
  notice({ quota_continuation: pending }, NOTICE_TEXT.zh, metadata);
const restoredNotice = (metadata: Record<string, unknown> = {}) => notice({}, RESTORED_TEXT, metadata);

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
const cancelButton = (label = '不用继续') => screen.getByRole('button', { name: label }) as HTMLButtonElement;

describe('QuotaContinuationCancel', () => {
  const mount = (message: WorkbenchMessage, props: { disabled?: boolean; onSettled?: () => Promise<void> } = {}) => {
    const onSettled = vi.fn(props.onSettled ?? (async () => undefined));
    const view = render(wrap(<QuotaContinuationCancel message={message} disabled={props.disabled} onSettled={onSettled} />));
    return { onSettled, view };
  };

  it.each([
    ['zh', '不用继续'],
    ['en', "Don't continue"],
  ] as const)('is a labelled button in %s while the continuation is pending', async (lng, label) => {
    await i18n.changeLanguage(lng);
    mount(notice({ quota_continuation: pending }, NOTICE_TEXT[lng]));
    const button = cancelButton(label);
    expect(button.tagName).toBe('BUTTON');
    expect(button.disabled).toBe(false);
  });

  it.each([
    ['absent', {}],
    ['canceled', { quota_continuation: { ...pending, state: 'canceled' } }],
  ])('draws nothing when the continuation is %s', (_case, content) => {
    mount(notice(content));
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('sends one cancel while in flight, then reads the notice again with the button hidden only for that read', async () => {
    let answer!: (response: Response) => void;
    apiFetch.mockReturnValueOnce(new Promise<Response>((resolve) => { answer = resolve; }));
    let reread!: () => void;
    const { onSettled } = mount(pendingNotice(), {
      onSettled: () => new Promise<void>((resolve) => { reread = resolve; }),
    });
    const button = cancelButton();
    fireEvent.click(button);
    fireEvent.click(button);
    expect(apiFetch).toHaveBeenCalledExactlyOnceWith(CANCEL_ROUTE, { method: 'POST' });
    expect(button.disabled).toBe(true);
    expect(button.getAttribute('aria-busy')).toBe('true');
    await act(async () => { answer(CANCELED()); });
    expect(onSettled).toHaveBeenCalledExactlyOnceWith('msg_cut');
    expect(screen.queryByRole('button')).toBeNull();
    // The read found the row unchanged (its update not yet written): nothing stays hidden.
    await act(async () => { reread(); });
    expect(cancelButton().disabled).toBe(false);
    expect(showToast).not.toHaveBeenCalled();
  });

  it.each([
    [409, { ok: false, code: 'stale_quota_continuation' }],
    [404, { ok: false, code: 'quota_auto_continue_disabled' }],
  ])('reads the notice again quietly on %s: nothing is left to cancel', async (status, body) => {
    apiFetch.mockResolvedValueOnce(json(status, body));
    const { onSettled } = mount(pendingNotice());
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(onSettled).toHaveBeenCalledExactlyOnceWith('msg_cut');
    expect(showToast).not.toHaveBeenCalled();
  });

  it.each([
    ['zh', 403, { ok: false, error: 'instance_access_forbidden', required_role: 'editor' }],
    ['en', 403, { ok: false, error: 'instance_access_forbidden' }],
    ['zh', 503, { ok: false, code: 'internal_unavailable' }],
    ['en', 503, {}],
  ] as const)('keeps the button and says the cancel failed (%s, %s)', async (lng, status, body) => {
    await i18n.changeLanguage(lng);
    const label = lng === 'zh' ? zh.chat.quotaContinuation.cancel : en.chat.quotaContinuation.cancel;
    const failed = lng === 'zh' ? '没能取消，可以再点一次。' : "Couldn't cancel. You can try again.";
    apiFetch.mockResolvedValueOnce(json(status, body));
    const { onSettled } = mount(pendingNotice());
    await act(async () => { fireEvent.click(cancelButton(label)); });
    expect(showToast).toHaveBeenCalledExactlyOnceWith(failed, 'warning');
    expect(onSettled).not.toHaveBeenCalled();
    expect(cancelButton(label).disabled).toBe(false);
    apiFetch.mockResolvedValueOnce(CANCELED());
    await act(async () => { fireEvent.click(cancelButton(label)); });
    expect(cancelCalls()).toHaveLength(2);
    expect(onSettled).toHaveBeenCalledOnce();
  });

  it('shows the server’s localized rejection verbatim when it sends one', async () => {
    const message = 'Local {{Qwen}} 已停用，这个会话没法继续。可以新开一个会话，换一个助手。';
    apiFetch.mockResolvedValueOnce(json(403, { ok: false, code: 'assistant_disabled', message, error: { code: 'assistant_disabled', message } }));
    mount(pendingNotice());
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(showToast).toHaveBeenCalledExactlyOnceWith(message, 'warning');
  });

  it.each(['zh', 'en'] as const)('says the cancel failed when the request cannot be sent (%s)', async (lng) => {
    await i18n.changeLanguage(lng);
    apiFetch.mockRejectedValueOnce(new TypeError('offline'));
    mount(pendingNotice());
    const label = lng === 'zh' ? '不用继续' : "Don't continue";
    await act(async () => { fireEvent.click(cancelButton(label)); });
    expect(showToast).toHaveBeenCalledExactlyOnceWith(
      lng === 'zh' ? zh.chat.quotaContinuation.cancelFailed : en.chat.quotaContinuation.cancelFailed,
      'warning',
    );
    expect(cancelButton(label)).toBeTruthy();
  });

  it('survives a failed read: no toast, nothing thrown, the button back', async () => {
    apiFetch.mockResolvedValueOnce(CANCELED());
    mount(pendingNotice(), { onSettled: () => Promise.reject(new Error('offline')) });
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(showToast).not.toHaveBeenCalled();
    expect(cancelButton().disabled).toBe(false);
  });

  it('cannot be pressed while the row says so', async () => {
    mount(pendingNotice(), { disabled: true });
    expect(cancelButton().disabled).toBe(true);
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(cancelCalls()).toHaveLength(0);
  });

  it('offers a successor continuation once the read shows it', async () => {
    apiFetch.mockResolvedValueOnce(CANCELED());
    const successor = notice({ quota_continuation: { ...pending, id: '~quota_del_2', cut_turn_id: 'turn-next' } });
    const onSettled = vi.fn(async () => {
      view.rerender(wrap(<QuotaContinuationCancel message={successor} onSettled={onSettled} />));
    });
    const view = render(wrap(<QuotaContinuationCancel message={pendingNotice()} onSettled={onSettled} />));
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(cancelButton().disabled).toBe(false);
    apiFetch.mockResolvedValueOnce(CANCELED());
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(apiFetch).toHaveBeenLastCalledWith('/api/sessions/ses_q/quota-continuations/~quota_del_2/cancel', { method: 'POST' });
  });
});

describe('the quota notice row', () => {
  type RowProps = { readOnly?: boolean; retryDisabled?: boolean; settled?: boolean };
  const row = (message: WorkbenchMessage, onSettled: (id: string) => Promise<void>, props: RowProps = {}) => wrap(
    <MessageRow
      message={message}
      messageFontSize={13}
      onFailureRetry={vi.fn().mockResolvedValue(true)}
      onQuotaContinuationSettled={props.settled === false ? undefined : onSettled}
      readOnly={props.readOnly}
      retryDisabled={props.retryDisabled}
    />,
  );
  const retry = () => screen.queryByRole('button', { name: zh.common.retry });

  it('offers only 「不用继续」 while pending, and converges on the server’s notice by its re-read', async () => {
    apiFetch.mockResolvedValueOnce(CANCELED());
    // No message.updated arrives: only the re-read brings the restored notice, committed
    // before it resolves (as the chat page's re-read does).
    const onSettled = vi.fn();
    function Transcript() {
      const [message, setMessage] = useState(pendingNotice);
      const reread = useCallback(async (id: string) => {
        onSettled(id);
        flushSync(() => setMessage(restoredNotice()));
      }, []);
      return row(message, reread);
    }
    render(<Transcript />);
    expect(screen.getByText(NOTICE_TEXT.zh, { exact: false })).toBeTruthy();
    expect(retry()).toBeNull();
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(onSettled).toHaveBeenCalledExactlyOnceWith('msg_cut');
    expect(screen.getByText(RESTORED_TEXT, { exact: false })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '不用继续' })).toBeNull();
    // Focus goes to the Retry the restored notice offers.
    expect(document.activeElement).toBe(retry());
  });

  it('keeps the pending row after a failed re-read, without throwing', async () => {
    apiFetch.mockResolvedValueOnce(CANCELED());
    render(row(pendingNotice(), () => Promise.reject(new Error('offline'))));
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(cancelButton().disabled).toBe(false);
    expect(retry()).toBeNull();
    expect(showToast).not.toHaveBeenCalled();
  });

  it('takes the server’s notice when message.updated arrives before the cancel answers', async () => {
    let answer!: (response: Response) => void;
    apiFetch.mockReturnValueOnce(new Promise<Response>((resolve) => { answer = resolve; }));
    const onSettled = vi.fn(async () => undefined);
    const view = render(row(pendingNotice(), onSettled));
    fireEvent.click(cancelButton());
    view.rerender(row(restoredNotice(), onSettled));
    expect(screen.queryByRole('button', { name: '不用继续' })).toBeNull();
    expect(retry()).toBeTruthy();
    await act(async () => { answer(CANCELED()); });
    expect(retry()).toBeTruthy();
    expect(showToast).not.toHaveBeenCalled();
  });

  it('offers no Continue with Vibey while pending, and gives it back once the notice is restored', () => {
    const vibey = { failure_next_step: 'continue_on_vibey' };
    const onSettled = vi.fn(async () => undefined);
    const view = render(row(pendingNotice(vibey), onSettled));
    expect(screen.queryByRole('button', { name: zh.chat.failureNextStep.continueOnVibey })).toBeNull();
    expect(cancelButton()).toBeTruthy();
    view.rerender(row(restoredNotice(vibey), onSettled));
    expect(screen.getByRole('button', { name: zh.chat.failureNextStep.continueOnVibey })).toBeTruthy();
  });

  it('disables the cancel on an older notice, as it does Retry', () => {
    render(row(pendingNotice(), vi.fn(), { retryDisabled: true }));
    expect(cancelButton().disabled).toBe(true);
  });

  it.each([
    ['a read-only transcript', { readOnly: true }],
    ['a view that cannot read the notice again', { settled: false }],
  ] as const)('draws no cancel in %s', (_case, props) => {
    render(row(pendingNotice(), vi.fn(), props));
    expect(screen.queryByRole('button', { name: '不用继续' })).toBeNull();
  });
});
