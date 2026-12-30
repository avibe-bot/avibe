import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import type { RunningAgent, RunningAgentsResult, WorkbenchMessage } from '@/context/ApiContext';

import {
  conversationAgentWorking,
  derivePetPose,
  derivePetState,
  latestExchange,
  latestFailureNotice,
  openQuickReplies,
  type PetState,
  type PetStateInputs,
} from './petState';

let nextId = 0;
const row = (overrides: Partial<WorkbenchMessage>): WorkbenchMessage => ({
  id: `m${(nextId += 1)}`,
  scope_id: 'scope',
  session_id: 'S',
  platform: 'avibe',
  author: 'agent',
  type: 'result',
  source: 'agent',
  author_id: null,
  author_name: null,
  native_message_id: null,
  parent_native_message_id: null,
  text: 'text',
  content: {},
  metadata: {},
  created_at: '2026-10-04T00:00:00Z',
  updated_at: '2026-10-04T00:00:00Z',
  delivered_at: null,
  read_at: '2026-10-04T00:00:01Z',
  ...overrides,
});

const user = (text = 'hi') => row({ author: 'user', type: 'user', source: 'user', text });
const result = (overrides: Partial<WorkbenchMessage> = {}) => row(overrides);
const asking = (chosen?: string) => result({
  content: { quick_replies: ['Yes', 'No'], ...(chosen ? { quick_reply_chosen: chosen } : {}) },
});
const answerKinds = JSON.parse(readFileSync(
  resolve(process.cwd(), '../tests/fixtures/message_answer_contract_vectors.json'), 'utf8',
)).answerKinds as { answer_kind: string; choice: string | null; storedChoice: string }[];

const quiet: PetStateInputs = {
  session: { agent_status: 'idle' },
  turn: { foreground: 'idle', in_flight: false },
  pendingVaultRequests: 0,
  unreadCount: 0,
};

describe('derivePetState', () => {
  it.each<[string, Partial<PetStateInputs>, ReturnType<typeof derivePetState>]>([
    ['nothing is happening', {}, 'idle'],
    ['the agent is working', { turn: { foreground: 'running', in_flight: true } }, 'running'],
    ['a turn is in flight before the foreground flips', { turn: { foreground: 'idle', in_flight: true } }, 'running'],
    ['a reply is unread and the agent is idle', { unreadCount: 2 }, 'ready'],
    ['the last run failed', { session: { agent_status: 'failed' } }, 'blocked'],
    ['a vault request is pending', { pendingVaultRequests: 1 }, 'needs_input'],
  ])('is %s → %s', (_case, override, expected) => {
    expect(derivePetState({ ...quiet, ...override })).toBe(expected);
  });

  it('orders Needs input > Blocked > Ready > Running > Idle', () => {
    const everything: PetStateInputs = {
      session: { agent_status: 'failed' },
      turn: { foreground: 'running', in_flight: true },
      pendingVaultRequests: 1,
      unreadCount: 3,
    };
    expect(derivePetState(everything)).toBe('needs_input');
    expect(derivePetState({ ...everything, pendingVaultRequests: 0 })).toBe('blocked');
    expect(derivePetState({
      ...everything, pendingVaultRequests: 0, session: { agent_status: 'idle' }, turn: null,
    })).toBe('ready');
    // A running turn is not Ready even with unread replies: the reply is not final yet.
    expect(derivePetState({
      ...everything, pendingVaultRequests: 0, session: { agent_status: 'idle' },
    })).toBe('running');
  });

});

describe('openQuickReplies', () => {
  it.each(answerKinds)('closes a $answer_kind-answered group before input enters the transcript', (vector) => {
    expect(openQuickReplies([user(), result({
      content: {
        quick_replies: ['Yes', 'No'],
        quick_reply_chosen: vector.storedChoice,
        quick_reply_answer_kind: vector.answer_kind,
      },
    })])).toBeNull();
  });

  it('offers the latest result\'s group until an option is chosen', () => {
    expect(openQuickReplies([user(), asking()])?.options).toEqual(['Yes', 'No']);
    expect(openQuickReplies([user(), asking('Yes')])).toBeNull();
  });

  it('treats a free-text reply after the group as its answer', () => {
    expect(openQuickReplies([user(), asking(), user('free text')])).toBeNull();
    // Rows that are not the user's input do not answer it: a harness message,
    // or the user's own display-only Show Page annotation.
    expect(openQuickReplies([user(), asking(), row({ author: 'harness', type: 'harness' })])).not.toBeNull();
    expect(openQuickReplies([user(), asking(), row({ author: 'user', type: 'annotation', source: 'user' })])).not.toBeNull();
  });

  it('ignores an older unanswered group once a newer result exists', () => {
    expect(openQuickReplies([user(), asking(), user('free text'), result()])).toBeNull();
  });
});

describe('latestExchange', () => {
  it('shows the last user message and the last result when nothing is unread', () => {
    const last = result({ text: 'latest' });
    const exchange = latestExchange([user('old'), result(), user('ask'), last], true);
    expect(exchange.user?.text).toBe('ask');
    expect(exchange.results).toEqual([last]);
    expect(exchange.unreadComplete).toBe(true);
  });

  it('shows every unread result, oldest first', () => {
    const first = result({ read_at: null, text: 'one' });
    const second = result({ read_at: null, text: 'two' });
    const exchange = latestExchange([result(), user(), first, second], true);
    expect(exchange.results).toEqual([first, second]);
    expect(exchange.unreadComplete).toBe(true);
  });

  it('is incomplete when unread results may reach past the loaded tail', () => {
    const tail = [result({ read_at: null }), user(), result({ read_at: null })];
    expect(latestExchange(tail, true).unreadComplete).toBe(false);
    // The tail already starts at the session's first row.
    expect(latestExchange(tail, false).unreadComplete).toBe(true);
  });

  it('is incomplete when the inbox count is ahead of the loaded unread results', () => {
    const visible = result({ read_at: null, text: 'visible' });
    expect(latestExchange([visible], true, 3).unreadComplete).toBe(false);
    expect(latestExchange([visible], true, 3).results).toEqual([visible]);
    // Inbox says unread, the loaded tail is all read: those replies sit past it.
    expect(latestExchange([result({ text: 'read' })], true, 2).unreadComplete).toBe(false);
    // A leftover count on a fully loaded session is stale.
    expect(latestExchange([result({ text: 'read' })], false, 2).unreadComplete).toBe(true);
  });

  it('leaves out process rows', () => {
    const exchange = latestExchange([user(), row({ type: 'tool_call' }), result({ text: 'done' })], false);
    expect(exchange.results.map((message) => message.text)).toEqual(['done']);
  });

  it('pairs a promoted result with the input before it, not a later input answered by silence', () => {
    // Scenario: MESSAGE-DELIVERY-325. The earlier text was promoted where it stood.
    const report = result({ read_at: null, text: 'report', metadata: { promoted_from: 'output' } });
    const exchange = latestExchange([user('check CI'), report, user('also the docs')], false);
    expect(exchange.user?.text).toBe('also the docs');
    expect(exchange.results).toEqual([report]);
    expect(exchange.answersEarlierInput).toBe(true);
  });

  it.each([
    ['a promoted result after the latest input answers that input', { promoted_from: 'interim' }, 'after'],
    ['an unpromoted result before the latest input keeps today\'s order', {}, 'before'],
  ] as const)('%s', (_name, metadata, position) => {
    const reply = result({ read_at: null, text: 'reply', metadata });
    const rows = position === 'after' ? [user('old'), user('ask'), reply] : [user('old'), reply, user('ask')];
    expect(latestExchange(rows, false).answersEarlierInput).toBe(false);
  });
});

const agent = (overrides: Partial<RunningAgent>): RunningAgent => ({
  backend: 'claude',
  state: 'active',
  base_session_id: 'S',
  composite_key: 'S:/w',
  workdir: '/w',
  pid: 1,
  pid_shared: false,
  native_session_id: null,
  model: null,
  elapsed_seconds: 1,
  session_id: 'S',
  title: 'S',
  platform: 'avibe',
  scope_type: 'project',
  scope_display_name: 'p',
  visibility: 'foreground',
  trigger_source: 'human',
  agent_name: 'claude',
  openable_in_chat: true,
  ...overrides,
});
const snapshot = (agents: RunningAgent[]): RunningAgentsResult => ({
  ok: true,
  agents,
  counts: { total: agents.length, active: 0, idle: 0, orphan: 0, by_backend: {} },
});

describe('conversationAgentWorking', () => {
  it('is true only for an active agent in a foreground conversation', () => {
    expect(conversationAgentWorking(snapshot([agent({})]))).toBe(true);
    expect(conversationAgentWorking(snapshot([agent({ visibility: 'topic' })]))).toBe(true);
    expect(conversationAgentWorking(snapshot([agent({ state: 'idle' }), agent({ state: 'orphan' })]))).toBe(false);
    expect(conversationAgentWorking(snapshot([agent({ visibility: 'background' })]))).toBe(false);
    expect(conversationAgentWorking(snapshot([agent({ visibility: 'system' })]))).toBe(false);
    expect(conversationAgentWorking(snapshot([agent({ session_id: null, visibility: null })]))).toBe(false);
    expect(conversationAgentWorking(snapshot([agent({ state: 'idle' }), agent({ session_id: 'T' })]))).toBe(true);
  });

  it('is false when the Runtime cannot answer', () => {
    expect(conversationAgentWorking({ ok: false, unreachable: true, agents: [agent({})], counts: {} })).toBe(false);
  });
});

describe('derivePetPose', () => {
  const states: PetState[] = ['needs_input', 'blocked', 'ready', 'running', 'idle'];

  it('keeps every bound-session state other than idle, whatever else is working', () => {
    for (const state of states.filter((value) => value !== 'idle')) {
      for (const othersWorking of [false, true]) {
        for (const asleep of [false, true]) {
          expect(derivePetPose(state, { othersWorking, asleep })).toBe(state);
        }
      }
    }
  });

  it('shows the team pose for another conversation\'s work before sleep', () => {
    expect(derivePetPose('idle', { othersWorking: true, asleep: true })).toBe('team');
    expect(derivePetPose('idle', { othersWorking: true, asleep: false })).toBe('team');
    expect(derivePetPose('idle', { othersWorking: false, asleep: true })).toBe('sleeping');
    expect(derivePetPose('idle', { othersWorking: false, asleep: false })).toBe('idle');
  });
});

describe('latestFailureNotice', () => {
  const failure = () => row({ type: 'notify', metadata: { event: 'backend_failure', failure_id: 'f', turn_id: 't' } });

  it('is the failure that ended the latest exchange', () => {
    const notice = failure();
    expect(latestFailureNotice([user(), notice])).toBe(notice);
  });

  it('is cleared by a later result or a new user message', () => {
    expect(latestFailureNotice([user(), failure(), result()])).toBeNull();
    expect(latestFailureNotice([user(), failure(), user('retry')])).toBeNull();
  });

  it('ignores detached or replayed failures, which report work outside this exchange', () => {
    const detached = row({ type: 'notify', metadata: { event: 'backend_failure', failure_id: 'f', turn_id: 't', detached: true } });
    const replayed = row({ type: 'notify', metadata: { event: 'backend_failure', failure_id: 'f', turn_id: 't', replayed: true } });
    expect(latestFailureNotice([user(), detached])).toBeNull();
    expect(latestFailureNotice([user(), replayed])).toBeNull();
  });

  it('is not hidden by a detached result from background work', () => {
    const notice = failure();
    const detachedResult = result({ metadata: { detached: true } });
    expect(latestFailureNotice([user(), notice, detachedResult])).toBe(notice);
  });

  it('ignores notices that are not backend failures', () => {
    expect(latestFailureNotice([user(), row({ type: 'notify', metadata: {} })])).toBeNull();
  });

  it('is NOT cleared by a revision_successor output (successors do not settle turns)', () => {
    const notice = failure();
    const successor = row({
      type: 'output',
      revision_successor: true,
      text: 'Newer words after split',
    });
    expect(latestFailureNotice([user(), notice, successor])).toBe(notice);
  });
});

describe('revision_successor and withdrawn messages in Pet state', () => {
  const successor = (over: Partial<WorkbenchMessage> = {}) =>
    row({
      id: 'succ',
      type: 'output',
      revision_successor: true,
      text: 'Newer words',
      read_at: null,
      ...over,
    });
  const plainOutput = (over: Partial<WorkbenchMessage> = {}) =>
    row({
      id: 'out',
      type: 'output',
      text: 'Side remark',
      read_at: null,
      ...over,
    });

  it('shows a revision_successor as the latest exchange message and offers its quick replies, while ignoring ordinary output', () => {
    const restored = result({
      id: 'm1',
      text: 'Older restored words',
      content: { quick_replies: ['Old A', 'Old B'], quick_reply_chosen: 'Old B' },
    });
    const succ = successor({ content: { quick_replies: ['Monday 10am', 'Wednesday'] } });

    const ex = latestExchange([restored, user('Old B'), succ], false, 0);
    expect(ex.results).toEqual([succ]);
    expect(openQuickReplies([restored, user('Old B'), succ])).toEqual({
      message: succ,
      options: ['Monday 10am', 'Wednesday'],
    });

    // Ordinary `output` without `revision_successor` stays ignored.
    const out = plainOutput({ content: { quick_replies: ['Ignored'] } });
    expect(latestExchange([restored, user('Old B'), out], false, 0).results).toEqual([restored]);
    expect(openQuickReplies([restored, user('Old B'), out])).toBeNull();
  });

  it('does not let a successor satisfy unread counts, and surfaces the successor ahead of an unread earlier result (read_at null and read_at set)', () => {
    const unreadEarlier = result({ id: 'm1', text: 'Older unread', read_at: null });
    const succNullRead = successor({ text: 'Newer split words', read_at: null });

    // Unread completeness still sees only 1 unread `result` against unreadCount=2.
    const exNull = latestExchange([unreadEarlier, user('late'), succNullRead], true, 2);
    expect(exNull.unreadComplete).toBe(false);
    expect(exNull.results).toEqual([unreadEarlier, succNullRead]);

    // Server shape: successor carries `read_at` set, with an unread `result` before it.
    const succReadSet = successor({
      id: 'succ_read',
      text: 'Server-shaped successor',
      read_at: '2026-12-23T03:58:44Z',
    });
    const exReadSet = latestExchange([unreadEarlier, user('late'), succReadSet], false, 1);
    expect(exReadSet.unreadComplete).toBe(true);
    expect(exReadSet.results).toEqual([unreadEarlier, succReadSet]);
  });

  it('keeps earlier unread results visible when the last row is a withdrawn result or withdrawn successor', () => {
    const unreadEarlier = result({ id: 'r1', text: 'Still unread', read_at: null });
    const withdrawnRes = result({
      id: 'w_res',
      text: '',
      revision: 2,
      withdrawn: true,
      revised_at: '2026-12-23T04:13:00Z',
    });
    const withdrawnSucc = successor({
      id: 'w_succ',
      text: '',
      withdrawn: true,
      revised_at: '2026-12-23T04:13:36Z',
      read_at: '2026-12-23T04:13:36Z',
    });

    expect(latestExchange([user(), unreadEarlier, withdrawnRes], false, 1).results).toEqual([unreadEarlier]);
    expect(latestExchange([unreadEarlier, user('late'), withdrawnSucc], false, 1).results).toEqual([unreadEarlier]);
  });

  it('supersedes a successor once the Bot answers with a new result', () => {
    const succ = successor({ content: { quick_replies: ['Monday 10am', 'Wednesday'] } });
    const answer = result({ id: 'm_ans', text: 'Bot answered', read_at: null });
    const rows = [result({ id: 'm1' }), user('late'), succ, answer];
    expect(latestExchange(rows, false, 1).results).toEqual([answer]);
    expect(openQuickReplies(rows)).toBeNull();
  });

  it('shows nothing (no empty bubble, no old buttons) when the latest message is a withdrawn result or withdrawn successor (switch on & off)', () => {
    const olderWithButtons = result({
      id: 'm_old',
      text: 'Older reply',
      content: { quick_replies: ['Old button'] },
    });

    // 1. Plain withdrawn `result` (switch on), even if stale buttons remain in content.
    const withdrawnResult = result({
      id: 'm_w_res',
      text: '',
      revision: 2,
      withdrawn: true,
      revised_at: '2026-12-23T04:13:00Z',
      content: { quick_replies: ['Stale button'] },
    });
    expect(latestExchange([olderWithButtons, withdrawnResult], false, 0).results).toEqual([]);
    expect(openQuickReplies([olderWithButtons, withdrawnResult])).toBeNull();

    // 2. Withdrawn successor (switch on: `withdrawn: true`).
    const withdrawnSuccOn = successor({
      id: 'm_w_succ_on',
      text: '',
      withdrawn: true,
      revised_at: '2026-12-23T04:13:36Z',
    });
    expect(latestExchange([olderWithButtons, user('late'), withdrawnSuccOn], false, 0).results).toEqual([]);
    expect(openQuickReplies([olderWithButtons, user('late'), withdrawnSuccOn])).toBeNull();

    // 3. Withdrawn successor (switch off: no `withdrawn`/`revised_at`, empty text/buttons/attachments).
    const withdrawnSuccOff = successor({
      id: 'm_w_succ_off',
      text: '',
      content: {},
    });
    expect(latestExchange([olderWithButtons, user('late'), withdrawnSuccOff], false, 0).results).toEqual([]);
    expect(openQuickReplies([olderWithButtons, user('late'), withdrawnSuccOff])).toBeNull();

    // 4. Successor with only buttons or only an attachment is NOT withdrawn.
    const buttonsOnly = successor({
      id: 'm_succ_btns',
      text: '',
      content: { quick_replies: ['Only button'] },
    });
    expect(latestExchange([olderWithButtons, user('late'), buttonsOnly], false, 0).results).toEqual([buttonsOnly]);
    expect(openQuickReplies([olderWithButtons, user('late'), buttonsOnly])?.options).toEqual(['Only button']);

    const attachmentOnly = successor({
      id: 'm_succ_att',
      text: '',
      content: { attachments: [{ url: '/api/media/a1', name: 'doc.pdf', kind: 'file' }] },
    });
    expect(latestExchange([olderWithButtons, user('late'), attachmentOnly], false, 0).results).toEqual([attachmentOnly]);
  });
});
