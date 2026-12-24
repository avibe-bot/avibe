/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import i18next from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';

import { ApiContext } from '@/context/apiContextInstance';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import type { ApiContextType } from '@/context/ApiContext';
import type { BotCard, HarnessWaitsCountsResult, WorkbenchEventHandlers } from '@/lib/apiClient/types';
import type { Bot } from '@/lib/bots';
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
  const connectWorkbenchEvents = vi.fn((handlers: WorkbenchEventHandlers) => {
    onConnectEvents?.(handlers);
    return () => undefined;
  });

  const api = {
    getBotCard: getBotCardMock,
    getHarnessWaitsCounts: getHarnessWaitsCountsMock,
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

    expect(await screen.findByText('2 个定时出了问题')).toBeTruthy();
    expect(getBotCardMock).not.toHaveBeenCalled();
    expect(screen.queryByRole('complementary')).toBeNull();
    expect(screen.queryByRole('link', { name: '打开对话' })).toBeNull();
  });

  it('renders desktop two-column layout with partner lines, plain-text status, exact links, and standalone running sessions row', async () => {
    renderContacts({ initialEntries: ['/contacts/release'] });

    // Header problem sentence and waits row
    expect(await screen.findByText('2 个定时出了问题')).toBeTruthy();
    expect(screen.queryByText('没有陌生人来信。')).toBeNull();

    const waitsLink = screen.getByRole('link', { name: /定时和等待/ });
    expect(waitsLink.getAttribute('href')).toBe('/harness');
    expect(within(waitsLink).getByText('2 个出了问题')).toBeTruthy();
    expect(within(waitsLink).getByText('274')).toBeTruthy();

    // Partner rows: age prefix on >1d old line, failed row in red, selected row marked current
    expect(screen.getByText(/5 天前 · 整理本周发布清单与回归记录/)).toBeTruthy();
    expect(screen.getByText('上一轮出错了')).toBeTruthy();
    const selectedRow = screen.getByRole('link', { name: /发布负责人/ });
    expect(selectedRow.getAttribute('aria-current')).toBe('true');

    // Card: links, standalone 正在跑的会话 (no 在和谁来往 heading), and plain text (no Markdown <a> tags)
    await waitFor(() => {
      expect(screen.getByRole('link', { name: /正在跑的会话/ })).toBeTruthy();
    });
    expect(screen.queryByText('在和谁来往')).toBeNull();
    expect(screen.getByRole('link', { name: '打开对话' }).getAttribute('href')).toBe('/chat/ses_release');
    expect(screen.getByRole('link', { name: '它的设置' }).getAttribute('href')).toBe('/agents?agent=release');
    expect(screen.getByRole('link', { name: /正在跑的会话/ }).getAttribute('href')).toBe(
      '/agents?tab=running&from=release',
    );

    const doingHeading = screen.getByRole('heading', { name: '现在在做' });
    const doingSection = doingHeading.closest('section')!;
    expect(within(doingSection).getByText('核对 [候选版](https://example.com) 与 **校验值**')).toBeTruthy();
    expect(within(doingSection).queryByRole('link')).toBeNull();

    // Interruption section is NOT drawn while server returns `when: null`
    expect(screen.queryByText('什么事可以打断它')).toBeNull();
    expect(screen.queryByText(/想让它写一句/)).toBeNull();
  });

  it('gathers 50 definitions.updated events in 1 second into one read each, ignores runs.updated, and skips hidden reads', async () => {
    vi.useFakeTimers();
    let handlers: WorkbenchEventHandlers | null = null;
    const { getBotCardMock, getHarnessWaitsCountsMock } = renderContacts({
      initialEntries: ['/contacts/release'],
      onConnectEvents: (h) => {
        handlers = h;
      },
    });

    // Initial mount reads once each
    await act(async () => {
      await Promise.resolve();
    });
    expect(getHarnessWaitsCountsMock).toHaveBeenCalledTimes(1);
    expect(getBotCardMock).toHaveBeenCalledTimes(1);

    // runs.updated does not trigger counts or card reads
    await act(async () => {
      for (let i = 0; i < 10; i += 1) {
        handlers?.onRunsUpdated?.({ run_id: `r_${i}`, status: 'running' });
      }
      vi.advanceTimersByTime(6_000);
    });
    expect(getHarnessWaitsCountsMock).toHaveBeenCalledTimes(1);
    expect(getBotCardMock).toHaveBeenCalledTimes(1);

    // 50 definitions.updated events in 1 second -> exactly 1 read of counts and 1 read of card
    await act(async () => {
      for (let i = 0; i < 50; i += 1) {
        handlers?.onDefinitionsUpdated?.({});
        vi.advanceTimersByTime(20);
      }
      vi.advanceTimersByTime(5_000);
    });
    expect(getHarnessWaitsCountsMock).toHaveBeenCalledTimes(2);
    expect(getBotCardMock).toHaveBeenCalledTimes(2);

    // While hidden, events trigger zero reads; returning to visible triggers one read each
    setDocumentVisibility('hidden');
    await act(async () => {
      for (let i = 0; i < 20; i += 1) {
        handlers?.onDefinitionsUpdated?.({});
        vi.advanceTimersByTime(500);
      }
    });
    expect(getHarnessWaitsCountsMock).toHaveBeenCalledTimes(2);
    expect(getBotCardMock).toHaveBeenCalledTimes(2);

    setDocumentVisibility('visible');
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
      await Promise.resolve();
    });
    expect(getHarnessWaitsCountsMock).toHaveBeenCalledTimes(3);
    expect(getBotCardMock).toHaveBeenCalledTimes(3);
  });

  it('re-reads roster and card only on session.status -> failed or idle-while-failed, never on ordinary idle or turn.end', async () => {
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
    });
    expect(screen.getByRole('alert')).toBeTruthy();
    expect(getBotCardMock).toHaveBeenCalledTimes(1);
    expect(refreshBotsMock).toHaveBeenCalledTimes(0);

    // Ordinary idle for healthy partner (release) & turn.end -> ZERO re-reads
    await act(async () => {
      handlers?.onSessionStatus?.({ session_id: 'ses_release', agent_status: 'idle' });
      handlers?.onSessionStatus?.({ session_id: 'ses_cso', agent_status: 'running' });
      handlers?.onTurnEnd?.({ session_id: 'ses_cso' });
      vi.advanceTimersByTime(6_000);
    });
    expect(refreshBotsMock).toHaveBeenCalledTimes(0);
    expect(getBotCardMock).toHaveBeenCalledTimes(1);

    // Partner shown as failed goes to idle -> gathered re-read of roster and open card clears banner
    recovered = true;
    await act(async () => {
      handlers?.onSessionStatus?.({ session_id: 'ses_cso', agent_status: 'idle' });
      vi.advanceTimersByTime(5_500);
      await Promise.resolve();
    });
    expect(refreshBotsMock).toHaveBeenCalledTimes(1);
    expect(getBotCardMock).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole('alert')).toBeNull();

    // Healthy partner goes to failed -> triggers gathered roster re-read
    await act(async () => {
      handlers?.onSessionStatus?.({ session_id: 'ses_release', agent_status: 'failed' });
      vi.advanceTimersByTime(5_500);
    });
    expect(refreshBotsMock).toHaveBeenCalledTimes(2);
    // Card is open for cso, not release, so cso's card is not re-read
    expect(getBotCardMock).toHaveBeenCalledTimes(2);
  });

  it('uses roster failure state for an inactive partner whose cached card predates its failure', async () => {
    vi.useFakeTimers();
    let handlers: WorkbenchEventHandlers | null = null;
    const refreshBotsMock = vi.fn(async () => undefined);
    const getBotCardMock = vi.fn(async (handle: string): Promise<BotCard> => ({
      handle,
      session_id: `ses_${handle}`,
      when: null,
      last_turn_failed: false,
      last_turn_error: null,
      waits: [],
      wait_count: 0,
      running_count: 0,
    }));
    const api = {
      getBotCard: getBotCardMock,
      getHarnessWaitsCounts: vi.fn(async () => ({ ok: true, counts: { waiting: 1, problem: 0 } })),
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => undefined;
      }),
    } as unknown as ApiContextType;
    const i18n = createI18n('zh');
    const renderTree = (bots: Bot[]) => (
      <I18nextProvider i18n={i18n}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: 'personal',
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
          }}
        >
          <ApiContext.Provider value={api}>
            <BotsContext.Provider value={makeBotsState(bots, { refresh: refreshBotsMock })}>
              <MemoryRouter initialEntries={['/contacts/release']}>
                <Routes>
                  <Route path="/contacts" element={<ContactsPage />} />
                  <Route path="/contacts/:handle" element={<ContactsPage />} />
                </Routes>
              </MemoryRouter>
            </BotsContext.Provider>
          </ApiContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </I18nextProvider>
    );

    const { rerender } = render(renderTree([MAIN_BOT, RELEASE_BOT, SECURITY_BOT]));
    await act(async () => {
      await Promise.resolve();
    });
    // Cached card for `release` now has last_turn_failed: false; switch to `cso`
    fireEvent.click(screen.getByRole('link', { name: /首席安全官/ }));
    await act(async () => {
      await Promise.resolve();
    });

    // `release` subsequently fails (roster updates to last_turn_failed: true while inactive)
    const failedRelease: Bot = { ...RELEASE_BOT, last_turn_failed: true };
    rerender(renderTree([MAIN_BOT, failedRelease, SECURITY_BOT]));

    // `release` recovers and emits idle -> must still trigger roster refresh despite stale inactive card cache
    await act(async () => {
      handlers?.onSessionStatus?.({ session_id: 'ses_release', agent_status: 'idle' });
      vi.advanceTimersByTime(5_500);
    });
    expect(refreshBotsMock).toHaveBeenCalledTimes(1);
  });

  it('keeps the previous card content on re-read failure and shows the error sentence small underneath', async () => {
    vi.useFakeTimers();
    let handlers: WorkbenchEventHandlers | null = null;
    let shouldFail = false;
    renderContacts({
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
    });
    expect(screen.getByRole('link', { name: /正在跑的会话/ })).toBeTruthy();

    shouldFail = true;
    await act(async () => {
      handlers?.onBotsChanged?.({ handle: 'release' });
      vi.advanceTimersByTime(5_500);
      await Promise.resolve();
    });

    // Existing card content stays visible
    expect(screen.getByRole('link', { name: /正在跑的会话/ })).toBeTruthy();
    const status = screen.getByRole('status');
    expect(status.textContent).toBe('暂时读不到名片，稍后再试。');
    expect(status.className).toContain('text-muted');
    expect(status.className).not.toContain('border-pink');
    // Placed after the card's content
    const runningLink = screen.getByRole('link', { name: /正在跑的会话/ });
    expect(runningLink.compareDocumentPosition(status) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('holds partner order while mouse pointer or touch is on the list and releases after', async () => {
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
    expect(screen.queryByText('它的设置')).toBeNull();
    expect(screen.queryByText('正在跑的会话')).toBeNull();
    expect(screen.queryByText(/个定时出了问题/)).toBeNull();
    expect(screen.queryByText('没有新的事。')).toBeNull();
    // Main partner's fixed role line stays away for a viewer without keys
    expect(screen.queryByText(zh.bots.mainRole)).toBeNull();
  });

  it('shows "没有新的事。" once waits counts are read with 0 failing, treats missing counts as unknown, and preserves last known counts on failure', async () => {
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
    });
    const waitsLink = screen.getByRole('link', { name: /定时和等待/ });
    expect(within(waitsLink).queryByText('没有')).toBeNull();
    expect(within(waitsLink).queryByText('0')).toBeNull();
    expect(screen.queryByText('没有新的事。')).toBeNull();

    await act(async () => {
      handlers?.onDefinitionsUpdated?.({});
      vi.advanceTimersByTime(5_500);
      await Promise.resolve();
    });
    expect(within(waitsLink).getByText('12')).toBeTruthy();
    expect(screen.getByText('没有新的事。')).toBeTruthy();

    await act(async () => {
      handlers?.onDefinitionsUpdated?.({});
      vi.advanceTimersByTime(5_500);
      await Promise.resolve();
    });
    expect(within(waitsLink).getByText('12')).toBeTruthy();
    expect(screen.getByText('没有新的事。')).toBeTruthy();
  });

  it('navigates one level down on a phone and restores list scroll position on Back', async () => {
    mockIsDesktop.value = false;
    renderContacts({ initialEntries: ['/contacts'] });

    const scrollContainer = document.getElementById(APP_SHELL_SCROLL_ID)!;
    scrollContainer.scrollTop = 240;

    const releaseRow = await screen.findByRole('link', { name: /发布负责人/ });
    fireEvent.click(releaseRow);

    await waitFor(() => {
      expect(screen.getByTestId('location-probe').textContent).toBe('/contacts/release');
    });
    const backBtn = await screen.findByRole('button', { name: '通讯录' });
    scrollContainer.scrollTop = 0;

    fireEvent.click(backBtn);
    await waitFor(() => {
      expect(screen.getByTestId('location-probe').textContent).toBe('/contacts');
      expect(scrollContainer.scrollTop).toBe(240);
    });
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
