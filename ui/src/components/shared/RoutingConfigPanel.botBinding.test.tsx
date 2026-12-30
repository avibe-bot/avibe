// @vitest-environment jsdom
import i18n from 'i18next';
import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import React from 'react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { ApiError } from '@/lib/apiClient/transport';
import { botDisplayName, type Bot, type MainBotUnavailableCode } from '@/lib/bots';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import enCatalog from '@/i18n/en.json';
import zhCatalog from '@/i18n/zh.json';

import { BotRouteMeta } from './BotRouteMeta';
import { RoutingConfigPanel, type RoutingConfigValue } from './RoutingConfigPanel';
import { ChannelList } from '../steps/ChannelList';
import { UserList } from '../steps/UserList';

const api = vi.hoisted(() => ({
  getConfig: vi.fn(),
  getSettings: vi.fn(),
  slackChannels: vi.fn(),
  telegramChats: vi.fn(),
  getUsers: vi.fn(),
  getBindCodes: vi.fn(),
  patchScopeSettings: vi.fn(),
}));
const toast = vi.hoisted(() => vi.fn());

vi.mock('@/context/ApiContext', async (loadOriginal) => ({
  ...(await loadOriginal<typeof import('@/context/ApiContext')>()),
  useApi: () => api,
}));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: toast }) }));
vi.mock('../workbench/AgentRoutePicker', () => ({
  AgentRoutePicker: ({ onChange }: { onChange: (patch: Record<string, string | null>) => void }) => (
    <div data-testid="agent-route-picker">
      <button type="button" onClick={() => onChange({ agent_name: 'reviewer', model: null, reasoning_effort: null })}>
        pick:reviewer
      </button>
    </div>
  ),
}));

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

const orangeBot: Bot = {
  handle: 'main',
  display_name: '阿橙',
  avatar: { kind: 'emoji', emoji: '🍊', hue: 30 },
  role: 'builtin english role',
  agent_name: 'bot_main',
  session_id: 'ses_main',
  builtin: true,
  hide_details: true,
};

const pmBot: Bot = {
  handle: 'pm',
  display_name: '产品经理',
  avatar: { kind: 'emoji', emoji: '🧭', hue: 42 },
  role: '需求池整理与优先级',
  agent_name: 'bot_pm',
  session_id: 'ses_pm',
  builtin: false,
  hide_details: true,
};

const researchBot: Bot = {
  handle: 'research',
  display_name: '市场研究员',
  avatar: { kind: 'emoji', emoji: '🔭', hue: 265 },
  role: '竞品与市场动态',
  agent_name: 'bot_research',
  session_id: 'ses_research',
  builtin: false,
  hide_details: true,
};

const activeBots = [orangeBot, pmBot, researchBot];

function makeBotsState(
  bots: Bot[] = activeBots,
  listed = true,
  canManage = true,
  mainBotUnavailable: MainBotUnavailableCode | null = null,
): BotsState {
  return {
    enabled: true,
    canManage,
    bots,
    loaded: listed,
    listed,
    mainBot: bots.find((b) => b.builtin) ?? null,
    mainBotUnavailable,
    limit: null,
    atLimit: false,
    statusBySession: {},
    botForSession: (sid) => bots.find((b) => b.session_id === sid),
    botForAgent: (name) => bots.find((b) => b.agent_name === name),
    botForHandle: (handle) => (handle ? bots.find((b) => b.handle === handle) : undefined),
    displayName: (bot) => botDisplayName(bot, '歪比'),
    afterWrite: async () => undefined,
    holdOrder: () => () => undefined,
    setHideDetails: async () => true,
    openProfile: () => undefined,
    profileRequest: null,
    closeProfile: () => undefined,
  };
}

function wrap(
  children: React.ReactNode,
  opts: {
    role?: 'owner' | 'member' | 'viewer';
    bots?: Bot[];
    listed?: boolean;
    mainBotUnavailable?: MainBotUnavailableCode | null;
  } = {},
) {
  const role = opts.role ?? 'owner';
  const isOwner = role === 'owner';
  const canManage = role !== 'viewer';
  return (
    <I18nextProvider i18n={testI18n}>
      <InstanceAuthorizationContext.Provider
        value={{
          remote: true,
          instanceKind: 'organization',
          instanceRole: role,
          capabilities: {
            ...OWNER_INSTANCE_CAPABILITIES,
            can_manage_instance: canManage,
            is_instance_owner: isOwner,
            can_manage_access_members: isOwner,
          },
        }}
      >
        <BotsContext.Provider
          value={makeBotsState(
            opts.bots ?? activeBots,
            opts.listed ?? true,
            canManage,
            opts.mainBotUnavailable ?? null,
          )}
        >
          <MemoryRouter>{children}</MemoryRouter>
        </BotsContext.Provider>
      </InstanceAuthorizationContext.Provider>
    </I18nextProvider>
  );
}

const baseValue = (overrides: Partial<RoutingConfigValue> = {}): RoutingConfigValue => ({
  custom_cwd: '/Users/demo/project',
  show_message_types: ['assistant'],
  require_mention: true,
  require_bind: false,
  routing: {
    agent_name: null,
    model: null,
    reasoning_effort: null,
    opencode_agent: null,
    claude_agent: null,
    codex_agent: null,
    antigravity_agent: null,
    bot_handle: null,
  },
  ...overrides,
});

afterEach(cleanup);
beforeEach(async () => {
  vi.clearAllMocks();
  await testI18n.changeLanguage('zh');
  api.getBindCodes.mockResolvedValue({ ok: true, bind_codes: [] });
});

describe('RoutingConfigPanel Bot binding selector', () => {
  it('places 绑定到 伙伴 | Agent first with no 推荐 mark, and holds off saving until a Bot is chosen', async () => {
    const onChange = vi.fn();
    render(
      wrap(
        <RoutingConfigPanel
          value={baseValue({ routing: { agent_name: 'reviewer', model: 'gpt-6', bot_handle: null } })}
          onChange={onChange}
          onBrowseDirectory={vi.fn()}
          globalConfig={{}}
          showRequireMention
          inheritsFromKey="slack"
        />,
      ),
    );

    // No 推荐 badge anywhere.
    expect(screen.queryByText('推荐')).toBeNull();

    // 绑定到 comes before 工作目录 in the panel.
    const bindLabel = screen.getByText('绑定到');
    const cwdLabel = screen.getByText('工作目录');
    expect(bindLabel.compareDocumentPosition(cwdLabel) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    // Initially on Agent side: Agent picker, cwd input, and message-type chips visible.
    expect(screen.getByRole('radio', { name: 'Agent' }).getAttribute('aria-checked')).toBe('true');
    expect(screen.getByTestId('agent-route-picker')).toBeTruthy();
    expect(screen.getByDisplayValue('/Users/demo/project')).toBeTruthy();
    expect(screen.getByText('显示的消息类型')).toBeTruthy();

    // Click 伙伴: opens the Bot picker without saving and WITHOUT hiding the Agent fields yet.
    await userEvent.click(screen.getByRole('radio', { name: '伙伴' }));
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByText('选一个伙伴')).toBeTruthy();
    expect(screen.getByDisplayValue('/Users/demo/project')).toBeTruthy();
    expect(screen.getByText('显示的消息类型')).toBeTruthy();
    expect(screen.queryByTestId('agent-route-picker')).toBeNull();

    // Active Bots are listed (archived Bots are absent from the roster).
    const listbox = screen.getByRole('listbox');
    expect(within(listbox).getByRole('option', { name: /阿橙/ })).toBeTruthy();
    expect(within(listbox).getByRole('option', { name: /产品经理/ })).toBeTruthy();
    expect(within(listbox).queryByRole('option', { name: /ledger/ })).toBeNull();

    // Dismissing the popover via Esc with nothing stored returns to the Agent side with no onChange.
    await userEvent.keyboard('{Escape}');
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByRole('radio', { name: 'Agent' }).getAttribute('aria-checked')).toBe('true');
    expect(screen.getByTestId('agent-route-picker')).toBeTruthy();
    expect(screen.getByDisplayValue('/Users/demo/project')).toBeTruthy();

    // Re-open 伙伴 and choose 产品经理 -> emits bot_handle with cleared Agent fields only.
    await userEvent.click(screen.getByRole('radio', { name: '伙伴' }));
    await userEvent.click(within(screen.getByRole('listbox')).getByRole('option', { name: /产品经理/ }));
    expect(onChange).toHaveBeenCalledTimes(1);
    expect(onChange).toHaveBeenCalledWith({
      routing: {
        agent_name: null,
        model: null,
        reasoning_effort: null,
        opencode_agent: null,
        claude_agent: null,
        codex_agent: null,
        antigravity_agent: null,
        bot_handle: 'pm',
      },
    });
  });

  it('shows loading instead of "No Bots" while the Bot roster has not loaded yet, and supports radiogroup arrow keys + aria-describedby lock reason', async () => {
    const { rerender } = render(
      wrap(
        <RoutingConfigPanel
          value={baseValue()}
          onChange={vi.fn()}
          onBrowseDirectory={vi.fn()}
          globalConfig={{}}
          showRequireMention
          inheritsFromKey="slack"
        />,
        { bots: [], listed: false },
      ),
    );

    const agentRadio = screen.getByRole('radio', { name: 'Agent' });
    const botRadio = screen.getByRole('radio', { name: '伙伴' });
    expect(agentRadio.tabIndex).toBe(0);
    expect(botRadio.tabIndex).toBe(-1);

    // Arrow key moves focus and opens the Bot picker.
    agentRadio.focus();
    await userEvent.keyboard('{ArrowLeft}');
    expect(screen.getByText('加载中...')).toBeTruthy();
    expect(screen.queryByText('暂无可用伙伴')).toBeNull();

    // Once listed with no Bots, shows the empty message.
    rerender(
      wrap(
        <RoutingConfigPanel
          value={baseValue()}
          onChange={vi.fn()}
          onBrowseDirectory={vi.fn()}
          globalConfig={{}}
          showRequireMention
          inheritsFromKey="slack"
        />,
        { bots: [], listed: true },
      ),
    );
    expect(screen.getByText('暂无可用伙伴')).toBeTruthy();

    // Viewer lock reason is linked via aria-describedby on the radiogroup.
    rerender(
      wrap(
        <RoutingConfigPanel
          value={baseValue()}
          onChange={vi.fn()}
          onBrowseDirectory={vi.fn()}
          globalConfig={{}}
          showRequireMention
          inheritsFromKey="slack"
        />,
        { role: 'viewer' },
      ),
    );
    const radiogroup = screen.getByRole('radiogroup', { name: '绑定到' });
    const describedById = radiogroup.getAttribute('aria-describedby');
    expect(describedById).toBeTruthy();
    expect(document.getElementById(describedById!)?.textContent).toContain('绑定伙伴只有所有者能改');
  });

  it.each([
    {
      scopeKind: 'group' as const,
      requireBind: true,
      requireMention: true,
      expected:
        '绑定用户在这个群里 @ 阿橙的话，都进它的同一个对话；标为管理员的用户会被当作所有者。对其他人，它知道说话的不是你，帮到什么程度由它判断。请你教它该如何行事。',
    },
    {
      scopeKind: 'group' as const,
      requireBind: true,
      requireMention: false,
      expected:
        '绑定用户在这个群里说的话，都进阿橙的同一个对话；标为管理员的用户会被当作所有者。对其他人，它知道说话的不是你，帮到什么程度由它判断。请你教它该如何行事。',
    },
    {
      scopeKind: 'group' as const,
      requireBind: false,
      requireMention: true,
      expected:
        '这个群里任何人 @ 阿橙的话，都进它的同一个对话；标为管理员的用户会被当作所有者。对其他人，它知道说话的不是你，帮到什么程度由它判断。请你教它该如何行事。',
    },
    {
      scopeKind: 'group' as const,
      requireBind: false,
      requireMention: false,
      expected:
        '这个群里任何人说的话，都进阿橙的同一个对话；标为管理员的用户会被当作所有者。对其他人，它知道说话的不是你，帮到什么程度由它判断。请你教它该如何行事。',
    },
    {
      scopeKind: 'topic' as const,
      requireBind: true,
      requireMention: true,
      expected:
        '绑定用户在这个 Telegram 话题里 @ 阿橙的话，都进它的同一个对话；标为管理员的用户会被当作所有者。对其他人，它知道说话的不是你，帮到什么程度由它判断。请你教它该如何行事。',
    },
    {
      scopeKind: 'topic' as const,
      requireBind: false,
      requireMention: false,
      expected:
        '这个 Telegram 话题里任何人说的话，都进阿橙的同一个对话；标为管理员的用户会被当作所有者。对其他人，它知道说话的不是你，帮到什么程度由它判断。请你教它该如何行事。',
    },
  ])(
    'puts the live-value sentence behind the ⓘ popover beside 仅绑定用户 for $scopeKind with requireBind=$requireBind and requireMention=$requireMention',
    async ({ scopeKind, requireBind, requireMention, expected }) => {
      render(
        wrap(
          <RoutingConfigPanel
            value={baseValue({
              require_bind: requireBind,
              require_mention: requireMention,
              routing: { bot_handle: 'main', agent_name: null },
              bot_available: true,
            })}
            onChange={vi.fn()}
            onBrowseDirectory={vi.fn()}
            globalConfig={{}}
            showRequireMention
            scopeKind={scopeKind}
            bindTurnedOn={requireBind}
            inheritsFromKey="slack"
          />,
        ),
      );

      expect(screen.getByText('谁来回应')).toBeTruthy();
      expect(screen.getByText('谁能和它说话')).toBeTruthy();
      expect(screen.getByText('模型和工作目录跟随伙伴')).toBeTruthy();
      expect(screen.queryByText('显示的消息类型')).toBeNull();
      expect(screen.queryByText(expected)).toBeNull();
      if (requireBind) {
        expect(screen.getByText('绑定伙伴时已打开，可以关')).toBeTruthy();
      } else {
        expect(screen.queryByText('绑定伙伴时已打开，可以关')).toBeNull();
        expect(screen.getByText('只有绑定过的用户能和它说话')).toBeTruthy();
      }

      // Click ⓘ opens the popover with dialog aria-describedby + trigger aria-describedby; Escape closes it.
      const infoBtn = screen.getByRole('button', { name: '说明' });
      expect(infoBtn.getAttribute('aria-expanded')).toBe('false');
      await userEvent.click(infoBtn);
      expect(infoBtn.getAttribute('aria-expanded')).toBe('true');
      const dialog = screen.getByRole('dialog', { name: '说明' });
      const dialogDescribedById = dialog.getAttribute('aria-describedby');
      expect(dialogDescribedById).toBeTruthy();
      expect(document.getElementById(dialogDescribedById!)?.textContent).toBe(expected);
      expect(infoBtn.getAttribute('aria-describedby')).toBe(dialogDescribedById);
      expect(screen.getByText(expected)).toBeTruthy();

      await userEvent.keyboard('{Escape}');
      expect(infoBtn.getAttribute('aria-expanded')).toBe('false');
      expect(screen.queryByText(expected)).toBeNull();
    },
  );

  it('shows the DM sentences behind ⓘ on the 伙伴 row with no 仅绑定用户 or 需要 @提及 switches', async () => {
    const { rerender } = render(
      wrap(
        <RoutingConfigPanel
          value={baseValue({ routing: { bot_handle: 'main', agent_name: null }, bot_available: true })}
          onChange={vi.fn()}
          onBrowseDirectory={vi.fn()}
          globalConfig={{}}
          showRequireMention={false}
          scopeKind="user"
          dmUser={{ name: 'Alex Liu', isAdmin: true }}
        />,
      ),
    );

    expect(screen.getByText('谁来回应')).toBeTruthy();
    expect(screen.queryByText('谁能和它说话')).toBeNull();
    expect(screen.queryByRole('switch')).toBeNull();
    expect(screen.queryByText('仅绑定用户')).toBeNull();
    expect(screen.queryByText('需要 @提及')).toBeNull();
    expect(screen.queryByText('显示的消息类型')).toBeNull();

    const infoBtn = screen.getByRole('button', { name: '说明' });
    await userEvent.click(infoBtn);
    expect(screen.getByText('Alex Liu 的私聊会进阿橙的同一个对话；这位管理员会被当作所有者。')).toBeTruthy();
    await userEvent.keyboard('{Escape}');

    rerender(
      wrap(
        <RoutingConfigPanel
          value={baseValue({ routing: { bot_handle: 'main', agent_name: null }, bot_available: true })}
          onChange={vi.fn()}
          onBrowseDirectory={vi.fn()}
          globalConfig={{}}
          showRequireMention={false}
          scopeKind="user"
          dmUser={{ name: 'Marc Lin', isAdmin: false }}
        />,
      ),
    );

    await userEvent.click(screen.getByRole('button', { name: '说明' }));
    expect(
      screen.getByText('Marc Lin 的私聊会进阿橙的同一个对话；它知道对方不是你，帮到什么程度由它判断。请你教它该如何行事。'),
    ).toBeTruthy();
  });

  it('inherits platform require_mention default when null and renders English copy without raw keys', async () => {
    const { rerender } = render(
      wrap(
        <RoutingConfigPanel
          value={baseValue({
            require_bind: true,
            require_mention: null,
            routing: { bot_handle: 'main', agent_name: null },
            bot_available: true,
          })}
          onChange={vi.fn()}
          onBrowseDirectory={vi.fn()}
          globalConfig={{ telegram: { require_mention: true } }}
          showRequireMention
          scopeKind="group"
          inheritsFromKey="telegram"
        />,
      ),
    );
    await userEvent.click(screen.getByRole('button', { name: '说明' }));
    expect(
      screen.getByText(
        '绑定用户在这个群里 @ 阿橙的话，都进它的同一个对话；标为管理员的用户会被当作所有者。对其他人，它知道说话的不是你，帮到什么程度由它判断。请你教它该如何行事。',
      ),
    ).toBeTruthy();
    await userEvent.keyboard('{Escape}');

    await testI18n.changeLanguage('en');
    rerender(
      wrap(
        <RoutingConfigPanel
          value={baseValue({
            require_bind: true,
            require_mention: null,
            routing: { bot_handle: 'main', agent_name: null },
            bot_available: true,
          })}
          onChange={vi.fn()}
          onBrowseDirectory={vi.fn()}
          globalConfig={{ telegram: { require_mention: true } }}
          showRequireMention
          scopeKind="group"
          bindTurnedOn
          inheritsFromKey="telegram"
        />,
      ),
    );
    expect(screen.getByText('Who responds')).toBeTruthy();
    expect(screen.getByText('Who can talk to it')).toBeTruthy();
    expect(screen.getByText('Bind to')).toBeTruthy();
    expect(screen.getByText('Who handles messages here')).toBeTruthy();
    expect(screen.getByText('Model and working directory follow the Bot')).toBeTruthy();
    expect(screen.getByText('Replies only to messages that @mention it')).toBeTruthy();
    expect(screen.getByText('Turned on when you bind a Bot; you can turn it off')).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: 'About this binding' }));
    const enDialog = screen.getByRole('dialog', { name: 'About this binding' });
    const enTextId = enDialog.getAttribute('aria-describedby');
    expect(enTextId).toBeTruthy();
    expect(document.getElementById(enTextId!)?.textContent).toBe(
      'Messages from bound users who @mention 阿橙 in this group go into the same conversation you have with it; users marked as admins are treated as the owner. For everyone else, it knows the speaker is not you and judges how far to help. Teach it how it should act.',
    );
  });

  it.each([
    {
      requireBind: true,
      requireMention: false,
      expected:
        'Messages from bound users in this group go into the same conversation you have with 阿橙; users marked as admins are treated as the owner. For everyone else, it knows the speaker is not you and judges how far to help. Teach it how it should act.',
    },
    {
      requireBind: false,
      requireMention: true,
      expected:
        'Messages from anyone who @mentions 阿橙 in this group go into the same conversation you have with it; users marked as admins are treated as the owner. For everyone else, it knows the speaker is not you and judges how far to help. Teach it how it should act.',
    },
    {
      requireBind: false,
      requireMention: false,
      expected:
        'Messages from anyone in this group go into the same conversation you have with 阿橙; users marked as admins are treated as the owner. For everyone else, it knows the speaker is not you and judges how far to help. Teach it how it should act.',
    },
  ])(
    'pins the English room sentence for requireBind=$requireBind and requireMention=$requireMention',
    async ({ requireBind, requireMention, expected }) => {
      await testI18n.changeLanguage('en');
      render(
        wrap(
          <RoutingConfigPanel
            value={baseValue({
              require_bind: requireBind,
              require_mention: requireMention,
              routing: { bot_handle: 'main', agent_name: null },
              bot_available: true,
            })}
            onChange={vi.fn()}
            onBrowseDirectory={vi.fn()}
            globalConfig={{}}
            showRequireMention
            scopeKind="group"
            inheritsFromKey="slack"
          />,
        ),
      );
      await userEvent.click(screen.getByRole('button', { name: 'About this binding' }));
      expect(screen.getByText(expected)).toBeTruthy();
    },
  );

  it('keeps the Bot name untruncated on its own line and truncates only the description in the Bot picker', async () => {
    render(
      wrap(
        <RoutingConfigPanel
          value={baseValue({
            require_bind: true,
            routing: { bot_handle: 'research', agent_name: null },
            bot_available: true,
          })}
          onChange={vi.fn()}
          onBrowseDirectory={vi.fn()}
          globalConfig={{}}
          showRequireMention
          inheritsFromKey="slack"
        />,
      ),
    );

    const triggerName = screen.getByText('市场研究员');
    const triggerRole = screen.getByText('竞品与市场动态');
    expect(triggerName.className).not.toContain('truncate');
    expect(triggerRole.className).toContain('truncate');

    await userEvent.click(triggerName.closest('button') as HTMLButtonElement);
    const listbox = screen.getByRole('listbox');
    const option = within(listbox).getByRole('option', { name: /市场研究员/ });
    const optionName = within(option).getByText('市场研究员');
    const optionRole = within(option).getByText('竞品与市场动态');
    expect(optionName.className).not.toContain('truncate');
    expect(optionRole.className).toContain('line-clamp-2');
  });

  it('closes an open ⓘ popover when the Settings route surface becomes inactive so it does not reappear on reactivation', async () => {
    const panel = (
      <RoutingConfigPanel
        value={baseValue({
          require_bind: true,
          require_mention: true,
          routing: { bot_handle: 'main', agent_name: null },
          bot_available: true,
        })}
        onChange={vi.fn()}
        onBrowseDirectory={vi.fn()}
        globalConfig={{}}
        showRequireMention
        scopeKind="group"
        inheritsFromKey="slack"
      />
    );

    const { rerender } = render(
      <RouteSurfaceActiveContext.Provider value={true}>
        {wrap(panel)}
      </RouteSurfaceActiveContext.Provider>,
    );

    const infoBtn = screen.getByRole('button', { name: '说明' });
    await userEvent.click(infoBtn);
    expect(screen.getByRole('dialog', { name: '说明' })).toBeTruthy();

    // Surface goes inactive (e.g. user closes Settings overlay while surface stays mounted).
    rerender(
      <RouteSurfaceActiveContext.Provider value={false}>
        {wrap(panel)}
      </RouteSurfaceActiveContext.Provider>,
    );
    expect(screen.queryByRole('dialog', { name: '说明' })).toBeNull();

    // Returning to Settings does not reopen the stale popover.
    rerender(
      <RouteSurfaceActiveContext.Provider value={true}>
        {wrap(panel)}
      </RouteSurfaceActiveContext.Provider>,
    );
    expect(screen.queryByRole('dialog', { name: '说明' })).toBeNull();
    expect(screen.getByRole('button', { name: '说明' }).getAttribute('aria-expanded')).toBe('false');
  });

  it('keeps the Bot name intact in collapsed card headers so the trailing ID shrinks first', () => {
    const { container } = render(wrap(<BotRouteMeta handle="pm" available />));
    const root = container.firstElementChild as HTMLElement;
    expect(root.className).toContain('shrink-0');
    expect(root.className).toContain('max-w-[60%]');
    expect(screen.getByText('产品经理')).toBeTruthy();
  });

  it('shows archived Bots as 已归档 (never as an Agent) for both owner and member with no ⓘ popover', async () => {
    const onChange = vi.fn();
    const archivedValue = baseValue({
      require_bind: true,
      routing: { bot_handle: 'ledger', agent_name: null },
      bot_available: false,
    });

    const { rerender } = render(
      wrap(
        <RoutingConfigPanel
          value={archivedValue}
          onChange={onChange}
          onBrowseDirectory={vi.fn()}
          globalConfig={{}}
          showRequireMention
          inheritsFromKey="slack"
        />,
        { role: 'owner' },
      ),
    );

    expect(screen.getByRole('radio', { name: '伙伴' }).getAttribute('aria-checked')).toBe('true');
    expect(screen.getByText('ledger')).toBeTruthy();
    expect(screen.getByText('已归档')).toBeTruthy();
    expect(screen.getByText('这个伙伴已归档，这里的消息不会送达。换一个伙伴，或改回 Agent。')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '说明' })).toBeNull();
    expect(screen.queryByTestId('agent-route-picker')).toBeNull();

    // Owner can switch an archived Bot room back to Agent.
    await userEvent.click(screen.getByRole('radio', { name: 'Agent' }));
    expect(onChange).toHaveBeenCalledWith({
      routing: { bot_handle: null, agent_name: null },
    });

    // Viewer sees archived Bot locked with no "switch" instruction.
    rerender(
      wrap(
        <RoutingConfigPanel
          value={archivedValue}
          onChange={onChange}
          onBrowseDirectory={vi.fn()}
          globalConfig={{}}
          showRequireMention
          inheritsFromKey="slack"
        />,
        { role: 'viewer' },
      ),
    );
    expect(screen.getByText('只有所有者能改')).toBeTruthy();
    expect(screen.getByText('这个伙伴已归档，这里的消息不会送达。')).toBeTruthy();
    expect((screen.getByRole('radio', { name: 'Agent' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('lets Members manage Bot bindings (keeping 仅绑定用户 Owner-only) while locking Bot-bound rooms for Viewers', async () => {
    const onChange = vi.fn();
    const { rerender } = render(
      wrap(
        <RoutingConfigPanel
          value={baseValue({
            require_bind: true,
            require_mention: true,
            routing: { bot_handle: 'main', agent_name: null },
            bot_available: true,
          })}
          onChange={onChange}
          onBrowseDirectory={vi.fn()}
          globalConfig={{}}
          showRequireMention
          inheritsFromKey="slack"
        />,
        { role: 'member' },
      ),
    );

    // Member: 绑定到 is unlocked, while 仅绑定用户 stays Owner-only with its lock hint.
    expect(screen.getByRole('radiogroup', { name: '绑定到' }).getAttribute('aria-describedby')).toBeNull();
    expect(screen.getByText('只有所有者能改')).toBeTruthy();
    expect((screen.getByRole('radio', { name: '伙伴' }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole('radio', { name: 'Agent' }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole('switch', { name: '需要 @提及' }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole('switch', { name: '仅绑定用户' }) as HTMLButtonElement).disabled).toBe(true);

    // Viewer: Bot-bound room is locked whole.
    rerender(
      wrap(
        <RoutingConfigPanel
          value={baseValue({
            require_bind: true,
            require_mention: true,
            routing: { bot_handle: 'main', agent_name: null },
            bot_available: true,
          })}
          onChange={onChange}
          onBrowseDirectory={vi.fn()}
          globalConfig={{}}
          showRequireMention
          inheritsFromKey="slack"
        />,
        { role: 'viewer' },
      ),
    );
    expect(screen.getByText('只有所有者能改')).toBeTruthy();
    expect((screen.getByRole('radio', { name: '伙伴' }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('radio', { name: 'Agent' }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('switch', { name: '需要 @提及' }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('switch', { name: '仅绑定用户' }) as HTMLButtonElement).disabled).toBe(true);

    // Agent room for member: both 伙伴 and Agent routes are editable, while 仅绑定用户 stays Owner-only.
    rerender(
      wrap(
        <RoutingConfigPanel
          value={baseValue({ require_bind: false, require_mention: false })}
          onChange={onChange}
          onBrowseDirectory={vi.fn()}
          globalConfig={{}}
          showRequireMention
          inheritsFromKey="slack"
        />,
        { role: 'member' },
      ),
    );

    expect(screen.queryByText('绑定伙伴只有所有者能改')).toBeNull();
    expect((screen.getByRole('radio', { name: '伙伴' }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole('switch', { name: '需要 @提及' }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole('switch', { name: '仅绑定用户' }) as HTMLButtonElement).disabled).toBe(true);

    await userEvent.click(screen.getByRole('button', { name: 'pick:reviewer' }));
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ routing: expect.objectContaining({ agent_name: 'reviewer' }) }),
    );
  });
});

type TestScopeRow = {
  display_name?: string;
  is_admin?: boolean;
  bound_at?: string;
  enabled: boolean;
  show_message_types: string[];
  custom_cwd: string | null;
  require_mention?: boolean | null;
  require_bind?: boolean | null;
  routing: {
    agent_name: string | null;
    model: string | null;
    reasoning_effort: string | null;
    bot_handle: string | null;
  };
  expected_agent_name: string | null;
  expected_bot_handle: string | null;
  bot_available?: boolean;
};

describe('Settings pages end-to-end Bot binding against #5579 contract', () => {
  const agentCatalog = {
    default_agent_name: 'vibey',
    agents: [
      { name: 'vibey', display_name: 'vibey', backend: 'vibey', model: 'claude-sonnet-5-5', reasoning_effort: null },
      { name: 'reviewer', display_name: 'reviewer', backend: 'vibey', model: 'gpt-6-astra', reasoning_effort: null },
    ],
  };

  it('binds a group Agent -> Bot (turning 仅绑定用户 on), updates sentence on toggle, switches Bot -> Agent, and handles 409 reload', async () => {
    let stored: TestScopeRow = {
      enabled: true,
      show_message_types: ['assistant', 'toolcall'],
      custom_cwd: '/tmp/work',
      require_mention: true,
      require_bind: false,
      routing: { agent_name: 'reviewer', model: null, reasoning_effort: null, bot_handle: null },
      expected_agent_name: 'reviewer',
      expected_bot_handle: null,
    };

    const serveSettings = () => {
      api.getSettings.mockResolvedValue({ agent_catalog: agentCatalog, channels: { C1: stored } });
    };
    api.getConfig.mockResolvedValue({
      platform: 'slack',
      platforms: { enabled: ['slack'] },
      slack: { bot_token: 'xoxb-test', require_mention: true },
    });
    api.slackChannels.mockResolvedValue({ ok: true, channels: [{ id: 'C1', name: 'ai-bots' }] });
    serveSettings();

    api.patchScopeSettings.mockImplementation(async (req) => {
      if (req.changes.routing?.bot_handle) {
        stored = {
          ...stored,
          custom_cwd: null,
          require_bind: true,
          routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: req.changes.routing.bot_handle },
          expected_agent_name: null,
          expected_bot_handle: req.changes.routing.bot_handle,
          bot_available: true,
        };
      } else if (req.changes.routing && req.changes.routing.bot_handle === null) {
        stored = {
          ...stored,
          routing: { agent_name: req.changes.routing.agent_name ?? null, model: null, reasoning_effort: null, bot_handle: null },
          expected_agent_name: req.changes.routing.agent_name ?? null,
          expected_bot_handle: null,
        };
        delete stored.bot_available;
      } else if ('require_bind' in req.changes) {
        stored = { ...stored, require_bind: req.changes.require_bind };
      }
      serveSettings();
      return { ok: true, settings: stored };
    });

    render(wrap(<ChannelList isPage />));
    await userEvent.click(await screen.findByText('ai-bots'));

    // Switch Agent -> Bot (阿橙): sends expected_agent_name + expected_bot_handle: null.
    await userEvent.click(screen.getByRole('radio', { name: '伙伴' }));
    await userEvent.click(within(screen.getByRole('listbox')).getByRole('option', { name: /阿橙/ }));

    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(1));
    expect(api.patchScopeSettings).toHaveBeenNthCalledWith(1, {
      platform: 'slack',
      scope: 'channel',
      id: 'C1',
      changes: { routing: { agent_name: null, bot_handle: 'main' } },
      expected_agent_name: 'reviewer',
      expected_bot_handle: null,
    });

    // Server turned 仅绑定用户 on in the same write; note and bound-users sentence (behind ⓘ) appear.
    expect(await screen.findByText('绑定伙伴时已打开，可以关')).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: '说明' }));
    expect(
      screen.getByText(
        '绑定用户在这个群里 @ 阿橙的话，都进它的同一个对话；标为管理员的用户会被当作所有者。对其他人，它知道说话的不是你，帮到什么程度由它判断。请你教它该如何行事。',
      ),
    ).toBeTruthy();
    await userEvent.keyboard('{Escape}');

    // User turns 仅绑定用户 off: note disappears and sentence behind ⓘ switches to 任何人.
    await userEvent.click(screen.getByRole('switch', { name: '仅绑定用户' }));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(2));
    expect(screen.queryByText('绑定伙伴时已打开，可以关')).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: '说明' }));
    expect(
      screen.getByText(
        '这个群里任何人 @ 阿橙的话，都进它的同一个对话；标为管理员的用户会被当作所有者。对其他人，它知道说话的不是你，帮到什么程度由它判断。请你教它该如何行事。',
      ),
    ).toBeTruthy();
    await userEvent.keyboard('{Escape}');

    // 409 conflict: shows the conflict toast and reloads server state (产品经理).
    stored = {
      ...stored,
      require_bind: true,
      routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: 'pm' },
      expected_bot_handle: 'pm',
      bot_available: true,
    };
    serveSettings();
    api.patchScopeSettings.mockRejectedValueOnce(new ApiError('conflict', 409, 'settings_conflict'));
    await userEvent.click(screen.getByRole('radio', { name: 'Agent' }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith('这个群的设置已在别处变更，已重新加载，请再选一次。', 'error'),
    );
    expect(await screen.findByText('需求池整理与优先级')).toBeTruthy();

    // After reload, switching Bot -> Agent sends refreshed expected_bot_handle ('pm').
    await userEvent.click(screen.getByRole('radio', { name: 'Agent' }));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(4));
    expect(api.patchScopeSettings).toHaveBeenNthCalledWith(4, {
      platform: 'slack',
      scope: 'channel',
      id: 'C1',
      changes: { routing: { bot_handle: null } },
      expected_agent_name: null,
      expected_bot_handle: 'pm',
    });
    // Stored show_message_types was untouched through the round trip.
    expect(stored.show_message_types).toEqual(['assistant', 'toolcall']);
  });

  it('shows archived Bot meta on collapsed channel row, never falls back to Agent summary, and clears stale archived badge immediately when replaced', async () => {
    api.getConfig.mockResolvedValue({
      platform: 'slack',
      platforms: { enabled: ['slack'] },
      slack: { bot_token: 'xoxb-test', require_mention: true },
    });
    api.slackChannels.mockResolvedValue({ ok: true, channels: [{ id: 'C9', name: 'archived-room' }] });
    api.getSettings.mockResolvedValue({
      agent_catalog: agentCatalog,
      channels: {
        C9: {
          enabled: true,
          show_message_types: ['assistant'],
          custom_cwd: null,
          require_mention: true,
          require_bind: true,
          routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: 'ledger' },
          expected_agent_name: null,
          expected_bot_handle: 'ledger',
          bot_available: false,
        },
      },
    });

    // Keep PATCH pending so we observe the optimistic state before the save returns.
    let resolvePatch!: (value: unknown) => void;
    api.patchScopeSettings.mockReturnValueOnce(
      new Promise((resolve) => {
        resolvePatch = resolve;
      }),
    );

    render(wrap(<ChannelList isPage />));
    expect(await screen.findByText('ledger（已归档）')).toBeTruthy();
    expect(screen.queryByText(/vibey/)).toBeNull();

    // Expand and replace the archived Bot with an active Bot (产品经理).
    await userEvent.click(screen.getByText('archived-room'));
    expect(screen.getByText('已归档')).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: 'ledger已归档' }));
    await userEvent.click(within(screen.getByRole('listbox')).getByRole('option', { name: /产品经理/ }));

    // Even before the save resolves, the replacement Bot is no longer drawn as archived.
    expect(screen.queryByText('已归档')).toBeNull();
    expect(screen.queryByText('这个伙伴已归档，这里的消息不会送达。换一个伙伴，或改回 Agent。')).toBeNull();
    expect(screen.getByText('需求池整理与优先级')).toBeTruthy();

    resolvePatch({
      ok: true,
      settings: {
        enabled: true,
        show_message_types: ['assistant'],
        custom_cwd: null,
        require_mention: true,
        require_bind: true,
        routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: 'pm' },
        expected_agent_name: null,
        expected_bot_handle: 'pm',
        bot_available: true,
      },
    });
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(1));
  });

  it('binds a DM user to a Bot with no 仅绑定用户 switch, shows admin DM sentence, and handles 409 conflict', async () => {
    let storedUser: TestScopeRow = {
      display_name: 'Alex Liu',
      is_admin: true,
      bound_at: '',
      enabled: true,
      show_message_types: ['assistant'],
      custom_cwd: null,
      routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: null },
      expected_agent_name: null,
      expected_bot_handle: null,
    };
    const serveUsers = () => {
      api.getUsers.mockImplementation(async (platform) => ({
        ok: true,
        users: platform === 'lark' ? { ou_alex: storedUser } : {},
      }));
    };
    api.getConfig.mockResolvedValue({ platform: 'lark', platforms: { enabled: ['lark'] } });
    api.getSettings.mockResolvedValue({ agent_catalog: agentCatalog });
    serveUsers();

    api.patchScopeSettings.mockImplementation(async (req) => {
      storedUser = {
        ...storedUser,
        routing: {
          agent_name: req.changes.routing?.agent_name ?? null,
          model: null,
          reasoning_effort: null,
          bot_handle: req.changes.routing?.bot_handle ?? null,
        },
        expected_agent_name: req.changes.routing?.agent_name ?? null,
        expected_bot_handle: req.changes.routing?.bot_handle ?? null,
        ...(req.changes.routing?.bot_handle ? { bot_available: true } : {}),
      };
      serveUsers();
      return { ok: true, settings: storedUser };
    });

    render(wrap(<UserList />));
    await userEvent.click(await screen.findByText('Alex Liu'));

    await userEvent.click(screen.getByRole('radio', { name: '伙伴' }));
    await userEvent.click(within(screen.getByRole('listbox')).getByRole('option', { name: /阿橙/ }));

    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(1));
    expect(api.patchScopeSettings).toHaveBeenNthCalledWith(1, {
      platform: 'lark',
      scope: 'user',
      id: 'ou_alex',
      changes: { routing: { bot_handle: 'main' } },
      expected_agent_name: null,
      expected_bot_handle: null,
    });

    await userEvent.click(await screen.findByRole('button', { name: '说明' }));
    expect(screen.getByText('Alex Liu 的私聊会进阿橙的同一个对话；这位管理员会被当作所有者。')).toBeTruthy();
    await userEvent.keyboard('{Escape}');
    expect(screen.queryByText('仅绑定用户')).toBeNull();
    expect(screen.queryByText('绑定伙伴时已打开，可以关')).toBeNull();

    // 409 conflict on DM user shows the DM conflict toast and reloads.
    api.patchScopeSettings.mockRejectedValueOnce(new ApiError('conflict', 409, 'settings_conflict'));
    await userEvent.click(screen.getByRole('radio', { name: 'Agent' }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith('这位用户的设置已在别处变更，已重新加载，请再选一次。', 'error'),
    );
  });

  it('binds a Telegram topic to a Bot with topic-specific sentence and topic 409 conflict toast', async () => {
    const channelRow = {
      enabled: true,
      show_message_types: ['assistant'],
      custom_cwd: null,
      require_mention: true,
      require_bind: false,
      routing: { agent_name: 'vibey', model: null, reasoning_effort: null, bot_handle: null },
      expected_agent_name: 'vibey',
      expected_bot_handle: null,
    };
    let topicRow: TestScopeRow | null = null;
    const serveTelegram = () => {
      api.getSettings.mockResolvedValue({
        agent_catalog: agentCatalog,
        channels: { '-1001': channelRow },
        threads: topicRow ? { '-1001': { '57': topicRow } } : {},
      });
    };
    api.getConfig.mockResolvedValue({
      platform: 'telegram',
      platforms: { enabled: ['telegram'] },
      telegram: { bot_token: 'bot-test', require_mention: true },
    });
    api.telegramChats.mockResolvedValue({
      ok: true,
      channels: [{ id: '-1001', name: '研发论坛', supports_topics: true, topics: [{ id: '57', name: '竞品' }] }],
    });
    serveTelegram();

    api.patchScopeSettings.mockImplementation(async (req) => {
      const current = topicRow ?? { ...channelRow };
      if (req.changes.routing?.bot_handle) {
        topicRow = {
          ...current,
          custom_cwd: null,
          require_bind: true,
          routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: req.changes.routing.bot_handle },
          expected_agent_name: null,
          expected_bot_handle: req.changes.routing.bot_handle,
          bot_available: true,
        };
      } else {
        topicRow = { ...current };
      }
      serveTelegram();
      return { ok: true, settings: topicRow };
    });

    render(wrap(<ChannelList isPage />));
    await userEvent.click(await screen.findByText('研发论坛'));
    await userEvent.click(await screen.findByText('单独配置'));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(1));

    // Topic editor is the second radiogroup (group editor is first).
    const botRadios = await waitFor(() => {
      const radios = screen.getAllByRole('radio', { name: '伙伴' });
      expect(radios).toHaveLength(2);
      return radios;
    });
    await userEvent.click(botRadios[1]);
    await userEvent.click(within(screen.getByRole('listbox')).getByRole('option', { name: /市场研究员/ }));

    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(2));
    expect(api.patchScopeSettings).toHaveBeenNthCalledWith(2, {
      platform: 'telegram',
      scope: 'thread',
      id: '-1001',
      thread_id: '57',
      changes: { routing: { agent_name: null, bot_handle: 'research' } },
      expected_agent_name: 'vibey',
      expected_bot_handle: null,
    });
    expect(await screen.findByText('绑定伙伴时已打开，可以关')).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: '说明' }));
    expect(
      screen.getByText(
        '绑定用户在这个 Telegram 话题里 @ 市场研究员的话，都进它的同一个对话；标为管理员的用户会被当作所有者。对其他人，它知道说话的不是你，帮到什么程度由它判断。请你教它该如何行事。',
      ),
    ).toBeTruthy();
    await userEvent.keyboard('{Escape}');

    // 409 conflict on topic shows topic conflict toast.
    api.patchScopeSettings.mockRejectedValueOnce(new ApiError('conflict', 409, 'settings_conflict'));
    await userEvent.click(screen.getAllByRole('radio', { name: 'Agent' })[1]);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith('这个 Telegram 话题的设置已在别处变更，已重新加载，请再选一次。', 'error'),
    );
  });

  it('sends default_bot_on_enable for both Owner and Member when enabling a new group and explains require_bind lock for Member', async () => {
    api.getConfig.mockResolvedValue({
      platform: 'slack',
      platforms: { enabled: ['slack'] },
      slack: { bot_token: 'xoxb-test', require_mention: true, require_bind: false },
    });
    api.slackChannels.mockResolvedValue({ ok: true, channels: [{ id: 'C_NEW', name: 'new-room' }] });
    api.getSettings.mockResolvedValue({ agent_catalog: agentCatalog, channels: {} });

    api.patchScopeSettings.mockResolvedValueOnce({
      ok: true,
      settings: {
        enabled: true,
        show_message_types: ['assistant'],
        custom_cwd: null,
        require_mention: true,
        require_bind: true,
        routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: 'main' },
        expected_agent_name: null,
        expected_bot_handle: 'main',
        bot_available: true,
      },
    });

    const { unmount } = render(wrap(<ChannelList isPage />, { role: 'owner' }));
    const row = (await screen.findByText('new-room')).closest('.rounded-xl') as HTMLElement;
    await userEvent.click(within(row).getAllByRole('switch')[0]);

    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(1));
    expect(api.patchScopeSettings).toHaveBeenNthCalledWith(1, {
      platform: 'slack',
      scope: 'channel',
      id: 'C_NEW',
      default_bot_on_enable: true,
      changes: { enabled: true, require_mention: true, require_bind: false },
    });

    // Room opens with main Bot + 仅绑定用户 ON + note.
    expect(await screen.findByText('绑定伙伴时已打开，可以关')).toBeTruthy();
    expect(screen.getByRole('radio', { name: '伙伴' }).getAttribute('aria-checked')).toBe('true');
    expect(screen.getByText('模型和工作目录跟随伙伴')).toBeTruthy();

    unmount();

    // Member enabling a new group also sends default_bot_on_enable (main Bot + 仅绑定用户 tightened on server).
    api.patchScopeSettings.mockClear();
    api.patchScopeSettings.mockResolvedValueOnce({
      ok: true,
      settings: {
        enabled: true,
        show_message_types: ['assistant'],
        custom_cwd: null,
        require_mention: true,
        require_bind: true,
        routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: 'main' },
        expected_agent_name: null,
        expected_bot_handle: 'main',
        bot_available: true,
      },
    });

    render(wrap(<ChannelList isPage />, { role: 'member' }));
    const memberRow = (await screen.findByText('new-room')).closest('.rounded-xl') as HTMLElement;
    await userEvent.click(within(memberRow).getAllByRole('switch')[0]);

    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(1));
    expect(api.patchScopeSettings).toHaveBeenNthCalledWith(1, {
      platform: 'slack',
      scope: 'channel',
      id: 'C_NEW',
      default_bot_on_enable: true,
      changes: { enabled: true, require_mention: true },
    });
    // Member sees why 仅绑定用户 is locked (Owner-only) and never the Owner's "can turn off" note.
    expect(await screen.findByText('只有所有者能改')).toBeTruthy();
    expect(screen.queryByText('绑定伙伴时已打开，可以关')).toBeNull();
  });

  it('sends default_bot_on_enable for both Owner and Member when enabling a disabled Telegram topic', async () => {
    const channelRow = {
      enabled: true,
      show_message_types: ['assistant'],
      custom_cwd: null,
      require_mention: true,
      require_bind: false,
      routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: null },
      expected_agent_name: null,
      expected_bot_handle: null,
    };
    const disabledTopic = { ...channelRow, enabled: false };

    api.getConfig.mockResolvedValue({
      platform: 'telegram',
      platforms: { enabled: ['telegram'] },
      telegram: { bot_token: 'bot-test', require_mention: true },
    });
    api.telegramChats.mockResolvedValue({
      ok: true,
      channels: [{ id: '-1001', name: '研发论坛', supports_topics: true, topics: [{ id: '57', name: '竞品' }] }],
    });
    api.getSettings.mockResolvedValue({
      agent_catalog: agentCatalog,
      channels: { '-1001': channelRow },
      threads: { '-1001': { '57': disabledTopic } },
    });

    api.patchScopeSettings.mockResolvedValueOnce({
      ok: true,
      settings: {
        ...disabledTopic,
        enabled: true,
        require_bind: true,
        routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: 'main' },
        expected_bot_handle: 'main',
        bot_available: true,
      },
    });

    const { unmount } = render(wrap(<ChannelList isPage />, { role: 'owner' }));
    await userEvent.click(await screen.findByText('研发论坛'));
    const topicTitle = await screen.findByText('竞品');
    const topicCard = topicTitle.closest('.rounded-lg') as HTMLElement;
    await userEvent.click(within(topicCard).getByRole('switch'));

    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(1));
    expect(api.patchScopeSettings).toHaveBeenNthCalledWith(1, {
      platform: 'telegram',
      scope: 'thread',
      id: '-1001',
      thread_id: '57',
      default_bot_on_enable: true,
      changes: { enabled: true },
    });
    expect(await screen.findByText('绑定伙伴时已打开，可以关')).toBeTruthy();

    unmount();

    // Member enabling a disabled Telegram topic also sends default_bot_on_enable.
    api.patchScopeSettings.mockClear();
    api.patchScopeSettings.mockResolvedValueOnce({
      ok: true,
      settings: {
        ...disabledTopic,
        enabled: true,
        require_bind: true,
        routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: 'main' },
        expected_bot_handle: 'main',
        bot_available: true,
      },
    });

    render(wrap(<ChannelList isPage />, { role: 'member' }));
    await userEvent.click(await screen.findByText('研发论坛'));
    const memberTopicCard = (await screen.findByText('竞品')).closest('.rounded-lg') as HTMLElement;
    await userEvent.click(within(memberTopicCard).getByRole('switch'));

    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(1));
    expect(api.patchScopeSettings).toHaveBeenNthCalledWith(1, {
      platform: 'telegram',
      scope: 'thread',
      id: '-1001',
      thread_id: '57',
      default_bot_on_enable: true,
      changes: { enabled: true },
    });
  });

  it('shows the bind-code main-Bot sentence once on BindCodeCard for Owners when a usable main Bot exists (incl. reusable codes) and hides it otherwise', async () => {
    api.getConfig.mockResolvedValue({ platform: 'lark', platforms: { enabled: ['lark'] } });
    api.getSettings.mockResolvedValue({ agent_catalog: agentCatalog });
    api.getUsers.mockResolvedValue({ ok: true, users: {} });
    api.getBindCodes.mockResolvedValue({
      ok: true,
      bind_codes: [
        {
          code: 'REUSE-77',
          type: 'expiring',
          created_at: '2026-12-16T00:00:00Z',
          expires_at: '2026-12-20T00:00:00Z',
          is_active: true,
          used_by: [],
        },
      ],
    });

    const { rerender, unmount } = render(wrap(<UserList />, { role: 'owner' }));
    expect(
      await screen.findByText(
        '生成一个一次性绑定码，让用户从 Slack/Discord/Telegram 等平台私信机器人发送该码。用这个码绑定的人，私聊会进阿橙的同一个对话。',
      ),
    ).toBeTruthy();

    // English copy matches exact specification.
    await testI18n.changeLanguage('en');
    rerender(wrap(<UserList />, { role: 'owner' }));
    expect(
      screen.getByText(
        "Generate a one-time code. They DM your bot the code from Slack/Discord/Telegram/etc. A person who binds with this code has their DM go into 阿橙's one conversation.",
      ),
    ).toBeTruthy();

    // Hidden when there is no main Bot: shows only the shipped first sentence.
    await testI18n.changeLanguage('zh');
    rerender(wrap(<UserList />, { role: 'owner', bots: [pmBot] }));
    expect(
      screen.getByText('生成一个一次性绑定码，让用户从 Slack/Discord/Telegram 等平台私信机器人发送该码。'),
    ).toBeTruthy();
    expect(screen.queryByText(/私聊会进.*的同一个对话/)).toBeNull();

    // Hidden when the main Bot is marked unavailable.
    rerender(wrap(<UserList />, { role: 'owner', bots: activeBots, mainBotUnavailable: 'main_session_archived' }));
    expect(
      screen.getByText('生成一个一次性绑定码，让用户从 Slack/Discord/Telegram 等平台私信机器人发送该码。'),
    ).toBeTruthy();
    expect(screen.queryByText(/私聊会进.*的同一个对话/)).toBeNull();

    unmount();

    // Member does not see the Owner-only BindCodeCard or the sentence.
    render(wrap(<UserList />, { role: 'member' }));
    await waitFor(() => expect(api.getConfig).toHaveBeenCalled());
    expect(screen.queryByText(/私聊会进.*的同一个对话/)).toBeNull();
  });
});
