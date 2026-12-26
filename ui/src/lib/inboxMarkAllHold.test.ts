import { describe, expect, it } from 'vitest';

import {
  collectHeldCommits,
  dropFromHold,
  projectDisplayedUnread,
  reconcileHoldWithServer,
  startOrJoinMarkAllHold,
} from './inboxMarkAllHold';

describe('inboxMarkAllHold', () => {
  it('handles 3 held -> 3 again -> 4 -> undo', () => {
    const ids = new Map<string, string | undefined>([['ses_a', 'msg_3']]);
    let server: Record<string, number> = { ses_a: 3 };
    let hold = startOrJoinMarkAllHold(null, 1, server, ids);
    expect(hold).not.toBeNull();
    expect(projectDisplayedUnread(server, hold)).toEqual({});

    // Server re-reports 3 during the hold: stays 0.
    hold = reconcileHoldWithServer(hold, server);
    expect(projectDisplayedUnread(server, hold)).toEqual({});

    // New reply arrives (4): shows 1 on top, keeps untilMessageId = msg_3.
    server = { ses_a: 4 };
    hold = reconcileHoldWithServer(hold, server);
    expect(projectDisplayedUnread(server, hold)).toEqual({ ses_a: 1 });
    expect(collectHeldCommits(hold)).toEqual([{ sessionId: 'ses_a', untilMessageId: 'msg_3', cleared: 3 }]);

    // Undo drops the hold: displayed count is what the server currently says (4, not 3).
    hold = null;
    expect(projectDisplayedUnread(server, hold)).toEqual({ ses_a: 4 });
  });

  it('lowers cleared on 3 -> 0 -> 1 (and 3 -> 2 -> 3) so a later reply is never hidden', () => {
    const ids = new Map<string, string | undefined>([['ses_a', 'msg_3'], ['ses_b', 'msg_b3']]);
    let server: Record<string, number> = { ses_a: 3, ses_b: 3 };
    let hold = startOrJoinMarkAllHold(null, 1, server, ids);
    expect(projectDisplayedUnread(server, hold)).toEqual({});

    // ses_a read on another device (0); ses_b partially read (2).
    server = { ses_b: 2 };
    hold = reconcileHoldWithServer(hold, server);
    expect(hold?.entries.has('ses_a')).toBe(false);
    expect(hold?.entries.get('ses_b')?.cleared).toBe(2);
    expect(projectDisplayedUnread(server, hold)).toEqual({});

    // New reply arrives on both: ses_a -> 1 (visible immediately, not committed by hold);
    // ses_b -> 3 (1 visible on top, commits up to msg_b3).
    server = { ses_a: 1, ses_b: 3 };
    hold = reconcileHoldWithServer(hold, server);
    expect(projectDisplayedUnread(server, hold)).toEqual({ ses_a: 1, ses_b: 1 });
    expect(collectHeldCommits(hold)).toEqual([{ sessionId: 'ses_b', untilMessageId: 'msg_b3', cleared: 2 }]);
  });

  it('shows an event for a conversation that was not unread at the tap', () => {
    const ids = new Map<string, string | undefined>([['ses_a', 'msg_1']]);
    const hold = startOrJoinMarkAllHold(null, 1, { ses_a: 2 }, ids);
    const server = { ses_a: 2, ses_fresh: 1 };
    const nextHold = reconcileHoldWithServer(hold, server);
    expect(projectDisplayedUnread(server, nextHold)).toEqual({ ses_fresh: 1 });
    expect(collectHeldCommits(nextHold)).toEqual([{ sessionId: 'ses_a', untilMessageId: 'msg_1', cleared: 2 }]);
  });

  it('joins a second tap on Mark all read into the same hold (both new sessions and new replies)', () => {
    const ids1 = new Map<string, string | undefined>([['ses_a', 'msg_a2']]);
    let hold = startOrJoinMarkAllHold(null, 1, { ses_a: 2 }, ids1);

    // New reply on ses_a (2 -> 3) plus a newly unread ses_b (1).
    const server2 = { ses_a: 3, ses_b: 1 };
    hold = reconcileHoldWithServer(hold, server2);
    expect(projectDisplayedUnread(server2, hold)).toEqual({ ses_a: 1, ses_b: 1 });

    // Second tap joins the same hold with updated preview_message_ids.
    const ids2 = new Map<string, string | undefined>([['ses_a', 'msg_a3'], ['ses_b', 'msg_b1']]);
    hold = startOrJoinMarkAllHold(hold, 2, server2, ids2);
    expect(hold?.token).toBe(2);
    expect(projectDisplayedUnread(server2, hold)).toEqual({});
    expect(collectHeldCommits(hold)).toEqual([
      { sessionId: 'ses_a', untilMessageId: 'msg_a3', cleared: 3 },
      { sessionId: 'ses_b', untilMessageId: 'msg_b1', cleared: 1 },
    ]);

    // A third tap while nothing is visibly unread is a no-op (returns null).
    expect(startOrJoinMarkAllHold(hold, 3, server2, ids2)).toBeNull();
  });

  it('handles unloaded sessions without preview_message_id and failed-write / single-read handoff', () => {
    // ses_far is beyond page 1 (no preview_message_id), ses_ok is also unloaded.
    let hold = startOrJoinMarkAllHold(null, 1, { ses_far: 2, ses_ok: 1 }, new Map());
    expect(projectDisplayedUnread({ ses_far: 2, ses_ok: 1 }, hold)).toEqual({});

    // A new reply arrives on ses_far (2 -> 3), none on ses_ok (still 1).
    const server = { ses_far: 3, ses_ok: 1 };
    hold = reconcileHoldWithServer(hold, server);
    expect(projectDisplayedUnread(server, hold)).toEqual({ ses_far: 1 });
    // ses_far has no untilMessageId and a new reply came -> skipped on commit; ses_ok writes without until.
    expect(collectHeldCommits(hold)).toEqual([{ sessionId: 'ses_ok', untilMessageId: undefined, cleared: 1 }]);

    // Dropping a single session when direct markRead takes over leaves only the rest.
    const afterDrop = dropFromHold(hold, 'ses_ok');
    expect(afterDrop?.entries.has('ses_ok')).toBe(false);
    expect(dropFromHold(afterDrop, 'ses_far')).toBeNull();

    // Unbounded pending in-flight write hides count; bounded pending write keeps remainder (4 - 3 = 1);
    // when a new hold overlaps a bounded pending write (second tap on Mark all read), the larger cleared wins (4 -> 0);
    // when write fails and pending is cleared, full server count restores.
    expect(projectDisplayedUnread({ ses_ok: 1 }, null, new Map([['ses_ok', null]]))).toEqual({});
    expect(projectDisplayedUnread({ ses_a: 4 }, null, new Map([['ses_a', 3]]))).toEqual({ ses_a: 1 });
    const overlapHold = startOrJoinMarkAllHold(null, 2, { ses_a: 4 }, new Map([['ses_a', 'msg_a4']]), new Map([['ses_a', 3]]));
    expect(overlapHold?.entries.get('ses_a')?.cleared).toBe(4);
    expect(projectDisplayedUnread({ ses_a: 4 }, overlapHold, new Map([['ses_a', 3]]))).toEqual({});
    expect(projectDisplayedUnread({ ses_ok: 1 }, null, new Map())).toEqual({ ses_ok: 1 });
  });
});
