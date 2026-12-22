// @vitest-environment jsdom
import { createElement, StrictMode, useEffect, useRef, useState } from 'react';
import { act, cleanup, render } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import 'fake-indexeddb/auto';

import type { WorkbenchMessage } from '../context/ApiContext';
import {
  applyMessageUpdateById,
  createVisitRevisionTracker,
  drainPendingUnheldRevisions,
  fenceWindowAgainstHeld,
  heldRevisionForMessage,
  isSinceLineDue,
  latestHeldBotRevision,
  MAX_SEEN_REVISIONS_PER_REQUEST,
  mergeReadRow,
  parseHeldRevision,
  recordPendingUnheldRevision,
  revisionOf,
  safeSeenRevisionsUntilMessageId,
  shouldAcceptIncomingRevision,
} from './messageRevision';
import {
  forgetSessionUnacknowledgedSends,
  rememberSend,
  settleSend,
  unacknowledgedSends,
} from './unacknowledgedSends';
import { chatChromeFromBootstrap, knownChatSnapshot, readChatSnapshot } from './chatSnapshots';
import { setLocalSnapshotPrincipal } from './localSnapshots';
import {
  beginLocalStoreRead,
  recordLocalStorePage,
  wipeLocalStore,
} from './localStore';
import { formatLocalDayOrClockTime } from './relativeTime';
import { normalizeSessionInfo } from './sessionInfo';
import { insertMessageOrdered, mergeById } from './transcriptOrder';

function msg(over: Partial<WorkbenchMessage> = {}): WorkbenchMessage {
  return {
    id: 'msg_1',
    scope_id: 'scope_1',
    session_id: 'ses_1',
    platform: 'avibe',
    author: 'agent',
    type: 'result',
    source: 'agent',
    author_id: null,
    author_name: 'pm',
    native_message_id: null,
    parent_native_message_id: null,
    text: 'Initial reply',
    content: {},
    metadata: {},
    created_at: '2026-12-22T07:00:00Z',
    updated_at: '2026-12-22T07:00:00Z',
    delivered_at: null,
    read_at: null,
    ...over,
  };
}

describe('revise_latest session normalization', () => {
  it('defaults revise_latest off when absent and preserves true on local and authorized remote sessions', () => {
    const localOff = normalizeSessionInfo({ remote: false });
    expect(localOff.remote === false && localOff.revise_latest).toBeUndefined();

    const localOn = normalizeSessionInfo({ remote: false, revise_latest: true });
    expect(localOn.remote === false && localOn.revise_latest).toBe(true);

    const remoteOn = normalizeSessionInfo({
      remote: true,
      authenticated: true,
      email: 'owner@example.com',
      authorization_state: 'current',
      revise_latest: true,
    });
    expect(
      remoteOn.remote === true &&
        remoteOn.authenticated === true &&
        remoteOn.authorization_state === 'current' &&
        remoteOn.revise_latest,
    ).toBe(true);

    const remoteRevoked = normalizeSessionInfo({
      remote: true,
      authenticated: true,
      email: 'owner@example.com',
      authorization_state: 'revoked',
      revise_latest: true,
    });
    expect('revise_latest' in remoteRevoked).toBe(false);
  });
});

describe('revision fence', () => {
  it('ignores an incoming row whose revision is strictly lower than held', () => {
    expect(shouldAcceptIncomingRevision({ revision: 2 }, { revision: 1 })).toBe(false);
    expect(shouldAcceptIncomingRevision({ revision: 5 }, { revision: 3 })).toBe(false);
  });

  it('applies an incoming row whose revision is equal or higher than held', () => {
    expect(shouldAcceptIncomingRevision({ revision: 2 }, { revision: 2 })).toBe(true);
    expect(shouldAcceptIncomingRevision({ revision: 2 }, { revision: 3 })).toBe(true);
  });

  it('has no fence when held or incoming omits revision', () => {
    expect(shouldAcceptIncomingRevision({}, {})).toBe(true);
    expect(shouldAcceptIncomingRevision(undefined, { revision: 1 })).toBe(true);
    expect(shouldAcceptIncomingRevision({}, { revision: 1 })).toBe(true);
    expect(shouldAcceptIncomingRevision({ revision: 2 }, {})).toBe(true);
    expect(revisionOf({ revision: Number.NaN })).toBeNull();
  });

  it('applyMessageUpdateById keeps the same array ref when fenced out or missing, and replaces on equal/higher', () => {
    const rev2 = msg({ id: 'm1', revision: 2, text: 'v2', revising: 'op_1' });
    const list = [rev2];

    // Strictly lower is ignored without allocating a new array.
    const staleRev1 = msg({ id: 'm1', revision: 1, text: 'v1' });
    expect(applyMessageUpdateById(list, staleRev1)).toBe(list);

    // Equal revision applies (e.g. clearing `revising` or writing `quick_reply_chosen`).
    const clearedSameRev = msg({
      id: 'm1',
      revision: 2,
      text: 'v2',
      revising: null,
      content: { quick_reply_chosen: 'Light' },
    });
    const afterEqual = applyMessageUpdateById(list, clearedSameRev);
    expect(afterEqual).not.toBe(list);
    expect(afterEqual[0]).toBe(clearedSameRev);

    // Higher revision applies.
    const rev3 = msg({ id: 'm1', revision: 3, text: 'v3', revising: null });
    expect(applyMessageUpdateById(afterEqual, rev3)[0]).toBe(rev3);

    // Unknown id returns same reference.
    expect(applyMessageUpdateById(list, msg({ id: 'other', revision: 9 }))).toBe(list);
  });

  it('fenceWindowAgainstHeld prevents a slower list/reload read from overwriting a newer live revision or equal-revision live state', () => {
    const held = [
      msg({ id: 'm1', revision: 3, text: 'live v3' }),
      msg({ id: 'm2', revision: 1, text: 'live m2 v1' }),
      msg({
        id: 'm4',
        revision: 1,
        text: 'answered',
        revising: null,
        content: { quick_replies: ['A', 'B'], quick_reply_chosen: 'A' },
      }),
    ];
    const staleList = [
      msg({ id: 'm1', revision: 2, text: 'stale v2' }),
      msg({ id: 'm2', revision: 2, text: 'fresh m2 v2' }),
      msg({ id: 'm3', text: 'unrevised row' }),
      msg({
        id: 'm4',
        revision: 1,
        text: 'answered',
        revising: 'stale_op',
        content: { quick_replies: ['A', 'B'] },
      }),
    ];

    const fenced = fenceWindowAgainstHeld(held, staleList);
    expect(fenced.map((r) => [r.id, r.revision, r.text])).toEqual([
      ['m1', 3, 'live v3'],
      ['m2', 2, 'fresh m2 v2'],
      ['m3', undefined, 'unrevised row'],
      ['m4', 1, 'answered'],
    ]);
    // Equal-revision stale read must not unlock quick replies or re-set revising, and keeps held identity.
    expect(fenced[3]).toBe(held[2]);

    // Equal-revision replaced window still adopts late read-side provenance.
    const [withProvenance] = fenceWindowAgainstHeld(
      [msg({ id: 'm5', revision: 1, author_name: null })],
      [msg({ id: 'm5', revision: 1, author_name: 'pm' })],
    );
    expect(withProvenance.author_name).toBe('pm');
  });

  it('mergeReadRow enforces monotonic equal-revision read merges, supports typed "" answers, and preserves held identity when unchanged', () => {
    const held = msg({
      id: 'm1',
      revision: 1,
      read_at: null,
      seen_revision: null,
      revising: 'op_1',
      content: { quick_replies: ['A', 'B'] },
    });

    // Unchanged read returns the exact same held object reference.
    expect(mergeReadRow(held, { ...held })).toBe(held);

    // A typed answer recorded as `quick_reply_chosen: ""` counts as answered (no length check).
    const typedAnswered = mergeReadRow(
      held,
      msg({
        id: 'm1',
        revision: 1,
        content: { quick_replies: ['A', 'B'], quick_reply_chosen: '' },
      }),
    );
    expect((typedAnswered.content as { quick_reply_chosen?: string }).quick_reply_chosen).toBe('');
    // A subsequent read with another value does not overwrite an already-recorded `""` answer.
    const keptTyped = mergeReadRow(
      typedAnswered,
      msg({
        id: 'm1',
        revision: 1,
        content: { quick_replies: ['A', 'B'], quick_reply_chosen: 'A' },
      }),
    );
    expect((keptTyped.content as { quick_reply_chosen?: string }).quick_reply_chosen).toBe('');

    // Equal-revision read may monotonically add quick_reply_chosen, fill null read_at, raise seen_revision, and clear revising.
    const upgraded = mergeReadRow(
      held,
      msg({
        id: 'm1',
        revision: 1,
        read_at: '2026-12-22T07:05:00Z',
        seen_revision: 1,
        revising: null,
        text: 'stale body must not overwrite held',
        content: { quick_replies: ['A', 'B'], quick_reply_chosen: 'A' },
      }),
    );
    expect(upgraded.text).toBe(held.text);
    expect((upgraded.content as { quick_reply_chosen?: string }).quick_reply_chosen).toBe('A');
    expect(upgraded.read_at).toBe('2026-12-22T07:05:00Z');
    expect(upgraded.seen_revision).toBe(1);
    expect(upgraded.revising).toBeNull();

    // A stale equal-revision read cannot unset quick_reply_chosen, clear read_at, lower seen_revision, or re-set revising.
    const afterStale = mergeReadRow(
      upgraded,
      msg({
        id: 'm1',
        revision: 1,
        read_at: null,
        seen_revision: null,
        revising: 'op_old',
        content: { quick_replies: ['A', 'B'] },
      }),
    );
    expect(afterStale).toBe(upgraded);
  });

  it('buffers newest unheld live rewrite (revision > 1) and drains purely without losing equal-revision read upgrades or StrictMode double-invokes', async () => {
    const pending = new Map<string, WorkbenchMessage>();
    // Revision 1 is not buffered.
    recordPendingUnheldRevision(pending, msg({ id: 'm1', revision: 1, text: 'v1' }));
    expect(pending.size).toBe(0);

    // Revision 2 buffered; lower revision ignored; revision 3 replaces revision 2.
    const rev2 = msg({ id: 'm1', revision: 2, text: 'v2' });
    const rev3 = msg({ id: 'm1', revision: 3, text: 'v3' });
    recordPendingUnheldRevision(pending, rev2);
    recordPendingUnheldRevision(pending, msg({ id: 'm1', revision: 1, text: 'stale v1' }));
    expect(pending.get('m1')).toBe(rev2);
    recordPendingUnheldRevision(pending, rev3);
    expect(pending.get('m1')).toBe(rev3);

    // Pure drain applies rev 3 over an older rev-1 read without mutating the snapshot map.
    const drained = drainPendingUnheldRevisions([msg({ id: 'm1', revision: 1, text: 'old read v1' })], pending);
    expect(drained[0]).toBe(rev3);
    expect(pending.has('m1')).toBe(true);

    // At an equal revision, draining merges what the newer read brought onto the buffered row.
    const bufferedInFlight = msg({
      id: 'm1',
      revision: 2,
      text: 'v2',
      revising: 'op',
      content: { quick_replies: ['A'] },
    });
    const newerRead = msg({
      id: 'm1',
      revision: 2,
      text: 'v2',
      revising: null,
      seen_revision: 2,
      content: { quick_replies: ['A'], quick_reply_chosen: 'A' },
    });
    const [mergedEqual] = drainPendingUnheldRevisions(
      [newerRead],
      new Map([['m1', bufferedInFlight]]),
    );
    expect([
      mergedEqual.revising,
      mergedEqual.seen_revision,
      (mergedEqual.content as { quick_reply_chosen?: string }).quick_reply_chosen,
    ]).toEqual([null, 2, 'A']);

    // If the arriving read already has a higher revision (rev 4), draining keeps rev 4.
    const rev4 = msg({ id: 'm1', revision: 4, text: 'fresh read v4' });
    const kept = drainPendingUnheldRevisions([rev4], new Map([['m1', rev2]]));
    expect(kept[0]).toBe(rev4);

    // StrictMode + concurrent queued updater: copying/deleting in microtask + pure drain never loses the rewrite.
    function DrainHost({
      initialPending,
      load,
      busy,
    }: {
      initialPending: Map<string, WorkbenchMessage>;
      load: { go?: () => void };
      busy: boolean;
    }) {
      const [messages, setMessages] = useState<WorkbenchMessage[]>([]);
      const messagesRef = useRef(messages);
      useEffect(() => {
        messagesRef.current = messages;
      }, [messages]);
      const pendingRef = useRef(initialPending);
      useEffect(() => {
        load.go = () => setMessages([msg({ id: 'm1', revision: 1, text: 'v1' })]);
      }, [load]);
      useEffect(() => {
        const p = pendingRef.current;
        if (p.size === 0 || !messages.some((r) => p.has(r.id))) return undefined;
        let cancelled = false;
        queueMicrotask(() => {
          if (cancelled) return;
          const snapshot = new Map<string, WorkbenchMessage>();
          for (const row of messagesRef.current) {
            const buffered = p.get(row.id);
            if (buffered) {
              snapshot.set(row.id, buffered);
              p.delete(row.id);
            }
          }
          if (snapshot.size === 0) return;
          if (busy) setMessages((c) => c.slice());
          setMessages((c) => drainPendingUnheldRevisions(c, snapshot));
        });
        return () => {
          cancelled = true;
        };
      }, [messages, busy]);
      return createElement('div', { 'data-testid': 'drain-host' }, messages.map((r) => r.text).join());
    }

    for (const strict of [false, true]) {
      for (const busy of [false, true]) {
        const hostPending = new Map([['m1', msg({ id: 'm1', revision: 2, text: 'v2' })]]);
        const load: { go?: () => void } = {};
        const el = createElement(DrainHost, { initialPending: hostPending, load, busy });
        const view = render(strict ? createElement(StrictMode, null, el) : el);
        await act(async () => {
          load.go!();
        });
        await act(async () => {
          await Promise.resolve();
        });
        expect(view.getByTestId('drain-host').textContent).toBe('v2');
        expect(hostPending.size).toBe(0);
        cleanup();
      }
    }
  });

  it('mergeById ignores stale equal/lower list-reads, preserves held identity when unchanged, and adopts higher revisions', () => {
    const liveRev2 = msg({
      id: 'm1',
      revision: 2,
      text: 'live v2',
      source_session_id: 'ses_src',
    });
    const staleListRev1 = msg({ id: 'm1', revision: 1, text: 'stale v1' });

    const afterStale = mergeById([liveRev2], [staleListRev1]);
    expect(afterStale[0]).toBe(liveRev2);

    // Equal revision unchanged keeps exact object identity (P1c).
    const plain = msg({ id: 'm1', revision: 1, revising: null });
    expect(mergeById([plain], [msg({ id: 'm1', revision: 1, revising: null })])[0]).toBe(plain);

    // Equal revision stale read does not bring revising back (P1b).
    expect(mergeById([plain], [msg({ id: 'm1', revision: 1, revising: 'op_stale' })])[0]).toBe(plain);

    // Equal revision on a gap refetch drops stale `revising` and raises `seen_revision` while keeping resolved provenance.
    const liveInFlight = msg({
      id: 'm1',
      revision: 2,
      revising: 'op_stale',
      text: 'live v2',
      source_session_id: 'ses_src',
    });
    const gapRefetchCleared = msg({
      id: 'm1',
      revision: 2,
      revising: null,
      text: 'live v2',
      seen_revision: 2,
    });
    const afterGap = mergeById([liveInFlight], [gapRefetchCleared]);
    expect(afterGap[0].revising).toBeNull();
    expect(afterGap[0].seen_revision).toBe(2);
    expect(afterGap[0].source_session_id).toBe('ses_src');

    // Higher revision from gap refetch replaces held row.
    const gapRefetchRev3 = msg({ id: 'm1', revision: 3, text: 'v3 from refetch' });
    const afterHigher = mergeById([liveInFlight], [gapRefetchRev3]);
    expect(afterHigher[0].revision).toBe(3);
    expect(afterHigher[0].text).toBe('v3 from refetch');
  });

  it('insertMessageOrdered adopts a strictly newer revision for an existing id and ignores lower/equal', () => {
    const rev2 = msg({ id: 'm1', revision: 2, text: 'v2' });
    const list = [rev2];

    expect(insertMessageOrdered(list, msg({ id: 'm1', revision: 1, text: 'v1' }))).toBe(list);
    expect(insertMessageOrdered(list, msg({ id: 'm1', revision: 2, text: 'v2 dup' }))).toBe(list);

    const rev3 = msg({ id: 'm1', revision: 3, text: 'v3' });
    expect(insertMessageOrdered(list, rev3)[0]).toBe(rev3);
  });
});

describe('isSinceLineDue', () => {
  const dueBase = () =>
    msg({
      id: 'm1',
      revision: 2,
      revised_at: '2026-12-22T07:42:00Z',
      read_at: '2026-12-22T07:10:00Z',
      withdrawn: false,
      seen_revision: null,
    });

  it('is true when switch on, revision > 1, not withdrawn, read_at < revised_at, and seen_revision < revision', () => {
    expect(isSinceLineDue(dueBase(), true)).toBe(true);
    expect(isSinceLineDue({ ...dueBase(), seen_revision: 1 }, true)).toBe(true);
  });

  it('is false when switch is off', () => {
    expect(isSinceLineDue(dueBase(), false)).toBe(false);
  });

  it('is false when never read (read_at is null)', () => {
    expect(isSinceLineDue({ ...dueBase(), read_at: null }, true)).toBe(false);
  });

  it('is false when read after or at the exact moment of the rewrite', () => {
    expect(isSinceLineDue({ ...dueBase(), read_at: '2026-12-22T07:45:00Z' }, true)).toBe(false);
    expect(isSinceLineDue({ ...dueBase(), read_at: '2026-12-22T07:42:00Z' }, true)).toBe(false);
  });

  it('is false when seen_revision is current or ahead', () => {
    expect(isSinceLineDue({ ...dueBase(), seen_revision: 2 }, true)).toBe(false);
    expect(isSinceLineDue({ ...dueBase(), seen_revision: 3 }, true)).toBe(false);
  });

  it('is false when withdrawn', () => {
    expect(isSinceLineDue({ ...dueBase(), withdrawn: true }, true)).toBe(false);
  });

  it('is false for revision 1 or missing revision', () => {
    expect(isSinceLineDue({ ...dueBase(), revision: 1 }, true)).toBe(false);
    expect(isSinceLineDue({ ...dueBase(), revision: undefined }, true)).toBe(false);
  });

  it('is false when revised_at is missing or unparseable', () => {
    expect(isSinceLineDue({ ...dueBase(), revised_at: null }, true)).toBe(false);
    expect(isSinceLineDue({ ...dueBase(), revised_at: 'not-a-date' }, true)).toBe(false);
  });
});

describe('VisitRevisionTracker (per-visit memo & watched-land)', () => {
  const rev2Due = msg({
    id: 'm1',
    revision: 2,
    revised_at: '2026-12-22T07:42:00Z',
    read_at: '2026-12-22T07:10:00Z',
    seen_revision: null,
  });

  it('keeps the since-line for the rest of the visit even after seen_revision catches up, and clears on the next visit', () => {
    const visit1 = createVisitRevisionTracker();
    expect(visit1.peekSinceLine(rev2Due, true)).toBe(true);
    expect(visit1.latchSinceLine(rev2Due, true)).toBe(true);

    // Later fetch returns seen_revision === 2: same visit MUST still keep the line.
    const caughtUp = { ...rev2Due, seen_revision: 2 };
    expect(visit1.peekSinceLine(caughtUp, true)).toBe(true);

    // Next visit (fresh tracker): line is gone.
    const visit2 = createVisitRevisionTracker();
    expect(visit2.peekSinceLine(caughtUp, true)).toBe(false);
  });

  it('suppresses the since-line on a watched-land rewrite and counts the revision as shown', () => {
    const visit = createVisitRevisionTracker();
    visit.noteWatchedLand('m1', 2);

    expect(visit.peekSinceLine(rev2Due, true)).toBe(false);
    expect(visit.latchSinceLine(rev2Due, true)).toBe(false);
    expect(visit.getShownRevisions()).toEqual([{ message_id: 'm1', revision: 2 }]);
  });

  it('keys the memo by messageId@revision so a later watched-land revision has its own entry', () => {
    const visit = createVisitRevisionTracker();
    // Opened at revision 2 (unseen): line is due and latched true.
    expect(visit.latchSinceLine(rev2Due, true)).toBe(true);

    // Revision 3 lands while user watches: m1@3 is false, m1@2 remains independent.
    visit.noteWatchedLand('m1', 3);
    const rev3 = { ...rev2Due, revision: 3, revised_at: '2026-12-22T07:50:00Z' };
    expect(visit.peekSinceLine(rev3, true)).toBe(false);
    expect(visit.getShownRevisions()).toEqual([{ message_id: 'm1', revision: 3 }]);
  });

  it('tracks only strictly increasing revisions > 1 in markRevisionShown', () => {
    const visit = createVisitRevisionTracker();
    expect(visit.markRevisionShown('m1', 1)).toBe(false);
    expect(visit.markRevisionShown('m1', 2)).toBe(true);
    expect(visit.markRevisionShown('m1', 2)).toBe(false);
    expect(visit.markRevisionShown('m1', 1)).toBe(false);
    expect(visit.markRevisionShown('m1', 3)).toBe(true);
    expect(visit.getShownRevisions()).toEqual([{ message_id: 'm1', revision: 3 }]);
  });
});

describe('formatLocalDayOrClockTime', () => {
  it('formats same local calendar day as HH:mm and another day as MM-DD HH:mm', () => {
    const now = new Date(2026, 11, 22, 16, 0, 0); // local 2026-12-22 16:00
    const sameDay = new Date(2026, 11, 22, 15, 42, 0).toISOString();
    const otherDay = new Date(2026, 9, 31, 17, 40, 0).toISOString();

    expect(formatLocalDayOrClockTime(sameDay, now)).toBe('15:42');
    expect(formatLocalDayOrClockTime(otherDay, now)).toBe('10-31 17:40');
    expect(formatLocalDayOrClockTime(null, now)).toBe('—');
  });
});

describe('chatSnapshots clears stored revising', () => {
  it('clears persisted revising operation keys when reading a chat snapshot', async () => {
    await wipeLocalStore();
    setLocalSnapshotPrincipal('local');
    const sessionRow = {
      id: 'ses_snap_rev',
      scope_id: 'scope_1',
      project_id: null,
      title: 'PM',
      agent_id: null,
      agent_name: 'codex',
      agent_backend: 'codex',
      agent_variant: null,
      model: null,
      reasoning_effort: null,
      status: 'active',
      pinned: false,
      agent_status: 'idle' as const,
      workdir: null,
      native_session_id: null,
      created_at: '2026-12-22T07:00:00Z',
      updated_at: '2026-12-22T07:00:00Z',
      last_active_at: '2026-12-22T07:00:00Z',
      metadata: {},
    };
    const storedRow = msg({
      id: 'm_revising',
      session_id: 'ses_snap_rev',
      revision: 1,
      revising: 'op_from_days_ago',
    });
    const chrome = chatChromeFromBootstrap({
      session: sessionRow,
      capabilities: { can_chat: true },
      agents: [],
      default_agent_name: 'codex',
      config: null,
      messages: [storedRow],
      next_after_id: null,
      next_before_id: null,
      queued: [],
      draft: { text: '', updated_at: null },
      turn_state: {
        in_flight: false,
        foreground: 'idle',
        native_turn_started: false,
        pending_input_count: 0,
        background_activities: [],
        pending_activity_output_count: 0,
        connection: 'connected',
      },
    });
    await recordLocalStorePage(
      beginLocalStoreRead('ses_snap_rev'),
      { kind: 'tail' },
      { messages: [storedRow], next_before_id: null },
      sessionRow,
      chrome,
    );

    const snapshot = await readChatSnapshot('ses_snap_rev');
    expect(snapshot?.messages[0].revising).toBeNull();
    const known = knownChatSnapshot('ses_snap_rev');
    if (known) expect(known.messages[0].revising).toBeNull();
    setLocalSnapshotPrincipal(null);
    await wipeLocalStore();
  });
});

describe('held_revision helpers & unacknowledgedSends persistence', () => {
  it('validates held_revision and extracts from a drawn message only when switch is on', () => {
    expect(parseHeldRevision({ message_id: 'm1', revision: 2 })).toEqual({
      message_id: 'm1',
      revision: 2,
    });
    expect(parseHeldRevision({ message_id: '', revision: 2 })).toBeNull();
    expect(parseHeldRevision({ message_id: 'm1', revision: 0 })).toBeNull();
    expect(parseHeldRevision({ message_id: 'm1', revision: 1.5 })).toBeNull();
    expect(parseHeldRevision(null)).toBeNull();

    expect(heldRevisionForMessage(msg({ id: 'm1', revision: 3 }), true)).toEqual({
      message_id: 'm1',
      revision: 3,
    });
    expect(heldRevisionForMessage(msg({ id: 'm1', revision: 3 }), false)).toBeNull();
    expect(heldRevisionForMessage(msg({ id: 'm1', revision: undefined }), true)).toBeNull();
  });

  it('latestHeldBotRevision picks newest Bot row (including withdrawn) and omits on unrevised newest, historical window, or switch off', () => {
    const revBot = msg({ id: 'm1', author: 'agent', type: 'result', revision: 2 });
    const unrevisedBot = msg({ id: 'm2', author: 'agent', type: 'result', revision: undefined });
    const withdrawnBot = msg({
      id: 'm3',
      author: 'agent',
      type: 'result',
      revision: 3,
      withdrawn: true,
      text: '',
    });
    const userRow = msg({ id: 'u1', author: 'user', type: 'user', revision: undefined });

    // Newest Bot message has revision -> returned even when followed by a user message.
    expect(
      latestHeldBotRevision([revBot, userRow], {
        reviseLatestEnabled: true,
        historicalWindow: false,
      }),
    ).toEqual({ message_id: 'm1', revision: 2 });

    // Withdrawn newest Bot message still sends its revision like any other.
    expect(
      latestHeldBotRevision([revBot, withdrawnBot], {
        reviseLatestEnabled: true,
        historicalWindow: false,
      }),
    ).toEqual({ message_id: 'm3', revision: 3 });

    // Newer Bot message without revision -> omitted (must not fall back to an older revised Bot row).
    expect(
      latestHeldBotRevision([revBot, unrevisedBot], {
        reviseLatestEnabled: true,
        historicalWindow: false,
      }),
    ).toBeNull();

    // Historical window -> omitted.
    expect(
      latestHeldBotRevision([revBot], {
        reviseLatestEnabled: true,
        historicalWindow: true,
      }),
    ).toBeNull();

    // Switch off -> omitted.
    expect(
      latestHeldBotRevision([revBot], {
        reviseLatestEnabled: false,
        historicalWindow: false,
      }),
    ).toBeNull();
  });

  it('persists heldRevision in unacknowledgedSends and keeps legacy records without it readable', async () => {
    setLocalSnapshotPrincipal('local');
    forgetSessionUnacknowledgedSends('ses_held_unack');

    rememberSend({
      sessionId: 'ses_held_unack',
      clientId: 'cli_1',
      text: 'Original reply',
      attachments: [],
      heldRevision: { message_id: 'm1', revision: 1 },
    });
    // Simulate reload by clearing in-flight lock via direct storage inspection (unacknowledgedSends skips in-flight).
    const raw = localStorage.getItem('avibe.unacknowledged-send.v1.ses_held_unack:cli_1');
    expect(raw).not.toBeNull();
    settleSend('ses_held_unack', 'cli_1');
    // Put the stored payload back without an active in-flight lock to simulate a post-reload page.
    localStorage.setItem('avibe.unacknowledged-send.v1.ses_held_unack:cli_1', raw!);
    // Also place a legacy record with no heldRevision.
    localStorage.setItem(
      'avibe.unacknowledged-send.v1.ses_held_unack:cli_legacy',
      JSON.stringify({
        version: 1,
        sessionId: 'ses_held_unack',
        clientId: 'cli_legacy',
        principal: 'local',
        text: 'Legacy reply',
        attachments: [],
        sentAt: Date.now() + 1,
      }),
    );

    const restored = await unacknowledgedSends('ses_held_unack');
    expect(restored).toHaveLength(2);
    expect(restored[0].heldRevision).toEqual({ message_id: 'm1', revision: 1 });
    expect(restored[1].heldRevision).toBeUndefined();

    forgetSessionUnacknowledgedSends('ses_held_unack');
    setLocalSnapshotPrincipal(null);
  });
});

describe('safeSeenRevisionsUntilMessageId & tracker send lifecycle', () => {
  it('picks a safe persisted bound before any unread agent row so unseen tail replies stay unread', () => {
    const userStart = msg({ id: 'u0', author: 'user', type: 'user', read_at: null });
    const readAgent = msg({ id: 'a1', author: 'agent', type: 'result', read_at: '2026-12-22T07:05:00Z', revision: 2 });
    const unreadTail = msg({ id: 'a2', author: 'agent', type: 'result', read_at: null });
    const pendingRow = msg({ id: 'p0', author: 'user', type: 'user', read_at: null });

    // Already-read agent row exists before unread tail -> returns that read agent row (0 unread rows <= a1).
    expect(
      safeSeenRevisionsUntilMessageId([userStart, readAgent, unreadTail], { hasOlder: true }),
    ).toBe('a1');

    // Start of history (`hasOlder: false`) with leading persisted user row before unread agent row -> returns user row.
    expect(
      safeSeenRevisionsUntilMessageId([pendingRow, userStart, unreadTail], {
        pendingIds: new Set(['p0']),
        hasOlder: false,
      }),
    ).toBe('u0');

    // Historical window (`hasOlder: true`) with NO already-read agent row before unread agent row -> returns null (never unsafe).
    expect(
      safeSeenRevisionsUntilMessageId([userStart, unreadTail], { hasOlder: true }),
    ).toBeNull();

    // First row is itself an unread agent row -> returns null.
    expect(safeSeenRevisionsUntilMessageId([unreadTail], { hasOlder: false })).toBeNull();
  });

  it('caps seen_revisions at 20, skips already-seen/acknowledged/in-flight revisions, retries only after failure, and preserves since-line memo', () => {
    const visit = createVisitRevisionTracker();
    const rows: WorkbenchMessage[] = [];
    for (let i = 1; i <= 25; i += 1) {
      const id = `m_${i}`;
      rows.push(
        msg({
          id,
          revision: 2,
          revised_at: '2026-12-22T07:42:00Z',
          read_at: '2026-12-22T07:05:00Z',
          seen_revision: i === 1 ? 2 : null, // m_1 is already covered by row.seen_revision
        }),
      );
      visit.latchSinceLine(rows[rows.length - 1], true);
      visit.markRevisionShown(id, 2);
    }

    // Batch 1: skips m_1 (already seen_revision === 2), caps at 20 items (m_2..m_21).
    const batch1 = visit.takeUnsentSeenRevisions(rows);
    expect(batch1.entries).toHaveLength(MAX_SEEN_REVISIONS_PER_REQUEST);
    expect(batch1.entries[0]).toEqual({ message_id: 'm_2', revision: 2 });
    expect(batch1.entries[19]).toEqual({ message_id: 'm_21', revision: 2 });

    // While batch1 is in flight, taking again returns only the remaining 4 (m_22..m_25), never duplicates.
    const batch2 = visit.takeUnsentSeenRevisions(rows);
    expect(batch2.entries.map((e) => e.message_id)).toEqual(['m_22', 'm_23', 'm_24', 'm_25']);

    // Batch 1 fails -> m_2..m_21 become eligible again on the next natural call; batch 2 succeeds -> m_22..m_25 never sent again.
    batch1.finish(false);
    batch2.finish(true);
    const retryBatch = visit.takeUnsentSeenRevisions(rows);
    expect(retryBatch.entries).toHaveLength(MAX_SEEN_REVISIONS_PER_REQUEST);
    expect(retryBatch.entries.some((e) => e.message_id === 'm_22')).toBe(false);
    retryBatch.finish(true);

    // Everything shown is now acknowledged -> nothing left to send.
    expect(visit.hasUnsentSeenRevisions(rows)).toBe(false);
    expect(visit.takeUnsentSeenRevisions(rows).entries).toEqual([]);

    // The since-line memo is untouched by sending: m_2 still shows its line for this visit.
    expect(visit.peekSinceLine({ ...rows[1], seen_revision: 2 }, true)).toBe(true);
  });
});
