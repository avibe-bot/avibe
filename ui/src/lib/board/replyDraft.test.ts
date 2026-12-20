// @vitest-environment jsdom
import { describe, expect, it } from 'vitest';

import {
  BOARD_REPLY_STATE_KEY,
  BoundReplyOperationTracker,
  SESSION_DRAFT_REPLY_STORAGE_PREFIX,
  SessionDraftReplyCache,
  buildAskOpenNavigation,
  buildBoundReplyPayload,
  canArmReplyForAsk,
  classifyBoundReplyResponse,
  createBoardReplyLocationState,
  readBoardReplyLocationState,
  stripBoardReplyLocationState,
  toArmedReplyAsk,
  type ArmedReplyAsk,
  type EnvelopeRow,
} from './index';

const REV = 'a'.repeat(64);

function makeRow(overrides: Partial<EnvelopeRow> = {}): EnvelopeRow {
  return {
    message_id: 'm2',
    session_id: 'ses_pm',
    session_title: null,
    lane_bot_handle: 'pm',
    bot_handle: 'pm',
    dispatched_by_session_id: null,
    dispatched_by_title: null,
    subject: '2.4 的更新公告写哪几项',
    expects: 'reply',
    when: 'whenever',
    created_at: '2026-12-20T10:00:00Z',
    answered_at: null,
    buttons: [],
    chosen: null,
    revision: REV,
    ...overrides,
  };
}

describe('replyDraft arm eligibility & router state', () => {
  it('arms only unanswered expects=reply rows and rejects read or answered rows', () => {
    const replyRow = makeRow();
    expect(canArmReplyForAsk(replyRow)).toBe(true);
    expect(toArmedReplyAsk(replyRow)).toEqual({
      sessionId: 'ses_pm',
      messageId: 'm2',
      subject: '2.4 的更新公告写哪几项',
      revision: REV,
    });

    expect(canArmReplyForAsk(makeRow({ expects: 'read' }))).toBe(false);
    expect(createBoardReplyLocationState(makeRow({ expects: 'read' }))).toBeUndefined();

    expect(canArmReplyForAsk(makeRow({ answered_at: '2026-12-20T11:00:00Z' }))).toBe(false);
    expect(createBoardReplyLocationState(makeRow({ answered_at: '2026-12-20T11:00:00Z' }))).toBeUndefined();

    expect(canArmReplyForAsk(makeRow({ subject: '   ' }))).toBe(false);
    // Rows without a server revision cannot succeed as a bound send, so they open ordinarily.
    expect(canArmReplyForAsk(makeRow({ revision: null }))).toBe(false);
    expect(canArmReplyForAsk(makeRow({ revision: undefined }))).toBe(false);
    expect(createBoardReplyLocationState(makeRow({ revision: null }))).toBeUndefined();
  });

  it('keys router location state by sessionId and optional ?msg= messageId, and strips cleanly', () => {
    const state = createBoardReplyLocationState(makeRow());
    expect(state).toBeDefined();

    expect(readBoardReplyLocationState(state, 'ses_pm', 'm2')).toEqual({
      sessionId: 'ses_pm',
      messageId: 'm2',
      subject: '2.4 的更新公告写哪几项',
      revision: REV,
    });
    expect(readBoardReplyLocationState(state, 'ses_pm', null)).toEqual({
      sessionId: 'ses_pm',
      messageId: 'm2',
      subject: '2.4 的更新公告写哪几项',
      revision: REV,
    });
    // Mismatched session or mismatched ?msg= id does not arm.
    expect(readBoardReplyLocationState(state, 'ses_other', 'm2')).toBeNull();
    expect(readBoardReplyLocationState(state, 'ses_pm', 'm999')).toBeNull();
    expect(readBoardReplyLocationState(null, 'ses_pm', 'm2')).toBeNull();

    expect(stripBoardReplyLocationState(state)).toBeNull();
    expect(stripBoardReplyLocationState({ ...state, keepMe: 123 })).toEqual({ keepMe: 123 });
    expect(stripBoardReplyLocationState({ keepMe: 123 })).toEqual({ keepMe: 123 });
    expect(BOARD_REPLY_STATE_KEY).toBe('boardReply');
  });

  it('builds consistent ask-open navigation via buildAskOpenNavigation across all surfaces', () => {
    const opened: string[] = [];
    const openRow = (row: EnvelopeRow) => {
      opened.push(row.message_id);
      return `/chat/${row.session_id}?msg=${row.message_id}`;
    };

    const replyNav = buildAskOpenNavigation(makeRow(), openRow);
    expect(replyNav).toEqual({
      to: '/chat/ses_pm?msg=m2',
      options: {
        state: {
          boardReply: {
            sessionId: 'ses_pm',
            messageId: 'm2',
            subject: '2.4 的更新公告写哪几项',
            revision: REV,
          },
        },
      },
    });

    const replaceReplyNav = buildAskOpenNavigation(makeRow(), openRow, { replace: true });
    expect(replaceReplyNav.options).toEqual({
      replace: true,
      state: replyNav.options?.state,
    });

    // Read-only, answered, or revisionless asks do not attach boardReply state.
    expect(buildAskOpenNavigation(makeRow({ expects: 'read' }), openRow)).toEqual({
      to: '/chat/ses_pm?msg=m2',
    });
    expect(buildAskOpenNavigation(makeRow({ expects: 'read' }), openRow, { replace: true })).toEqual({
      to: '/chat/ses_pm?msg=m2',
      options: { replace: true },
    });
    expect(buildAskOpenNavigation(makeRow({ answered_at: '2026-12-20T11:00:00Z' }), openRow)).toEqual({
      to: '/chat/ses_pm?msg=m2',
    });
    expect(buildAskOpenNavigation(makeRow({ revision: null }), openRow)).toEqual({
      to: '/chat/ses_pm?msg=m2',
    });
    expect(opened).toEqual(['m2', 'm2', 'm2', 'm2', 'm2', 'm2']);
  });
});

describe('SessionDraftReplyCache', () => {
  const armed: ArmedReplyAsk = {
    sessionId: 'ses_pm',
    messageId: 'm2',
    subject: '2.4 的更新公告写哪几项',
    revision: REV,
  };

  it('persists per session, enforces writeIfGeneration, and seals/wipes on discardAll', () => {
    const store = new Map<string, string>();
    const fakeStorage = {
      get length() { return store.size; },
      key(index: number) { return [...store.keys()][index] ?? null; },
      getItem(k: string) { return store.get(k) ?? null; },
      setItem(k: string, v: string) { store.set(k, v); },
      removeItem(k: string) { store.delete(k); },
    };
    const cache = new SessionDraftReplyCache(fakeStorage);

    expect(cache.read('ses_pm')).toBeNull();
    cache.write('ses_pm', armed);
    expect(cache.read('ses_pm')).toEqual(armed);
    expect([...store.keys()].some((k) => k.startsWith(SESSION_DRAFT_REPLY_STORAGE_PREFIX))).toBe(true);

    const clearGen = cache.clear('ses_pm');
    expect(cache.read('ses_pm')).toBeNull();

    // Matching generation restores (e.g. failed retryable send).
    expect(cache.writeIfGeneration('ses_pm', clearGen, armed)).toBe(true);
    expect(cache.read('ses_pm')).toEqual(armed);

    // Stale generation refuses to clobber a newer change.
    const nextGen = cache.clear('ses_pm');
    cache.write('ses_pm', { ...armed, messageId: 'm3', subject: '另一件' });
    expect(cache.writeIfGeneration('ses_pm', nextGen, armed)).toBe(false);
    expect(cache.read('ses_pm')?.messageId).toBe('m3');

    // Sign-out wipes storage and seals further writes until reopen.
    cache.discardAll();
    expect(cache.read('ses_pm')).toBeNull();
    expect(store.size).toBe(0);
    cache.write('ses_pm', armed);
    expect(cache.read('ses_pm')).toBeNull();

    cache.reopen();
    cache.write('ses_pm', armed);
    expect(cache.read('ses_pm')).toEqual(armed);

    // clearIfPresent skips writing any tombstone when nothing is cached for a session.
    const keysBefore = store.size;
    cache.clearIfPresent('ses_never_armed');
    expect(store.size).toBe(keysBefore);
    cache.clearIfPresent('ses_pm');
    expect(cache.read('ses_pm')).toBeNull();
    expect(store.size).toBe(0);
  });
});

describe('BoundReplyOperationTracker', () => {
  it('reuses operation_id only on retry of the exact same send, and mints fresh ids otherwise', () => {
    let seq = 0;
    const tracker = new BoundReplyOperationTracker(() => `op-${++seq}`);

    const first = tracker.operationIdFor({
      sessionId: 'ses_pm',
      messageId: 'm2',
      revision: REV,
      text: '写前四项',
    });
    expect(first).toBe('op-1');

    // Exact same retry reuses op-1.
    expect(tracker.operationIdFor({
      sessionId: 'ses_pm',
      messageId: 'm2',
      revision: REV,
      text: '写前四项',
    })).toBe('op-1');

    // Edited text mints a fresh id.
    expect(tracker.operationIdFor({
      sessionId: 'ses_pm',
      messageId: 'm2',
      revision: REV,
      text: '写前五项',
    })).toBe('op-2');

    // Clearing after success or conflict mints a fresh id even for identical text.
    tracker.clear();
    expect(tracker.operationIdFor({
      sessionId: 'ses_pm',
      messageId: 'm2',
      revision: REV,
      text: '写前五项',
    })).toBe('op-3');

    // Files-only identity is keyed by empty text + ordered file tokens.
    const fileOp1 = tracker.operationIdFor({
      sessionId: 'ses_pm',
      messageId: 'm2',
      revision: REV,
      text: '',
      attachmentTokens: ['tok_1', 'tok_2'],
    });
    expect(fileOp1).toBe('op-4');
    expect(tracker.operationIdFor({
      sessionId: 'ses_pm',
      messageId: 'm2',
      revision: REV,
      text: '',
      attachmentTokens: ['tok_1', 'tok_2'],
    })).toBe('op-4');
    expect(tracker.operationIdFor({
      sessionId: 'ses_pm',
      messageId: 'm2',
      revision: REV,
      text: '',
      attachmentTokens: ['tok_2', 'tok_1'],
    })).toBe('op-5');
  });
});

describe('buildBoundReplyPayload & classifyBoundReplyResponse', () => {
  const armed: ArmedReplyAsk = {
    sessionId: 'ses_pm',
    messageId: 'm2',
    subject: '2.4 的更新公告写哪几项',
    revision: REV,
  };

  it('produces the exact bound-reply body, sets input_surface=board, and never includes quick_reply_for', () => {
    const body = buildBoundReplyPayload({
      text: '写前四项',
      reply: armed,
      operationId: 'uuid-1',
      metadata: { quick_reply_for: 'm2', client_message_id: 'c1', input_surface: 'ask_vibey' },
    });

    expect(body).toEqual({
      text: '写前四项',
      in_reply_to: 'm2',
      operation_id: 'uuid-1',
      revision: REV,
      metadata: {
        client_message_id: 'c1',
        input_surface: 'board',
      },
    });
    expect('quick_reply_for' in body.metadata).toBe(false);
    expect(body.content).toBeUndefined();
  });

  it('allows files-only or text-with-files bound sends and rejects empty text with no attachments', () => {
    expect(() => buildBoundReplyPayload({
      text: '   ',
      reply: armed,
      operationId: 'uuid-1',
    })).toThrow();

    const filesOnly = buildBoundReplyPayload({
      text: '',
      reply: armed,
      operationId: 'uuid-files-only',
      content: { text: '', attachments: [{ token: 't1', name: '2.4-公告候选.md' }] },
      metadata: { client_message_id: 'c1' },
    });
    expect(filesOnly).toEqual({
      text: '',
      in_reply_to: 'm2',
      operation_id: 'uuid-files-only',
      revision: REV,
      content: { text: '', attachments: [{ token: 't1', name: '2.4-公告候选.md' }] },
      metadata: {
        client_message_id: 'c1',
        input_surface: 'board',
      },
    });

    const withFiles = buildBoundReplyPayload({
      text: '写前四项',
      reply: armed,
      operationId: 'uuid-2',
      content: { text: '写前四项', attachments: [{ token: 't1', name: '2.4-公告候选.md' }] },
      metadata: { client_message_id: 'c2' },
    });
    expect(withFiles).toEqual({
      text: '写前四项',
      in_reply_to: 'm2',
      operation_id: 'uuid-2',
      revision: REV,
      content: { text: '写前四项', attachments: [{ token: 't1', name: '2.4-公告候选.md' }] },
      metadata: {
        client_message_id: 'c2',
        input_surface: 'board',
      },
    });
  });

  it('classifies 409 stale, 409 already_handled, 409 operation_conflict, and duplicate accepted/pending/failed replays', () => {
    expect(classifyBoundReplyResponse(201, { id: 'msg_1' })).toBe('ok');
    expect(classifyBoundReplyResponse(200, { answer: { outcome: 'duplicate', original_outcome: 'accepted' } })).toBe('duplicate_accepted');
    expect(classifyBoundReplyResponse(200, { answer: { outcome: 'duplicate', original_outcome: 'stale' } })).toBe('stale');
    expect(classifyBoundReplyResponse(200, { answer: { outcome: 'duplicate', original_outcome: null, dispatch_error: 'internal_dispatch_rejected_503' } })).toBe('duplicate_failed');
    expect(classifyBoundReplyResponse(202, { answer: { outcome: 'duplicate', original_outcome: null }, dispatch_error: 'dispatch_pending' })).toBe('duplicate_pending');
    expect(classifyBoundReplyResponse(409, { answer: { outcome: 'stale' } })).toBe('stale');
    expect(classifyBoundReplyResponse(409, { code: 'stale' })).toBe('stale');
    expect(classifyBoundReplyResponse(409, { error: { code: 'stale' } })).toBe('stale');
    expect(classifyBoundReplyResponse(409, { answer: { outcome: 'already_handled' }, already_answered: true })).toBe('stale');
    expect(classifyBoundReplyResponse(409, { error: { code: 'operation_conflict' } })).toBe('operation_conflict');
    expect(classifyBoundReplyResponse(409, { code: 'operation_conflict' })).toBe('operation_conflict');
    expect(classifyBoundReplyResponse(404, { answer: { outcome: 'not_found' } })).toBe('stale');
    expect(classifyBoundReplyResponse(503, { error: 'unavailable' })).toBe('other_error');
  });
});
