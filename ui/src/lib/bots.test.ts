import { describe, expect, it } from 'vitest';

import { botsInFixedOrder, conversationDetails, liveBotAgentNames, parseBot, parseMainBotUnavailable } from './bots';

// What a Bot's conversation shows besides what the Bot says (docs/plans/bots.md D5):
// "Hide details" (per Bot, on by default) and the Settings switch "Show Agent
// Activity" together decide it.
describe('conversationDetails', () => {
  it.each([
    // hide details, Settings switch → execution process, Harness messages, background tasks
    [true, true, { executionProcess: false, harnessMessages: false, backgroundTasks: false }],
    [true, false, { executionProcess: false, harnessMessages: false, backgroundTasks: false }],
    [false, true, { executionProcess: true, harnessMessages: true, backgroundTasks: true }],
    [false, false, { executionProcess: false, harnessMessages: true, backgroundTasks: true }],
  ])('hide details %s with the Settings switch %s', (hideDetails, showAgentActivity, shown) => {
    expect(conversationDetails(hideDetails, showAgentActivity)).toEqual(shown);
  });
});

describe('parseBot', () => {
  it('keeps when a Bot was added, which gives its face a place that never moves', () => {
    const read = (handle: string, created_at: string) => parseBot({ handle, created_at })!;
    const bots = [read('money', '2026-12-17T00:00:00Z'), read('product', '2026-11-08T00:00:00Z'), { ...read('main', '2026-12-20T00:00:00Z'), builtin: true }];
    expect(botsInFixedOrder(bots).map((bot) => bot.handle)).toEqual(['main', 'product', 'money']);
  });

  it('reads "Hide details" as on unless the server says it is off', () => {
    const payload = { handle: 'cso', display_name: 'CSO', avatar: null, role: '', builtin: false };

    // A server from before the switch existed sends no field.
    expect(parseBot(payload)?.hide_details).toBe(true);
    expect(parseBot({ ...payload, hide_details: true })?.hide_details).toBe(true);
    expect(parseBot({ ...payload, hide_details: false })?.hide_details).toBe(false);
  });

  it('parses the smaller non-owner roster row without fabricating agent_name or leaking management defaults', () => {
    const parsed = parseBot({
      handle: 'cso',
      display_name: 'Security Lead',
      avatar: { kind: 'emoji', emoji: '🛡️', hue: 200 },
      session_id: 'ses_cso',
      builtin: false,
      agent_status: 'running',
    });
    expect(parsed).toEqual({
      handle: 'cso',
      display_name: 'Security Lead',
      avatar: { kind: 'emoji', emoji: '🛡️', hue: 200 },
      role: '',
      agent_name: '',
      session_id: 'ses_cso',
      builtin: false,
      hide_details: true,
      agent_status: 'running',
    });
  });

  it('parses optional Contacts fields when present and keeps missing fields undefined', () => {
    const older = parseBot({
      handle: 'pm',
      display_name: 'Product Manager',
      avatar: null,
      role: 'Keeps the backlog in order',
      agent_name: 'pm',
      session_id: 'ses_pm',
      builtin: false,
    });
    expect(older).not.toBeNull();
    expect('line' in older!).toBe(false);
    expect('line_set_at' in older!).toBe(false);
    expect('last_turn_failed' in older!).toBe(false);
    expect('last_turn_error' in older!).toBe(false);
    expect('rooms' in older!).toBe(false);

    const enriched = parseBot({
      handle: 'pm',
      display_name: 'Product Manager',
      avatar: null,
      role: 'Keeps the backlog in order',
      agent_name: 'pm',
      session_id: 'ses_pm',
      builtin: false,
      line: 'Reviewing the release checklist',
      line_set_at: '2026-12-24T04:00:00Z',
      last_turn_failed: true,
      last_turn_error: { text: 'Upstream timed out', at: '2026-12-24T07:55:00Z' },
      rooms: { groups: 2, direct: 1 },
    });
    expect(enriched?.line).toBe('Reviewing the release checklist');
    expect(enriched?.line_set_at).toBe('2026-12-24T04:00:00Z');
    expect(enriched?.last_turn_failed).toBe(true);
    expect(enriched?.last_turn_error).toEqual({ text: 'Upstream timed out', at: '2026-12-24T07:55:00Z' });
    expect(enriched?.rooms).toEqual({ groups: 2, direct: 1 });
  });
});

describe('liveBotAgentNames', () => {
  it('returns null when management is off or roster rows omit agent_name so pickers fall back to agent.bot', () => {
    expect(liveBotAgentNames({ bots: [{ agent_name: 'cso' }], listed: true, canManage: false })).toBeNull();
    expect(liveBotAgentNames({ bots: [{ agent_name: '' }], listed: true, canManage: true })).toBeNull();
    expect(liveBotAgentNames({ bots: [{ agent_name: 'cso' }], listed: true, canManage: true })).toEqual(new Set(['cso']));
  });
});

describe('parseMainBotUnavailable', () => {
  it('accepts only the three closed main-Bot unavailable codes', () => {
    expect(parseMainBotUnavailable('builtin_agent_unavailable')).toBe('builtin_agent_unavailable');
    expect(parseMainBotUnavailable('main_session_archived')).toBe('main_session_archived');
    expect(parseMainBotUnavailable('main_session_invalid')).toBe('main_session_invalid');
    expect(parseMainBotUnavailable('unknown_code')).toBeNull();
    expect(parseMainBotUnavailable('')).toBeNull();
    expect(parseMainBotUnavailable(null)).toBeNull();
    expect(parseMainBotUnavailable(undefined)).toBeNull();
  });
});
