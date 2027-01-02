/* @vitest-environment jsdom */

// 「待办」 under a message opens the Inbox on its To-do tab, with that row in sight (owner, 2027-01-02).
import { StrictMode } from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';

import type { TodoItem } from '../../context/ApiContext';
import { APP_SHELL_SCROLL_ID } from '../../lib/mobileProjectsListMemory';
import { InboxPage } from './InboxPage';
import { TodoMarks } from './todo/TodoMarks';
import { INERT_TODOS_CONTEXT, TodosContext } from './todo/TodosContext';
import { TodoStore } from './todo/todoStore';

vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => ({
    inboxSessions: [], unreadBySession: {}, unreadLoaded: true, feedStatus: 'loaded', loading: false, nextCursor: null,
    refresh: vi.fn(), loadMore: vi.fn(), markRead: vi.fn(), markAllRead: vi.fn(), totalUnread: 0, unreadSessions: 0, loadingMore: false,
  }),
}));
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities: { can_chat: true, can_read_instance: false, can_manage_instance: true } }),
}));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

const todo = (n: number, over: Partial<TodoItem> = {}) => ({
  id: `m${n}:0`, message_id: `m${n}`, n: 0, session_id: 'ses_main', partner: null, topic: null, title: 'A chat', kind: 'message',
  line: `Line ${n}`, words: null, hurry: null, by: { kind: 'partner' }, at: '2027-01-02T01:00:00Z', answered_at: null, answered_by: null, ...over,
}) as TodoItem;
const HEIGHT = 60;
let shell: HTMLDivElement;
let store: TodoStore;

function Chat() {
  const navigate = useNavigate();
  return (
    <>
      <TodoMarks messageId="m40" />
      <button onClick={() => navigate('/inbox')}>icon</button>
      <button onClick={() => navigate('/inbox', { state: { inboxTodo: 'of-an-earlier-page' } })}>reloaded</button>
    </>
  );
}
function Leave() {
  const navigate = useNavigate();
  return <button onClick={() => navigate(-1)}>back</button>;
}

const mount = () => render(
  <StrictMode>
    <TodosContext.Provider value={{ ...INERT_TODOS_CONTEXT, store, canManageTodos: true }}>
      <MemoryRouter initialEntries={['/chat']}>
        <Routes>
          <Route path="/chat" element={<Chat />} />
          <Route path="/inbox" element={<><InboxPage onOpenSearch={() => {}} /><Leave /></>} />
        </Routes>
      </MemoryRouter>
    </TodosContext.Provider>
  </StrictMode>,
  { container: shell },
);
const frame = () => act(async () => { await new Promise((resolve) => requestAnimationFrame(resolve)); });
const tab = () => document.querySelector('[data-inbox-filter][aria-selected="true"]')?.getAttribute('data-inbox-filter');
const mark = () => document.querySelector<HTMLElement>('[data-todo-mark]')!;
const inSight = (id: string) => {
  const box = shell.querySelector<HTMLElement>(`[data-todo="${id}"]`)!.getBoundingClientRect();
  return box.top >= 0 && box.bottom <= 600;
};

beforeEach(() => {
  store = new TodoStore();
  store.seed({ todos: Array.from({ length: 60 }, (_, n) => todo(n)), todosStatus: 'loaded', todosLoadedOnce: true });
  shell = document.createElement('div');
  shell.id = APP_SHELL_SCROLL_ID;
  shell.style.overflowY = 'auto';
  document.body.appendChild(shell);
  let top = 0;
  Object.defineProperties(shell, {
    scrollTop: { configurable: true, get: () => top, set: (next: number) => { top = Math.max(0, next); } },
    clientHeight: { configurable: true, value: 600 },
  });
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    const y = this === shell ? 0 : Math.max(0, Array.from(shell.querySelectorAll('article')).indexOf(this)) * HEIGHT - shell.scrollTop;
    const height = this === shell ? 600 : HEIGHT;
    return { x: 0, y, top: y, bottom: y + height, left: 0, right: 390, width: 390, height, toJSON: () => ({}) };
  });
});
afterEach(() => { cleanup(); shell.remove(); vi.restoreAllMocks(); });

describe('a press on the to-do mark under a message', () => {
  it('opens the list with this row in sight, once; what he leaves there he finds on coming back', async () => {
    mount();
    expect(mark().tagName).toBe('BUTTON');
    fireEvent.click(mark());
    await frame();
    expect(tab()).toBe('todo');
    expect(inSight('m40:0')).toBe(true);
    expect(inSight('m0:0')).toBe(false);

    // His own scrolling is left alone when the list changes.
    shell.scrollTop = 0;
    act(() => store.seed({ todos: Array.from({ length: 61 }, (_, n) => todo(n)) }));
    await frame();
    expect(shell.scrollTop).toBe(0);
  });

  it('does so for a row that is answered, and waits for the list when it is not read yet', async () => {
    store.seed({ todos: [...Array.from({ length: 40 }, (_, n) => todo(n)), todo(40, { answered_at: '2027-01-02T02:00:00Z', answered_by: { kind: 'me' } })] });
    mount();
    expect(mark().textContent).toBe('todo.answered');
    fireEvent.click(mark());
    act(() => store.seed({ todosStatus: 'loading', todosLoadedOnce: false }));
    await frame();
    act(() => store.seed({ todosStatus: 'loaded', todosLoadedOnce: true }));
    await frame();
    expect(inSight('m40:0')).toBe(true);
  });

  it('changes nothing for who comes by the icon, or for a page that was loaded anew', async () => {
    mount();
    fireEvent.click(mark());
    await frame();
    fireEvent.click(screen.getByText('back'));
    fireEvent.click(screen.getByText('icon'));
    expect(tab()).toBe('unread');
    fireEvent.click(screen.getByText('back'));
    fireEvent.click(screen.getByText('reloaded'));
    expect(tab()).toBe('unread');
  });
});
