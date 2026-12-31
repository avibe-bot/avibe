/* @vitest-environment jsdom */
import { createInstance } from 'i18next';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '../../../i18n/en.json';
import zh from '../../../i18n/zh.json';
import { ApiContext } from '../../../context/apiContextInstance';
import { ApiError, type ApiContextType, type WorkbenchMessage } from '../../../context/ApiContext';
import { InstanceAuthorizationContext } from '../../../context/InstanceAuthorizationContext';
import { ToastProvider } from '../../../context/ToastProvider';
import { createSessionsApi } from '../../../lib/apiClient/domains/sessionsApi';
import { OWNER_INSTANCE_CAPABILITIES } from '../../../lib/sessionInfo';
import { EndTopicCard } from './EndTopicCard';
import { endTopicChoices, parseEndTopicContent } from './endTopic';
import { TodosProvider } from './TodosProvider';
import { useTodosContext } from './TodosContext';

function makeI18n(lng: 'en' | 'zh' = 'zh') {
  const inst = createInstance();
  void inst.use(initReactI18next).init({
    lng,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return inst;
}

const makeEndMessage = (overrides: Partial<WorkbenchMessage> = {}): WorkbenchMessage => ({
  id: 'm_end_1',
  session_id: 'top_1',
  scope_id: null,
  platform: 'avibe',
  type: 'result',
  author: 'agent',
  source: 'agent',
  // Deliberately distinct from content.end_topic.why so tests prove we NEVER read `why` from `text`.
  text: 'RAW TEXT THAT MUST NEVER BE USED AS CARD SENTENCE',
  created_at: '2026-12-28T10:00:00.000Z',
  updated_at: '2026-12-28T10:00:00.000Z',
  delivered_at: '2026-12-28T10:00:00.000Z',
  read_at: '2026-12-28T10:00:00.000Z',
  content: {
    quick_replies: ['结束', '还要聊'],
    end_topic: { why: '两处都合并好了。' },
  },
  metadata: {},
  ...overrides,
});

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  cleanup();
});

describe('EndTopicCard and endTopic helpers', () => {
  it('parses end_topic.why and quick_replies without reading message.text', () => {
    const msg = makeEndMessage();
    expect(parseEndTopicContent(msg.content)).toEqual({ why: '两处都合并好了。' });
    expect(endTopicChoices(msg.content)).toEqual(['结束', '还要聊']);
    expect(parseEndTopicContent({})).toBeNull();
    expect(parseEndTopicContent({ end_topic: true })).toBeNull();
  });

  it('renders why from content.end_topic, answers End via answerEndTopic (no bubble), and offers Undo handing over undo_token to restoreSession', async () => {
    const answerEndTopic = vi.fn(async () => ({ outcome: 'accepted' as const, choice: '结束', undo_token: 'tok_end_42' }));
    const restoreSession = vi.fn(async () => ({ session: { id: 'top_1', status: 'active' } }));
    const mockApi = {
      getTodos: vi.fn(async () => ({ todos: [], struck_today: [], server_time: '2026-12-28T12:00:00.000Z' })),
      putMessageTodo: vi.fn(async () => ({ todo: null, changed: false })),
      getKeeps: vi.fn(async () => ({ keeps: [] })),
      putMessageKeep: vi.fn(async () => ({ kept: false })),
      answerEndTopic,
      restoreSession,
      getSessionMessages: vi.fn(async () => ({ messages: [] })),
      connectWorkbenchEvents: vi.fn(() => () => {}),
    } as unknown as ApiContextType;

    const msg = makeEndMessage();
    const endTopic = parseEndTopicContent(msg.content)!;

    const first = render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <MemoryRouter initialEntries={['/chat/top_1']}>
          <ToastProvider>
            <ApiContext.Provider value={mockApi}>
              <InstanceAuthorizationContext.Provider
                value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
              >
                <TodosProvider>
                  <EndTopicCard message={msg} endTopic={endTopic} readOnly={false} />
                </TodosProvider>
              </InstanceAuthorizationContext.Provider>
            </ApiContext.Provider>
          </ToastProvider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(document.querySelector('[data-end-topic-sentence]')?.textContent).toBe('两处都合并好了。');
    expect(screen.queryByText(/RAW TEXT/)).toBeNull();

    fireEvent.click(document.querySelector('[data-end-topic="end"]')!);
    await waitFor(() => expect(answerEndTopic).toHaveBeenCalledWith('top_1', 'm_end_1', '结束'));
    await waitFor(() => expect(document.querySelector('[data-end-topic-answer="end"]')).toBeTruthy());

    // Undo toast appears and hands over { undo: true, undoToken } to restoreSession.
    const undoBtn = await screen.findByRole('button', { name: '撤销' });
    fireEvent.click(undoBtn);
    await waitFor(() => expect(restoreSession).toHaveBeenCalledWith('top_1', { undo: true, undoToken: 'tok_end_42' }));
    first.unmount();

    // Without undo_token, Undo falls back to { undo: true }.
    const answerNoToken = vi.fn(async () => ({ outcome: 'accepted' as const, choice: '结束' }));
    const restoreNoToken = vi.fn(async () => ({ session: { id: 'top_2', status: 'active' } }));
    const mockApiNoToken = {
      ...mockApi,
      answerEndTopic: answerNoToken,
      restoreSession: restoreNoToken,
    } as unknown as ApiContextType;
    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <MemoryRouter initialEntries={['/chat/top_2']}>
          <ToastProvider>
            <ApiContext.Provider value={mockApiNoToken}>
              <InstanceAuthorizationContext.Provider
                value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
              >
                <TodosProvider>
                  <EndTopicCard message={makeEndMessage({ session_id: 'top_2' })} endTopic={endTopic} readOnly={false} />
                </TodosProvider>
              </InstanceAuthorizationContext.Provider>
            </ApiContext.Provider>
          </ToastProvider>
        </MemoryRouter>
      </I18nextProvider>,
    );
    fireEvent.click(document.querySelector('[data-end-topic="end"]')!);
    const undoBtn2 = await screen.findByRole('button', { name: '撤销' });
    fireEvent.click(undoBtn2);
    await waitFor(() => expect(restoreNoToken).toHaveBeenCalledWith('top_2', { undo: true }));
  });

  it('settles quietly on 409 already_handled without showing an error toast', async () => {
    const answerEndTopic = vi.fn(async () => ({ outcome: 'already_handled' as const, choice: '还要聊' }));
    const mockApi = {
      getTodos: vi.fn(async () => ({ todos: [], struck_today: [], server_time: '2026-12-28T12:00:00.000Z' })),
      putMessageTodo: vi.fn(async () => ({ todo: null, changed: false })),
      getKeeps: vi.fn(async () => ({ keeps: [] })),
      putMessageKeep: vi.fn(async () => ({ kept: false })),
      answerEndTopic,
      restoreSession: vi.fn(),
      getSessionMessages: vi.fn(async () => ({ messages: [] })),
      connectWorkbenchEvents: vi.fn(() => () => {}),
    } as unknown as ApiContextType;

    const msg = makeEndMessage();
    const endTopic = parseEndTopicContent(msg.content)!;

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <MemoryRouter initialEntries={['/chat/top_1']}>
          <ToastProvider>
            <ApiContext.Provider value={mockApi}>
              <InstanceAuthorizationContext.Provider
                value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
              >
                <TodosProvider>
                  <EndTopicCard message={msg} endTopic={endTopic} readOnly={false} />
                </TodosProvider>
              </InstanceAuthorizationContext.Provider>
            </ApiContext.Provider>
          </ToastProvider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    fireEvent.click(document.querySelector('[data-end-topic="end"]')!);
    await waitFor(() => expect(document.querySelector('[data-end-topic-answer="stay"]')).toBeTruthy());
    expect(screen.queryByText('待办没有保存。')).toBeNull();
  });

  it('clears optimistic decision and refreshes messages + todos when answer is stale', async () => {
    const answerEndTopic = vi.fn(async () => ({ outcome: 'stale' as const, choice: null }));
    const getTodos = vi.fn(async () => ({ todos: [], struck_today: [], server_time: '2026-12-28T12:00:00.000Z' }));
    const onRefreshMessages = vi.fn();
    const mockApi = {
      getTodos,
      putMessageTodo: vi.fn(async () => ({ todo: null, changed: false })),
      getKeeps: vi.fn(async () => ({ keeps: [] })),
      putMessageKeep: vi.fn(async () => ({ kept: false })),
      answerEndTopic,
      restoreSession: vi.fn(),
      getSessionMessages: vi.fn(async () => ({ messages: [] })),
      connectWorkbenchEvents: vi.fn(() => () => {}),
    } as unknown as ApiContextType;

    const msg = makeEndMessage();
    const endTopic = parseEndTopicContent(msg.content)!;

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <MemoryRouter initialEntries={['/chat/top_1']}>
          <ToastProvider>
            <ApiContext.Provider value={mockApi}>
              <InstanceAuthorizationContext.Provider
                value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
              >
                <TodosProvider>
                  <EndTopicCard message={msg} endTopic={endTopic} readOnly={false} onRefreshMessages={onRefreshMessages} />
                </TodosProvider>
              </InstanceAuthorizationContext.Provider>
            </ApiContext.Provider>
          </ToastProvider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    fireEvent.click(document.querySelector('[data-end-topic="end"]')!);
    await waitFor(() => expect(onRefreshMessages).toHaveBeenCalledTimes(1));
    // Optimistic decision cleared so both buttons return cleanly rather than sticking as Ended.
    expect(document.querySelector('[data-end-topic-answer]')).toBeNull();
    expect(document.querySelector('[data-end-topic="end"]')).toBeTruthy();
    expect(document.querySelector('[data-end-topic="stay"]')).toBeTruthy();
    await waitFor(() => expect(getTodos.mock.calls.length).toBeGreaterThanOrEqual(2));
  });

  it('does not pull the reader away if they leave for another chat before End resolves, and falls back to /inbox when history idx is 0', async () => {
    let resolveAnswer!: (value: { outcome: 'accepted'; choice: string }) => void;
    const answerEndTopic = vi.fn(
      () => new Promise<{ outcome: 'accepted'; choice: string }>((resolve) => { resolveAnswer = resolve; }),
    );
    const mockApi = {
      getTodos: vi.fn(async () => ({ todos: [], struck_today: [], server_time: '2026-12-28T12:00:00.000Z' })),
      putMessageTodo: vi.fn(async () => ({ todo: null, changed: false })),
      getKeeps: vi.fn(async () => ({ keeps: [] })),
      putMessageKeep: vi.fn(async () => ({ kept: false })),
      answerEndTopic,
      restoreSession: vi.fn(),
      getSessionMessages: vi.fn(async () => ({ messages: [] })),
      connectWorkbenchEvents: vi.fn(() => () => {}),
    } as unknown as ApiContextType;

    const msg = makeEndMessage();
    const endTopic = parseEndTopicContent(msg.content)!;

    function Harness() {
      const navigate = useNavigate();
      const loc = useLocation();
      return (
        <>
          <span data-path="">{loc.pathname}</span>
          <button type="button" data-go-other="" onClick={() => navigate('/chat/other')}>Go other</button>
          <Routes>
            <Route path="/chat/top_1" element={<EndTopicCard message={msg} endTopic={endTopic} readOnly={false} />} />
            <Route path="/chat/other" element={<div>Other chat</div>} />
            <Route path="/inbox" element={<div>Inbox</div>} />
          </Routes>
        </>
      );
    }

    // 1. Press End, then leave for /chat/other while the request is in flight -> stays on /chat/other.
    const first = render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <MemoryRouter initialEntries={['/inbox', '/chat/top_1']} initialIndex={1}>
          <ToastProvider>
            <ApiContext.Provider value={mockApi}>
              <InstanceAuthorizationContext.Provider
                value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
              >
                <TodosProvider>
                  <Harness />
                </TodosProvider>
              </InstanceAuthorizationContext.Provider>
            </ApiContext.Provider>
          </ToastProvider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    fireEvent.click(document.querySelector('[data-end-topic="end"]')!);
    await waitFor(() => expect(answerEndTopic).toHaveBeenCalledTimes(1));
    fireEvent.click(document.querySelector('[data-go-other]')!);
    expect(document.querySelector('[data-path]')?.textContent).toBe('/chat/other');

    resolveAnswer({ outcome: 'accepted', choice: '结束' });
    await new Promise((r) => setTimeout(r, 450));
    expect(document.querySelector('[data-path]')?.textContent).toBe('/chat/other');
    first.unmount();

    // 2. Stay on /chat/top_1 with window.history.state = { idx: 0 } (even with non-default location.key) -> goes to /inbox.
    const origHistoryState = window.history.state;
    window.history.replaceState({ idx: 0 }, '');
    try {
      const fastApi = {
        ...mockApi,
        answerEndTopic: vi.fn(async () => ({ outcome: 'accepted' as const, choice: '结束' })),
      } as unknown as ApiContextType;
      render(
        <I18nextProvider i18n={makeI18n('zh')}>
          <MemoryRouter initialEntries={[{ pathname: '/chat/top_1', key: 'replaced-entry' }]}>
            <ToastProvider>
              <ApiContext.Provider value={fastApi}>
                <InstanceAuthorizationContext.Provider
                  value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
                >
                  <TodosProvider>
                    <Harness />
                  </TodosProvider>
                </InstanceAuthorizationContext.Provider>
              </ApiContext.Provider>
            </ToastProvider>
          </MemoryRouter>
        </I18nextProvider>,
      );

      fireEvent.click(document.querySelector('[data-end-topic="end"]')!);
      await waitFor(() => expect(document.querySelector('[data-path]')?.textContent).toBe('/inbox'), { timeout: 1500 });
    } finally {
      window.history.replaceState(origHistoryState, '');
    }
  });

  it('formats decided timestamp with month-day on another day, accepts HTTP 200 already_handled, and silences 409 already_handled on PUT todo', async () => {
    // 1. Another-day timestamp shows MM-DD HH:MM and renders zero interactive buttons when decided.
    const oldIso = '2025-10-15T09:05:00';
    const msg = makeEndMessage({
      content: {
        quick_replies: ['结束', '还要聊'],
        end_topic: { why: '两处都合并好了。', ended: true, at: oldIso },
      },
    });
    const decided = render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <MemoryRouter initialEntries={['/chat/top_1']}>
          <EndTopicCard message={msg} endTopic={parseEndTopicContent(msg.content)!} readOnly={false} />
        </MemoryRouter>
      </I18nextProvider>,
    );
    expect(document.querySelector('[data-end-topic-answer="end"]')?.textContent).toContain('10-15 09:05');
    expect(document.querySelectorAll('button')).toHaveLength(0);
    decided.unmount();

    // 2. sessionsApi.answerEndTopic preserves undo_token on accepted answers and accepts HTTP 200 already_handled.
    const requestJson = vi
      .fn()
      .mockResolvedValueOnce({
        res: { ok: true, status: 200 } as Response,
        payloadJson: { answer: { outcome: 'accepted', choice: '结束', undo_token: 'tok_srv_1' } },
      })
      .mockResolvedValueOnce({
        res: { ok: true, status: 200 } as Response,
        payloadJson: { answer: { outcome: 'already_handled', choice: '还要聊' } },
      });
    const sessionsApi = createSessionsApi({
      transport: {
        requestJson,
        getJson: vi.fn(),
        getCachedJson: vi.fn(),
        postJson: vi.fn(),
        patchJson: vi.fn(),
        putJson: vi.fn(),
        deleteJson: vi.fn(),
        apiFetch: vi.fn(),
        clearReadCacheMatching: vi.fn(),
      },
      drafts: { persistence: { peek: vi.fn() } },
    } as never);
    await expect(sessionsApi.api.answerEndTopic('top_1', 'm_end_1', '结束')).resolves.toEqual({
      outcome: 'accepted',
      choice: '结束',
      undo_token: 'tok_srv_1',
    });
    await expect(sessionsApi.api.answerEndTopic('top_1', 'm_end_1', '结束')).resolves.toEqual({
      outcome: 'already_handled',
      choice: '还要聊',
    });

    // 3. PUT .../todo returning 409 already_handled reloads list silently with NO error toast.
    const getTodos = vi.fn(async () => ({ todos: [], struck_today: [], server_time: '2026-12-28T12:00:00.000Z' }));
    const putMessageTodo = vi.fn(async () => {
      throw new ApiError('Already handled', 409, 'already_handled');
    });
    const mockApi = {
      getTodos,
      putMessageTodo,
      getKeeps: vi.fn(async () => ({ keeps: [] })),
      putMessageKeep: vi.fn(async () => ({ kept: false })),
      answerEndTopic: vi.fn(),
      restoreSession: vi.fn(),
      getSessionMessages: vi.fn(async () => ({ messages: [] })),
      connectWorkbenchEvents: vi.fn(() => () => {}),
    } as unknown as ApiContextType;

    function TriggerPut() {
      const { addTodo } = useTodosContext();
      return (
        <button
          type="button"
          data-trigger-put=""
          onClick={() => addTodo({ sessionId: 'top_1', messageId: 'm_end_1', partner: 'main', topic: 'T', title: 'Chat', line: 'L' })}
        >
          Put
        </button>
      );
    }

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <MemoryRouter>
          <ToastProvider>
            <ApiContext.Provider value={mockApi}>
              <InstanceAuthorizationContext.Provider
                value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
              >
                <TodosProvider>
                  <TriggerPut />
                </TodosProvider>
              </InstanceAuthorizationContext.Provider>
            </ApiContext.Provider>
          </ToastProvider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    fireEvent.click(document.querySelector('[data-trigger-put]')!);
    await waitFor(() => expect(putMessageTodo).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(getTodos.mock.calls.length).toBeGreaterThanOrEqual(2));
    expect(screen.queryByText('待办没有保存。')).toBeNull();
    expect(screen.queryByText('话题已经结束了。')).toBeNull();
  });

  it('focuses the decided status after keyboard stay, restores button focus with answerFailed toast on error, and disables buttons when readOnly', async () => {
    // 1. readOnly (e.g. topic ended from menu): open card disables both buttons.
    const msg = makeEndMessage({
      content: { quick_replies: ['End it', 'Not yet'], end_topic: { why: 'All checks passed.' } },
    });
    const endTopic = parseEndTopicContent(msg.content)!;
    const ro = render(
      <I18nextProvider i18n={makeI18n('en')}>
        <MemoryRouter initialEntries={['/chat/top_1']}>
          <EndTopicCard message={msg} endTopic={endTopic} readOnly />
        </MemoryRouter>
      </I18nextProvider>,
    );
    expect(document.querySelector<HTMLButtonElement>('[data-end-topic="end"]')?.disabled).toBe(true);
    expect(document.querySelector<HTMLButtonElement>('[data-end-topic="stay"]')?.disabled).toBe(true);
    ro.unmount();

    // 2. Keyboard press on Not yet -> focuses status ("Kept open"); if request fails, shows "Couldn't save your answer."
    // and returns focus to the Not yet button.
    let rejectAnswer!: (err: Error) => void;
    const answerEndTopic = vi
      .fn<() => Promise<{ outcome: 'accepted'; choice: string }>>()
      .mockImplementationOnce(() => new Promise((_res, rej) => { rejectAnswer = rej; }))
      .mockResolvedValueOnce({ outcome: 'accepted', choice: 'Not yet' });
    const mockApi = {
      getTodos: vi.fn(async () => ({ todos: [], struck_today: [], server_time: '2026-12-28T12:00:00.000Z' })),
      putMessageTodo: vi.fn(async () => ({ todo: null, changed: false })),
      getKeeps: vi.fn(async () => ({ keeps: [] })),
      putMessageKeep: vi.fn(async () => ({ kept: false })),
      answerEndTopic,
      restoreSession: vi.fn(),
      getSessionMessages: vi.fn(async () => ({ messages: [] })),
      connectWorkbenchEvents: vi.fn(() => () => {}),
    } as unknown as ApiContextType;

    render(
      <I18nextProvider i18n={makeI18n('en')}>
        <MemoryRouter initialEntries={['/chat/top_1']}>
          <ToastProvider>
            <ApiContext.Provider value={mockApi}>
              <InstanceAuthorizationContext.Provider
                value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
              >
                <TodosProvider>
                  <EndTopicCard message={msg} endTopic={endTopic} readOnly={false} />
                </TodosProvider>
              </InstanceAuthorizationContext.Provider>
            </ApiContext.Provider>
          </ToastProvider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    const stayBtn = document.querySelector<HTMLButtonElement>('[data-end-topic="stay"]')!;
    stayBtn.focus();
    fireEvent.click(stayBtn, { detail: 0 });
    await waitFor(() => {
      const status = document.querySelector('[data-end-topic-answer="stay"]');
      expect(status?.textContent).toContain('Kept open');
      expect(document.activeElement).toBe(status);
    });

    // Request rejects -> shows answerFailed copy (NOT todo.saveFailed) and restores focus to stay button.
    rejectAnswer(new Error('500'));
    await screen.findByText("Couldn't save your answer.");
    expect(screen.queryByText("Couldn't update the to-do.")).toBeNull();
    await waitFor(() => {
      expect(document.activeElement).toBe(document.querySelector('[data-end-topic="stay"]'));
    });

    // Retry with keyboard -> settles on status and keeps focus there.
    fireEvent.click(document.querySelector('[data-end-topic="stay"]')!, { detail: 0 });
    await waitFor(() => expect(answerEndTopic).toHaveBeenCalledTimes(2));
    expect(document.activeElement).toBe(document.querySelector('[data-end-topic-answer="stay"]'));
  });
});
