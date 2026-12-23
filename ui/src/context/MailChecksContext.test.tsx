/* @vitest-environment jsdom */

import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError, MailCheckLostAnswerError, type MailCheckAnswerResponse, type MailCheckCard, type WorkbenchEventHandlers } from './ApiContext';
import { createInitialVaultApi } from '../lib/apiClient/domains/initialCoreApi';
import type { ApiTransport } from '../lib/apiClient/transport';
import { useMailChecksSource } from './MailChecksContext';
import { ToastContext } from './ToastContext';

const showToast = vi.hoisted(() => vi.fn());
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

const toastWrapper = ({ children }: { children: ReactNode }) => (
  <ToastContext.Provider value={{ showToast }}>{children}</ToastContext.Provider>
);

const api = vi.hoisted(() => ({
  getMailChecks: vi.fn(),
  answerMailCheck: vi.fn(),
  connectWorkbenchEvents: vi.fn(),
}));
const authorization = vi.hoisted(() => ({
  capabilities: { is_instance_owner: true },
  mailboxEnabled: true as boolean | undefined,
}));

vi.mock('./ApiContext', async (original) => ({
  ...(await original<typeof import('./ApiContext')>()),
  useApi: () => api,
}));
vi.mock('./InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => authorization,
}));

const sampleCard = (over: Partial<MailCheckCard> = {}): MailCheckCard => ({
  instance_id: 'inst-harbor',
  key_id: 'key-1',
  address: 'harbor.avibe.email',
  cause: 'key',
  can_confirm: true,
  state: 'open',
  letters: 2,
  placed_at: '2026-12-23T06:00:00Z',
  answered_at: null,
  bot: { handle: 'release', session_id: 'ses_release', name: 'Release lead' },
  ...over,
});

let handlers: WorkbenchEventHandlers | null = null;

beforeEach(() => {
  authorization.capabilities.is_instance_owner = true;
  authorization.mailboxEnabled = true;
  handlers = null;
  api.connectWorkbenchEvents.mockImplementation((next: WorkbenchEventHandlers) => {
    handlers = next;
    return () => {};
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('useMailChecksSource', () => {
  it('loads and subscribes to nothing when mailbox is off, missing from /api/session, or viewer is not the owner', () => {
    authorization.mailboxEnabled = undefined;
    const missing = renderHook(() => useMailChecksSource());
    expect(missing.result.current.enabled).toBe(false);
    expect(missing.result.current.checks).toEqual([]);
    expect(missing.result.current.openChecks).toEqual([]);
    expect(api.getMailChecks).not.toHaveBeenCalled();
    expect(api.connectWorkbenchEvents).not.toHaveBeenCalled();
    missing.unmount();

    authorization.mailboxEnabled = false;
    const off = renderHook(() => useMailChecksSource());
    expect(off.result.current.enabled).toBe(false);
    expect(off.result.current.checks).toEqual([]);
    expect(off.result.current.openChecks).toEqual([]);
    expect(api.getMailChecks).not.toHaveBeenCalled();
    expect(api.connectWorkbenchEvents).not.toHaveBeenCalled();
    off.unmount();

    authorization.mailboxEnabled = true;
    authorization.capabilities.is_instance_owner = false;
    const member = renderHook(() => useMailChecksSource());
    expect(member.result.current.enabled).toBe(false);
    expect(api.getMailChecks).not.toHaveBeenCalled();
    expect(api.connectWorkbenchEvents).not.toHaveBeenCalled();
  });

  it('sends the exact four values from the clicked snapshot, deduplicates double clicks, and clears busy on failure', async () => {
    const initial = sampleCard({ key_id: 'key-old', address: 'old.avibe.email', cause: 'key' });
    const newer = sampleCard({ key_id: 'key-new', address: 'new.avibe.email', cause: 'moved' });
    api.getMailChecks.mockResolvedValueOnce({ checks: [initial] });

    let resolveAnswer!: (value: MailCheckAnswerResponse) => void;
    api.answerMailCheck.mockImplementationOnce(
      () => new Promise<MailCheckAnswerResponse>((resolve) => { resolveAnswer = resolve; }),
    );

    const { result } = renderHook(() => useMailChecksSource());
    await waitFor(() => expect(result.current.checks).toEqual([initial]));

    // Newer card lands via event, but user clicked the earlier on-screen snapshot.
    api.getMailChecks.mockResolvedValueOnce({ checks: [newer] });
    act(() => handlers?.onMailChecksUpdated?.());
    await waitFor(() => expect(result.current.checks).toEqual([newer]));

    const snapshot = {
      instance_id: initial.instance_id,
      key_id: initial.key_id,
      address: initial.address,
      cause: initial.cause,
    };
    let p1!: Promise<void>;
    let p2!: Promise<void>;
    act(() => {
      p1 = result.current.answer(snapshot, 'yes');
      p2 = result.current.answer(snapshot, 'no'); // Double-click while in flight must be ignored.
    });
    expect(api.answerMailCheck).toHaveBeenCalledTimes(1);
    expect(api.answerMailCheck).toHaveBeenCalledWith({
      instance_id: 'inst-harbor',
      key_id: 'key-old',
      address: 'old.avibe.email',
      cause: 'key',
      answer: 'yes',
    });
    expect(result.current.pendingByInstance['inst-harbor']).toBe('yes');

    const kept = sampleCard({ ...newer, state: 'kept', answered_at: '2026-12-23T06:10:00Z' });
    await act(async () => {
      resolveAnswer({ status: 200, card: kept });
      await Promise.all([p1, p2]);
    });
    expect(result.current.pendingByInstance['inst-harbor']).toBeUndefined();
    expect(result.current.checks).toEqual([kept]);
    expect(result.current.openChecks).toEqual([]);
  });

  it('never silences failed calls: 503 to no, 500, and network failure keep the card and show an error toast', async () => {
    const open = sampleCard();
    api.getMailChecks.mockResolvedValueOnce({ checks: [open] });
    const { result } = renderHook(() => useMailChecksSource(), { wrapper: toastWrapper });
    await waitFor(() => expect(result.current.checks).toEqual([open]));
    const snap = { instance_id: open.instance_id, key_id: open.key_id, address: open.address, cause: open.cause };

    // 503 to `yes`: uses the inline `later` notice, NOT the generic error toast.
    api.answerMailCheck.mockResolvedValueOnce({ status: 503, error: 'later' });
    await act(async () => {
      await result.current.answer(snap, 'yes');
    });
    expect(result.current.checks).toEqual([open]);
    expect(result.current.noticeByInstance['inst-harbor']).toBe('later');
    expect(showToast).not.toHaveBeenCalled();

    // 503 to `no`: keeps the card unchanged, clears inline `later` notice, shows ordinary error toast.
    api.answerMailCheck.mockResolvedValueOnce({ status: 503, error: 'later' });
    await act(async () => {
      await result.current.answer(snap, 'no');
    });
    expect(result.current.checks).toEqual([open]);
    expect(result.current.noticeByInstance['inst-harbor']).toBeUndefined();
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(showToast).toHaveBeenLastCalledWith('mailCheck.answerFailed', 'error', undefined, {
      replaceKey: 'mail-check-error:inst-harbor',
    });

    // 500 server error (HTTP response received): certain it wasn't saved; shows answerFailed.
    api.answerMailCheck.mockRejectedValueOnce(new ApiError('Request failed: /api/mail/checks/answer (500)', 500, null));
    await act(async () => {
      await result.current.answer(snap, 'no');
    });
    expect(result.current.checks).toEqual([open]);
    expect(showToast).toHaveBeenCalledTimes(2);
    expect(showToast).toHaveBeenLastCalledWith('mailCheck.answerFailed', 'error', undefined, {
      replaceKey: 'mail-check-error:inst-harbor',
    });

    // No connection / network rejection (no HTTP response): click may have arrived;
    // shows answerNoResponse and triggers a fresh GET of cards.
    const readsBefore = api.getMailChecks.mock.calls.length;
    api.getMailChecks.mockResolvedValueOnce({ checks: [open] });
    api.answerMailCheck.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    await act(async () => {
      await result.current.answer(snap, 'yes');
    });
    expect(result.current.checks).toEqual([open]);
    expect(result.current.pendingByInstance['inst-harbor']).toBeUndefined();
    expect(showToast).toHaveBeenCalledTimes(3);
    expect(showToast).toHaveBeenLastCalledWith('mailCheck.answerNoResponse', 'error', undefined, {
      replaceKey: 'mail-check-error:inst-harbor',
    });
    await waitFor(() => expect(api.getMailChecks.mock.calls.length).toBeGreaterThan(readsBefore));
  });

  it('handles 409 open, 409 settled, 409 null, 200 null, and 503 later per contract sections 6 and 9', async () => {
    const open = sampleCard();
    api.getMailChecks.mockResolvedValueOnce({ checks: [open] });
    const { result } = renderHook(() => useMailChecksSource());
    await waitFor(() => expect(result.current.openChecks).toHaveLength(1));

    const snap = { instance_id: open.instance_id, key_id: open.key_id, address: open.address, cause: open.cause };

    // 503 later: card stays open unchanged, shows 'later' notice.
    api.answerMailCheck.mockResolvedValueOnce({ status: 503, error: 'later' });
    await act(async () => {
      await result.current.answer(snap, 'yes');
    });
    expect(result.current.checks).toEqual([open]);
    expect(result.current.noticeByInstance['inst-harbor']).toBe('later');

    // 409 with updated open card: replaces card and shows 'changed' notice; surviving same-stamp reload.
    const moved = sampleCard({ key_id: 'key-2', cause: 'moved', letters: 3 });
    api.answerMailCheck.mockResolvedValueOnce({ status: 409, card: moved });
    await act(async () => {
      await result.current.answer(snap, 'yes');
    });
    expect(result.current.checks).toEqual([moved]);
    expect(result.current.noticeByInstance['inst-harbor']).toBe('changed');
    api.getMailChecks.mockResolvedValueOnce({ checks: [moved] });
    act(() => handlers?.onMailChecksUpdated?.());
    await waitFor(() => expect(result.current.noticeByInstance['inst-harbor']).toBe('changed'));

    // 409 with settled record: shows the record and clears the notice.
    const blocked = sampleCard({ ...moved, state: 'blocked', answered_at: '2026-12-23T06:20:00Z' });
    api.answerMailCheck.mockResolvedValueOnce({ status: 409, card: blocked });
    await act(async () => {
      await result.current.answer(
        { instance_id: moved.instance_id, key_id: moved.key_id, address: moved.address, cause: moved.cause },
        'yes',
      );
    });
    expect(result.current.checks).toEqual([blocked]);
    expect(result.current.openChecks).toEqual([]);
    expect(result.current.noticeByInstance['inst-harbor']).toBeUndefined();

    // 200 with card: null (allow_again lifted block without new trust): removes card.
    api.answerMailCheck.mockResolvedValueOnce({ status: 200, card: null });
    await act(async () => {
      await result.current.answer(
        { instance_id: blocked.instance_id, key_id: blocked.key_id, address: blocked.address, cause: blocked.cause },
        'allow_again',
      );
    });
    expect(result.current.checks).toEqual([]);

    // 409 with card: null (reset / switched off): removes card.
    const reopened = sampleCard({ key_id: 'key-3' });
    api.getMailChecks.mockResolvedValueOnce({ checks: [reopened] });
    act(() => handlers?.onMailChecksUpdated?.());
    await waitFor(() => expect(result.current.checks).toEqual([reopened]));

    api.answerMailCheck.mockResolvedValueOnce({ status: 409, card: null });
    await act(async () => {
      await result.current.answer(
        { instance_id: reopened.instance_id, key_id: reopened.key_id, address: reopened.address, cause: reopened.cause },
        'no',
      );
    });
    expect(result.current.checks).toEqual([]);
  });

  it('reloads checks when an answer supersedes an in-flight event-triggered GET for another correspondent', async () => {
    const first = sampleCard({ instance_id: 'inst-a', address: 'a.avibe.email' });
    const second = sampleCard({ instance_id: 'inst-b', address: 'b.avibe.email', placed_at: '2026-12-23T06:05:00Z' });
    api.getMailChecks.mockResolvedValueOnce({ checks: [first] });

    const { result } = renderHook(() => useMailChecksSource());
    await waitFor(() => expect(result.current.checks).toEqual([first]));

    let resolveAnswer!: (value: MailCheckAnswerResponse) => void;
    api.answerMailCheck.mockImplementationOnce(
      () => new Promise<MailCheckAnswerResponse>((resolve) => { resolveAnswer = resolve; }),
    );
    let resolveMidGet!: (value: { checks: MailCheckCard[] }) => void;
    api.getMailChecks.mockImplementationOnce(
      () => new Promise<{ checks: MailCheckCard[] }>((resolve) => { resolveMidGet = resolve; }),
    );

    let answerPromise!: Promise<void>;
    act(() => {
      answerPromise = result.current.answer(
        { instance_id: first.instance_id, key_id: first.key_id, address: first.address, cause: first.cause },
        'yes',
      );
    });
    // Event arrives while answer is in flight and starts a GET that will be superseded.
    act(() => handlers?.onMailChecksUpdated?.());

    const keptFirst = { ...first, state: 'kept' as const, answered_at: '2026-12-23T06:10:00Z' };
    // Replacement GET scheduled after superseding the active read brings both correspondents up to date.
    api.getMailChecks.mockResolvedValueOnce({ checks: [second, keptFirst] });

    await act(async () => {
      resolveAnswer({ status: 200, card: keptFirst });
      await answerPromise;
    });
    // Late resolution of the superseded GET must be ignored while replacement GET lands `second`.
    await act(async () => {
      resolveMidGet({ checks: [first, second] });
    });
    await waitFor(() => expect(result.current.checks).toEqual([second, keptFirst]));
    expect(result.current.openChecks).toEqual([second]);
  });

  it('preserves existing checks when a refresh returns an HTTP error body without a checks array', async () => {
    const existing = sampleCard();
    api.getMailChecks.mockResolvedValueOnce({ checks: [existing] });
    const { result } = renderHook(() => useMailChecksSource(), { wrapper: toastWrapper });
    await waitFor(() => expect(result.current.checks).toEqual([existing]));

    // Simulate a non-2xx JSON body lacking `checks` (e.g. 503 {"error":"later"}) as well as a rejected read.
    api.getMailChecks.mockResolvedValueOnce({ error: 'later' } as unknown as { checks: MailCheckCard[] });
    act(() => handlers?.onMailChecksUpdated?.());
    await waitFor(() => expect(api.getMailChecks).toHaveBeenCalledTimes(2));
    expect(result.current.checks).toEqual([existing]);
    expect(result.current.openChecks).toEqual([existing]);

    api.getMailChecks.mockRejectedValueOnce(new ApiError('Request failed: /api/mail/checks (503)', 503, 'later'));
    act(() => handlers?.onMailChecksUpdated?.());
    await waitFor(() => expect(api.getMailChecks).toHaveBeenCalledTimes(3));
    expect(result.current.checks).toEqual([existing]);
    expect(result.current.openChecks).toEqual([existing]);
  });

  it('reconciles with a fresh GET when an event-triggered GET already completed while an answer was in flight', async () => {
    const first = sampleCard({ key_id: 'key-1' });
    const newerOpen = sampleCard({ key_id: 'key-2', cause: 'moved', placed_at: '2026-12-23T06:15:00Z' });
    api.getMailChecks.mockResolvedValueOnce({ checks: [first] });

    const { result } = renderHook(() => useMailChecksSource(), { wrapper: toastWrapper });
    await waitFor(() => expect(result.current.checks).toEqual([first]));

    let resolveAnswer!: (value: MailCheckAnswerResponse) => void;
    api.answerMailCheck.mockImplementationOnce(
      () => new Promise<MailCheckAnswerResponse>((resolve) => { resolveAnswer = resolve; }),
    );

    let answerPromise!: Promise<void>;
    act(() => {
      answerPromise = result.current.answer(
        { instance_id: first.instance_id, key_id: first.key_id, address: first.address, cause: first.cause },
        'yes',
      );
    });

    // Intervening SSE read starts AND COMPLETES before the delayed POST returns.
    api.getMailChecks.mockResolvedValueOnce({ checks: [newerOpen] });
    act(() => handlers?.onMailChecksUpdated?.());
    await waitFor(() => expect(result.current.checks).toEqual([newerOpen]));

    // Delayed POST returns the earlier settled card; replacement GET must reconcile back to newerOpen.
    const earlierKept = { ...first, state: 'kept' as const, answered_at: '2026-12-23T06:10:00Z' };
    api.getMailChecks.mockResolvedValueOnce({ checks: [newerOpen] });
    await act(async () => {
      resolveAnswer({ status: 200, card: earlierKept });
      await answerPromise;
    });
    await waitFor(() => expect(result.current.checks).toEqual([newerOpen]));
    expect(result.current.openChecks).toEqual([newerOpen]);
  });

  it('keeps cards across authorization.changed if the refresh fails, retries once, and clears on 403', async () => {
    const existing = sampleCard();
    api.getMailChecks.mockResolvedValueOnce({ checks: [existing] });
    const { result } = renderHook(() => useMailChecksSource(), { wrapper: toastWrapper });
    await waitFor(() => expect(result.current.checks).toEqual([existing]));

    vi.useFakeTimers();
    api.getMailChecks.mockRejectedValueOnce(new ApiError('Request failed: /api/mail/checks (500)', 500, null));
    act(() => handlers?.onAuthorizationChanged?.({}));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    // Existing cards are NOT blanked while the refresh failed transiently.
    expect(result.current.checks).toEqual([existing]);

    // Bounded retry fires once after 3s and installs the fresh card.
    const refreshed = sampleCard({ letters: 5 });
    api.getMailChecks.mockResolvedValueOnce({ checks: [refreshed] });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3100);
    });
    vi.useRealTimers();
    await waitFor(() => expect(result.current.checks).toEqual([refreshed]));

    // 403 refusal clears cards immediately without retaining stale data.
    api.getMailChecks.mockRejectedValueOnce(new ApiError('Request failed: /api/mail/checks (403)', 403, 'forbidden'));
    act(() => handlers?.onMailChecksUpdated?.());
    await waitFor(() => expect(result.current.checks).toEqual([]));
  });

  it('treats MailCheckLostAnswerError (gateway 502-530 or missing card field) as no-response and re-reads', async () => {
    const open = sampleCard();
    api.getMailChecks.mockResolvedValueOnce({ checks: [open] });
    const { result } = renderHook(() => useMailChecksSource(), { wrapper: toastWrapper });
    await waitFor(() => expect(result.current.checks).toEqual([open]));

    const readsBefore = api.getMailChecks.mock.calls.length;
    api.getMailChecks.mockResolvedValueOnce({ checks: [open] });
    api.answerMailCheck.mockRejectedValueOnce(new MailCheckLostAnswerError());
    await act(async () => {
      await result.current.answer(
        { instance_id: open.instance_id, key_id: open.key_id, address: open.address, cause: open.cause },
        'no',
      );
    });
    expect(result.current.checks).toEqual([open]);
    expect(showToast).toHaveBeenLastCalledWith('mailCheck.answerNoResponse', 'error', undefined, {
      replaceKey: 'mail-check-error:inst-harbor',
    });
    await waitFor(() => expect(api.getMailChecks.mock.calls.length).toBeGreaterThan(readsBefore));
  });
});

describe('answerMailCheck wire validation (P2-2 gateway statuses & P2-3 strict card field)', () => {
  const payload = {
    instance_id: 'inst-harbor',
    key_id: 'key-1',
    address: 'harbor.avibe.email',
    cause: 'key' as const,
    answer: 'yes' as const,
  };

  function makeVaultApi(status: number, payloadJson: unknown) {
    const clearReadCacheMatching = vi.fn();
    const transport = {
      requestJson: vi.fn().mockResolvedValue({ res: { status, ok: status >= 200 && status < 300 }, payloadJson }),
      clearReadCacheMatching,
      getJson: vi.fn(),
      getCachedJson: vi.fn(),
      postJson: vi.fn(),
      patchJson: vi.fn(),
    } as unknown as ApiTransport;
    return createInitialVaultApi(transport);
  }

  it.each([502, 504, 524, 530])('throws MailCheckLostAnswerError on gateway status %i without instance error', async (status) => {
    const vaultApi = makeVaultApi(status, {});
    await expect(vaultApi.answerMailCheck(payload)).rejects.toBeInstanceOf(MailCheckLostAnswerError);
  });

  it('throws MailCheckLostAnswerError on gateway 503 without error field, while keeping 503 later and 500 ApiError', async () => {
    await expect(makeVaultApi(503, { error_code: 5030 }).answerMailCheck(payload)).rejects.toBeInstanceOf(
      MailCheckLostAnswerError,
    );
    await expect(makeVaultApi(503, { error: 'later' }).answerMailCheck(payload)).resolves.toEqual({
      status: 503,
      error: 'later',
    });
    await expect(makeVaultApi(500, { error: 'internal' }).answerMailCheck(payload)).rejects.toBeInstanceOf(ApiError);
  });

  it.each([
    { status: 200, body: {}, label: '200 foreign HTML/empty object without card field' },
    { status: 200, body: { ok: true }, label: '200 unrelated JSON without card field' },
    { status: 200, body: { card: { bad: true } }, label: '200 malformed card object' },
    { status: 409, body: {}, label: '409 proxy error without card field' },
  ])('throws MailCheckLostAnswerError on $label instead of removing the card', async ({ status, body }) => {
    await expect(makeVaultApi(status, body).answerMailCheck(payload)).rejects.toBeInstanceOf(MailCheckLostAnswerError);
  });

  it('accepts 200/409 when explicit card: null or valid Card is present', async () => {
    await expect(makeVaultApi(200, { card: null }).answerMailCheck(payload)).resolves.toEqual({ status: 200, card: null });
    await expect(makeVaultApi(409, { card: null }).answerMailCheck(payload)).resolves.toEqual({ status: 409, card: null });
    const card = sampleCard({ state: 'kept' });
    await expect(makeVaultApi(200, { card }).answerMailCheck(payload)).resolves.toEqual({ status: 200, card });
  });
});
