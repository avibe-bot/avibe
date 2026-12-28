/* @vitest-environment jsdom */
import { createInstance } from 'i18next';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import en from '../../../i18n/en.json';
import { BotsContext, type BotsState } from '../../../context/BotsContext';
import { ToastProvider } from '../../../context/ToastProvider';
import { useToast } from '../../../context/ToastContext';
import type { Bot } from '../../../lib/bots';
import { RouteSurfaceActivityBoundary } from '../../RouteSurfaceActivityBoundary';
import { TodosContext } from '../todo/TodosContext';
import { TodoStore } from '../todo/todoStore';
import { SearchPalette } from './SearchPalette';

const api = vi.hoisted(() => ({
  searchMessages: vi.fn(),
  connectWorkbenchEvents: vi.fn(),
  getConfig: vi.fn(),
}));
const inventory = vi.hoisted(() => ({ demand: vi.fn() }));
vi.mock('../../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../../useShowPages', async () => {
  const { useEffect } = await import('react');
  return { useShowPageInventory: () => {
    useEffect(() => { inventory.demand(true); return () => inventory.demand(false); }, []);
    return { pages: [], loading: false, loaded: true };
  } };
});
vi.mock('../../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../../context/WindowManagerContext')>()), useWindowManager: () => ({ openApp: vi.fn() }) }));
const i18n = createInstance();
void i18n.use(initReactI18next).init({ lng: 'en', resources: { en: { translation: en } }, interpolation: { escapeValue: false } });
const results = { sessions: [{ session_id: 's1', title: 'Search fixture', project_name: '项目', archived: true,
  matches: [1, 2].map((id) => ({ id: `m${id}`, snippet: { prefix: '', match: `星河结果${id}`, suffix: '' }, author: 'user', type: 'user', source: 'user', created_at: '2026-09-19T00:00:00Z' })) }] };
const queryInput = () => screen.getByRole('textbox') as HTMLInputElement;
const selected = () => document.querySelector('[aria-current="true"]')?.textContent;
const view = (active: boolean, open: boolean, close: () => void) => <I18nextProvider i18n={i18n}>
  <MemoryRouter><RouteSurfaceActivityBoundary active={active}>
    <SearchPalette open={open} onClose={close} />
  </RouteSurfaceActivityBoundary></MemoryRouter>
</I18nextProvider>;
beforeEach(() => {
  vi.clearAllMocks();
  api.searchMessages.mockResolvedValue(results);
  api.connectWorkbenchEvents.mockImplementation(() => vi.fn());
  api.getConfig.mockResolvedValue({ capabilities: { model_hub: { enabled: true } } });
  Element.prototype.scrollIntoView = vi.fn();
});
afterEach(cleanup);

describe('SearchPalette owner and presentation lifetime', () => {
  it('retains Unicode, archived opt-in and a nonfirst result across repeated suspension; true close starts fresh', async () => {
    const close = vi.fn();
    const rendered = render(view(true, true, close));
    fireEvent.change(queryInput(), { target: { value: '星河 🌱' } });
    fireEvent.click(screen.getByRole('switch'));
    await waitFor(() => expect(selected()).toContain('星河结果1'));
    queryInput().focus();
    fireEvent.keyDown(queryInput(), { key: 'ArrowDown' });
    expect(selected()).toContain('星河结果2');
    for (let round = 0; round < 2; round += 1) {
      rendered.rerender(view(false, true, close));
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(inventory.demand).toHaveBeenLastCalledWith(false);
      const requestCount = api.searchMessages.mock.calls.length;
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 250)); });
      expect(api.searchMessages).toHaveBeenCalledTimes(requestCount);
      fireEvent.keyDown(window, { key: 'Escape' });
      expect(close).not.toHaveBeenCalled();
      rendered.rerender(view(true, true, close));
      expect(queryInput().value).toBe('星河 🌱');
      expect(screen.getByRole('switch').getAttribute('aria-checked')).toBe('true');
      await waitFor(() => expect(selected()).toContain('星河结果2'));
      expect(document.activeElement).toBe(queryInput());
    }
    rendered.rerender(view(true, false, close));
    rendered.rerender(view(true, true, close));
    expect(queryInput().value).toBe('');
    expect(screen.getByRole('switch').getAttribute('aria-checked')).toBe('false');
  });

  it('calls a topic ended, and only a Session archived', async () => {
    i18n.addResource('en', 'translation', 'archived.title', 'Ended'); // Its word while topics are on.
    const [session] = results.sessions;
    api.searchMessages.mockResolvedValue({ sessions: [{ ...session, session_id: 'topk7m2x9qf4c' }, session] });
    render(view(true, true, vi.fn()));
    fireEvent.change(queryInput(), { target: { value: '星河' } });
    await screen.findByText('Ended');
    expect(screen.getAllByText('Archived')).toHaveLength(1);
  });

  it('retires a pending fetch with the presentation and ignores its late result', async () => {
    let release!: (value: typeof results) => void;
    api.searchMessages.mockImplementationOnce(() => new Promise((resolve) => { release = resolve; }));
    const close = vi.fn();
    const rendered = render(view(true, true, close));
    fireEvent.change(queryInput(), { target: { value: '星河' } });
    await waitFor(() => expect(api.searchMessages).toHaveBeenCalledTimes(1));
    rendered.rerender(view(false, true, close));
    await act(async () => { release(results); });
    expect(screen.queryByRole('dialog')).toBeNull();
    api.searchMessages.mockResolvedValue({ sessions: [] });
    rendered.rerender(view(true, true, close));
    await waitFor(() => expect(api.searchMessages).toHaveBeenCalledTimes(2));
    expect(selected()).toBeUndefined();
    expect(queryInput().value).toBe('星河');
  });

  it('starts inactive with no modal, data subscription or demand', () => {
    render(view(false, true, vi.fn()));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(api.connectWorkbenchEvents).not.toHaveBeenCalled();
    expect(inventory.demand).not.toHaveBeenCalled();
  });

  it('draws a partner topic group with the partner face and name, and drops them once removed', async () => {
    const productBot: Bot = {
      handle: 'product',
      display_name: '产品伙伴',
      role: 'Product',
      avatar: { kind: 'preset', value: 'bot-a' },
      is_main: false,
      session_id: 'ses_product',
      agent_name: 'vibey',
      hide_details: false,
    };
    const botsState: BotsState = {
      enabled: true,
      canManage: true,
      bots: [productBot],
      loaded: true,
      listed: true,
      mainBot: null,
      limit: null,
      atLimit: false,
      statusBySession: {},
      botForSession: () => undefined,
      botForAgent: () => undefined,
      botForHandle: (h) => (h === 'product' ? productBot : undefined),
      displayName: (b) => b.display_name || b.handle,
      afterWrite: async () => undefined,
      holdOrder: () => () => undefined,
      setHideDetails: async () => false,
      openProfile: () => undefined,
      profileRequest: null,
      closeProfile: () => undefined,
    };
    const [base] = results.sessions;
    api.searchMessages.mockResolvedValue({
      sessions: [
        { ...base, session_id: 'top_with_proj', title: '产品评审', project_name: '项目', partner: 'product', archived: false },
        { ...base, session_id: 'top_no_proj', title: '临时沟通', project_name: null, partner: 'product', archived: false },
        { ...base, session_id: 'top_removed', title: '旧伙伴话题', project_name: '项目', partner: 'gone_bot', archived: false },
      ],
    });

    render(<BotsContext.Provider value={botsState}>{view(true, true, vi.fn())}</BotsContext.Provider>);
    fireEvent.change(queryInput(), { target: { value: '星河' } });
    await screen.findByText(/产品评审/);

    expect(screen.getByText('产品伙伴 · 项目 · 产品评审')).toBeTruthy();
    expect(screen.getByText('产品伙伴 · 临时沟通')).toBeTruthy();
    expect(screen.getByText('旧伙伴话题')).toBeTruthy();
    expect(document.querySelectorAll('.bot-avatar')).toHaveLength(2);
    expect(document.body.textContent).not.toContain('gone_bot');
  });

  it('keeps Undo toast clickable and does not dismiss the modal palette when Unsave is undone', async () => {
    const store = new TodoStore();
    const keptItem = {
      id: 'k_1',
      message_id: 'm_1',
      session_id: 'ses_1',
      partner: null,
      topic: null,
      title: 'Notes',
      line: 'Important saved note',
      words: null,
      at: new Date().toISOString(),
    };
    store.seed({ keeps: [keptItem], keepsStatus: 'loaded', keepsLoadedOnce: true });
    const onClose = vi.fn();

    function PaletteWithUndoToast() {
      const { showToast } = useToast();
      return (
        <TodosContext.Provider
          value={{
            store,
            canManageTodos: true,
            addTodo: () => {},
            strikeTodo: () => {},
            putBackTodo: () => {},
            setTodoHurry: () => {},
            setKeep: () => {},
            unkeepWithUndo: (keep) => {
              store.seed({ keeps: [], keepsStatus: 'loaded', keepsLoadedOnce: true });
              showToast('Removed from Saved', 'success', {
                label: 'Undo',
                onClick: () => store.seed({ keeps: [keep], keepsStatus: 'loaded', keepsLoadedOnce: true }),
              });
            },
            refreshTodos: () => {},
            refreshKeeps: () => {},
          }}
        >
          {view(true, true, onClose)}
        </TodosContext.Provider>
      );
    }

    render(
      <ToastProvider>
        <PaletteWithUndoToast />
      </ToastProvider>,
    );

    await screen.findByText('Important saved note');
    fireEvent.click(document.querySelector('[data-kept-unkeep]')!);

    const undoBtn = await screen.findByRole('button', { name: 'Undo', hidden: true });
    const toastCard = undoBtn.closest('[role="status"]');
    expect(toastCard?.className).toContain('pointer-events-auto');
    expect(undoBtn.closest('[data-toast-region]')).toBeTruthy();

    // Pointer-down + click on Undo outside the modal dialog must NOT close the palette and MUST restore the item.
    fireEvent.pointerDown(undoBtn);
    fireEvent.click(undoBtn);

    await screen.findByText('Important saved note');
    expect(onClose).not.toHaveBeenCalled();
  });

  it('navigates saved items with ArrowDown/ArrowUp and opens the highlighted one on Enter', async () => {
    const store = new TodoStore();
    store.seed({
      keeps: [
        {
          id: 'k_1',
          message_id: 'm_1',
          session_id: 'ses_1',
          partner: null,
          topic: null,
          title: 'First chat',
          line: 'First saved item',
          words: null,
          at: new Date().toISOString(),
        },
        {
          id: 'k_2',
          message_id: 'm_2',
          session_id: 'ses_2',
          partner: null,
          topic: null,
          title: 'Second chat',
          line: 'Second saved passage',
          words: { text: 'important phrase', nth: 0, of: 1, stands: true },
          at: new Date().toISOString(),
        },
      ],
      keepsStatus: 'loaded',
      keepsLoadedOnce: true,
    });
    const onClose = vi.fn();

    function LocationProbe() {
      const loc = useLocation();
      return <span data-loc="">{`${loc.pathname}${loc.search}`}</span>;
    }

    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/inbox']}>
          <LocationProbe />
          <RouteSurfaceActivityBoundary active>
            <TodosContext.Provider
              value={{
                store,
                canManageTodos: true,
                addTodo: () => {},
                strikeTodo: () => {},
                putBackTodo: () => {},
                setTodoHurry: () => {},
                setKeep: () => {},
                unkeepWithUndo: () => {},
                refreshTodos: () => {},
                refreshKeeps: () => {},
              }}
            >
              <SearchPalette open onClose={onClose} />
            </TodosContext.Provider>
          </RouteSurfaceActivityBoundary>
        </MemoryRouter>
      </I18nextProvider>,
    );

    await screen.findByText('First saved item');
    const input = queryInput();
    input.focus();
    expect(document.querySelector('[data-kept="k_1"]')?.getAttribute('aria-current')).toBe('true');

    fireEvent.keyDown(input, { key: 'ArrowDown' });
    expect(document.querySelector('[data-kept="k_2"]')?.getAttribute('aria-current')).toBe('true');

    fireEvent.keyDown(input, { key: 'Enter' });
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(document.querySelector('[data-loc]')?.textContent).toBe('/chat/ses_2?msg=m_2');
  });

  it('does not re-scroll the saved list when keeps changes without changing the selected key', async () => {
    const store = new TodoStore();
    const keep1 = {
      id: 'k_1',
      message_id: 'm_1',
      session_id: 'ses_1',
      partner: null,
      topic: null,
      title: 'First chat',
      line: 'First saved item',
      words: null,
      at: new Date().toISOString(),
    };
    const keep2 = {
      id: 'k_2',
      message_id: 'm_2',
      session_id: 'ses_2',
      partner: null,
      topic: null,
      title: 'Second chat',
      line: 'Second saved item',
      words: null,
      at: new Date().toISOString(),
    };
    store.seed({
      keeps: [keep1, keep2],
      keepsStatus: 'loaded',
      keepsLoadedOnce: true,
    });
    const scrollSpy = vi.spyOn(HTMLElement.prototype, 'scrollIntoView').mockImplementation(() => {});
    try {
      render(
        <I18nextProvider i18n={i18n}>
          <MemoryRouter initialEntries={['/inbox']}>
            <RouteSurfaceActivityBoundary active>
              <TodosContext.Provider
                value={{
                  store,
                  canManageTodos: true,
                  addTodo: () => {},
                  strikeTodo: () => {},
                  putBackTodo: () => {},
                  setTodoHurry: () => {},
                  setKeep: () => {},
                  unkeepWithUndo: () => {},
                  refreshTodos: () => {},
                  refreshKeeps: () => {},
                }}
              >
                <SearchPalette open onClose={() => {}} />
              </TodosContext.Provider>
            </RouteSurfaceActivityBoundary>
          </MemoryRouter>
        </I18nextProvider>,
      );

      await screen.findByText('First saved item');
      scrollSpy.mockClear();

      // Changing keeps (e.g. unsaving row 2 or refreshing) while k_1 stays selected must not jump scroll.
      act(() => {
        store.seed({ keeps: [keep1], keepsStatus: 'loaded', keepsLoadedOnce: true });
      });
      expect(scrollSpy).not.toHaveBeenCalled();
    } finally {
      scrollSpy.mockRestore();
    }
  });
});
