/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import i18next from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';

import { ApiContext } from '@/context/apiContextInstance';
import { ApiError, type ApiContextType } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { BotsProvider } from '@/context/BotsProvider';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import type { BotCard, HarnessWaitsCountsResult, WorkbenchEventHandlers } from '@/lib/apiClient/types';
import { nextBotActivityReadOrder, type Bot } from '@/lib/bots';
import { APP_SHELL_SCROLL_ID } from '@/lib/mobileProjectsListMemory';
import {
  DENIED_INSTANCE_CAPABILITIES,
  OWNER_INSTANCE_CAPABILITIES,
  type InstanceCapabilities,
} from '@/lib/sessionInfo';

const mockIsDesktop = vi.hoisted(() => ({ value: true }));
vi.mock('@/lib/useIsDesktop', () => ({
  useIsDesktop: () => mockIsDesktop.value,
}));
vi.mock('../CapabilityTabs', () => ({
  CapabilityTabs: () => <div data-testid="capability-tabs" />,
}));

import { ContactsPage } from './ContactsPage';
import { PartnerCardView } from './PartnerCardView';
import { resolvePartnerCardModel, type PartnerCardModel } from './contactsModel';

function createI18n(lng: 'zh' | 'en' = 'zh') {
  const inst = i18next.createInstance();
  void inst.use(initReactI18next).init({
    lng,
    resources: { zh: { translation: zh }, en: { translation: en } },
    interpolation: { escapeValue: false },
  });
  return inst;
}

const MAIN_BOT: Bot = {
  handle: 'main',
  display_name: '歪比',
  avatar: { kind: 'mascot' },
  role: '你的第一联系人',
  agent_name: 'main',
  session_id: 'ses_main',
  builtin: true,
  hide_details: true,
  line: '整理本周发布清单与回归记录',
  line_set_at: new Date(Date.now() - 5 * 24 * 60 * 60_000).toISOString(),
  last_turn_failed: false,
};

const RELEASE_BOT: Bot = {
  handle: 'release',
  display_name: '发布负责人',
  avatar: { kind: 'emoji', emoji: '🚀', hue: 262 },
  role: '版本发布与验收',
  agent_name: 'release',
  session_id: 'ses_release',
  builtin: false,
  hide_details: true,
  line: '核对 [候选版](https://example.com) 与 **校验值**',
  line_set_at: new Date(Date.now() - 2 * 60 * 60_000).toISOString(),
  last_turn_failed: false,
};

const SECURITY_BOT: Bot = {
  handle: 'cso',
  display_name: '首席安全官',
  avatar: { kind: 'emoji', emoji: '🛡️', hue: 200 },
  role: '依赖与权限的安全审计',
  agent_name: 'cso',
  session_id: 'ses_cso',
  builtin: false,
  hide_details: true,
  last_turn_failed: true,
  last_turn_error: { text: '依赖扫描超时，未完成检查。', at: new Date(Date.now() - 10 * 60_000).toISOString() },
};

function makeBotsState(bots: Bot[], overrides: Partial<BotsState> = {}): BotsState {
  const byHandle = new Map(bots.map((b) => [b.handle, b]));
  const bySession = new Map(bots.map((b) => [b.session_id, b]));
  const byAgent = new Map(bots.map((b) => [b.agent_name, b]));
  return {
    enabled: true,
    canManage: true,
    bots,
    loaded: true,
    listed: true,
    rosterReadOrder: nextBotActivityReadOrder(),
    mainBot: bots.find((b) => b.builtin) ?? null,
    mainBotUnavailable: null,
    limit: { count: bots.filter((b) => !b.builtin).length, max: 8 },
    atLimit: false,
    statusBySession: {},
    botForSession: (id) => (id ? bySession.get(id) : undefined),
    botForAgent: (name) => (name ? byAgent.get(name) : undefined),
    botForHandle: (handle) => (handle ? byHandle.get(handle) : undefined),
    displayName: (bot) => bot.display_name || (bot.builtin ? '歪比' : bot.handle),
    afterWrite: async () => undefined,
    refresh: async () => undefined,
    holdOrder: () => () => undefined,
    setHideDetails: async () => true,
    openProfile: () => undefined,
    profileRequest: null,
    closeProfile: () => undefined,
    ...overrides,
  };
}

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="location-probe">{`${loc.pathname}${loc.search}`}</div>;
}

function setDocumentVisibility(state: 'visible' | 'hidden') {
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    value: state,
  });
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function renderContacts({
  initialEntries = ['/contacts'],
  bots = [MAIN_BOT, RELEASE_BOT, SECURITY_BOT],
  botsOverrides,
  capabilities = OWNER_INSTANCE_CAPABILITIES,
  getBotCard,
  getHarnessWaitsCounts,
  onConnectEvents,
  lng = 'zh',
}: {
  initialEntries?: string[];
  bots?: Bot[];
  botsOverrides?: Partial<BotsState>;
  capabilities?: InstanceCapabilities;
  getBotCard?: (handle: string) => Promise<BotCard>;
  getHarnessWaitsCounts?: () => Promise<HarnessWaitsCountsResult>;
  onConnectEvents?: (handlers: WorkbenchEventHandlers) => void;
  lng?: 'zh' | 'en';
}) {
  const getBotCardMock = vi.fn(
    getBotCard ??
      (async (handle: string): Promise<BotCard> => {
        const base = bots.find((b) => b.handle === handle) ?? MAIN_BOT;
        return {
          handle: base.handle,
          session_id: base.session_id,
          when: null,
          line: base.line ?? null,
          line_set_at: base.line_set_at ?? null,
          last_turn_failed: base.last_turn_failed ?? false,
          last_turn_error: base.last_turn_error ?? null,
          waits: [],
          wait_count: 0,
          running_count: handle === 'release' ? 4 : 0,
          directory: `/Users/demo/.avibe/bots/${base.handle}`,
        };
      }),
  );
  const getHarnessWaitsCountsMock = vi.fn(
    getHarnessWaitsCounts ??
      (async (): Promise<HarnessWaitsCountsResult> => ({
        ok: true,
        counts: { waiting: 274, problem: 2 },
      })),
  );
  const refreshBotsMock = vi.fn(async () => undefined);
  const eventListeners: WorkbenchEventHandlers[] = [];
  const connectWorkbenchEvents = vi.fn((handlers: WorkbenchEventHandlers) => {
    eventListeners.push(handlers);
    // Fan out events to every subscriber (ContactsPage + usePartnerTopics) through one proxy.
    onConnectEvents?.({
      onConnected: () => { for (const h of [...eventListeners]) h.onConnected?.(); },
      onBotsChanged: (d) => { for (const h of [...eventListeners]) h.onBotsChanged?.(d); },
      onSessionStatus: (d) => { for (const h of [...eventListeners]) h.onSessionStatus?.(d); },
      onSessionActivity: (d) => { for (const h of [...eventListeners]) h.onSessionActivity?.(d); },
      onTurnEnd: (d) => { for (const h of [...eventListeners]) h.onTurnEnd?.(d); },
      onDefinitionsUpdated: () => { for (const h of [...eventListeners]) h.onDefinitionsUpdated?.(); },
      onRunsUpdated: () => { for (const h of [...eventListeners]) h.onRunsUpdated?.(); },
    });
    return () => {
      const idx = eventListeners.indexOf(handlers);
      if (idx >= 0) eventListeners.splice(idx, 1);
    };
  });

  const api = {
    getBotCard: getBotCardMock,
    getHarnessWaitsCounts: getHarnessWaitsCountsMock,
    readPartnerTopicsPage: vi.fn(async () => ({ rows: [], next: null })),
    connectWorkbenchEvents,
  } as unknown as ApiContextType;

  const botsState = makeBotsState(bots, {
    canManage: capabilities.is_instance_owner,
    refresh: refreshBotsMock,
    ...botsOverrides,
  });

  const i18n = createI18n(lng);
  const result = render(
    <I18nextProvider i18n={i18n}>
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: 'personal',
          instanceRole: capabilities.is_instance_owner ? 'owner' : capabilities.can_chat ? 'member' : 'viewer',
          capabilities,
        }}
      >
        <ApiContext.Provider value={api}>
          <BotsContext.Provider value={botsState}>
            <MemoryRouter initialEntries={initialEntries}>
              <div id={APP_SHELL_SCROLL_ID} style={{ overflowY: 'auto', height: 600 }}>
                <Routes>
                  <Route path="/contacts" element={<ContactsPage />} />
                  <Route path="/contacts/:handle" element={<ContactsPage />} />
                  <Route path="*" element={<LocationProbe />} />
                </Routes>
                <LocationProbe />
              </div>
            </MemoryRouter>
          </BotsContext.Provider>
        </ApiContext.Provider>
      </InstanceAuthorizationContext.Provider>
    </I18nextProvider>,
  );

  return {
    ...result,
    getBotCardMock,
    getHarnessWaitsCountsMock,
    refreshBotsMock,
    connectWorkbenchEvents,
  };
}

function renderWithRealBotsProvider({
  initialEntries = ['/contacts'],
  listBots,
  getBotCard,
  getHarnessWaitsCounts,
  capabilities = OWNER_INSTANCE_CAPABILITIES,
}: {
  initialEntries?: string[];
  listBots: () => Promise<{ bots: Bot[]; limit: { count: number; max: number } | null }>;
  getBotCard: (handle: string) => Promise<BotCard>;
  getHarnessWaitsCounts?: () => Promise<HarnessWaitsCountsResult>;
  capabilities?: InstanceCapabilities;
}) {
  const allHandlers: WorkbenchEventHandlers[] = [];
  const listBotsMock = vi.fn(listBots);
  const getBotCardMock = vi.fn(getBotCard);
  const getHarnessWaitsCountsMock = vi.fn(
    getHarnessWaitsCounts ?? (async () => ({ ok: true, counts: { waiting: 3, problem: 0 } })),
  );
  const getSessionMock = vi.fn(async (id: string) => ({ id, agent_status: 'idle' as const }));
  const connectWorkbenchEvents = vi.fn((handlers: WorkbenchEventHandlers) => {
    allHandlers.push(handlers);
    return () => {
      const idx = allHandlers.indexOf(handlers);
      if (idx !== -1) allHandlers.splice(idx, 1);
    };
  });

  const api = {
    listBots: listBotsMock,
    getBotCard: getBotCardMock,
    getHarnessWaitsCounts: getHarnessWaitsCountsMock,
    getSession: getSessionMock,
    connectWorkbenchEvents,
  } as unknown as ApiContextType;

  const i18n = createI18n('zh');
  const rendered = render(
    <I18nextProvider i18n={i18n}>
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: 'personal',
          instanceRole: capabilities.is_instance_owner ? 'owner' : capabilities.can_chat ? 'member' : 'viewer',
          capabilities,
        }}
      >
        <ApiContext.Provider value={api}>
          <BotsProvider>
            <MemoryRouter initialEntries={initialEntries}>
              <div id={APP_SHELL_SCROLL_ID} style={{ overflowY: 'auto', height: 600 }}>
                <Routes>
                  <Route path="/contacts" element={<ContactsPage />} />
                  <Route path="/contacts/:handle" element={<ContactsPage />} />
                  <Route path="*" element={<LocationProbe />} />
                </Routes>
              </div>
            </MemoryRouter>
          </BotsProvider>
        </ApiContext.Provider>
      </InstanceAuthorizationContext.Provider>
    </I18nextProvider>,
  );

  return {
    ...rendered,
    listBotsMock,
    getBotCardMock,
    getHarnessWaitsCountsMock,
    emit: (fn: (h: WorkbenchEventHandlers) => void) => {
      for (const h of [...allHandlers]) fn(h);
    },
  };
}

beforeEach(() => {
  mockIsDesktop.value = true;
  setDocumentVisibility('visible');
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  setDocumentVisibility('visible');
});

describe('ContactsPage', () => {
  it('keeps the desktop right side empty with no card request until a partner is opened', async () => {
    const { getBotCardMock } = renderContacts({ initialEntries: ['/contacts'] });

    expect(await screen.findByText('274')).toBeTruthy();
    expect(getBotCardMock).not.toHaveBeenCalled();
    expect(screen.queryByRole('complementary')).toBeNull();
    expect(screen.queryByRole('link', { name: '打开对话' })).toBeNull();
  });

  it('lists what a partner has in hand, opens a row and all of them in place, and closes them with the card', () => {
    const now = Date.now();
    const i18n = createI18n('zh');
    const t = i18n.t.bind(i18n);
    const card = (handle: string) => {
      const matters = ['一', '二', '三', '四', '五', '六'].map((n, index) => ({
        name: `第${n}件`, line: index ? `${n}在等` : '', set_at: new Date(now - (index + 1) * 60_000).toISOString(),
      }));
      const model = resolvePartnerCardModel({
        partner: { ...RELEASE_BOT, handle, line: matters.map((matter) => matter.name).join(' · '), matters },
        card: null, canEditSettings: true, canReadWaits: true, canReadRunning: true, t, now,
      });
      return <I18nextProvider i18n={i18n}><MemoryRouter><PartnerCardView model={model} /></MemoryRouter></I18nextProvider>;
    };
    const { rerender, container } = render(card('release'));
    const section = screen.getByRole('heading', { name: '现在在做' }).closest('section')!;
    const names = (): (string | null)[] => [...container.querySelectorAll('[data-partner-matter]')].map((row) => row.textContent);
    expect(names()).toEqual(['第一件1 分钟前', '第二件二在等2 分钟前', '第三件三在等3 分钟前', '第四件四在等4 分钟前', '第五件五在等5 分钟前']);
    expect(within(section).queryByRole('link')).toBeNull();
    expect(screen.queryByText(/它自己写的/)).toBeNull();
    // A line is longer than a phone is wide: the row opens. Without a line there is nothing to open.
    const second = within(section).getByRole('button', { name: /第二件/ });
    expect(within(section).queryByRole('button', { name: /第一件/ })).toBeNull();
    expect(second.getAttribute('aria-expanded')).toBe('false');
    expect(within(second).getByText('二在等').className).toContain('truncate');
    fireEvent.click(second);
    expect(second.getAttribute('aria-expanded')).toBe('true');
    expect(within(second).getByText('二在等').className).not.toContain('truncate');
    fireEvent.click(second);
    expect(second.getAttribute('aria-expanded')).toBe('false');

    fireEvent.click(within(section).getByRole('button', { name: '全部 6 件' }));
    expect(within(section).getAllByRole('listitem')).toHaveLength(6);
    // The button is gone, and with it the focus: it goes on at the first row that is new.
    expect(document.activeElement).toBe(within(section).getAllByRole('listitem')[5]);
    expect(screen.queryByRole('button', { name: '全部 6 件' })).toBeNull();
    rerender(card('cso'));
    expect(names()).toHaveLength(5);
  });

  it('keeps a row open, and the focus in it, while another matter with new words passes it', () => {
    const i18n = createI18n('zh');
    const now = Date.now();
    const card = (...matters: [string, string][]) => {
      const model = resolvePartnerCardModel({
        partner: { ...RELEASE_BOT, matters: matters.map(([name, line], n) => ({ name, line, set_at: new Date(now - n * 60_000).toISOString() })) },
        card: null, canEditSettings: true, canReadWaits: true, canReadRunning: true, t: i18n.t.bind(i18n), now,
      });
      return <I18nextProvider i18n={i18n}><MemoryRouter><PartnerCardView model={model} /></MemoryRouter></I18nextProvider>;
    };
    const { rerender } = render(card(['报价', '等回话'], ['发版', '在签名'], ['发版', '另一件同名的']));
    const row = screen.getByRole('button', { name: /报价/ });
    row.focus();
    fireEvent.click(row);
    rerender(card(['发版', '签好了'], ['报价', '等回话'], ['发版', '另一件同名的']));
    expect(screen.getByRole('button', { name: /报价/ })).toBe(row);
    expect(row.getAttribute('aria-expanded')).toBe('true');
    expect(document.activeElement).toBe(row);
    expect(screen.getAllByRole('button', { name: /发版/ })).toHaveLength(2);
  });

  it('says for whom it waits above its Tasks and Watches, and leads to the message he has to answer', () => {
    const i18n = createI18n('zh');
    const go = vi.fn();
    const model = resolvePartnerCardModel({
      partner: RELEASE_BOT,
      card: {
        handle: 'release', session_id: 'ses_release', waits: [], wait_count: 0,
        next: [
          { name: '最后一句', message: '他选了就写进去', answer: { session_id: 'top_1', message_id: 'msg_1' } },
          { name: '签好就传', message: '传完核对大小', of: '签名', who: { handle: 'main', display_name: '' } },
          { name: '看读数', message: 'x', of: '一周的数', who: { title: '' } },
          { name: '合并', message: 'y', of: '', who: { title: '设计评审' } },
        ],
      },
      canEditSettings: true, canReadWaits: true, canReadRunning: true, t: i18n.t.bind(i18n), now: Date.now(),
    });
    render(<I18nextProvider i18n={i18n}><MemoryRouter><PartnerCardView model={model} onNavigate={go} /></MemoryRouter></I18nextProvider>);
    const section = screen.getByRole('heading', { name: '在等什么' }).closest('section')!;
    const rows = within(section).getAllByRole('button');
    expect(rows.map((row) => row.textContent)).toEqual([
      '最后一句等你回话', `签好就传等${i18n.t('bots.mainDefaultName')}的「签名」`, `看读数等${i18n.t('workbench.untitledSession')}的「一周的数」`,
      '合并等设计评审回话',
    ]);
    expect(within(section).queryByText('传完核对大小')).toBeNull();
    fireEvent.click(rows[1]);
    expect(within(section).getByText('传完核对大小')).toBeTruthy();
    expect(within(section).queryByRole('link')).toBeNull();
    fireEvent.click(rows[0]);
    fireEvent.click(within(section).getByRole('link', { name: '去看那条消息' }));
    expect(go).toHaveBeenCalledWith('/chat/top_1?msg=msg_1');
  });

  it('shows nobody else what it waits for, and no empty section', () => {
    const i18n = createI18n('zh');
    const card = { handle: 'release', session_id: 'ses_release', waits: [], wait_count: 0, next: [{ name: 'a', message: 'b', of: 'c', who: {} }] };
    const model = (canReadWaits: boolean, next = card.next) => resolvePartnerCardModel({
      partner: RELEASE_BOT, card: { ...card, next }, canEditSettings: true, canReadWaits, canReadRunning: true, t: i18n.t.bind(i18n), now: Date.now(),
    });
    for (const each of [model(false), model(true, [])]) {
      const { unmount } = render(<I18nextProvider i18n={i18n}><MemoryRouter><PartnerCardView model={each} /></MemoryRouter></I18nextProvider>);
      expect(screen.queryByRole('heading', { name: '在等什么' })).toBeNull();
      unmount();
    }
  });

  it('renders desktop two-column layout with partner lines, plain-text status, exact links, and standalone running sessions row', async () => {
    renderContacts({ initialEntries: ['/contacts/release'] });

    expect(await screen.findByText('274')).toBeTruthy();
    // Two of the timers have a problem: this page does not speak of it, the one behind the row does.
    expect(screen.queryByText(/出了问题|没有新的事/)).toBeNull();
    expect(document.querySelector('[data-contacts-title] h1')?.parentElement?.children).toHaveLength(1);
    expect(screen.queryByText('没有陌生人来信。')).toBeNull();

    const waitsLink = screen.getByRole('link', { name: /定时和等待/ });
    expect(waitsLink.getAttribute('href')).toBe('/harness');
    expect(within(waitsLink).getByText('274')).toBeTruthy();

    // Five days old: the row says who the partner is, as if it had written nothing.
    expect(screen.queryByText(/整理本周发布清单与回归记录/)).toBeNull();
    expect(screen.getByText('上一轮出错了')).toBeTruthy();
    const selectedRow = screen.getByRole('link', { name: /发布负责人/ });
    expect(selectedRow.getAttribute('aria-current')).toBe('true');
    // Inside the rounded card: the fill, without the inset line of the sidebar's rows.
    expect(selectedRow.className).toContain('card-row-selected');
    expect(selectedRow.className).not.toContain('session-row-selected');
    expect(selectedRow.closest('.card-rows')).toBeTruthy();

    await waitFor(() => {
      expect(screen.getByRole('link', { name: /正在跑的会话/ })).toBeTruthy();
    });
    expect(screen.queryByText('在和谁来往')).toBeNull();
    expect(screen.getByRole('link', { name: '打开对话' }).getAttribute('href')).toBe('/chat/ses_release');
    // 它的设置 stands behind the ⋯ at the right end of the card's head; the menu closes again.
    expect(screen.queryByRole('link', { name: '它的设置' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '更多操作' }));
    expect(screen.getByRole('link', { name: '它的设置' }).getAttribute('href')).toBe('/agents?agent=release');
    fireEvent.click(screen.getByRole('button', { name: '更多操作' }));
    expect(screen.queryByRole('link', { name: '它的设置' })).toBeNull();
    expect(screen.getByRole('link', { name: /正在跑的会话/ }).getAttribute('href')).toBe(
      '/agents?tab=running&from=release',
    );

    const doingHeading = screen.getByRole('heading', { name: '现在在做' });
    const doingSection = doingHeading.closest('section')!;
    expect(within(doingSection).getByText('核对 [候选版](https://example.com) 与 **校验值**')).toBeTruthy();
    expect(within(doingSection).queryByRole('link')).toBeNull();

    expect(screen.queryByText('什么事可以打断它')).toBeNull();
    expect(screen.queryByText(/想让它写一句/)).toBeNull();
  });

  it('takes 「现在在做」 away when its hour comes, without a reload', async () => {
    vi.useFakeTimers();
    const almost = { ...RELEASE_BOT, line_set_at: new Date(Date.now() - 24 * 60 * 60_000 + 90_000).toISOString() };
    renderContacts({ initialEntries: ['/contacts/release'], bots: [almost] });
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(screen.getByRole('heading', { name: '现在在做' })).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(150_000); });
    expect(screen.queryByRole('heading', { name: '现在在做' })).toBeNull();
    expect(within(screen.getByRole('link', { name: /发布负责人/ })).getByText('版本发布与验收')).toBeTruthy();
  });

  it('gathers 50 definitions.updated and runs.updated events into 5s reads, skips hidden reads, and keeps runs.updated off counts', async () => {
    vi.useFakeTimers();
    let handlers: WorkbenchEventHandlers | null = null;
    const { getBotCardMock, getHarnessWaitsCountsMock } = renderContacts({
      initialEntries: ['/contacts/release'],
      onConnectEvents: (h) => {
        handlers = h;
      },
    });

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(getHarnessWaitsCountsMock).toHaveBeenCalledTimes(1);
    expect(getBotCardMock).toHaveBeenCalledTimes(1);

    // 50 runs.updated events in 1s -> 1 gathered card read, 0 counts reads
    await act(async () => {
      for (let i = 0; i < 50; i += 1) {
        handlers?.onRunsUpdated?.({ run_id: `r_${i}`, status: 'completed' });
        vi.advanceTimersByTime(20);
      }
      vi.advanceTimersByTime(5_000);
    });
    expect(getHarnessWaitsCountsMock).toHaveBeenCalledTimes(1);
    expect(getBotCardMock).toHaveBeenCalledTimes(2);

    // 50 definitions.updated events in 1s -> 1 read of counts and 1 read of card
    await act(async () => {
      for (let i = 0; i < 50; i += 1) {
        handlers?.onDefinitionsUpdated?.({});
        vi.advanceTimersByTime(20);
      }
      vi.advanceTimersByTime(5_000);
    });
    expect(getHarnessWaitsCountsMock).toHaveBeenCalledTimes(2);
    expect(getBotCardMock).toHaveBeenCalledTimes(3);

    // While hidden, events trigger zero reads; returning to visible triggers one read each
    setDocumentVisibility('hidden');
    await act(async () => {
      for (let i = 0; i < 20; i += 1) {
        handlers?.onDefinitionsUpdated?.({});
        handlers?.onRunsUpdated?.({ run_id: `h_${i}`, status: 'running' });
        vi.advanceTimersByTime(500);
      }
    });
    expect(getHarnessWaitsCountsMock).toHaveBeenCalledTimes(2);
    expect(getBotCardMock).toHaveBeenCalledTimes(3);

    setDocumentVisibility('visible');
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
      await Promise.resolve();
    });
    expect(getHarnessWaitsCountsMock).toHaveBeenCalledTimes(3);
    expect(getBotCardMock).toHaveBeenCalledTimes(4);
  });

  it('re-reads card on matching or empty bots.changed, skips other handles, and refreshes counts+roster+card on onConnected', async () => {
    vi.useFakeTimers();
    let handlers: WorkbenchEventHandlers | null = null;
    const { getBotCardMock, getHarnessWaitsCountsMock, refreshBotsMock } = renderContacts({
      initialEntries: ['/contacts/release'],
      onConnectEvents: (h) => {
        handlers = h;
      },
    });

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(getBotCardMock).toHaveBeenCalledTimes(1);
    expect(getHarnessWaitsCountsMock).toHaveBeenCalledTimes(1);

    // Non-matching handle -> zero card reads
    await act(async () => {
      handlers?.onBotsChanged?.({ handle: 'cso' });
      vi.advanceTimersByTime(5_500);
    });
    expect(getBotCardMock).toHaveBeenCalledTimes(1);

    // Matching handle -> 1 card read
    await act(async () => {
      handlers?.onBotsChanged?.({ handle: 'release' });
      vi.advanceTimersByTime(5_500);
    });
    expect(getBotCardMock).toHaveBeenCalledTimes(2);

    // Empty handle (non-owner event stream) -> 1 card read
    await act(async () => {
      handlers?.onBotsChanged?.({});
      vi.advanceTimersByTime(5_500);
    });
    expect(getBotCardMock).toHaveBeenCalledTimes(3);

    // Reconnect (onConnected) -> triggers counts, roster, and active card reads
    await act(async () => {
      handlers?.onConnected?.();
      vi.advanceTimersByTime(5_500);
    });
    expect(getHarnessWaitsCountsMock).toHaveBeenCalledTimes(2);
    expect(refreshBotsMock).toHaveBeenCalledTimes(1);
    expect(getBotCardMock).toHaveBeenCalledTimes(4);
  });

  it('ignores stale out-of-order responses for both card and waits counts', async () => {
    vi.useFakeTimers();
    let handlers: WorkbenchEventHandlers | null = null;
    const counts1 = deferred<HarnessWaitsCountsResult>();
    const counts2 = deferred<HarnessWaitsCountsResult>();
    const card1 = deferred<BotCard>();
    const card2 = deferred<BotCard>();
    let countsCall = 0;
    let cardCall = 0;

    renderContacts({
      initialEntries: ['/contacts/release'],
      onConnectEvents: (h) => {
        handlers = h;
      },
      getHarnessWaitsCounts: () => (++countsCall === 1 ? counts1.promise : counts2.promise),
      getBotCard: () => (++cardCall === 1 ? card1.promise : card2.promise),
    });

    // Let initial queued reads start before triggering the second reads
    await act(async () => {
      await Promise.resolve();
    });
    // Trigger second reads before the first ones resolve
    await act(async () => {
      handlers?.onDefinitionsUpdated?.({});
      vi.advanceTimersByTime(5_500);
    });
    expect(countsCall).toBe(2);
    expect(cardCall).toBe(2);

    // Newer responses arrive first
    await act(async () => {
      counts2.resolve({ ok: true, counts: { waiting: 20, problem: 0 } });
      card2.resolve({
        handle: 'release',
        session_id: 'ses_release',
        when: null,
        line: '最新状态',
        line_set_at: new Date().toISOString(),
        last_turn_failed: false,
        last_turn_error: null,
        running_count: 2,
      });
      await Promise.resolve();
    });
    expect(screen.getByText('20')).toBeTruthy();
    expect(screen.getAllByText('最新状态').length).toBe(2);

    // Older stale responses arrive later and must be ignored
    await act(async () => {
      counts1.resolve({ ok: true, counts: { waiting: 999, problem: 5 } });
      card1.resolve({
        handle: 'release',
        session_id: 'ses_release',
        when: null,
        line: '过期的旧状态',
        line_set_at: new Date().toISOString(),
        last_turn_failed: true,
        last_turn_error: { text: '过期报错', at: new Date().toISOString() },
        running_count: 99,
      });
      await Promise.resolve();
    });
    expect(screen.getByText('20')).toBeTruthy();
    expect(screen.queryByText('999')).toBeNull();
    expect(screen.getAllByText('最新状态').length).toBe(2);
    expect(screen.queryByText('过期的旧状态')).toBeNull();
  });

  it('re-reads roster and card only on session.status -> failed or idle-while-failed, keeps timestamp outside role="alert", and never refreshes on turn.end', async () => {
    vi.useFakeTimers();
    let handlers: WorkbenchEventHandlers | null = null;
    let recovered = false;
    const { getBotCardMock, refreshBotsMock } = renderContacts({
      initialEntries: ['/contacts/cso'],
      onConnectEvents: (h) => {
        handlers = h;
      },
      getBotCard: async () => ({
        handle: SECURITY_BOT.handle,
        session_id: SECURITY_BOT.session_id,
        when: null,
        line: SECURITY_BOT.line ?? null,
        line_set_at: SECURITY_BOT.line_set_at ?? null,
        last_turn_failed: !recovered,
        last_turn_error: recovered ? null : SECURITY_BOT.last_turn_error,
        waits: [],
        wait_count: 0,
        running_count: 0,
      }),
    });

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    const alert = screen.getByRole('alert');
    expect(alert.textContent).toBe('依赖扫描超时，未完成检查。');
    // Relative timestamp stays outside role="alert" so minute ticks do not re-announce the alert
    expect(within(alert).queryByText(/分钟前/)).toBeNull();
    expect(screen.getByText(/分钟前/)).toBeTruthy();

    await act(async () => {
      handlers?.onSessionStatus?.({ session_id: 'ses_release', agent_status: 'idle' });
      handlers?.onSessionStatus?.({ session_id: 'ses_cso', agent_status: 'running' });
      handlers?.onTurnEnd?.({ session_id: 'ses_cso' });
      vi.advanceTimersByTime(6_000);
    });
    expect(refreshBotsMock).toHaveBeenCalledTimes(0);
    expect(getBotCardMock).toHaveBeenCalledTimes(1);

    recovered = true;
    await act(async () => {
      handlers?.onSessionStatus?.({ session_id: 'ses_cso', agent_status: 'idle' });
      vi.advanceTimersByTime(5_500);
      await Promise.resolve();
    });
    expect(refreshBotsMock).toHaveBeenCalledTimes(1);
    expect(getBotCardMock).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('preserves a pending gathered roster refresh when the user opens another partner card before the timer fires', async () => {
    vi.useFakeTimers();
    let handlers: WorkbenchEventHandlers | null = null;
    const { refreshBotsMock, getBotCardMock } = renderContacts({
      initialEntries: ['/contacts/main'],
      onConnectEvents: (h) => {
        handlers = h;
      },
    });

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(getBotCardMock).toHaveBeenCalledTimes(1);

    // `release` fails -> schedules a gathered roster refresh
    await act(async () => {
      handlers?.onSessionStatus?.({ session_id: 'ses_release', agent_status: 'failed' });
    });

    // User immediately opens `cso` before the 5s gather timer fires
    await act(async () => {
      fireEvent.click(screen.getByRole('link', { name: /首席安全官/ }));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(getBotCardMock).toHaveBeenCalledTimes(2);

    // The pending roster refresh MUST still fire rather than being cancelled by opening `cso`
    await act(async () => {
      vi.advanceTimersByTime(5_500);
    });
    expect(refreshBotsMock).toHaveBeenCalledTimes(1);
  });

  it('keeps the previous card content on re-read failure, shows error small underneath, and retries when clicking the same row', async () => {
    vi.useFakeTimers();
    let handlers: WorkbenchEventHandlers | null = null;
    let shouldFail = false;
    const { getBotCardMock } = renderContacts({
      initialEntries: ['/contacts/release'],
      onConnectEvents: (h) => {
        handlers = h;
      },
      getBotCard: async () => {
        if (shouldFail) throw new Error('network error');
        return {
          handle: RELEASE_BOT.handle,
          session_id: RELEASE_BOT.session_id,
          when: null,
          line: RELEASE_BOT.line ?? null,
          line_set_at: RELEASE_BOT.line_set_at ?? null,
          last_turn_failed: false,
          last_turn_error: null,
          waits: [],
          wait_count: 0,
          running_count: 4,
        };
      },
    });

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByRole('link', { name: /正在跑的会话/ })).toBeTruthy();

    shouldFail = true;
    await act(async () => {
      handlers?.onBotsChanged?.({ handle: 'release' });
      vi.advanceTimersByTime(5_500);
      await Promise.resolve();
    });

    const status = screen.getByRole('status');
    expect(status.textContent).toBe('暂时读不到名片，稍后再试。');
    expect(status.className).toContain('text-muted');
    const runningLink = screen.getByRole('link', { name: /正在跑的会话/ });
    expect(runningLink.compareDocumentPosition(status) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    // Clicking the same row retries the card read and clears the error
    shouldFail = false;
    await act(async () => {
      fireEvent.click(screen.getByRole('link', { name: /发布负责人/ }));
      await Promise.resolve();
    });
    expect(getBotCardMock).toHaveBeenCalledTimes(3);
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('holds partner order on mouse hover and keeps touch hold across pointercancel until touchend', async () => {
    const release = vi.fn();
    const holdOrder = vi.fn(() => release);
    renderContacts({
      botsOverrides: { holdOrder },
    });

    const row = await screen.findByRole('link', { name: /发布负责人/ });
    const listWrap = row.parentElement!.parentElement!;

    fireEvent.pointerEnter(listWrap, { pointerType: 'mouse' });
    expect(holdOrder).toHaveBeenCalledTimes(1);
    expect(release).not.toHaveBeenCalled();

    fireEvent.pointerLeave(listWrap, { pointerType: 'mouse' });
    expect(release).toHaveBeenCalledTimes(1);

    fireEvent.touchStart(listWrap);
    expect(holdOrder).toHaveBeenCalledTimes(2);

    // pointercancel fires when a touch becomes a scroll: hold MUST stay active
    fireEvent.pointerCancel(window);
    expect(release).toHaveBeenCalledTimes(1);

    fireEvent.touchEnd(window);
    expect(release).toHaveBeenCalledTimes(2);
  });

  it('hides waits, running sessions, owner settings, and main partner role line for viewers and never sends forbidden requests', async () => {
    const viewerCapabilities: InstanceCapabilities = {
      ...DENIED_INSTANCE_CAPABILITIES,
      can_read_instance: true,
    };

    const viewerMain: Bot = {
      handle: 'main',
      display_name: '',
      avatar: { kind: 'mascot' },
      role: '',
      agent_name: '',
      session_id: 'ses_main',
      builtin: true,
      hide_details: true,
    };

    const { getHarnessWaitsCountsMock } = renderContacts({
      initialEntries: ['/contacts/main'],
      bots: [viewerMain],
      capabilities: viewerCapabilities,
      getBotCard: async () => ({
        handle: 'main',
        session_id: 'ses_main',
        when: null,
      }),
    });

    await screen.findByRole('heading', { name: '歪比' });
    expect(getHarnessWaitsCountsMock).not.toHaveBeenCalled();
    expect(screen.queryByText('定时和等待')).toBeNull();
    // No way to its settings: nothing stands behind a ⋯, so there is none.
    expect(screen.queryByRole('button', { name: '更多操作' })).toBeNull();
    expect(screen.queryByText('它的设置')).toBeNull();
    expect(screen.queryByText('正在跑的会话')).toBeNull();
    expect(screen.queryByText(zh.bots.mainRole)).toBeNull();
  });

  it('shows a Member the role of a partner and the way to its settings', async () => {
    const [partner] = [{ handle: 'cso', display_name: 'Audit', avatar: { kind: 'mascot' }, role: 'Looks after releases', agent_name: 'cso',
      session_id: 'ses_cso', builtin: false }] as unknown as Bot[];
    renderContacts({
      initialEntries: ['/contacts/cso'],
      bots: [partner],
      capabilities: { ...OWNER_INSTANCE_CAPABILITIES, is_instance_owner: false },
      getBotCard: async () => ({ handle: 'cso', session_id: 'ses_cso', when: null }),
    });
    await screen.findByRole('heading', { name: 'Audit' });
    fireEvent.click(screen.getByRole('button', { name: '更多操作' }));
    expect(screen.getByText('它的设置')).toBeTruthy();
    expect(screen.getAllByText('Looks after releases').length).toBeGreaterThan(0);
  });

  it('keeps the number in the waits row when a re-read fails', async () => {
    vi.useFakeTimers();
    let handlers: WorkbenchEventHandlers | null = null;
    let callCount = 0;
    renderContacts({
      onConnectEvents: (h) => {
        handlers = h;
      },
      getHarnessWaitsCounts: async () => {
        callCount += 1;
        if (callCount === 1) {
          return { ok: true, counts: { waiting: null, problem: null } };
        }
        if (callCount === 2) {
          return { ok: true, counts: { waiting: 12, problem: 0 } };
        }
        throw new Error('network error');
      },
    });

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    const waitsLink = screen.getByRole('link', { name: /定时和等待/ });
    expect(within(waitsLink).queryByText('没有')).toBeNull();
    expect(within(waitsLink).queryByText('0')).toBeNull();

    await act(async () => {
      handlers?.onDefinitionsUpdated?.({});
      vi.advanceTimersByTime(5_500);
      await Promise.resolve();
    });
    expect(within(waitsLink).getByText('12')).toBeTruthy();

    // Failed re-read: the number in the row stays
    await act(async () => {
      handlers?.onDefinitionsUpdated?.({});
      vi.advanceTimersByTime(5_500);
      await Promise.resolve();
    });
    expect(within(waitsLink).getByText('12')).toBeTruthy();
  });

  it('shows a skeleton on the card while bots have not finished their first load even after card answers', async () => {
    renderContacts({
      initialEntries: ['/contacts/release'],
      bots: [],
      botsOverrides: { loaded: false, listed: false },
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    const cardAside = screen.getByRole('complementary');
    expect(within(cardAside).queryByText('通讯录里没有这位伙伴。')).toBeNull();
    expect(within(cardAside).getByRole('status').getAttribute('aria-busy')).toBe('true');
  });

  it('resets phone scroll to top when opening a card and restores list scroll position on Back', async () => {
    mockIsDesktop.value = false;
    renderContacts({ initialEntries: ['/contacts'] });

    const scrollContainer = document.getElementById(APP_SHELL_SCROLL_ID)!;
    scrollContainer.scrollTop = 240;

    const releaseRow = await screen.findByRole('link', { name: /发布负责人/ });
    fireEvent.click(releaseRow);

    await waitFor(() => {
      expect(screen.getByTestId('location-probe').textContent).toBe('/contacts/release');
      // Card automatically opens scrolled to the top (0), not left at 240
      expect(scrollContainer.scrollTop).toBe(0);
    });
    const backBtn = await screen.findByRole('button', { name: '通讯录' });

    fireEvent.click(backBtn);
    await waitFor(() => {
      expect(screen.getByTestId('location-probe').textContent).toBe('/contacts');
      expect(scrollContainer.scrollTop).toBe(240);
    });
  });
});

describe('ContactsPage with real BotsProvider', () => {
  it('keeps row and card in sync across newer card reads and newer roster reads even when a card re-read fails', async () => {
    let rosterBots: Bot[] = [MAIN_BOT, { ...RELEASE_BOT, last_turn_failed: false, line: '初始近况' }];
    let cardMode: 'failed' | 'fail_fetch' = 'failed';

    const { emit } = renderWithRealBotsProvider({
      initialEntries: ['/contacts'],
      listBots: async () => ({ bots: rosterBots, limit: { count: 1, max: 8 } }),
      getBotCard: async (handle) => {
        if (handle === 'release' && cardMode === 'fail_fetch') {
          throw new Error('network error');
        }
        if (handle === 'release' && cardMode === 'failed') {
          return {
            handle: 'release',
            session_id: 'ses_release',
            when: null,
            line: '初始近况',
            line_set_at: RELEASE_BOT.line_set_at,
            last_turn_failed: true,
            last_turn_error: { text: '刚发生的错误', at: new Date().toISOString() },
            running_count: 1,
          };
        }
        return {
          handle,
          session_id: `ses_${handle}`,
          when: null,
          line: MAIN_BOT.line,
          line_set_at: MAIN_BOT.line_set_at,
          last_turn_failed: false,
          last_turn_error: null,
          running_count: 0,
        };
      },
    });

    // Wait for initial roster read, then open release card (strictly newer request order)
    const releaseRow = await screen.findByRole('link', { name: /发布负责人/ });
    expect(within(releaseRow).getByText('初始近况')).toBeTruthy();
    fireEvent.click(releaseRow);

    // Opening release card sees a newer failure than the roster -> BOTH card AND list row show failure immediately
    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(within(screen.getByRole('link', { name: /发布负责人/ })).getByText('上一轮出错了')).toBeTruthy();

    // Switch to main, then release recovers in roster while inactive
    fireEvent.click(screen.getByRole('link', { name: /歪比/ }));
    await waitFor(() => {
      expect(screen.queryByRole('alert')).toBeNull();
    });
    rosterBots = [MAIN_BOT, { ...RELEASE_BOT, last_turn_failed: false, last_turn_error: null, line: '恢复后的新近况' }];
    await act(async () => {
      emit((h) => h.onBotsChanged?.({ handle: 'release' }));
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(within(screen.getByRole('link', { name: /发布负责人/ })).getByText('恢复后的新近况')).toBeTruthy();
    });

    // Switch back to release with card re-read failing -> card takes newer roster (no stale alert, new line) + small error below
    cardMode = 'fail_fetch';
    fireEvent.click(screen.getByRole('link', { name: /发布负责人/ }));
    expect(await screen.findByText('暂时读不到名片，稍后再试。')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    const cardAside = screen.getByRole('complementary');
    expect(within(cardAside).getByText('恢复后的新近况')).toBeTruthy();
  });

  it('shows the unreadable-list sentence when initial roster fails, never claims not-found, and retries after 60s while visible', async () => {
    vi.useFakeTimers();
    let rosterReady = false;
    const { listBotsMock } = renderWithRealBotsProvider({
      initialEntries: ['/contacts/release'],
      listBots: async () => {
        if (!rosterReady) throw new Error('offline');
        return { bots: [MAIN_BOT, RELEASE_BOT], limit: { count: 1, max: 8 } };
      },
      getBotCard: async (handle) => ({
        handle,
        session_id: `ses_${handle}`,
        when: null,
        line: RELEASE_BOT.line,
        line_set_at: RELEASE_BOT.line_set_at,
        last_turn_failed: false,
        last_turn_error: null,
        running_count: 0,
      }),
    });

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(listBotsMock).toHaveBeenCalledTimes(1);
    expect(screen.getAllByText('暂时读不到名单，稍后会再试。').length).toBeGreaterThan(0);
    expect(screen.queryByText('通讯录里没有这位伙伴。')).toBeNull();

    // After 60 s while visible, retries roster automatically and recovers
    rosterReady = true;
    await act(async () => {
      vi.advanceTimersByTime(60_000);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(listBotsMock).toHaveBeenCalledTimes(2);
    expect(screen.queryByText('暂时读不到名单，稍后会再试。')).toBeNull();
    expect(screen.getByRole('link', { name: /发布负责人/ })).toBeTruthy();
  });

  it('treats 404 bot_not_found on card read as permanently not found rather than a transient load error', async () => {
    renderWithRealBotsProvider({
      initialEntries: ['/contacts/gone'],
      listBots: async () => ({ bots: [MAIN_BOT], limit: { count: 0, max: 8 } }),
      getBotCard: async () => {
        throw new ApiError('Not found', 404, 'bot_not_found');
      },
    });

    expect(await screen.findByText('通讯录里没有这位伙伴。')).toBeTruthy();
    expect(screen.queryByText('暂时读不到名片，稍后再试。')).toBeNull();
  });
});

describe('PartnerCardView: interrupt forms and email slot', () => {
  const i18n = createI18n('zh');
  const t = i18n.t.bind(i18n);

  it('can render both written and empty interrupt forms plus the reserved email slot', () => {
    const baseModel = resolvePartnerCardModel({
      partner: RELEASE_BOT,
      card: { handle: RELEASE_BOT.handle, session_id: RELEASE_BOT.session_id, when: null },
      canEditSettings: true,
      canReadWaits: true,
      canReadRunning: true,
      t,
      now: Date.now(),
    });

    const writtenModel: PartnerCardModel = {
      ...baseModel,
      interrupt: { kind: 'written', text: '卡住了马上找我；别的晚点再说。', when: '1 小时前' },
    };

    const { rerender } = render(
      <I18nextProvider i18n={i18n}>
        <PartnerCardView model={writtenModel} emailSlot={<div data-testid="email-slot" />} />
      </I18nextProvider>,
    );
    expect(screen.getByText('什么事可以打断它')).toBeTruthy();
    expect(screen.getByText('卡住了马上找我；别的晚点再说。')).toBeTruthy();
    expect(screen.getByText(/你的话总是马上到/)).toBeTruthy();
    expect(screen.getByTestId('email-slot')).toBeTruthy();

    const emptyModel: PartnerCardModel = {
      ...baseModel,
      interrupt: { kind: 'empty' },
    };
    rerender(
      <I18nextProvider i18n={i18n}>
        <PartnerCardView model={emptyModel} />
      </I18nextProvider>,
    );
    expect(screen.getByText('它还没有写。想让它写一句，直接告诉它。')).toBeTruthy();
    expect(screen.queryByTestId('email-slot')).toBeNull();
  });
});
