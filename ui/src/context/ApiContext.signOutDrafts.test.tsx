/* @vitest-environment jsdom */

import { act, cleanup, render, waitFor } from '@testing-library/react';
import { useEffect } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiFetch = vi.hoisted(() => vi.fn());

vi.mock('../lib/apiFetch', () => ({ apiFetch }));
vi.mock('./ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import { clearLocalSnapshots, setLocalSnapshotPrincipal } from '../lib/localSnapshots';
import { SessionDraftLocalCache } from '../lib/sessionDraftLocalCache';
import { sessionDraftAttachmentsCache } from '../lib/sessionDraftAttachmentsCache';
import { SIGN_OUT_GENERATION_KEY } from '../lib/signOutGeneration';
import { OWNER_INSTANCE_CAPABILITIES } from '../lib/sessionInfo';
import { ApiProvider, useApi } from './ApiContext';

// A signed-out identity's unsent drafts, its queued writes and the answers to
// requests it started do not outlive the sign-out, while the same person losing
// the network keeps theirs (docs: lib/sessionDraftPersistence).

let api: ReturnType<typeof useApi> | null = null;
const CaptureApi = () => {
  const value = useApi();
  useEffect(() => {
    api = value;
  }, [value]);
  return null;
};

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((next) => {
    resolve = next;
  });
  return { promise, resolve };
};

const draftKeys = () => Object.keys(window.localStorage).filter((key) => key.startsWith('avibe.session-draft'));
const draftPuts = () => apiFetch.mock.calls.filter(([path, init]) => (
  String(path).endsWith('/draft') && init?.method === 'PUT'
));
const accepted = (text: string, updatedAt: string) => Response.json({ ok: true, draft: { text, updated_at: updatedAt } });
const networkError = () => new TypeError('Failed to fetch');

const signedIn = {
  remote: true as const,
  authenticated: true as const,
  email: 'a@example.com',
  instance_kind: 'personal' as const,
  instance_role: 'owner' as const,
  capabilities: OWNER_INSTANCE_CAPABILITIES,
  authorization_state: 'current' as const,
  session_expires_at: Math.floor(Date.now() / 1000) + 3600,
  author_id: 'remote:user-a',
};

type Handler = (path: string, init?: RequestInit) => Promise<Response> | Response;
const serve = (draftWrite: Handler, authSession: () => unknown = () => ({})) => {
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/auth/logout') return Response.json({ ok: true });
    if (path === '/api/session') return Response.json(authSession());
    if (String(path).endsWith('/draft')) {
      if (init?.method === 'PUT') return draftWrite(path, init);
      return Response.json({ text: '', updated_at: null });
    }
    return Response.json({});
  });
};

const mount = async () => {
  const view = render(<ApiProvider><CaptureApi /></ApiProvider>);
  await waitFor(() => expect(api).not.toBeNull());
  return view;
};

beforeEach(() => {
  window.localStorage.clear();
  apiFetch.mockReset();
  api = null;
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
  setLocalSnapshotPrincipal('remote:user-a');
});

afterEach(async () => {
  cleanup();
  setLocalSnapshotPrincipal(null);
  window.localStorage.clear();
  await clearLocalSnapshots();
});

describe('local drafts and a sign-out', () => {
  it('clears dirty drafts, their attachments and the queue, and a remount sends nothing', async () => {
    serve(() => { throw networkError(); });
    const view = await mount();
    api!.cacheSessionDraft('session-a', 'unsent text');
    await api!.setSessionDraft('session-a', 'unsent text');
    sessionDraftAttachmentsCache.write('session-a', [
      { token: 't1', name: 'a.png', mime: 'image/png', size: 1, kind: 'image', url: '/u/t1' },
    ]);
    expect(new SessionDraftLocalCache(window.localStorage).read('session-a')).toMatchObject({ dirty: true });
    const putsBefore = draftPuts().length;

    await act(async () => {
      await api!.signOut();
    });

    expect(draftKeys()).toEqual([]);
    expect(api!.getCachedSessionDraft('session-a')).toBeNull();
    expect(sessionDraftAttachmentsCache.read('session-a')).toEqual([]);
    view.unmount();

    api = null;
    await mount();
    act(() => window.dispatchEvent(new Event('online')));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(draftPuts().length).toBe(putsBefore);
    expect(new SessionDraftLocalCache(window.localStorage).read('session-a')).toBeNull();
  });

  it('refuses a draft written after the sign-out, such as a pending autosave', async () => {
    serve(() => accepted('x', 'rev'));
    await mount();
    await act(async () => {
      await api!.signOut();
    });

    api!.cacheSessionDraft('session-a', 'typed after');
    const result = await api!.setSessionDraft('session-a', 'typed after');

    expect(result).toMatchObject({ ok: false });
    expect(draftKeys()).toEqual([]);
    expect(draftPuts()).toHaveLength(0);
  });

  it('ignores the answer to a write that was in flight when the reader signed out', async () => {
    const inFlight = deferred<Response>();
    serve(() => inFlight.promise);
    await mount();
    api!.cacheSessionDraft('session-a', 'in flight');
    const saving = api!.setSessionDraft('session-a', 'in flight');
    await waitFor(() => expect(draftPuts()).toHaveLength(1));

    await act(async () => {
      await api!.signOut();
    });
    inFlight.resolve(accepted('in flight', 'rev-1'));

    await expect(saving).resolves.toMatchObject({ ok: false });
    expect(draftKeys()).toEqual([]);
  });

  it('keeps a later identity\'s state when an earlier identity\'s write and read answer late', async () => {
    const lateWrite = deferred<Response>();
    const lateRead = deferred<Response>();
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/auth/logout') return Response.json({ ok: true });
      if (init?.method === 'PUT' && !String(init.body).includes('second reader')) return lateWrite.promise;
      if (init?.method === 'PUT') return new Promise<Response>(() => {});
      if (String(path).endsWith('/draft')) return lateRead.promise;
      return Response.json({});
    });
    await mount();
    api!.cacheSessionDraft('session-a', 'first reader');
    const firstWrite = api!.setSessionDraft('session-a', 'first reader');
    const firstRead = api!.getSessionDraft('session-a');
    await waitFor(() => expect(draftPuts()).toHaveLength(1));

    await act(async () => {
      await api!.signOut();
    });
    // Another reader signs in on this browser and types into the same session id.
    act(() => setLocalSnapshotPrincipal('remote:user-b'));
    api!.cacheSessionDraft('session-a', 'second reader');

    lateWrite.resolve(accepted('first reader', 'rev-first'));
    lateRead.resolve(Response.json({ text: 'first reader on the server', updated_at: 'rev-first' }));
    await expect(firstWrite).resolves.toMatchObject({ ok: false });
    await expect(firstRead).resolves.toEqual({ text: '' });

    expect(api!.getCachedSessionDraft('session-a')).toBe('second reader');
    expect(new SessionDraftLocalCache(window.localStorage).read('session-a')).toMatchObject({
      text: 'second reader',
      dirty: true,
    });
    expect(draftKeys().join('\n')).not.toContain('rev-first');
  });

  it('shows and sends nothing of an earlier identity to another account on the same browser', async () => {
    serve(() => { throw networkError(); });
    const first = await mount();
    api!.cacheSessionDraft('session-a', 'private words');
    await api!.setSessionDraft('session-a', 'private words');
    await act(async () => {
      await api!.signOut();
    });
    first.unmount();

    api = null;
    act(() => setLocalSnapshotPrincipal('remote:user-b'));
    apiFetch.mockClear();
    serve(() => accepted('', 'rev'));
    await mount();
    act(() => window.dispatchEvent(new Event('online')));
    const shown = await api!.getSessionDraft('session-a');
    await new Promise((resolve) => setTimeout(resolve, 20));

    expect(api!.getCachedSessionDraft('session-a')).toBeNull();
    expect(shown).toEqual({ text: '' });
    expect(JSON.stringify(apiFetch.mock.calls)).not.toContain('private words');
    expect(draftPuts()).toHaveLength(0);
    expect(draftKeys().join('\n')).not.toContain('private words');
  });

  it('keeps and re-sends the same identity\'s drafts after the network drops and returns', async () => {
    let online = false;
    serve(async (_path, init) => {
      if (!online) throw networkError();
      const body = JSON.parse(String(init?.body)) as { text: string };
      return accepted(body.text, 'rev-after-recovery');
    });
    await mount();
    api!.cacheSessionDraft('session-a', 'kept through the outage');
    await api!.setSessionDraft('session-a', 'kept through the outage');
    // What a quota failure or an access change runs; drafts are not part of it.
    await clearLocalSnapshots();
    const cache = new SessionDraftLocalCache(window.localStorage);
    expect(cache.read('session-a')).toMatchObject({ text: 'kept through the outage', dirty: true });

    online = true;
    act(() => window.dispatchEvent(new Event('online')));

    await waitFor(() => expect(cache.read('session-a')?.dirty).toBe(false));
    const resent = draftPuts().map(([, init]) => JSON.parse(String(init?.body)).text);
    expect(resent.at(-1)).toBe('kept through the outage');
    expect(api!.getCachedSessionDraft('session-a')).toBe('kept through the outage');
  });

  it('lets go of drafts, in memory and in storage, when another tab signs out', async () => {
    serve(() => { throw networkError(); });
    await mount();
    api!.cacheSessionDraft('session-a', 'held by this tab');
    await api!.setSessionDraft('session-a', 'held by this tab');
    const putsBefore = draftPuts().length;

    // The other tab bumps the shared generation; this one only hears the event.
    window.localStorage.setItem(SIGN_OUT_GENERATION_KEY, '1');
    act(() => {
      window.dispatchEvent(new StorageEvent('storage', { key: SIGN_OUT_GENERATION_KEY, newValue: '1' }));
    });

    expect(draftKeys()).toEqual([]);
    expect(api!.getCachedSessionDraft('session-a')).toBeNull();
    api!.cacheSessionDraft('session-a', 'typed afterwards');
    act(() => window.dispatchEvent(new Event('online')));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(draftKeys()).toEqual([]);
    expect(draftPuts().length).toBe(putsBefore);
  });

  it('accepts drafts again when another tab signed out and back in as the same reader', async () => {
    serve(() => { throw networkError(); }, () => signedIn);
    await mount();
    api!.cacheSessionDraft('session-a', 'before');

    window.localStorage.setItem(SIGN_OUT_GENERATION_KEY, '1');
    act(() => {
      window.dispatchEvent(new StorageEvent('storage', { key: SIGN_OUT_GENERATION_KEY, newValue: '1' }));
    });
    expect(draftKeys()).toEqual([]);

    await waitFor(() => {
      api!.cacheSessionDraft('session-a', 'typed after the other tab came back');
      expect(api!.getCachedSessionDraft('session-a')).toBe('typed after the other tab came back');
    });
    expect(new SessionDraftLocalCache(window.localStorage).read('session-a')).toMatchObject({ dirty: true });
  });

  it('stays closed to drafts while the instance no longer names a reader', async () => {
    serve(() => { throw networkError(); }, () => ({ remote: true, authenticated: false }));
    await mount();

    window.localStorage.setItem(SIGN_OUT_GENERATION_KEY, '1');
    act(() => {
      window.dispatchEvent(new StorageEvent('storage', { key: SIGN_OUT_GENERATION_KEY, newValue: '1' }));
    });
    await waitFor(() => expect(apiFetch.mock.calls.some(([path]) => path === '/api/session')).toBe(true));
    await new Promise((resolve) => setTimeout(resolve, 20));

    api!.cacheSessionDraft('session-a', 'typed with nobody signed in');
    expect(api!.getCachedSessionDraft('session-a')).toBeNull();
    expect(draftKeys()).toEqual([]);
  });
});
