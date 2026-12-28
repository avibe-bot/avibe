import { describe, expect, it } from 'vitest';

import { groupHarnessRuns } from './harnessGroups';
import {
  findFoldedNoticeId,
  groupNoticeRuns,
  isFoldableNoticeRow,
  stableNoticeGroupKeys,
  type GroupedTranscriptItem,
} from './noticeGroups';

type Row = {
  id: string;
  type: string;
  author: string;
  author_name?: string | null;
  source?: string | null;
  content?: unknown;
  metadata?: Record<string, unknown> | null;
};

const notice = (id: string, extra: Partial<Row> = {}): Row => ({
  id,
  type: 'notify',
  author: 'agent',
  source: 'agent',
  ...extra,
});
const failure = (id: string): Row =>
  notice(id, { metadata: { event: 'backend_failure', failure_id: `turn:${id}`, turn_id: id } });
const legacyError = (id: string): Row => ({ id, type: 'error', author: 'agent', source: 'agent' });
const user = (id: string): Row => ({ id, type: 'user', author: 'user', source: 'user' });
const reply = (id: string): Row => ({ id, type: 'result', author: 'agent', source: 'agent' });
const harness = (id: string): Row => ({ id, type: 'harness', author: 'harness', source: 'harness' });
const resetNotice = (id: string): Row =>
  notice(id, { author: 'system', source: 'system', metadata: { event: 'conversation_reset' } });
const profileChangedNotice = (id: string): Row =>
  notice(id, { author: 'system', source: 'system', metadata: { event: 'bot_profile_changed' } });
const healthRequestNotice = (id: string): Row =>
  notice(id, {
    author: 'harness',
    source: 'harness',
    metadata: {
      mobile_request: {
        id: 'mreq_0123456789abcdef0123456789abcdef',
        operation: 'health.connect',
        state: 'queued',
        created_at: '2026-12-07T00:00:00Z',
        expires_at: '2026-12-07T00:10:00Z',
        requires_user: true,
        metrics: ['steps'],
      },
    },
  });

const shape = (items: GroupedTranscriptItem<Row>[]) =>
  items.map((item) => {
    if (item.kind === 'message') return item.message.id;
    if (item.kind === 'harnessGroup') return { harness: item.members.map(({ message }) => message.id) };
    return { notices: item.members.map(({ message }) => message.id) };
  });

const runGroup = (
  messages: Row[],
  {
    hasOlder = true,
    hideHarness = false,
    enabled = true,
    beforeActivity,
    afterActivity,
  }: {
    hasOlder?: boolean;
    hideHarness?: boolean;
    enabled?: boolean;
    beforeActivity?: string[];
    afterActivity?: string[];
  } = {},
) => {
  const before = beforeActivity ? new Set(beforeActivity) : undefined;
  const after = afterActivity ? new Set(afterActivity) : undefined;
  return groupNoticeRuns(groupHarnessRuns(messages, { hasOlder, hideHarness }), {
    enabled,
    hasBeforeActivity: before ? (id) => before.has(id) : undefined,
    hasAfterActivity: after ? (id) => after.has(id) : undefined,
  });
};

describe('isFoldableNoticeRow', () => {
  it('accepts notify status pills and legacy error rows regardless of text/metadata', () => {
    expect(isFoldableNoticeRow(failure('n1'))).toBe(true);
    expect(isFoldableNoticeRow(notice('n2', { author: 'system' }))).toBe(true);
    expect(isFoldableNoticeRow(legacyError('e1'))).toBe(true);
  });

  it('excludes conversation-reset dividers, partner profile-change lines, mobile health requests, and agent-rendered notices', () => {
    expect(isFoldableNoticeRow(resetNotice('r1'))).toBe(false);
    expect(isFoldableNoticeRow(profileChangedNotice('p1'))).toBe(false);
    expect(isFoldableNoticeRow(healthRequestNotice('h1'))).toBe(false);
    expect(
      isFoldableNoticeRow(notice('cu1', { metadata: { event: 'computer_script_notify' } })),
    ).toBe(false);
  });

  it('keeps a failed turn notice visible (unfolded) when followed by a bot_profile_changed line', () => {
    const items = runGroup([user('u1'), failure('f1'), profileChangedNotice('p1')]);
    expect(shape(items)).toEqual(['u1', 'f1', 'p1']);
  });
});

describe('groupNoticeRuns', () => {
  it('folds runs of two or more consecutive notices and leaves single notices untouched', () => {
    const messages = [
      user('u1'),
      failure('n1'),
      reply('r1'),
      failure('n2'),
      notice('n3'),
      reply('r2'),
      failure('n4'),
      failure('n5'),
      legacyError('n6'),
    ];

    const items = runGroup(messages);

    expect(shape(items)).toEqual([
      'u1',
      'n1',
      'r1',
      { notices: ['n2', 'n3'] },
      'r2',
      { notices: ['n4', 'n5', 'n6'] },
    ]);
    // Original message indexes survive grouping so Retry/Reset eligibility keeps working.
    expect(items[3]).toMatchObject({ members: [{ index: 3 }, { index: 4 }] });
    expect(items[5]).toMatchObject({ members: [{ index: 6 }, { index: 7 }, { index: 8 }] });
  });

  it.each<[string, Row]>([
    ['a user message', user('x')],
    ['an Agent reply', reply('x')],
    ['mid-Turn Agent output', { id: 'x', type: 'output', author: 'agent', source: 'agent' }],
    ['muted interim narration', { id: 'x', type: 'interim', author: 'agent', source: 'agent' }],
    ['a visible Harness row', harness('x')],
    ['an annotation card', { id: 'x', type: 'annotation', author: 'harness', source: 'harness', content: { annotation: { direction: 'user' } } }],
    ['a conversation-reset divider', resetNotice('x')],
    ['a mobile health-request card', healthRequestNotice('x')],
  ])('breaks a run at %s', (_label, breaker) => {
    const items = runGroup([failure('n1'), failure('n2'), breaker, failure('n3'), failure('n4')]);

    expect(shape(items)).toEqual([{ notices: ['n1', 'n2'] }, 'x', { notices: ['n3', 'n4'] }]);
  });

  it('breaks a run when a visible Activity chip sits between two notices', () => {
    const messages = [failure('n1'), failure('n2'), failure('n3'), failure('n4')];

    // Activity anchored before n3 sits between n2 and n3.
    expect(shape(runGroup(messages, { beforeActivity: ['n3'] }))).toEqual([
      { notices: ['n1', 'n2'] },
      { notices: ['n3', 'n4'] },
    ]);
    // Activity anchored after n2 also sits between n2 and n3.
    expect(shape(runGroup(messages, { afterActivity: ['n2'] }))).toEqual([
      { notices: ['n1', 'n2'] },
      { notices: ['n3', 'n4'] },
    ]);
    // Activity before the first notice or after the last does not separate members.
    expect(shape(runGroup(messages, { beforeActivity: ['n1'], afterActivity: ['n4'] }))).toEqual([
      { notices: ['n1', 'n2', 'n3', 'n4'] },
    ]);
  });

  // A Retry press's input draws nothing unless an Activity chip hangs on it, so it does not split
  // failure, Retry, failure into separate pills.
  it('folds across a Retry input with no Activity chip, and breaks at one that has a chip', () => {
    const retry: Row = { id: 'rt', type: 'harness', author: 'harness', source: 'harness', author_name: 'retry' };
    const messages = [failure('n1'), retry, failure('n2')];

    expect(shape(runGroup(messages))).toEqual([{ notices: ['n1', 'n2'] }]);
    expect(shape(runGroup(messages, { afterActivity: ['rt'] }))).toEqual(['n1', 'rt', 'n2']);
  });

  it('folds across hidden Harness rows when Harness details are hidden', () => {
    const messages = [failure('n1'), harness('h1'), failure('n2')];

    expect(shape(runGroup(messages, { hideHarness: false }))).toEqual(['n1', 'h1', 'n2']);
    expect(shape(runGroup(messages, { hideHarness: true }))).toEqual([{ notices: ['n1', 'n2'] }]);
  });

  it('grows a run when a new notice joins the end', () => {
    const before = runGroup([user('u1'), failure('n1'), failure('n2')]);
    const after = runGroup([user('u1'), failure('n1'), failure('n2'), notice('n3')]);

    expect(shape(before)).toEqual(['u1', { notices: ['n1', 'n2'] }]);
    expect(shape(after)).toEqual(['u1', { notices: ['n1', 'n2', 'n3'] }]);
  });

  it('leaves every notice ungrouped when disabled (e.g. Workspace Notices feed)', () => {
    const items = runGroup([failure('n1'), failure('n2'), failure('n3')], { enabled: false });

    expect(shape(items)).toEqual(['n1', 'n2', 'n3']);
  });
});

describe('stableNoticeGroupKeys', () => {
  const keysFor = (messages: Row[], previous: ReadonlyMap<string, string> = new Map()) =>
    stableNoticeGroupKeys(runGroup(messages), previous);

  it('keeps the same group key as new notices join live or older notices load above', () => {
    const first = keysFor([failure('n3'), failure('n4')]);
    const key = first.get('n3');

    const grownLive = keysFor([failure('n3'), failure('n4'), failure('n5')], first);
    expect(grownLive.get('n5')).toBe(key);

    const olderLoaded = keysFor([failure('n1'), failure('n2'), failure('n3'), failure('n4'), failure('n5')], grownLive);
    expect(new Set(olderLoaded.values())).toEqual(new Set([key]));
  });

  it('never reuses one key for two runs if a run splits', () => {
    const before = keysFor([failure('n1'), failure('n2'), failure('n3'), failure('n4')]);
    const key = before.get('n1');

    const after = keysFor([failure('n1'), failure('n2'), reply('r1'), failure('n3'), failure('n4')], before);
    expect(after.get('n1')).toBe(key);
    expect(after.get('n2')).toBe(key);
    expect(after.get('n3')).not.toBe(key);
    expect(after.get('n4')).toBe(after.get('n3'));
  });
});

describe('findFoldedNoticeId', () => {
  it('identifies folded earlier notices and ignores the visible newest notice or standalone notices', () => {
    const items = runGroup([user('u1'), failure('n1'), failure('n2'), failure('n3'), reply('r1'), failure('solo')]);

    expect(findFoldedNoticeId(items, 'n1')).toBe('n1');
    expect(findFoldedNoticeId(items, 'n2')).toBe('n2');
    expect(findFoldedNoticeId(items, 'n3')).toBeNull();
    expect(findFoldedNoticeId(items, 'solo')).toBeNull();
    expect(findFoldedNoticeId(items, 'u1')).toBeNull();
    expect(findFoldedNoticeId(items, null)).toBeNull();
  });
});
