/** @vitest-environment jsdom */

// A quota cut ends the Turn, not the work: the notice says the Session continues by
// itself, and 「不用继续」 / "Don't continue" cancels that (docs/plans/quota-auto-continue.md, Q4).
import { useCallback, useState } from 'react';
import { flushSync } from 'react-dom';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import type { WorkbenchMessage } from '../../context/ApiContext';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { buildLocalFindMatches } from '../../lib/chatFind';
import { DENIED_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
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
const FUTURE_RESET_AT = '2033-07-07T03:05:00Z';
const pending = {
  id: '~quota_del_1', state: 'pending', cut_turn_id: 'turn-cut', source: 'Claude',
  since: '2026-12-21T13:00:00+00:00', reset_at: FUTURE_RESET_AT,
};
const json = (status: number, body: Record<string, unknown>) => new Response(JSON.stringify(body), { status });
const CANCELED = () => json(200, { ok: true, status: 'canceled' });

// Timeless transcript text from the server (shared with Find); the page formats the device clock time from reset_at.
const NOTICE_TEXT = {
  zh: 'Claude 额度已用完，恢复后自动继续。',
  en: 'Claude quota used up. This Session continues by itself when it is back.',
} as const;
const RESTORED_TEXT = 'Claude 额度已用完。';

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
  // Stub native and fallback clipboard paths for live-desktop test isolation.
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: { writeText: vi.fn().mockResolvedValue(undefined), readText: vi.fn().mockResolvedValue('') },
  });
  document.execCommand = vi.fn().mockReturnValue(false);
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

  it('says that it could not cancel when a topic’s server does not take the cancel, and keeps the button', async () => {
    const onSettled = vi.fn(async () => undefined);
    apiFetch.mockResolvedValue(json(409, { code: 'topic_not_runnable' }));
    render(wrap(<QuotaContinuationCancel message={pendingNotice()} onSettled={onSettled} />));
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(showToast).toHaveBeenCalledWith(zh.chat.quotaContinuation.cancelFailed, 'warning');
    expect(onSettled).not.toHaveBeenCalled();
    expect(cancelButton().disabled).toBe(false);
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

  // The chat page as far as this row needs it: the transcript row, whose re-read commits the
  // server's notice before it resolves, a composer, and the notice message.updated may bring first.
  const authorization = {
    remote: true, instanceKind: null, instanceRole: null,
    capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_chat: true, can_manage_instance: true },
  } as never;
  function Chat({ initial, restored, updated, onSettled, beforeCommit }: {
    initial: WorkbenchMessage;
    restored: WorkbenchMessage;
    updated?: WorkbenchMessage;
    onSettled: (id: string) => void;
    beforeCommit?: () => void;
  }) {
    const [message, setMessage] = useState(initial);
    const reread = useCallback(async (id: string) => {
      onSettled(id);
      beforeCommit?.();
      flushSync(() => setMessage(restored));
    }, [onSettled, beforeCommit, restored]);
    return (
      <InstanceAuthorizationContext.Provider value={authorization}>
        {row(updated ?? message, reread)}
        <textarea aria-label="composer" />
      </InstanceAuthorizationContext.Provider>
    );
  }
  const composer = () => screen.getByRole('textbox', { name: 'composer' });

  it('offers only 「不用继续」 while pending, and converges on the server’s notice by its re-read', async () => {
    apiFetch.mockResolvedValueOnce(CANCELED());
    // No message.updated arrives: only the re-read brings the restored notice.
    const onSettled = vi.fn();
    const prevTz = process.env.TZ;
    process.env.TZ = 'Asia/Shanghai';
    try {
      render(<Chat initial={pendingNotice()} restored={restoredNotice()} onSettled={onSettled} />);
      expect(screen.getByText('Claude 额度已用完，预计 7 月 7 日 11:05 恢复，届时自动继续。', { exact: false })).toBeTruthy();
      expect(retry()).toBeNull();
      cancelButton().focus();
      await act(async () => { fireEvent.click(cancelButton()); });
      expect(onSettled).toHaveBeenCalledExactlyOnceWith('msg_cut');
      expect(screen.getByText(RESTORED_TEXT, { exact: false })).toBeTruthy();
      expect(screen.queryByRole('button', { name: '不用继续' })).toBeNull();
      // Focus follows the cancel to the Retry the restored notice offers.
      expect(document.activeElement).toBe(retry());
    } finally {
      if (prevTz === undefined) delete process.env.TZ;
      else process.env.TZ = prevTz;
    }
  });

  it('prefers Retry over a Models step drawn before it, and skips a Retry it cannot press', async () => {
    const models = { failure_next_step: 'models' };
    const openModels = () => screen.getByRole('button', { name: zh.chat.failureNextStep.openModels });
    apiFetch.mockResolvedValueOnce(CANCELED());
    const first = render(<Chat initial={pendingNotice(models)} restored={restoredNotice(models)} onSettled={vi.fn()} />);
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(document.activeElement).toBe(retry());
    first.unmount();
    // A retry already started draws Retry disabled: focus goes to the next action it can press.
    const started = notice({ failure_retry: { delivery_id: 'dlv_1', state: 'accepted' } }, RESTORED_TEXT, models);
    apiFetch.mockResolvedValueOnce(CANCELED());
    render(<Chat initial={pendingNotice(models)} restored={started} onSettled={vi.fn()} />);
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(document.activeElement).toBe(openModels());
  });

  it('never takes focus from the composer the person moved to', async () => {
    apiFetch.mockResolvedValueOnce(CANCELED());
    render(
      <Chat
        initial={pendingNotice()}
        restored={restoredNotice()}
        onSettled={vi.fn()}
        beforeCommit={() => composer().focus()}
      />,
    );
    cancelButton().focus();
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(retry()).toBeTruthy();
    expect(document.activeElement).toBe(composer());
  });

  it('follows focus to Retry when the person focused another action of the same notice', async () => {
    const models = { failure_next_step: 'models' };
    const openModels = () => screen.getByRole('button', { name: zh.chat.failureNextStep.openModels });
    apiFetch.mockResolvedValueOnce(CANCELED());
    let activeBeforeCommit: Element | null = null;
    render(
      <Chat
        initial={pendingNotice(models)}
        restored={restoredNotice(models)}
        onSettled={vi.fn()}
        beforeCommit={() => {
          openModels().focus();
          activeBeforeCommit = document.activeElement;
        }}
      />,
    );
    cancelButton().focus();
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(activeBeforeCommit).toBe(openModels());
    expect(retry()).toBeTruthy();
    expect(document.activeElement).toBe(retry());
  });

  it('leaves focus on the page without throwing when the restored notice has nothing pressable', async () => {
    const started = notice({ failure_retry: { delivery_id: 'dlv_1', state: 'accepted' } }, RESTORED_TEXT);
    apiFetch.mockResolvedValueOnce(CANCELED());
    const unhandled: unknown[] = [];
    const onUnhandled = (reason: unknown) => { unhandled.push(reason); };
    process.on('unhandledRejection', onUnhandled);
    try {
      render(<Chat initial={pendingNotice()} restored={started} onSettled={vi.fn()} />);
      cancelButton().focus();
      await act(async () => { fireEvent.click(cancelButton()); });
      await act(async () => { await new Promise((resolve) => setTimeout(resolve)); });
    } finally {
      process.off('unhandledRejection', onUnhandled);
    }
    expect(unhandled).toEqual([]);
    expect(screen.getByText(RESTORED_TEXT, { exact: false })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '不用继续' })).toBeNull();
    expect((screen.getByRole('button', { name: zh.chat.retryRequested }) as HTMLButtonElement).disabled).toBe(true);
    expect(document.activeElement).toBe(document.body);
  });

  it('keeps the pending row after a failed re-read, without throwing', async () => {
    apiFetch.mockResolvedValueOnce(CANCELED());
    render(row(pendingNotice(), () => Promise.reject(new Error('offline'))));
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(cancelButton().disabled).toBe(false);
    expect(retry()).toBeNull();
    expect(showToast).not.toHaveBeenCalled();
  });

  it('moves focus to Retry when Retry becomes enabled shortly after cancel settles', async () => {
    apiFetch.mockResolvedValueOnce(CANCELED());
    function DelayedEnableChat({ retryEnabled }: { retryEnabled: boolean }) {
      const [message, setMessage] = useState<WorkbenchMessage>(pendingNotice());
      const [settledBusy, setSettledBusy] = useState(false);
      const reread = useCallback(async () => {
        // Cancel settles while the row is momentarily busy (retryDisabled: true),
        // unmounting QuotaContinuationCancel and mounting a disabled FailureRetry.
        flushSync(() => {
          setMessage(restoredNotice());
          setSettledBusy(true);
        });
      }, []);
      return (
        <InstanceAuthorizationContext.Provider value={authorization}>
          {row(message, reread, { retryDisabled: settledBusy && !retryEnabled })}
          <textarea aria-label="composer" />
        </InstanceAuthorizationContext.Provider>
      );
    }
    const view = render(<DelayedEnableChat retryEnabled={false} />);
    cancelButton().focus();
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(screen.queryByRole('button', { name: '不用继续' })).toBeNull();
    expect((retry() as HTMLButtonElement).disabled).toBe(true);
    expect(document.activeElement).toBe(document.body);

    view.rerender(<DelayedEnableChat retryEnabled />);
    await waitFor(() => expect(document.activeElement).toBe(retry()));
  });

  it('moves focus to Retry when the restored notice commits asynchronously after onSettled', async () => {
    apiFetch.mockResolvedValueOnce(CANCELED());
    // onSettled resolves before message.updated commits the restored notice.
    const reread = vi.fn(async () => undefined);
    const renderNotice = (message: WorkbenchMessage) => (
      <InstanceAuthorizationContext.Provider value={authorization}>
        {row(message, reread)}
        <textarea aria-label="composer" />
      </InstanceAuthorizationContext.Provider>
    );
    const view = render(renderNotice(pendingNotice()));
    cancelButton().focus();
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(retry()).toBeNull();

    view.rerender(renderNotice(restoredNotice()));
    await waitFor(() => expect(document.activeElement).toBe(retry()));
  });

  it('moves focus to Retry even when the notice row remounts and detaches the original actions node', async () => {
    apiFetch.mockResolvedValueOnce(CANCELED());
    function RemountingRowChat() {
      const [version, setVersion] = useState(0);
      const [message, setMessage] = useState<WorkbenchMessage>(pendingNotice());
      const reread = useCallback(async () => {
        flushSync(() => {
          setVersion((v) => v + 1);
          setMessage(restoredNotice());
        });
      }, []);
      return (
        <InstanceAuthorizationContext.Provider value={authorization}>
          <div key={version} data-remount-probe={version}>
            <MessageRow
              key={version}
              message={message}
              messageFontSize={13}
              onFailureRetry={vi.fn().mockResolvedValue(true)}
              onQuotaContinuationSettled={reread}
            />
          </div>
          <textarea aria-label="composer" />
        </InstanceAuthorizationContext.Provider>
      );
    }
    render(
      wrap(<RemountingRowChat />),
    );
    const originalActions = cancelButton().parentElement;
    cancelButton().focus();
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(originalActions?.isConnected).toBe(false);
    await waitFor(() => expect(document.activeElement).toBe(retry()));
  });

  it.each([
    ['stays in the composer', false],
    ['was moved to the composer and then blurred back to body', true],
  ])('never steals focus when the person moved focus elsewhere before Retry enabled (%s)', async (_case, blurAfter) => {
    apiFetch.mockResolvedValueOnce(CANCELED());
    function DelayedEnableChat({ retryEnabled }: { retryEnabled: boolean }) {
      const [message, setMessage] = useState<WorkbenchMessage>(pendingNotice());
      const [settledBusy, setSettledBusy] = useState(false);
      const reread = useCallback(async () => {
        flushSync(() => {
          setMessage(restoredNotice());
          setSettledBusy(true);
        });
      }, []);
      return (
        <InstanceAuthorizationContext.Provider value={authorization}>
          {row(message, reread, { retryDisabled: settledBusy && !retryEnabled })}
          <textarea aria-label="composer" />
        </InstanceAuthorizationContext.Provider>
      );
    }
    const view = render(<DelayedEnableChat retryEnabled={false} />);
    cancelButton().focus();
    await act(async () => { fireEvent.click(cancelButton()); });
    expect((retry() as HTMLButtonElement).disabled).toBe(true);

    composer().focus();
    expect(document.activeElement).toBe(composer());
    if (blurAfter) {
      composer().blur();
      expect(document.activeElement).toBe(document.body);
    }

    view.rerender(<DelayedEnableChat retryEnabled />);
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect((retry() as HTMLButtonElement).disabled).toBe(false);
    expect(document.activeElement).toBe(blurAfter ? document.body : composer());
  });

  it('does not install a post-settle focus handoff when cancel fails', async () => {
    apiFetch.mockResolvedValueOnce(json(503, { ok: false, code: 'internal_unavailable' }));
    const view = render(
      <InstanceAuthorizationContext.Provider value={authorization}>
        {row(pendingNotice(), vi.fn(async () => undefined))}
        <textarea aria-label="composer" />
      </InstanceAuthorizationContext.Provider>,
    );
    cancelButton().focus();
    await act(async () => { fireEvent.click(cancelButton()); });
    expect(showToast).toHaveBeenCalledOnce();
    expect(cancelButton().disabled).toBe(false);

    // A later external notice update after a failed cancel does not move focus onto Retry.
    view.rerender(
      <InstanceAuthorizationContext.Provider value={authorization}>
        {row(restoredNotice(), vi.fn(async () => undefined))}
        <textarea aria-label="composer" />
      </InstanceAuthorizationContext.Provider>,
    );
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect(retry()).toBeTruthy();
    expect(document.activeElement).not.toBe(retry());
  });

  it('stops waiting for Retry once the bounded post-settle window expires', async () => {
    vi.useFakeTimers();
    try {
      apiFetch.mockResolvedValueOnce(CANCELED());
      function DelayedEnableChat({ retryEnabled }: { retryEnabled: boolean }) {
        const [message, setMessage] = useState<WorkbenchMessage>(pendingNotice());
        const [settledBusy, setSettledBusy] = useState(false);
        const reread = useCallback(async () => {
          flushSync(() => {
            setMessage(restoredNotice());
            setSettledBusy(true);
          });
        }, []);
        return (
          <InstanceAuthorizationContext.Provider value={authorization}>
            {row(message, reread, { retryDisabled: settledBusy && !retryEnabled })}
            <textarea aria-label="composer" />
          </InstanceAuthorizationContext.Provider>
        );
      }
      const view = render(<DelayedEnableChat retryEnabled={false} />);
      cancelButton().focus();
      await act(async () => { fireEvent.click(cancelButton()); });
      expect((retry() as HTMLButtonElement).disabled).toBe(true);

      await act(async () => { vi.advanceTimersByTime(6_000); });
      view.rerender(<DelayedEnableChat retryEnabled />);
      expect((retry() as HTMLButtonElement).disabled).toBe(false);
      expect(document.activeElement).toBe(document.body);
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    ['moves focus to Retry when the page held it', false],
    ['leaves focus in the composer', true],
  ])('takes the server’s notice when message.updated arrives before the cancel answers, and %s', async (_case, typing) => {
    let answer!: (response: Response) => void;
    apiFetch.mockReturnValueOnce(new Promise<Response>((resolve) => { answer = resolve; }));
    const onSettled = vi.fn();
    const props = { initial: pendingNotice(), restored: restoredNotice(), onSettled };
    const view = render(<Chat {...props} />);
    cancelButton().focus();
    fireEvent.click(cancelButton());
    view.rerender(<Chat {...props} updated={restoredNotice()} />);
    expect(screen.queryByRole('button', { name: '不用继续' })).toBeNull();
    expect(retry()).toBeTruthy();
    if (typing) composer().focus();
    await act(async () => { answer(CANCELED()); });
    expect(retry()).toBeTruthy();
    expect(showToast).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(typing ? composer() : retry());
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

  it.each([
    [
      'Asia/Shanghai',
      'zh',
      'Claude 额度已用完，预计 7 月 7 日 11:05 恢复，届时自动继续。',
      'Claude 额度已用完，预计 7 月 7 日 11:05 恢复。',
    ],
    [
      'America/Los_Angeles',
      'zh',
      'Claude 额度已用完，预计 7 月 6 日 20:05 恢复，届时自动继续。',
      'Claude 额度已用完，预计 7 月 6 日 20:05 恢复。',
    ],
    [
      'Asia/Shanghai',
      'en',
      'Claude quota used up. Expected back Jul 7, 11:05; this conversation continues by itself then.',
      'Claude quota used up. Expected back Jul 7, 11:05.',
    ],
    [
      'America/Los_Angeles',
      'en',
      'Claude quota used up. Expected back Jul 6, 20:05; this conversation continues by itself then.',
      'Claude quota used up. Expected back Jul 6, 20:05.',
    ],
  ] as const)('renders waiting and plain reset times in the device timezone (%s, %s)', async (tz, lng, expectedWaiting, expectedPlain) => {
    await i18n.changeLanguage(lng);
    const prevTz = process.env.TZ;
    process.env.TZ = tz;
    try {
      const waitingMsg = notice(
        {
          quota_continuation: pending,
          quota_notice: { source: 'Claude', waiting: true, reset_at: FUTURE_RESET_AT },
        },
        NOTICE_TEXT[lng],
      );
      const plainMsg = notice(
        { quota_notice: { source: 'Claude', waiting: false, reset_at: FUTURE_RESET_AT } },
        RESTORED_TEXT,
      );
      const view = render(row(waitingMsg, vi.fn()));
      expect(screen.getByText(expectedWaiting, { exact: false })).toBeTruthy();
      view.rerender(row(plainMsg, vi.fn()));
      expect(screen.getByText(expectedPlain, { exact: false })).toBeTruthy();
    } finally {
      if (prevTz === undefined) delete process.env.TZ;
      else process.env.TZ = prevTz;
    }
  });

  it.each(['zh', 'en'] as const)('drops the time when reset_at is past or missing on waiting and plain lines (%s)', async (lng) => {
    await i18n.changeLanguage(lng);
    const untimedWaiting = lng === 'zh'
      ? 'Claude 额度已用完，恢复后自动继续。'
      : 'Claude quota used up. This conversation continues by itself when it is back.';
    const untimedPlain = lng === 'zh' ? 'Claude 额度已用完。' : 'Claude quota used up.';
    for (const reset_at of ['2020-01-01T00:00:00Z', undefined]) {
      const waitingMsg = notice({ quota_notice: { source: 'Claude', waiting: true, ...(reset_at ? { reset_at } : {}) } }, NOTICE_TEXT[lng]);
      const plainMsg = notice({ quota_notice: { source: 'Claude', waiting: false, ...(reset_at ? { reset_at } : {}) } }, RESTORED_TEXT);
      const view = render(row(waitingMsg, vi.fn()));
      expect(screen.getByText(untimedWaiting, { exact: false })).toBeTruthy();
      view.rerender(row(plainMsg, vi.fn()));
      expect(screen.getByText(untimedPlain, { exact: false })).toBeTruthy();
      view.unmount();
    }
  });

  it('says the same on the error row of a topic with a partner, with a way to stop it and nothing to retry', async () => {
    const prevTz = process.env.TZ;
    process.env.TZ = 'Asia/Shanghai';
    const inTopic = (content: Record<string, unknown>) => ({
      ...notice(content, RESTORED_TEXT), type: 'error', metadata: {},
    }) as unknown as WorkbenchMessage;
    const quota_notice = { source: 'Claude', reset_at: FUTURE_RESET_AT };
    try {
      const { cut_turn_id: _none, ...continuation } = pending;
      const view = render(row(inTopic({ quota_notice: { ...quota_notice, waiting: true }, quota_continuation: continuation }), vi.fn(async () => undefined)));
      expect(screen.getByText('Claude 额度已用完，预计 7 月 7 日 11:05 恢复，届时自动继续。', { exact: false })).toBeTruthy();
      expect(screen.queryByText(/再发一次/)).toBeNull();
      expect(retry()).toBeNull();
      fireEvent.click(cancelButton());
      await waitFor(() => expect(cancelCalls()).toHaveLength(1));

      view.rerender(row(inTopic({ quota_notice: { ...quota_notice, waiting: false } }), vi.fn()));
      expect(screen.getByText('Claude 额度已用完，预计 7 月 7 日 11:05 恢复。你的消息还没有得到回答，恢复后再发一次。', { exact: false })).toBeTruthy();
      expect(screen.queryByRole('button', { name: '不用继续' })).toBeNull();
      expect(retry()).toBeNull();
    } finally {
      if (prevTz === undefined) delete process.env.TZ;
      else process.env.TZ = prevTz;
    }
  });

  it('keeps legacy stored notice text untouched when no quota_notice payload is present', () => {
    const legacyText = 'Claude 额度已用完，预计 12 月 22 日 12:26 恢复。';
    render(row(notice({}, legacyText), vi.fn()));
    expect(screen.getByText(legacyText, { exact: false })).toBeTruthy();
  });

  it('keeps local chat Find timeless and aligns highlighting with the searched text', async () => {
    await i18n.changeLanguage('zh');
    const msg = notice(
      {
        quota_continuation: pending,
        quota_notice: { source: 'Claude', waiting: true, reset_at: FUTURE_RESET_AT },
      },
      NOTICE_TEXT.zh,
    );
    expect(buildLocalFindMatches([msg], '恢复后自动继续', false)).toEqual([{ message_id: 'msg_cut', count: 1 }]);
    expect(buildLocalFindMatches([msg], '11:05', false)).toEqual([]);
    expect(buildLocalFindMatches([msg], '预计', false)).toEqual([]);
    const { container } = render(
      wrap(
        <MessageRow
          message={msg}
          messageFontSize={13}
          onFailureRetry={vi.fn().mockResolvedValue(true)}
          onQuotaContinuationSettled={vi.fn().mockResolvedValue(undefined)}
          findQuery="恢复后自动继续"
          findActiveOccurrence={0}
        />,
      ),
    );
    const mark = container.querySelector('mark[data-chat-find-mark="active"]');
    expect(mark?.textContent).toBe('恢复后自动继续');
  });

  it('keeps Retry while the provider is away, and gives every further try its own', async () => {
    const away = (cut: string) => notice({
      quota_continuation: { id: pending.id, state: 'pending', cut_turn_id: cut, source: 'Relay', away: true },
    });
    const { rerender } = render(row(away('turn-1'), vi.fn()));
    expect(screen.getByText(/连不上 Relay，恢复以后自己接着做。/)).toBeTruthy();
    expect(cancelButton().disabled).toBe(false);
    await act(async () => { fireEvent.click(retry()!); });
    expect(retry()).toBeNull();  // It says that he has asked.
    expect(screen.getByRole('button', { name: zh.chat.retryRequested })).toBeTruthy();
    rerender(row(away('turn-2'), vi.fn()));  // Tried, and still away.
    expect((retry() as HTMLButtonElement).disabled).toBe(false);
  });

  it('offers no Retry while a quota is used up', () => {
    render(row(pendingNotice(), vi.fn()));
    expect(retry()).toBeNull();
  });
});
