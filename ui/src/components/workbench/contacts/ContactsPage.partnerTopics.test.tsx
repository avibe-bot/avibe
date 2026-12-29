/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import i18next from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';

import { ApiContext } from '@/context/apiContextInstance';
import { ApiError, type ApiContextType } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import type { BotCard, HarnessWaitsCountsResult, WorkbenchEventHandlers } from '@/lib/apiClient/types';
import { createTopicListApi, TOPIC_LIST_DISABLED } from '@/lib/apiClient/domains/topicListApi';
import { createApiTransport } from '@/lib/apiClient/transport';
import { nextBotActivityReadOrder, type Bot } from '@/lib/bots';
import { APP_SHELL_SCROLL_ID } from '@/lib/mobileProjectsListMemory';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import type { PartnerTopicsPageAnswer, TopicWireRow } from '@/lib/topicList/wire';

vi.mock('@/lib/useIsDesktop', () => ({ useIsDesktop: () => true }));
vi.mock('../CapabilityTabs', () => ({ CapabilityTabs: () => <div data-testid="capability-tabs" /> }));

import { ContactsPage } from './ContactsPage';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function createI18n() {
  const inst = i18next.createInstance();
  void inst.use(initReactI18next).init({
    lng: 'zh',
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
  line: '整理本周发布清单',
  line_set_at: new Date(Date.now() - 60_000).toISOString(),
  last_turn_failed: false,
};

function makeTopic(id: string, title: string, sentence: string | null, minutesAgo: number, unread = 0): TopicWireRow {
  const iso = new Date(Date.now() - minutesAgo * 60_000).toISOString();
  return {
    id,
    scope_id: null,
    project_id: null,
    title,
    agent_id: null,
    agent_name: null,
    agent_backend: null,
    agent_variant: null,
    model: null,
    reasoning_effort: null,
    status: 'active',
    visibility: 'topic',
    partner: 'main',
    pinned: false,
    agent_status: 'idle',
    workdir: null,
    native_session_id: null,
    created_at: iso,
    updated_at: iso,
    last_active_at: iso,
    metadata: {},
    sentence: sentence === null ? null : { text: sentence, message_id: `msg_${id}`, at: iso },
    sorted_at: iso,
    unread,
    capabilities: { can_chat: true, can_move: true, can_edit: true },
  };
}

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="location-probe">{`${loc.pathname}${loc.search}`}</div>;
}

function mountContacts({
  topicList = true,
  readPartnerTopicsPage,
}: {
  topicList?: boolean;
  readPartnerTopicsPage: (params: { partner: string; cursor?: string | null; limit?: number }) => Promise<PartnerTopicsPageAnswer>;
}) {
  const listeners: WorkbenchEventHandlers[] = [];
  const readPartnerTopicsPageMock = vi.fn(readPartnerTopicsPage);
  const api = {
    getBotCard: vi.fn(async (): Promise<BotCard> => ({
      handle: 'main',
      session_id: 'ses_main',
      when: null,
      line: MAIN_BOT.line ?? null,
      line_set_at: MAIN_BOT.line_set_at ?? null,
      last_turn_failed: false,
      last_turn_error: null,
      waits: [],
      wait_count: 0,
      running_count: 0,
      directory: '/Users/demo/.avibe/bots/main',
    })),
    getHarnessWaitsCounts: vi.fn(async (): Promise<HarnessWaitsCountsResult> => ({
      ok: true,
      counts: { waiting: 0, problem: 0 },
    })),
    readPartnerTopicsPage: readPartnerTopicsPageMock,
    connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
      listeners.push(h);
      return () => {
        const idx = listeners.indexOf(h);
        if (idx >= 0) listeners.splice(idx, 1);
      };
    }),
  } as unknown as ApiContextType;

  const botsState: BotsState = {
    enabled: true,
    canManage: true,
    bots: [MAIN_BOT],
    loaded: true,
    listed: true,
    rosterReadOrder: nextBotActivityReadOrder(),
    mainBot: MAIN_BOT,
    mainBotUnavailable: null,
    limit: { count: 0, max: 8 },
    atLimit: false,
    statusBySession: {},
    botForSession: (id) => (id === 'ses_main' ? MAIN_BOT : undefined),
    botForAgent: (name) => (name === 'main' ? MAIN_BOT : undefined),
    botForHandle: (h) => (h === 'main' ? MAIN_BOT : undefined),
    displayName: (b) => b.display_name || b.handle,
    afterWrite: async () => undefined,
    refresh: async () => undefined,
    holdOrder: () => () => undefined,
    setHideDetails: async () => true,
    openProfile: () => undefined,
    profileRequest: null,
    closeProfile: () => undefined,
  };

  render(
    <I18nextProvider i18n={createI18n()}>
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: 'personal',
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          topicList,
        }}
      >
        <ApiContext.Provider value={api}>
          <BotsContext.Provider value={botsState}>
            <MemoryRouter initialEntries={['/contacts/main']}>
              <div id={APP_SHELL_SCROLL_ID}>
                <Routes>
                  <Route path="/contacts/:handle" element={<ContactsPage />} />
                  <Route path="*" element={null} />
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
    readPartnerTopicsPageMock,
    emitActivity: (data: Parameters<NonNullable<WorkbenchEventHandlers['onSessionActivity']>>[0]) => {
      for (const h of [...listeners]) h.onSessionActivity?.(data);
    },
  };
}

describe('ContactsPage partner topics section', () => {
  it('renders 话题 rows without faces, paginates in place with 加载更多, updates live, and navigates on tap', async () => {
    const t1 = makeTopic('top2222222222', '发布清单', '四端一致', 5, 2);
    const t2 = makeTopic('top3333333333', '签名续期', '证书下周到期', 30);
    const t3 = makeTopic('top4444444444', '回滚演练', null, 90);
    const t4 = makeTopic('top5555555555', '更早的话题', '历史记录', 180);

    const { readPartnerTopicsPageMock, emitActivity } = mountContacts({
      readPartnerTopicsPage: async ({ cursor }) =>
        cursor
          ? { rows: [t4], next: null, total: 4 }
          : { rows: [t1, t2, t3], next: 'cur_2', total: 4 },
    });

    const section = await waitFor(() => {
      const el = document.querySelector('[data-partner-topics]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    expect(within(section).getByText('话题')).toBeTruthy();
    expect(within(section).getByText('发布清单')).toBeTruthy();
    expect(within(section).getByText('四端一致')).toBeTruthy();
    expect(within(section).getByText('2')).toBeTruthy();
    // No face inside the partner card's topic rows (the card head already shows the partner's face).
    expect(section.querySelector('.bot-avatar')).toBeNull();

    // Load more brings page 2 in place.
    const moreBtn = section.querySelector('[data-partner-topics-more]') as HTMLButtonElement;
    expect(moreBtn.textContent).toContain('加载更多');
    fireEvent.click(moreBtn);
    await waitFor(() => expect(within(section).getByText('更早的话题')).toBeTruthy());
    expect(readPartnerTopicsPageMock).toHaveBeenCalledWith({ partner: 'main', cursor: 'cur_2', limit: 3 });
    expect(section.querySelector('[data-partner-topics-more]')).toBeNull();

    // Live rename updates the row on the open card.
    act(() => {
      emitActivity({
        session_id: 'top2222222222',
        scope_id: null,
        event: 'updated',
        title: '发布清单（已核对）',
        project_id: null,
        partner: 'main',
      });
    });
    expect(within(section).getByText('发布清单（已核对）')).toBeTruthy();

    // Tapping a row navigates to that topic.
    const firstRow = section.querySelector('[data-partner-topic="top2222222222"]') as HTMLElement;
    fireEvent.click(firstRow.closest('a')!);
    expect(screen.getByTestId('location-probe').textContent).toBe('/chat/top2222222222');
  });

  it('shows 暂时读不到列表。 with 重试 on initial failure, keeps the section mounted while retrying, and recovers', async () => {
    let resolveRetry!: (value: PartnerTopicsPageAnswer) => void;
    const retryPromise = new Promise<PartnerTopicsPageAnswer>((resolve) => {
      resolveRetry = resolve;
    });
    const read = vi
      .fn<() => Promise<PartnerTopicsPageAnswer>>()
      .mockRejectedValueOnce(new Error('offline'))
      .mockImplementationOnce(() => retryPromise);

    mountContacts({ readPartnerTopicsPage: read });

    expect(await screen.findByText('暂时读不到列表。')).toBeTruthy();
    const retryButton = screen.getByRole('button', { name: '重试' }) as HTMLButtonElement;
    fireEvent.click(retryButton);
    // Section stays mounted (no layout jump / focus loss) with button disabled while retrying.
    expect(screen.getByText('暂时读不到列表。')).toBeTruthy();
    expect(retryButton.disabled).toBe(true);

    await act(async () => {
      resolveRetry({ rows: [makeTopic('top2222222222', '恢复后的话题', '已恢复', 1)], next: null, total: 1 });
    });
    expect(await screen.findByText('恢复后的话题')).toBeTruthy();
  });

  it('omits the section cleanly when empty, when 409 topic_list_disabled, or when switch is off', async () => {
    const emptyRead = vi.fn(async () => ({ rows: [], next: null }));
    mountContacts({ readPartnerTopicsPage: emptyRead });
    await waitFor(() => expect(emptyRead).toHaveBeenCalledTimes(1));
    expect(document.querySelector('[data-partner-topics]')).toBeNull();
    cleanup();

    const offRead = vi.fn(async () => ({ rows: [], next: null }));
    mountContacts({ topicList: false, readPartnerTopicsPage: offRead });
    await act(async () => {});
    expect(offRead).not.toHaveBeenCalled();
    expect(document.querySelector('[data-partner-topics]')).toBeNull();
    cleanup();

    const disabledRead = vi.fn(async () => {
      throw new ApiError('off', 409, TOPIC_LIST_DISABLED);
    });
    mountContacts({ readPartnerTopicsPage: disabledRead });
    await waitFor(() => expect(disabledRead).toHaveBeenCalledTimes(1));
    expect(document.querySelector('[data-partner-topics]')).toBeNull();
  });

  it('shows 暂时读不到列表。 without a corner toast when readPartnerTopicsPage answers 500', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const showToast = vi.fn();
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockImplementation(async () => new Response(JSON.stringify({ error: 'internal' }), { status: 500 }));
    const topicApi = createTopicListApi(
      createApiTransport({ showToast, tRef: { current: ((key: string) => key) as never } }),
    );

    mountContacts({ readPartnerTopicsPage: topicApi.readPartnerTopicsPage });

    expect(await screen.findByText('暂时读不到列表。')).toBeTruthy();
    expect(screen.getByRole('button', { name: '重试' })).toBeTruthy();
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(String(fetchSpy.mock.calls[0][0])).toContain('/api/topic-list/page?partner=main');
    expect(showToast).not.toHaveBeenCalled();
  });
});
