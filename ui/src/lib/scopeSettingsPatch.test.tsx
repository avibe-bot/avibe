// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  CHANNEL_SCOPE_FIELDS,
  scopeSettingsChange,
  USER_SCOPE_FIELDS,
  type ScopeSettingsSnapshot,
} from './scopeSettingsPatch';
import { RoutingConfigPanel, type RoutingConfigValue } from '../components/shared/RoutingConfigPanel';

vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities: { is_instance_owner: true, can_manage_instance: true, can_manage_access_members: true } }),
}));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('../components/workbench/AgentRoutePicker', () => ({
  AgentRoutePicker: ({ onChange }: { onChange: (patch: Record<string, string | null>) => void }) => (
    <>
      <button type="button" onClick={() => onChange({ agent_name: 'reviewer', model: null, reasoning_effort: null })}>
        pick:reviewer
      </button>
      <button type="button" onClick={() => onChange({ agent_name: null, model: null, reasoning_effort: null })}>
        pick:default
      </button>
    </>
  ),
}));

afterEach(cleanup);

type ScopeRow = ScopeSettingsSnapshot & {
  enabled: boolean;
  display_name?: string;
  show_message_types: string[];
  custom_cwd: string | null;
  require_mention?: boolean | null;
  require_bind?: boolean | null;
};

const makeRow = (overrides: Partial<ScopeRow> = {}): ScopeRow => ({
  enabled: true,
  show_message_types: ['assistant'],
  custom_cwd: null,
  require_mention: null,
  require_bind: null,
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
  expected_agent_name: null,
  expected_bot_handle: null,
  ...overrides,
});

describe('scopeSettingsChange', () => {
  it('keeps Agent -> Agent diffs unchanged while echoing expected_bot_handle: null', () => {
    const base = makeRow({
      routing: { agent_name: 'vibey', model: null, reasoning_effort: null, bot_handle: null },
      expected_agent_name: 'vibey',
      expected_bot_handle: null,
    });
    const next = { ...base, routing: { ...base.routing, agent_name: 'reviewer' } };

    expect(scopeSettingsChange(base, next, CHANNEL_SCOPE_FIELDS)).toEqual({
      changes: { routing: { agent_name: 'reviewer' } },
      expected_agent_name: 'vibey',
      expected_bot_handle: null,
    });
  });

  it('omits routing and concurrency tokens when editing non-routing fields on a Bot-bound scope', () => {
    const botChannel = makeRow({
      require_bind: true,
      routing: { agent_name: null, model: null, bot_handle: 'main' },
      expected_agent_name: null,
      expected_bot_handle: 'main',
      bot_available: true,
    });

    expect(
      scopeSettingsChange(botChannel, { ...botChannel, require_bind: false }, CHANNEL_SCOPE_FIELDS),
    ).toEqual({
      changes: { require_bind: false },
    });

    const botUser = makeRow({
      display_name: 'Pat',
      routing: { agent_name: null, model: null, bot_handle: 'main' },
      expected_agent_name: null,
      expected_bot_handle: 'main',
      bot_available: false,
    });

    expect(
      scopeSettingsChange(
        botUser,
        { ...botUser, show_message_types: ['assistant', 'toolcall'] },
        USER_SCOPE_FIELDS,
      ),
    ).toEqual({
      changes: { show_message_types: ['assistant', 'toolcall'] },
    });
  });

  it('carries expected_bot_handle alongside expected_agent_name when switching Bot -> Agent', () => {
    const botRow = makeRow({
      routing: { agent_name: null, model: null, bot_handle: 'main' },
      expected_agent_name: null,
      expected_bot_handle: 'main',
      bot_available: true,
    });

    // Clearing bot_handle while picking an Agent (the real RoutingConfigPanel path).
    expect(
      scopeSettingsChange(
        botRow,
        { ...botRow, routing: { ...botRow.routing, agent_name: 'reviewer', bot_handle: null } },
        CHANNEL_SCOPE_FIELDS,
      ),
    ).toEqual({
      changes: { routing: { agent_name: 'reviewer', bot_handle: null } },
      expected_agent_name: null,
      expected_bot_handle: 'main',
    });

    // Setting agent_name without manually clearing bot_handle still echoes expected_bot_handle.
    expect(
      scopeSettingsChange(
        botRow,
        { ...botRow, routing: { ...botRow.routing, agent_name: 'reviewer' } },
        USER_SCOPE_FIELDS,
      ),
    ).toEqual({
      changes: { routing: { agent_name: 'reviewer' } },
      expected_agent_name: null,
      expected_bot_handle: 'main',
    });

    // Clearing bot_handle back to the default Agent (agent_name stays null).
    expect(
      scopeSettingsChange(
        botRow,
        { ...botRow, routing: { ...botRow.routing, bot_handle: null } },
        CHANNEL_SCOPE_FIELDS,
      ),
    ).toEqual({
      changes: { routing: { bot_handle: null } },
      expected_agent_name: null,
      expected_bot_handle: 'main',
    });
  });

  it('preserves a stale expected_bot_handle from the loaded snapshot instead of overwriting it', () => {
    const staleBotRow = makeRow({
      routing: { agent_name: null, model: null, bot_handle: 'older' },
      expected_agent_name: null,
      expected_bot_handle: 'older',
    });
    const next = { ...staleBotRow, routing: { ...staleBotRow.routing, agent_name: 'reviewer', bot_handle: null } };
    expect(scopeSettingsChange(staleBotRow, next, CHANNEL_SCOPE_FIELDS)).toEqual({
      changes: { routing: { agent_name: 'reviewer', bot_handle: null } },
      expected_agent_name: null,
      expected_bot_handle: 'older',
    });

    // Falls back to top-level expected_bot_handle when routing omits bot_handle.
    const snapshotOnlyBot = {
      enabled: true,
      show_message_types: ['assistant'],
      custom_cwd: null,
      routing: { agent_name: null },
      expected_agent_name: null,
      expected_bot_handle: 'main',
    };
    expect(
      scopeSettingsChange(
        snapshotOnlyBot,
        { ...snapshotOnlyBot, routing: { agent_name: 'reviewer' } },
        CHANNEL_SCOPE_FIELDS,
      ),
    ).toEqual({
      changes: { routing: { agent_name: 'reviewer' } },
      expected_agent_name: null,
      expected_bot_handle: 'main',
    });
  });
});

describe('RoutingConfigPanel Bot-route switch-back', () => {
  it('clears bot_handle when switching back to Agent, keeps routing untouched on non-routing edits, and lets Agent picks update routing', async () => {
    const onChange = vi.fn();
    const botValue: RoutingConfigValue = {
      custom_cwd: '',
      show_message_types: ['assistant'],
      require_mention: false,
      require_bind: true,
      routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: 'main' },
    };

    const { rerender } = render(
      <RoutingConfigPanel
        value={botValue}
        onChange={onChange}
        onBrowseDirectory={vi.fn()}
        globalConfig={{}}
        showRequireMention
        inheritsFromKey="slack"
      />,
    );

    // Bot routes hide Agent-only message-type chips while keeping non-routing toggles routing-free.
    expect(screen.queryByRole('button', { name: 'channelList.messageType.toolcall' })).toBeNull();
    await userEvent.click(screen.getByRole('switch', { name: 'channelList.requireBind' }));
    expect(onChange).toHaveBeenLastCalledWith({ require_bind: false });

    // Switching the target from Bot to Agent clears bot_handle back to the default Agent.
    await userEvent.click(screen.getByRole('radio', { name: 'channelList.bindTargetAgent' }));
    expect(onChange).toHaveBeenLastCalledWith({
      routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: null },
    });

    // Once on the Agent side, picking an Agent or Default works normally and shows message-type chips.
    rerender(
      <RoutingConfigPanel
        value={{ ...botValue, routing: { ...botValue.routing, bot_handle: null } }}
        onChange={onChange}
        onBrowseDirectory={vi.fn()}
        globalConfig={{}}
        showRequireMention
        inheritsFromKey="slack"
      />,
    );
    await userEvent.click(screen.getByRole('button', { name: 'channelList.messageType.toolcall' }));
    expect(onChange).toHaveBeenLastCalledWith({ show_message_types: ['assistant', 'toolcall'] });

    await userEvent.click(screen.getByRole('button', { name: 'pick:reviewer' }));
    expect(onChange).toHaveBeenLastCalledWith({
      routing: { agent_name: 'reviewer', model: null, reasoning_effort: null, bot_handle: null },
    });

    await userEvent.click(screen.getByRole('button', { name: 'pick:default' }));
    expect(onChange).toHaveBeenLastCalledWith({
      routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: null },
    });
  });
});
