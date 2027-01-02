// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { declareReplayedShell, forgetBootSession, readBootSession, recordBootSession } from './bootSession';
import { OWNER_INSTANCE_CAPABILITIES } from './sessionInfo';

// Forgetting is what keeps a signed-out or revoked reader from being replayed on
// the next cold start, so it must hold even when storage refuses writes.

const TEST_HOME_MARK = 'hm1.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';

const reader = {
  remote: true as const,
  authenticated: true as const,
  email: 'alice@example.com',
  author_id: 'remote:alice',
  instance_kind: 'personal' as const,
  instance_role: 'owner' as const,
  capabilities: OWNER_INSTANCE_CAPABILITIES,
  authorization_state: 'current' as const,
  home_mark: TEST_HOME_MARK,
  // The instance reports when this browser's cookie expires (30 days out).
  session_expires_at: Math.floor(Date.now() / 1000) + 30 * 24 * 3600,
};

function setDocumentHomeMark(mark: string | null) {
  document.head.querySelectorAll('meta[name="avibe-home-mark"]').forEach((el) => el.remove());
  if (mark) {
    const meta = document.createElement('meta');
    meta.name = 'avibe-home-mark';
    meta.content = mark;
    document.head.appendChild(meta);
  }
}

beforeEach(() => {
  setDocumentHomeMark(TEST_HOME_MARK);
});

afterEach(() => {
  vi.restoreAllMocks();
  window.localStorage.clear();
  setDocumentHomeMark(null);
});

describe('forgetting the boot session', () => {
  it('deletes the record even when storage is too full to advance the generation', () => {
    recordBootSession(reader);
    expect(readBootSession()).not.toBeNull();
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('full', 'QuotaExceededError');
    });
    forgetBootSession();
    expect(readBootSession()).toBeNull();
  });

  it('ignores a record written after another tab forgot it, by the generation it carries', () => {
    recordBootSession(reader);
    const lateWrite = window.localStorage.getItem('avibe.boot-session.v1');
    expect(lateWrite).not.toBeNull();
    // Another tab forgets between this tab's generation check and its write...
    forgetBootSession();
    // ...and the write lands afterwards.
    window.localStorage.setItem('avibe.boot-session.v1', lateWrite!);
    expect(readBootSession()).toBeNull();
  });
});

describe('declaring a replayed shell to the phone app', () => {
  // The App uncovers a page shown from its cache only when the page says it
  // will keep its shell offline: in the App, behind a replayable outcome.
  it('says so in the App behind a replayable outcome, and not otherwise', () => {
    const root = document.createElement('html');
    recordBootSession(reader);
    declareReplayedShell(true, root);
    expect(root.dataset.avibeReplayedShell).toBe('1');

    declareReplayedShell(false, root);
    expect(root.dataset.avibeReplayedShell).toBeUndefined();

    forgetBootSession();
    declareReplayedShell(true, root);
    expect(root.dataset.avibeReplayedShell).toBeUndefined();

    // An outcome whose session has expired is not replayed either.
    recordBootSession({ ...reader, session_expires_at: Math.floor(Date.now() / 1000) + 60 });
    declareReplayedShell(true, root, Date.now() + 120_000);
    expect(root.dataset.avibeReplayedShell).toBeUndefined();
  });
});
