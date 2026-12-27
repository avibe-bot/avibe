/* @vitest-environment jsdom */

import { act, cleanup, render, waitFor } from '@testing-library/react';
import { useEffect } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiFetch = vi.hoisted(() => vi.fn());
const showToast = vi.hoisted(() => vi.fn());

vi.mock('../lib/apiFetch', () => ({ apiFetch }));
vi.mock('./ToastContext', () => ({ useToast: () => ({ showToast }) }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import { sessionDraftAttachmentsCache } from '../lib/sessionDraftAttachmentsCache';
import { SessionDraftLocalCache } from '../lib/sessionDraftLocalCache';
import { sessionDraftQuotes } from '../lib/sessionDraftQuotes';
import { rememberSend, UNACKNOWLEDGED_SEND_PREFIX } from '../lib/unacknowledgedSends';
import { setLocalSnapshotPrincipal } from '../lib/localSnapshots';
import { ApiProvider, useApi } from './ApiContext';

let capturedApi: ReturnType<typeof useApi> | null = null;

const CaptureApi = () => {
  const api = useApi();
  useEffect(() => {
    capturedApi = api;
  }, [api]);
  return null;
};

beforeEach(() => {
  window.localStorage.clear();
  sessionDraftQuotes.discardAll();
  apiFetch.mockReset();
  showToast.mockReset();
  capturedApi = null;
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    value: 'visible',
  });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  window.localStorage.clear();
});

describe('ApiProvider session draft reconnect', () => {
  it('syncs restored dirty drafts when a visible provider mounts', async () => {
    const cache = new SessionDraftLocalCache(window.localStorage);
    cache.writeDirty('session-a', 'restored A', 'rev-a');
    apiFetch.mockImplementation(async (_path: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body)) as { text: string };
      return new Response(JSON.stringify({
        ok: true,
        draft: { text: body.text, updated_at: 'synced-a' },
      }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });

    render(<ApiProvider><div /></ApiProvider>);

    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(1));
    expect(apiFetch.mock.calls[0]?.[0]).toBe('/api/sessions/session-a/draft');
    expect(cache.read('session-a')?.dirty).toBe(false);
  });

  it('syncs dirty drafts for every session when the browser comes online', async () => {
    const cache = new SessionDraftLocalCache(window.localStorage);
    cache.writeDirty('session-a', 'offline A', 'rev-a');
    cache.writeDirty('session-b', 'offline B', 'rev-b');
    cache.writeClean('session-c', 'already synced', 'rev-c');
    apiFetch.mockImplementation(async (_path: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body)) as {
        text: string;
        expected_updated_at: string | null;
      };
      return new Response(JSON.stringify({
        ok: true,
        draft: {
          text: body.text,
          updated_at: `synced-${body.expected_updated_at}`,
        },
      }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });

    render(<ApiProvider><div /></ApiProvider>);
    act(() => window.dispatchEvent(new Event('online')));

    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(2));
    const writes = apiFetch.mock.calls.map(([path, init]) => ({
      path,
      body: JSON.parse(String(init?.body)),
    }));
    expect(writes).toEqual(expect.arrayContaining([
      {
        path: '/api/sessions/session-a/draft',
        body: { text: 'offline A', expected_updated_at: 'rev-a', quote: null },
      },
      {
        path: '/api/sessions/session-b/draft',
        body: { text: 'offline B', expected_updated_at: 'rev-b', quote: null },
      },
    ]));
    expect(cache.read('session-a')?.dirty).toBe(false);
    expect(cache.read('session-b')?.dirty).toBe(false);
    expect(cache.read('session-c')).toMatchObject({ text: 'already synced', dirty: false });
  });

  it('bounds a stalled write and releases its reconciled successor', async () => {
    vi.useFakeTimers();
    let putCount = 0;
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (init?.method === 'PUT' && ++putCount === 1) {
        return new Promise<Response>((_resolve, reject) => {
          init.signal?.addEventListener('abort', () => {
            reject(new DOMException('aborted', 'AbortError'));
          }, { once: true });
        });
      }
      if (!init?.method) {
        return new Response(JSON.stringify({ text: '', updated_at: null }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      const body = JSON.parse(String(init.body)) as { text: string };
      return new Response(JSON.stringify({
        ok: true,
        draft: { text: body.text, updated_at: 'second-revision' },
      }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });

    render(<ApiProvider><CaptureApi /></ApiProvider>);
    capturedApi!.cacheSessionDraft('session-a', 'first');
    const first = capturedApi!.setSessionDraft('session-a', 'first');
    await Promise.resolve();
    capturedApi!.cacheSessionDraft('session-a', 'second');
    const second = capturedApi!.setSessionDraft('session-a', 'second');

    await vi.advanceTimersByTimeAsync(12_000);
    await expect(first).resolves.toMatchObject({ ok: false });
    await expect(second).resolves.toMatchObject({ ok: true });
    const writes = apiFetch.mock.calls
      .filter(([, init]) => init?.method === 'PUT')
      .map(([, init]) => JSON.parse(String(init?.body)));
    expect(writes).toEqual([
      { text: 'first', expected_updated_at: null, quote: null },
      { text: 'second', expected_updated_at: null, quote: null },
    ]);
  });

  it('rebases a successor when its timed-out predecessor commits after reconciliation', async () => {
    vi.useFakeTimers();
    const writes: Array<{ text: string; expected_updated_at: string | null }> = [];
    apiFetch.mockImplementation(async (_path: string, init?: RequestInit) => {
      if (!init?.method) {
        return Response.json({ text: '', updated_at: null });
      }
      const body = JSON.parse(String(init.body)) as {
        text: string;
        expected_updated_at: string | null;
      };
      writes.push(body);
      if (writes.length === 1) {
        return new Promise<Response>((_resolve, reject) => {
          init.signal?.addEventListener('abort', () => {
            reject(new DOMException('aborted', 'AbortError'));
          }, { once: true });
        });
      }
      if (writes.length === 2) {
        return Response.json({
          ok: false,
          code: 'draft_conflict',
          draft: { text: 'first', updated_at: 'late-first-revision' },
        }, { status: 409 });
      }
      return Response.json({
        ok: true,
        draft: { text: body.text, updated_at: 'second-revision' },
      });
    });

    render(<ApiProvider><CaptureApi /></ApiProvider>);
    capturedApi!.cacheSessionDraft('session-a', 'first');
    const first = capturedApi!.setSessionDraft('session-a', 'first');
    await Promise.resolve();
    capturedApi!.cacheSessionDraft('session-a', 'second');
    const second = capturedApi!.setSessionDraft('session-a', 'second');

    await vi.advanceTimersByTimeAsync(12_000);
    await expect(first).resolves.toMatchObject({ ok: false });
    await expect(second).resolves.toMatchObject({ ok: true });
    expect(writes).toEqual([
      { text: 'first', expected_updated_at: null, quote: null },
      { text: 'second', expected_updated_at: null, quote: null },
      { text: 'second', expected_updated_at: 'late-first-revision', quote: null },
    ]);
    expect(new SessionDraftLocalCache(window.localStorage).read('session-a')).toMatchObject({
      text: 'second',
      serverUpdatedAt: 'second-revision',
      dirty: false,
    });
  });

  it('gives the quote of one reader to nobody after him, whatever answer is still on its way', async () => {
    let answer!: (response: Response) => void;
    apiFetch.mockImplementation(() => new Promise<Response>((resolve) => { answer = resolve; }));
    render(<ApiProvider><CaptureApi /></ApiProvider>);
    const quote = { message_id: 'report', number: 9, author: 'agent', author_name: null, at: 'then', state: 'ok' as const, text: 'His words', selection: 'His words' };
    const reading = capturedApi!.getSessionDraft('session-a');
    sessionDraftQuotes.discardAll(); // The sign-out.
    answer(Response.json({ text: '', updated_at: 'rev-a', quote }));
    await reading;
    expect(sessionDraftQuotes.get('session-a')).toBeNull();

    const next = capturedApi!.getSessionDraft('session-a');
    answer(Response.json({ text: 'and more', updated_at: 'rev-b', quote }));
    expect(await next).toEqual({ text: 'and more' });
    expect(sessionDraftQuotes.get('session-a')).toEqual(quote);
  });

  it.each([
    ['keeps no draft of this reader', {}, 'First line', true, { stored: false }],
    ['stored it without the quote of a message taken back', {}, undefined, false],
    ['found the words between two cells', { quote: { message_id: 'report', selection: 'Login | slow', text: 'Login | slow', state: 'ok' } }, 'Login | slow', false],
  ])('keeps a quote alone when the instance %s', async (_, held, shown, dirty, more = {}) => {
    apiFetch.mockImplementation(async () => Response.json({ ok: true, ...more, draft: { text: '', updated_at: 'rev-a', ...held } }));
    render(<ApiProvider><CaptureApi /></ApiProvider>);
    sessionDraftQuotes.set('session-a', { message_id: 'report', number: null, author: 'agent', author_name: null, at: 'then', state: 'ok', text: 'First line', selection: 'quote' in held ? 'Login slow' : null });
    expect(await capturedApi!.setSessionDraft('session-a', '')).toMatchObject({ ok: !dirty });
    expect(sessionDraftQuotes.get('session-a')?.text).toBe(shown);
    expect(new SessionDraftLocalCache(window.localStorage).read('session-a')?.dirty ?? false).toBe(dirty);
  });

  it.each([
    ['told more exactly', { message_id: 'report', selection: 'Login | slow', text: 'Login | slow', state: 'ok' }, 'Login | slow'],
    ['of a message taken back', undefined, undefined],
  ])('keeps a quote %s as it was saved when a read from before lands after it', async (_, held, shown) => {
    let read!: (response: Response) => void;
    apiFetch.mockImplementation(async (_path: string, init?: RequestInit) => (init?.method === 'PUT'
      ? Response.json({ ok: true, draft: { text: 'typed', updated_at: 'rev-b', ...(held ? { quote: held } : {}) } })
      : new Promise<Response>((resolve) => { read = resolve; })));
    render(<ApiProvider><CaptureApi /></ApiProvider>);
    sessionDraftQuotes.set('session-a', { message_id: 'report', number: null, author: 'agent', author_name: null, at: 'then', state: 'ok', text: 'Login slow', selection: 'Login slow' });
    const reading = capturedApi!.getSessionDraft('session-a');
    await capturedApi!.setSessionDraft('session-a', 'typed');
    expect(sessionDraftQuotes.get('session-a')?.text).toBe(shown);
    read(Response.json({ text: '', updated_at: 'rev-a' }));
    expect((await reading).text).toBe('typed');
    expect(sessionDraftQuotes.get('session-a')?.text).toBe(shown);
  });

  it('rebases and retries text restored after a rejected send', async () => {
    let resolveDraft!: (response: Response) => void;
    const draft = new Promise<Response>((resolve) => { resolveDraft = resolve; });
    apiFetch.mockImplementation(async (_path: string, init?: RequestInit) => {
      if (!init?.method) return draft;
      const body = JSON.parse(String(init.body)) as { text: string };
      return new Response(JSON.stringify({
        ok: true,
        draft: { text: body.text, updated_at: 'restored-revision' },
      }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });

    render(<ApiProvider><CaptureApi /></ApiProvider>);
    capturedApi!.cacheSessionDraft('session-a', 'submitted');
    capturedApi!.cacheSessionDraft('session-a', '');
    const recovery = capturedApi!.recoverSessionDraftAfterRejectedSend('session-a');
    capturedApi!.cacheSessionDraft('session-a', 'submitted');
    resolveDraft(new Response(JSON.stringify({ text: '', updated_at: 'clear-revision' }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    }));
    await recovery;

    const write = apiFetch.mock.calls.find(([, init]) => init?.method === 'PUT');
    expect(JSON.parse(String(write?.[1]?.body))).toEqual({
      text: 'submitted',
      expected_updated_at: 'clear-revision',
      quote: null,
    });
  });

  it('rebases text typed while an accepted send advances the draft revision', async () => {
    let resolveStaleWrite!: (response: Response) => void;
    const staleWrite = new Promise<Response>((resolve) => { resolveStaleWrite = resolve; });
    let putCount = 0;
    apiFetch.mockImplementation(async (_path: string, init?: RequestInit) => {
      if (++putCount === 1) return staleWrite;
      const body = JSON.parse(String(init?.body)) as { text: string };
      return new Response(JSON.stringify({
        ok: true,
        draft: { text: body.text, updated_at: 'next-revision' },
      }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });

    render(<ApiProvider><CaptureApi /></ApiProvider>);
    capturedApi!.cacheSessionDraft('session-a', 'submitted');
    capturedApi!.cacheSessionDraft('session-a', '');
    capturedApi!.cacheSessionDraft('session-a', 'next prompt');
    const stale = capturedApi!.setSessionDraft('session-a', 'next prompt');
    await Promise.resolve();

    await capturedApi!.reconcileSessionDraftAfterSend('session-a', {
      text: '',
      updated_at: 'clear-revision',
    });
    resolveStaleWrite(new Response(JSON.stringify({
      ok: true,
      draft: { text: 'next prompt', updated_at: 'stale-write-revision' },
    }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    }));
    await stale;

    const writes = apiFetch.mock.calls.map(([, init]) => JSON.parse(String(init?.body)));
    expect(writes).toEqual([
      { text: 'next prompt', expected_updated_at: null, quote: null },
      { text: 'next prompt', expected_updated_at: 'clear-revision', quote: null },
    ]);
    const cache = new SessionDraftLocalCache(window.localStorage);
    expect(cache.read('session-a')).toMatchObject({
      text: 'next prompt',
      serverUpdatedAt: 'next-revision',
      dirty: false,
    });
  });

  it('preserves unsent draft text locally (rebased to null)', () => {
    render(<ApiProvider><CaptureApi /></ApiProvider>);
    capturedApi!.cacheSessionDraft('session-a', 'kept across archive');
    const archived = vi.fn();
    capturedApi!.onSessionArchived(archived);

    act(() => capturedApi!.convergeSessionArchived('session-a'));

    expect(archived).toHaveBeenCalledWith('session-a');
    expect(new SessionDraftLocalCache(window.localStorage).read('session-a')).toMatchObject({
      text: 'kept across archive',
      serverUpdatedAt: null,
      dirty: true,
    });
    expect(capturedApi!.getCachedSessionDraft('session-a')).toBe('kept across archive');
  });

  it('keeps all he had in a topic that was only ended: what was on its way, his photo and his words', async () => {
    setLocalSnapshotPrincipal('local');
    render(<ApiProvider><CaptureApi /></ApiProvider>);
    const photo = [{ token: 't1', name: 'photo.png', mime: 'image/png', size: 42, kind: 'image', url: '/api/media/t1' }] as never;
    const sends = () => Object.keys(window.localStorage).filter((key) => key.startsWith(UNACKNOWLEDGED_SEND_PREFIX)).length;
    for (const [id, kept] of [['topk7m2x9qf4c', 1], ['session-a', 0]] as const) {
      const before = sends();
      rememberSend({ sessionId: id, clientId: `c-${id}`, text: 'on its way', attachments: [] });
      sessionDraftAttachmentsCache.write(id, photo);
      capturedApi!.cacheSessionDraft(id, 'typed here');
      act(() => capturedApi!.convergeSessionArchived(id));
      expect([sends() - before, sessionDraftAttachmentsCache.read(id).length]).toEqual([kept, kept]);
    }
    apiFetch.mockImplementation(async () => Response.json({
      session: { id: 'topk7m2x9qf4c', status: 'archived' }, messages: [], draft: { text: '', updated_at: null },
    }));
    const opened = await act(async () => capturedApi!.getSessionBootstrap('topk7m2x9qf4c'));
    expect(opened.draft?.text).toBe('typed here');
    expect(sends()).toBe(1);
  });

  it('Finding A: keeps unsent local draft dirty when PUT /draft on an archived chat answers 200 with blank draft through retryAll', async () => {
    const cache = new SessionDraftLocalCache(window.localStorage);
    cache.writeDirty('session-arch', 'unsent words across archive', null);

    // First sync (while archived): server answers 200 { ok: true, draft: { text: '', updated_at: null } }.
    // Second sync (after Bring back): server accepts and returns the saved text.
    apiFetch
      .mockResolvedValueOnce(
        Response.json({ ok: true, draft: { text: '', updated_at: null } }),
      )
      .mockResolvedValueOnce(
        Response.json({ ok: true, draft: { text: 'unsent words across archive', updated_at: 'rev-restored' } }),
      );

    render(<ApiProvider><CaptureApi /></ApiProvider>);

    // Initial mount runs retryAll -> receives archived blank 200 -> MUST keep dirty local text!
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(1));
    await act(async () => {
      await Promise.resolve();
    });
    expect(cache.read('session-arch')).toMatchObject({
      text: 'unsent words across archive',
      dirty: true,
    });
    expect(capturedApi!.getCachedSessionDraft('session-arch')).toBe('unsent words across archive');

    // After Bring back, next online retryAll syncs the kept words cleanly.
    await act(async () => {
      window.dispatchEvent(new Event('online'));
    });
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(cache.read('session-arch')).toMatchObject({
        text: 'unsent words across archive',
        dirty: false,
        serverUpdatedAt: 'rev-restored',
      }),
    );
  });

  it('Item 5: keeps unsent partner-topic draft dirty when PUT /draft answers 200 with a different non-blank server draft', async () => {
    const cache = new SessionDraftLocalCache(window.localStorage);
    cache.writeDirty('top1234567890', 'first half and second half', null);

    // Archiving a partner topic leaves its old server draft intact: PUT /draft
    // answers 200 with the old non-blank text ('first half'), not what we sent.
    apiFetch
      .mockResolvedValueOnce(
        Response.json({ ok: true, draft: { text: 'first half', updated_at: 'rev-old' } }),
      )
      .mockResolvedValueOnce(
        Response.json({ ok: true, draft: { text: 'first half and second half', updated_at: 'rev-2' } }),
      );

    render(<ApiProvider><CaptureApi /></ApiProvider>);

    // Initial mount runs retryAll -> receives mismatched non-blank 200 -> MUST keep full local text dirty!
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(1));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(cache.read('top1234567890')).toMatchObject({
      text: 'first half and second half',
      dirty: true,
    });
    expect(capturedApi!.getCachedSessionDraft('top1234567890')).toBe('first half and second half');

    // After Bring back, retryAll receives matching text -> cleanly synced!
    await act(async () => {
      window.dispatchEvent(new Event('online'));
    });
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(cache.read('top1234567890')).toMatchObject({
        text: 'first half and second half',
        dirty: false,
        serverUpdatedAt: 'rev-2',
      }),
    );
  });
});
