/* @vitest-environment jsdom */
import { createInstance } from 'i18next';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '../../../i18n/en.json';
import zh from '../../../i18n/zh.json';
import { ApiContext } from '../../../context/apiContextInstance';
import type { ApiContextType, WorkbenchMessage } from '../../../context/ApiContext';
import { InstanceAuthorizationContext } from '../../../context/InstanceAuthorizationContext';
import { ToastProvider } from '../../../context/ToastProvider';
import { OWNER_INSTANCE_CAPABILITIES } from '../../../lib/sessionInfo';
import { EndTopicCard } from './EndTopicCard';
import { endTopicChoices, parseEndTopicContent } from './endTopic';
import { TodosProvider } from './TodosProvider';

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

  it('renders why from content.end_topic, answers End via answerEndTopic (no bubble), and offers Undo calling restoreSession', async () => {
    const answerEndTopic = vi.fn(async () => ({ outcome: 'accepted' as const, choice: '结束' }));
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

    expect(document.querySelector('[data-end-topic-sentence]')?.textContent).toBe('两处都合并好了。');
    expect(screen.queryByText(/RAW TEXT/)).toBeNull();

    fireEvent.click(document.querySelector('[data-end-topic="end"]')!);
    await waitFor(() => expect(answerEndTopic).toHaveBeenCalledWith('top_1', 'm_end_1', '结束'));
    await waitFor(() => expect(document.querySelector('[data-end-topic-answer="end"]')).toBeTruthy());

    // Undo toast appears and restores the ended topic via restoreSession.
    const undoBtn = await screen.findByRole('button', { name: '撤销' });
    fireEvent.click(undoBtn);
    await waitFor(() => expect(restoreSession).toHaveBeenCalledWith('top_1'));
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
});
