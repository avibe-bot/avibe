// @vitest-environment jsdom
import i18n from 'i18next';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import React from 'react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import enCatalog from '@/i18n/en.json';
import zhCatalog from '@/i18n/zh.json';
import { botDisplayName, type Bot } from '@/lib/bots';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

import { UserList } from './UserList';

const api = vi.hoisted(() => ({
  getConfig: vi.fn(),
  getSettings: vi.fn(),
  getUsers: vi.fn(),
  saveUsers: vi.fn(),
  getBindCodes: vi.fn(),
  patchScopeSettings: vi.fn(),
}));
const toast = vi.hoisted(() => vi.fn());

vi.mock('@/context/ApiContext', async (loadOriginal) => ({
  ...(await loadOriginal<typeof import('@/context/ApiContext')>()),
  useApi: () => api,
}));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: toast }) }));

const testI18n = i18n.createInstance();

beforeAll(async () => {
  await testI18n.use(initReactI18next).init({
    lng: 'zh',
    fallbackLng: 'en',
    interpolation: { escapeValue: false },
    resources: {
      zh: { translation: zhCatalog },
      en: { translation: enCatalog },
    },
  });
});

const mainBot: Bot = {
  handle: 'main',
  display_name: '奶酪包',
  avatar: { kind: 'mascot' },
  role: '主伙伴',
  agent_name: 'main',
  session_id: 'ses_main',
  builtin: true,
  hide_details: true,
};

const agentCatalog = {
  default_agent_name: 'vibey',
  agents: [{ name: 'vibey', display_name: 'vibey', backend: 'vibey', model: 'claude-sonnet-5-5', reasoning_effort: null }],
};

interface TestUser {
  display_name: string;
  display_name_custom?: boolean;
  is_admin: boolean;
  bound_at: string;
  enabled: boolean;
  show_message_types: string[];
  custom_cwd: string;
  routing: {
    agent_name: string | null;
    model: string | null;
    reasoning_effort: string | null;
    bot_handle: string | null;
  };
  expected_agent_name: string | null;
  expected_bot_handle: string | null;
  bot_available?: boolean;
}

const makeUser = (displayName: string, extra: Partial<TestUser> = {}): TestUser => ({
  display_name: displayName,
  display_name_custom: false,
  is_admin: false,
  bound_at: '2026-12-10T08:00:00.000Z',
  enabled: true,
  show_message_types: ['assistant'],
  custom_cwd: '',
  routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: 'main' },
  expected_agent_name: null,
  expected_bot_handle: 'main',
  bot_available: true,
  ...extra,
});

function renderUserList(options: {
  role?: 'owner' | 'member';
  lang?: 'zh' | 'en';
  initialEntry?: string;
} = {}) {
  const isOwner = (options.role ?? 'owner') === 'owner';
  if (options.lang && testI18n.language !== options.lang) {
    void testI18n.changeLanguage(options.lang);
  } else if (!options.lang && testI18n.language !== 'zh') {
    void testI18n.changeLanguage('zh');
  }
  const botsState: BotsState = {
    bots: [mainBot],
    mainBot,
    mainBotUnavailable: null,
    listed: true,
    loading: false,
    error: null,
    limit: { count: 0, max: 8 },
    refresh: vi.fn(async () => {}),
    botForHandle: (handle) => (handle === 'main' ? mainBot : undefined),
    botForSession: (sessionId) => (sessionId === 'ses_main' ? mainBot : undefined),
    displayName: (b) => botDisplayName(b, '奶酪包'),
    holdOrder: () => () => {},
  };
  return render(
    <I18nextProvider i18n={testI18n}>
      <InstanceAuthorizationContext.Provider
        value={{
          loaded: true,
          remote: false,
          instanceKind: 'personal',
          role: isOwner ? 'owner' : 'member',
          capabilities: {
            ...OWNER_INSTANCE_CAPABILITIES,
            is_instance_owner: isOwner,
            can_manage_access_members: isOwner,
          },
          principal: 'local',
        }}
      >
        <BotsContext.Provider value={botsState}>
          <RouteSurfaceActiveContext.Provider value={true}>
            <MemoryRouter initialEntries={[options.initialEntry ?? '/settings/platforms/users']}>
              <UserList />
            </MemoryRouter>
          </RouteSurfaceActiveContext.Provider>
        </BotsContext.Provider>
      </InstanceAuthorizationContext.Provider>
    </I18nextProvider>,
  );
}

function mockPlatforms(usersByPlatform: Record<string, Record<string, TestUser>>) {
  const platforms = Object.keys(usersByPlatform);
  api.getConfig.mockResolvedValue({
    platform: platforms[0] ?? 'slack',
    platforms: { enabled: platforms },
  });
  api.getSettings.mockResolvedValue({ agent_catalog: agentCatalog });
  api.getUsers.mockImplementation(async (platform: string) => ({
    ok: true,
    users: usersByPlatform[platform] ?? {},
  }));
}

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((ok, fail) => {
    resolve = ok;
    reject = fail;
  });
  return { promise, resolve, reject };
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

beforeEach(() => {
  api.getBindCodes.mockResolvedValue({ ok: true, bind_codes: [] });
});

describe('UserList DM title precedence, avatar, subtitle and search', () => {
  it('resolves titles across real name, id-equal, WeChat User placeholder, empty, and all 5 platforms in zh and en', async () => {
    mockPlatforms({
      slack: {
        U0E0FM3QT: makeUser('Alex Liu', { is_admin: true }),
        U09RAWID: makeUser('u09rawid'),
      },
      wechat: {
        'o9cq800wPaRTvvjcyu2rceLrVCpg@im.wechat': makeUser('WeChat User'),
      },
      discord: {
        '749794605024936027': makeUser('749794605024936027'),
      },
      lark: {
        ou_158856a9bc: makeUser(''),
      },
      telegram: {
        '58181121': makeUser('   '),
      },
    });

    const { unmount } = renderUserList({ lang: 'zh' });
    expect(await screen.findByText('Telegram 私聊')).toBeTruthy();
    expect(screen.getByText('Alex Liu')).toBeTruthy();
    expect(screen.getByText('Slack 私聊')).toBeTruthy();
    expect(screen.getByText('微信私聊')).toBeTruthy();
    expect(screen.getByText('Discord 私聊')).toBeTruthy();
    expect(screen.getByText('飞书私聊')).toBeTruthy();
    expect(screen.queryByText('WeChat User')).toBeNull();
    unmount();

    renderUserList({ lang: 'en' });
    expect(await screen.findByText('Telegram DM')).toBeTruthy();
    expect(screen.getByText('Alex Liu')).toBeTruthy();
    expect(screen.getByText('Slack DM')).toBeTruthy();
    expect(screen.getByText('WeChat DM')).toBeTruthy();
    expect(screen.getByText('Discord DM')).toBeTruthy();
    expect(screen.getByText('Feishu DM')).toBeTruthy();
  });

  it('disambiguates 2+ unnamed users on the same platform stably and sorts ordinals numerically without raw IDs in titles', async () => {
    const wechatUsers: Record<string, TestUser> = {};
    for (let i = 1; i <= 10; i++) {
      const padded = String(i).padStart(2, '0');
      wechatUsers[`o9cq800wUser${padded}@im.wechat`] = makeUser(i === 2 ? 'WeChat User' : '', {
        bound_at: `2026-12-${padded}T08:00:00.000Z`,
      });
    }
    mockPlatforms({ wechat: wechatUsers });

    renderUserList({ lang: 'zh' });
    expect(await screen.findByText('微信私聊 · 1')).toBeTruthy();
    expect(screen.getByText('微信私聊 · 2')).toBeTruthy();
    expect(screen.getByText('微信私聊 · 10')).toBeTruthy();

    // Numeric order: 微信私聊 · 2 appears before 微信私聊 · 10.
    const titles = screen.getAllByText(/^微信私聊 · \d+$/).map((el) => el.textContent);
    expect(titles.indexOf('微信私聊 · 2')).toBeLessThan(titles.indexOf('微信私聊 · 10'));

    // First bound user gets ordinal 1; raw ID appears only once (in subtitle), never in the bold title.
    const row1 = screen.getByText('微信私聊 · 1').closest('.rounded-xl') as HTMLElement;
    const row2 = screen.getByText('微信私聊 · 2').closest('.rounded-xl') as HTMLElement;
    expect(within(row1).getAllByText(/o9cq800wUser01@im\.wechat/)).toHaveLength(1);
    expect(within(row2).getAllByText(/o9cq800wUser02@im\.wechat/)).toHaveLength(1);
  });

  it('renders initials for named users, a User icon (never ID slices) for unnamed users, and shows each ID once in the subtitle', async () => {
    mockPlatforms({
      slack: { U0E0FM3QT: makeUser('Alex Liu') },
      discord: { '749794605024936027': makeUser('') },
      wechat: { 'o9cq800wPaRTvvjcyu2rceLrVCpg@im.wechat': makeUser('WeChat User') },
      lark: { ou_158856a9bc: makeUser('ou_158856a9bc') },
    });

    renderUserList({ lang: 'zh' });
    const larkCard = (await screen.findByText('飞书私聊')).closest('.rounded-xl') as HTMLElement;
    const namedCard = screen.getByText('Alex Liu').closest('.rounded-xl') as HTMLElement;
    expect(within(namedCard).getByText('AL')).toBeTruthy();
    expect(within(namedCard).getAllByText(/U0E0FM3QT/)).toHaveLength(1);

    const discordCard = screen.getByText('Discord 私聊').closest('.rounded-xl') as HTMLElement;
    expect(within(discordCard).queryByText('74')).toBeNull();
    expect(discordCard.querySelector('svg.lucide-user')).toBeTruthy();
    expect(within(discordCard).getAllByText(/749794605024936027/)).toHaveLength(1);

    const wechatCard = screen.getByText('微信私聊').closest('.rounded-xl') as HTMLElement;
    expect(within(wechatCard).queryByText('09')).toBeNull();
    expect(within(wechatCard).queryByText('O9')).toBeNull();
    expect(within(wechatCard).queryByText('WU')).toBeNull();
    expect(wechatCard.querySelector('svg.lucide-user')).toBeTruthy();
    expect(within(wechatCard).getAllByText(/o9cq800wPaRTvvjcyu2rceLrVCpg@im\.wechat/)).toHaveLength(1);

    expect(within(larkCard).queryByText('OU')).toBeNull();
    expect(larkCard.querySelector('svg.lucide-user')).toBeTruthy();
    expect(within(larkCard).getAllByText(/ou_158856a9bc/)).toHaveLength(1);
  });

  it('passes a neutral unnamed subject (not fallback title or raw ID) as dmUser.name to RoutingConfigPanel', async () => {
    mockPlatforms({
      wechat: { 'o9cq800wPaRTvvjcyu2rceLrVCpg@im.wechat': makeUser('') },
    });

    const { unmount } = renderUserList({ lang: 'zh' });
    await userEvent.click(await screen.findByText('微信私聊'));
    await userEvent.click(screen.getByRole('button', { name: '说明' }));
    expect(
      screen.getByText('这位用户 的私聊会进奶酪包的同一个对话；它知道对方不是你，帮到什么程度由它判断。它带着你和它聊过的全部记忆。'),
    ).toBeTruthy();
    unmount();

    renderUserList({ lang: 'en' });
    await userEvent.click(await screen.findByText('WeChat DM'));
    await userEvent.click(screen.getByRole('button', { name: 'About this binding' }));
    expect(
      screen.getByText('Direct messages from this user go into the same conversation you have with 奶酪包; it knows this is not you and judges how far to help. It carries everything you and it have talked about.'),
    ).toBeTruthy();
  });

  it('matches real name, unnamed fallback text, and raw ID in search without matching fallback text for named users', async () => {
    mockPlatforms({
      slack: { U0E0FM3QT: makeUser('Alex Liu') },
      wechat: { 'o9cq800wPaRTvvjcyu2rceLrVCpg@im.wechat': makeUser('') },
    });

    renderUserList({ lang: 'zh' });
    await screen.findByText('微信私聊');
    const search = screen.getByPlaceholderText('搜索用户…');

    await userEvent.type(search, '私聊');
    expect(screen.getByText('微信私聊')).toBeTruthy();
    expect(screen.queryByText('Alex Liu')).toBeNull();

    await userEvent.clear(search);
    await userEvent.type(search, 'U0E0FM3QT');
    expect(screen.getByText('Alex Liu')).toBeTruthy();
    expect(screen.queryByText('微信私聊')).toBeNull();

    await userEvent.clear(search);
    await userEvent.type(search, 'alex');
    expect(screen.getByText('Alex Liu')).toBeTruthy();
    expect(screen.queryByText('微信私聊')).toBeNull();
  });
});

describe('UserList remark field', () => {
  it('saves on Enter and blur with optimistic update, ignores IME composing Enter, and does not double-save on Enter+blur', async () => {
    const userId = 'o9cq800wPaRTvvjcyu2rceLrVCpg@im.wechat';
    mockPlatforms({ wechat: { [userId]: makeUser('') } });
    api.saveUsers.mockImplementation(async (payload: { users: Record<string, { display_name: string }> }) => ({
      ok: true,
      users: {
        [userId]: makeUser(payload.users[userId].display_name, {
          display_name_custom: payload.users[userId].display_name.length > 0,
        }),
      },
    }));

    renderUserList({ lang: 'zh' });
    await userEvent.click(await screen.findByText('微信私聊'));

    const input = screen.getByLabelText('备注名') as HTMLInputElement;
    expect(input.placeholder).toBe('微信私聊');
    expect(input.value).toBe('');
    expect(input.maxLength).toBe(80);
    const describedById = input.getAttribute('aria-describedby');
    expect(describedById).toBeTruthy();
    expect(document.getElementById(describedById!)?.textContent).toBe('平台没有提供名称');

    await userEvent.type(input, '老板微信');
    // IME composition Enter (standard isComposing AND WebKit keyCode 229) must not submit early.
    fireEvent.keyDown(input, { key: 'Enter', isComposing: true });
    fireEvent.keyDown(input, { key: 'Enter', keyCode: 229, isComposing: false });
    expect(api.saveUsers).not.toHaveBeenCalled();

    // Real Enter saves once; subsequent blur must not fire a second POST.
    await userEvent.keyboard('{Enter}');
    fireEvent.blur(input);

    await waitFor(() => expect(api.saveUsers).toHaveBeenCalledTimes(1));
    expect(api.saveUsers).toHaveBeenCalledWith(
      { users: { [userId]: { display_name: '老板微信' } } },
      'wechat',
    );
    expect(await screen.findByText('老板微信')).toBeTruthy();
    expect(screen.getByText('已自定义')).toBeTruthy();

    // Blur save for a subsequent edit.
    await userEvent.clear(input);
    await userEvent.type(input, '主力微信');
    fireEvent.blur(input);
    await waitFor(() => expect(api.saveUsers).toHaveBeenCalledTimes(2));
    expect(api.saveUsers).toHaveBeenLastCalledWith(
      { users: { [userId]: { display_name: '主力微信' } } },
      'wechat',
    );
    expect(await screen.findByText('主力微信')).toBeTruthy();
  });

  it('reverts unsaved draft on Escape without calling saveUsers', async () => {
    mockPlatforms({ slack: { U0E0FM3QT: makeUser('Alex Liu') } });

    renderUserList({ lang: 'zh' });
    await userEvent.click(await screen.findByText('Alex Liu'));

    const input = screen.getByLabelText('备注名') as HTMLInputElement;
    expect(input.placeholder).toBe('Alex Liu');
    expect(screen.getByText('当前使用平台名称')).toBeTruthy();

    await userEvent.type(input, '临时改动');
    expect(input.value).toBe('临时改动');

    await userEvent.keyboard('{Escape}');
    expect(input.value).toBe('');
    expect(api.saveUsers).not.toHaveBeenCalled();
  });

  it('clears an unsaved draft locally and resets a saved custom remark via POST /api/users with empty display_name', async () => {
    mockPlatforms({
      slack: {
        U0E0FM3QT: makeUser('产品老刘', { display_name_custom: true }),
      },
    });
    api.saveUsers.mockResolvedValue({
      ok: true,
      users: {
        U0E0FM3QT: makeUser('Alex Liu', { display_name_custom: false }),
      },
    });

    renderUserList({ lang: 'zh' });
    await userEvent.click(await screen.findByText('产品老刘'));

    const input = screen.getByLabelText('备注名') as HTMLInputElement;
    expect(input.value).toBe('产品老刘');
    expect(screen.getByText('已自定义')).toBeTruthy();

    // Clear remark button clears the custom remark and reconciles server response.
    await userEvent.click(screen.getByRole('button', { name: '清除备注' }));
    await waitFor(() => expect(api.saveUsers).toHaveBeenCalledTimes(1));
    expect(api.saveUsers).toHaveBeenCalledWith(
      { users: { U0E0FM3QT: { display_name: '' } } },
      'slack',
    );
    expect(await screen.findByText('Alex Liu')).toBeTruthy();
    expect(input.value).toBe('');
    expect(input.placeholder).toBe('Alex Liu');
    expect(screen.getByText('当前使用平台名称')).toBeTruthy();

    // Typing an unsaved draft and clicking the clear (X) button clears locally without hitting the API.
    await userEvent.type(input, '未保存草稿');
    await userEvent.click(screen.getByRole('button', { name: '清空备注名' }));
    expect(input.value).toBe('');
    expect(api.saveUsers).toHaveBeenCalledTimes(1);

    // Saving a new custom remark then clicking the clear (X) button sends empty display_name to clear it.
    api.saveUsers.mockResolvedValueOnce({
      ok: true,
      users: { U0E0FM3QT: makeUser('研发老刘', { display_name_custom: true }) },
    });
    await userEvent.type(input, '研发老刘{Enter}');
    await waitFor(() => expect(api.saveUsers).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('研发老刘')).toBeTruthy();

    api.saveUsers.mockResolvedValueOnce({
      ok: true,
      users: { U0E0FM3QT: makeUser('Alex Liu', { display_name_custom: false }) },
    });
    await userEvent.click(screen.getByRole('button', { name: '清空备注名' }));
    await waitFor(() => expect(api.saveUsers).toHaveBeenCalledTimes(3));
    expect(api.saveUsers).toHaveBeenLastCalledWith(
      { users: { U0E0FM3QT: { display_name: '' } } },
      'slack',
    );
    expect(await screen.findByText('Alex Liu')).toBeTruthy();
  });

  it('locks the remark field for non-owners (!canManageAccessMembers)', async () => {
    mockPlatforms({
      lark: { ou_158856: makeUser('产品小陈', { display_name_custom: true }) },
    });

    renderUserList({ role: 'member', lang: 'zh' });
    await userEvent.click(await screen.findByText('产品小陈'));

    const input = screen.getByLabelText('备注名') as HTMLInputElement;
    expect(input.disabled).toBe(true);
    expect(input.value).toBe('产品小陈');
    const remarkSection = input.closest('.border-t') as HTMLElement;
    expect(within(remarkSection).getByText('只有所有者能改')).toBeTruthy();
    expect(remarkSection.querySelector('svg.lucide-lock')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '清空备注名' })).toBeNull();
    expect(screen.queryByRole('button', { name: '清除备注' })).toBeNull();
    expect(api.saveUsers).not.toHaveBeenCalled();
  });

  it('gates remark editing off when the backend omits display_name_custom', async () => {
    const legacyUser = makeUser('Alex Liu');
    delete legacyUser.display_name_custom;
    mockPlatforms({ slack: { U0E0FM3QT: legacyUser } });

    renderUserList({ lang: 'zh' });
    await userEvent.click(await screen.findByText('Alex Liu'));
    expect(screen.queryByLabelText('备注名')).toBeNull();
  });

  it('preserves a completed remark edit when an older settings patch resolves afterward', async () => {
    const userId = 'o9cq800wPaRTvvjcyu2rceLrVCpg@im.wechat';
    const initial = makeUser('', { enabled: true });
    mockPlatforms({ wechat: { [userId]: initial } });

    const slowPatch = deferred<object>();
    api.patchScopeSettings.mockReturnValueOnce(slowPatch.promise);
    api.saveUsers.mockResolvedValueOnce({
      ok: true,
      users: { [userId]: makeUser('老板微信', { display_name_custom: true, enabled: false }) },
    });

    renderUserList({ lang: 'zh' });
    await userEvent.click(await screen.findByText('微信私聊'));
    // Show disabled so toggling enabled keeps the row visible.
    await userEvent.click(screen.getByText('显示已停用'));

    // Start a slow enabled toggle (captures pre-remark display_name '').
    const card = screen.getByText('微信私聊').closest('.rounded-xl') as HTMLElement;
    await userEvent.click(within(card).getByRole('switch'));
    expect(api.patchScopeSettings).toHaveBeenCalledTimes(1);

    // Save a remark while patchScopeSettings is still in flight; remark completes first.
    const input = screen.getByLabelText('备注名') as HTMLInputElement;
    await userEvent.type(input, '老板微信{Enter}');
    await waitFor(() => expect(api.saveUsers).toHaveBeenCalledTimes(1));
    expect(await screen.findByText('老板微信')).toBeTruthy();

    // Now the older patchScopeSettings returns with stale empty display_name.
    slowPatch.resolve({
      ok: true,
      settings: { ...initial, enabled: false, display_name: '', display_name_custom: false },
    });

    // Completed remark must remain intact.
    await waitFor(() => expect(screen.queryByLabelText('保存中…')).toBeNull());
    expect(screen.getByText('老板微信')).toBeTruthy();
    expect(input.value).toBe('老板微信');
  });

  it('rolls back optimistic update and shows an error toast when saveUsers fails', async () => {
    const userId = 'o9cq800wPaRTvvjcyu2rceLrVCpg@im.wechat';
    mockPlatforms({ wechat: { [userId]: makeUser('') } });
    const pending = deferred<object>();
    api.saveUsers.mockReturnValueOnce(pending.promise);

    renderUserList({ lang: 'zh' });
    await userEvent.click(await screen.findByText('微信私聊'));

    const input = screen.getByLabelText('备注名') as HTMLInputElement;
    await userEvent.type(input, '小王微信{Enter}');

    // Optimistic title appears immediately while request is in flight.
    expect(screen.getByText('小王微信')).toBeTruthy();

    pending.reject(new Error('network_error'));
    await waitFor(() => expect(toast).toHaveBeenCalledWith('保存备注名失败', 'error'));
    expect(await screen.findByText('微信私聊')).toBeTruthy();
    expect(input.value).toBe('');
  });
});
