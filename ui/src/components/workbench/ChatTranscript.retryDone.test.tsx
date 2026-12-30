/** @vitest-environment jsdom */
import { createRef, type ComponentProps, type MutableRefObject } from 'react';
import { act, cleanup, fireEvent, render, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import type { WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { InstanceAuthorizationProvider } from '../../context/InstanceAuthorizationProvider';
import { ToastProvider } from '../../context/ToastProvider';
import { normalizeSessionInfo } from '../../lib/sessionInfo';

vi.mock('../../context/ApiContext', () => ({ useApi: () => ({}) }));
vi.mock('../../context/BotsContext', () => ({
  useBots: () => ({ botForSession: () => undefined, displayName: () => '' }),
}));
vi.mock('../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/WindowManagerContext')>()),
  useWindowManager: () => ({ focusedId: null, focusCanvas: vi.fn() }),
}));
vi.mock('../../lib/useIsDesktop', () => ({
  isDesktopViewport: () => false,
  useIsDesktop: () => false,
}));

import { Transcript } from './ChatTranscript';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'zh',
  fallbackLng: 'en',
  resources: { en: { translation: en }, zh: { translation: zh } },
  interpolation: { escapeValue: false },
});

function makeMessage(id: string, over: Partial<WorkbenchMessage> = {}): WorkbenchMessage {
  return {
    id,
    scope_id: 'scope_1',
    session_id: 'ses_retry_done',
    platform: 'avibe',
    author: 'agent',
    type: 'result',
    source: 'agent',
    author_id: null,
    author_name: 'vibey',
    native_message_id: null,
    parent_native_message_id: null,
    text: `Body of ${id}`,
    content: {},
    metadata: {},
    created_at: '2026-12-24T12:00:00Z',
    updated_at: '2026-12-24T12:00:00Z',
    delivered_at: null,
    read_at: '2026-12-24T12:01:00Z',
    ...over,
  };
}

function makeFailureNotice(
  id: string,
  content: Record<string, unknown> = {},
  metadata: Record<string, unknown> = {},
  text = 'Claude 额度已用完。',
): WorkbenchMessage {
  return makeMessage(id, {
    type: 'notify',
    author: 'agent',
    source: 'agent',
    text,
    content,
    metadata: {
      event: 'backend_failure',
      failure_id: `fail_${id}`,
      turn_id: `turn_${id}`,
      ...metadata,
    },
  });
}

type TranscriptProps = ComponentProps<typeof Transcript>;

function renderTranscript(over: Partial<TranscriptProps>) {
  const followingTailRef = createRef<boolean>() as MutableRefObject<boolean>;
  followingTailRef.current = true;
  const onFailureRetry = vi.fn().mockResolvedValue(true);
  const onQuotaContinuationSettled = vi.fn().mockResolvedValue(undefined);
  const sessionInfo = normalizeSessionInfo({ remote: false });
  const baseProps: TranscriptProps = {
    messages: [],
    session: {
      id: 'ses_retry_done',
      scope_id: 'scope_1',
      project_id: null,
      title: 'Quota retry',
      agent_id: null,
      agent_name: 'vibey',
      agent_backend: 'vibey',
      agent_variant: null,
      model: null,
      reasoning_effort: null,
      status: 'active',
      pinned: false,
      agent_status: 'idle',
      workdir: null,
      native_session_id: null,
      created_at: '2026-12-24T12:00:00Z',
      updated_at: '2026-12-24T12:00:00Z',
      last_active_at: '2026-12-24T12:00:00Z',
      metadata: {},
    } as WorkbenchSession,
    agentDisplayName: 'Vibey',
    working: false,
    hasOlder: false,
    loadingOlder: false,
    historyGap: false,
    onLoadOlder: vi.fn().mockResolvedValue(true),
    needsLatestReload: false,
    onReloadLatest: vi.fn().mockResolvedValue(true),
    jumpTarget: null,
    onJumpHandled: vi.fn(),
    highlightedId: null,
    messageFontSize: 13,
    onQuickReply: vi.fn(),
    onFailureRetry,
    onQuotaContinuationSettled,
    provisionRequestsByMessage: new Map(),
    onVaultRequestResolved: vi.fn(),
    onQuoteSelection: vi.fn(),
    onAskInNewSession: vi.fn(),
    readOnly: false,
    followingTailRef,
    ...over,
  };

  const wrap = (props: TranscriptProps) => (
    <I18nextProvider i18n={i18n}>
      <ToastProvider>
        <MemoryRouter>
          <InstanceAuthorizationProvider session={sessionInfo}>
            <Transcript {...props} />
          </InstanceAuthorizationProvider>
        </MemoryRouter>
      </ToastProvider>
    </I18nextProvider>
  );

  const view = render(wrap(baseProps));
  return {
    ...view,
    onFailureRetry: baseProps.onFailureRetry as ReturnType<typeof vi.fn>,
    onQuotaContinuationSettled: baseProps.onQuotaContinuationSettled as ReturnType<typeof vi.fn>,
    rerenderProps: (next: Partial<TranscriptProps>) => {
      Object.assign(baseProps, next);
      view.rerender(wrap({ ...baseProps }));
    },
  };
}

describe('ChatTranscript retryDisabled with server content.retry_done', () => {
  const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
  const originalExecCommand = Object.getOwnPropertyDescriptor(document, 'execCommand');

  beforeEach(() => {
    void i18n.changeLanguage('zh');
    // Stub both native and fallback clipboard paths so tests never touch host clipboard.
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: vi.fn().mockResolvedValue(undefined),
        readText: vi.fn().mockResolvedValue(''),
      },
    });
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      writable: true,
      value: vi.fn().mockReturnValue(true),
    });
    vi.stubGlobal(
      'ResizeObserver',
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    if (originalClipboard) Object.defineProperty(navigator, 'clipboard', originalClipboard);
    else delete (navigator as { clipboard?: unknown }).clipboard;
    if (originalExecCommand) Object.defineProperty(document, 'execCommand', originalExecCommand);
    else delete (document as { execCommand?: unknown }).execCommand;
  });

  it('disables Retry when content.retry_done is true even when the failure is the latest boundary', async () => {
    const user = makeMessage('u_1', { type: 'user', author: 'user', source: 'user', text: 'Continue the report' });
    const notice = makeFailureNotice(
      'n_done',
      { retry_done: true },
      { failure_next_step: 'models' },
    );
    const answer = makeMessage('r_1', { type: 'result', text: 'Finished report.' });

    const view = renderTranscript({ messages: [user, notice, answer] });
    const row = view.container.querySelector('[data-message-id="n_done"]') as HTMLElement;
    const retryButton = within(row).getByRole('button', { name: zh.common.retry }) as HTMLButtonElement;
    const modelsButton = within(row).getByRole('button', { name: zh.chat.failureNextStep.openModels }) as HTMLButtonElement;

    expect(retryButton.disabled).toBe(true);
    expect(modelsButton.disabled).toBe(false);

    await act(async () => { fireEvent.click(retryButton); });
    expect(view.onFailureRetry).not.toHaveBeenCalled();
  });

  it.each([
    ['absent', {}],
    ['false', { retry_done: false }],
  ] as const)('keeps Retry enabled when content.retry_done is %s even with a later answer below', async (_label, content) => {
    const user = makeMessage('u_1', { type: 'user', author: 'user', source: 'user', text: 'Question' });
    const notice = makeFailureNotice('n_open', content);
    const laterOutput = makeMessage('o_1', { type: 'output', text: 'Intermediate note.' });
    const laterAnswer = makeMessage('r_1', { type: 'result', text: 'Answer below.' });

    const view = renderTranscript({ messages: [user, notice, laterOutput, laterAnswer] });
    const row = view.container.querySelector('[data-message-id="n_open"]') as HTMLElement;
    const retryButton = within(row).getByRole('button', { name: zh.common.retry }) as HTMLButtonElement;

    expect(retryButton.disabled).toBe(false);

    await act(async () => { fireEvent.click(retryButton); });
    expect(view.onFailureRetry).toHaveBeenCalledExactlyOnceWith('n_open');
  });

  it.each([
    ['user', { type: 'user', author: 'user', source: 'user', text: 'Next message' }],
    ['harness', { type: 'harness', author: 'harness', source: 'harness', text: 'Scheduled prompt' }],
  ] as const)('keeps Retry disabled when a later %s row stands below the notice', (_kind, later) => {
    const user = makeMessage('u_1', { type: 'user', author: 'user', source: 'user', text: 'Initial message' });
    const notice = makeFailureNotice('n_old', {});
    const nextRow = makeMessage('next_1', later);

    const view = renderTranscript({ messages: [user, notice, nextRow] });
    const row = view.container.querySelector('[data-message-id="n_old"]') as HTMLElement;
    const retryButton = within(row).getByRole('button', { name: zh.common.retry }) as HTMLButtonElement;

    expect(retryButton.disabled).toBe(true);
  });

  it('keeps the waiting line cancel button enabled, then shows disabled Retry once the server marks retry_done', () => {
    const user = makeMessage('u_1', { type: 'user', author: 'user', source: 'user', text: 'Work' });
    const waiting = makeFailureNotice(
      'n_wait',
      {
        quota_continuation: {
          id: '~quota_1',
          state: 'pending',
          cut_turn_id: 'turn_n_wait',
          source: 'Claude',
          since: '2026-12-24T12:00:00Z',
        },
      },
      {},
      'Claude 额度已用完，恢复后自动继续。',
    );

    const view = renderTranscript({ messages: [user, waiting] });
    const row = view.container.querySelector('[data-message-id="n_wait"]') as HTMLElement;
    const cancelButton = within(row).getByRole('button', { name: zh.chat.quotaContinuation.cancel }) as HTMLButtonElement;
    expect(cancelButton.disabled).toBe(false);
    expect(within(row).queryByRole('button', { name: zh.common.retry })).toBeNull();

    // Once the continuation finishes, message.updated drops quota_continuation and sets retry_done.
    const finishedNotice = makeFailureNotice('n_wait', { retry_done: true }, {}, 'Claude 额度已用完。');
    const finishedAnswer = makeMessage('r_done', { type: 'result', text: 'Done after quota returned.' });
    view.rerenderProps({ messages: [user, finishedNotice, finishedAnswer] });

    const updatedRow = view.container.querySelector('[data-message-id="n_wait"]') as HTMLElement;
    expect(within(updatedRow).queryByRole('button', { name: zh.chat.quotaContinuation.cancel })).toBeNull();
    const retryButton = within(updatedRow).getByRole('button', { name: zh.common.retry }) as HTMLButtonElement;
    expect(retryButton.disabled).toBe(true);
  });

  it('still advances the retry boundary past an earlier notice when a later notice has retry_done', () => {
    const user = makeMessage('u_1', { type: 'user', author: 'user', source: 'user', text: 'Work' });
    const earlier = makeFailureNotice('n_first', {});
    const partial = makeMessage('o_mid', { type: 'output', text: 'Partial progress before second cut.' });
    const later = makeFailureNotice('n_second', { retry_done: true });
    const answer = makeMessage('r_1', { type: 'result', text: 'Done.' });

    const view = renderTranscript({ messages: [user, earlier, partial, later, answer] });
    const earlierRow = view.container.querySelector('[data-message-id="n_first"]') as HTMLElement;
    const laterRow = view.container.querySelector('[data-message-id="n_second"]') as HTMLElement;

    expect((within(earlierRow).getByRole('button', { name: zh.common.retry }) as HTMLButtonElement).disabled).toBe(true);
    expect((within(laterRow).getByRole('button', { name: zh.common.retry }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('offers no Retry for what failed before a report this chat leaves out', () => {
    const failed = makeFailureNotice('n_1');
    const retry = (lastDetailAt: string | null) => {
      const view = renderTranscript({ messages: [failed], lastDetailAt });
      const button = within(view.container).getByRole('button', { name: zh.common.retry }) as HTMLButtonElement;
      const { disabled } = button;
      view.unmount();
      return disabled;
    };
    expect(retry('2026-12-24T12:00:01Z')).toBe(true);
    expect(retry('2026-12-24T11:59:59Z')).toBe(false);
    expect(retry(null)).toBe(false);
  });
});
