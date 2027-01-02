/* @vitest-environment jsdom */

import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { useEffect } from 'react';
import { cleanup, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiFetch = vi.hoisted(() => vi.fn());
const showToast = vi.hoisted(() => vi.fn());

vi.mock('../lib/apiFetch', () => ({ apiFetch }));
vi.mock('./ToastContext', () => ({ useToast: () => ({ showToast }) }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: { defaultValue?: string }) => options?.defaultValue ?? key,
  }),
}));

import { ApiError, ApiProvider, useApi } from './ApiContext';

let capturedApi: ReturnType<typeof useApi> | null = null;

const CaptureApi = () => {
  const api = useApi();
  useEffect(() => {
    capturedApi = api;
  }, [api]);
  return null;
};

// The nested-``error`` body every coded route answers with (``_coded_error_response``
// in ``vibe/ui_server.py``), so these tests exercise the same parse the real routes do.
const codedError = (code: string, status: number) => new Response(
  JSON.stringify({ ok: false, error: { code, message: `${code} message` }, code, message: `${code} message` }),
  { status, headers: { 'Content-Type': 'application/json' } },
);

let consoleError: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  capturedApi = null;
  window.localStorage.clear();
  apiFetch.mockReset();
  showToast.mockReset();
  consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
  apiFetch.mockResolvedValue(new Response('{}', {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  }));
});

afterEach(() => {
  cleanup();
  consoleError.mockRestore();
  window.localStorage.clear();
});

// Mount, then forget whatever the provider's own bootstrap did: these tests are about
// the single call each one makes afterwards.
const mountApi = async () => {
  render(<ApiProvider><CaptureApi /></ApiProvider>);
  await waitFor(() => expect(capturedApi).not.toBeNull());
  showToast.mockClear();
  consoleError.mockClear();
  return capturedApi!;
};

const showPagesApiSource = () => readFileSync(join(__dirname, '../lib/apiClient/domains/showPagesApi.ts'), 'utf8');
const allApiSources = () => [
  readFileSync(join(__dirname, 'ApiContext.tsx'), 'utf8'),
  showPagesApiSource(),
].join('\n');

describe('ApiProvider expected error codes', () => {
  it('marks push-triggered Inbox reads as non-renewing without changing interactive reads', async () => {
    const api = await mountApi();
    const inbox = { sessions: [], next_cursor: null, unread_by_session: {} };
    apiFetch.mockImplementation(async () => Response.json(inbox));

    await expect(api.listInbox({ platform: 'avibe', limit: 1, countsOnly: true, backgroundPush: true })).resolves.toEqual(inbox);
    expect(apiFetch).toHaveBeenLastCalledWith('/api/inbox?platform=avibe&counts_only=1&limit=1', {
      headers: { 'X-Avibe-Background-Push': '1' },
      unanswered: 'fail',
    });

    await expect(api.listInbox({ platform: 'avibe', limit: 1, cache: false })).resolves.toEqual(inbox);
    expect(apiFetch).toHaveBeenLastCalledWith('/api/inbox?platform=avibe&limit=1');

    apiFetch.mockResolvedValue(Response.json({ error: 'remote_access_login_required' }, { status: 401 }));
    await expect(api.listInbox({ platform: 'avibe', limit: 1, backgroundPush: true })).rejects.toThrow(
      'Background Inbox refresh failed (401)',
    );
  });

  it('suppresses only the expected refusal for the OpenCode picker POST', async () => {
    const api = await mountApi();

    apiFetch.mockResolvedValue(codedError('instance_access_forbidden', 403));
    await expect(api.readOpencodeOptionsForModelPicker()).rejects.toMatchObject({
      code: 'instance_access_forbidden',
    });
    expect(showToast).not.toHaveBeenCalled();
    expect(consoleError).not.toHaveBeenCalled();
    expect(apiFetch).toHaveBeenLastCalledWith('/api/opencode/options', expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({ cwd: '~' }),
    }));

    apiFetch.mockResolvedValue(codedError('opencode_runtime_failed', 500));
    await expect(api.readOpencodeOptionsForModelPicker()).rejects.toMatchObject({
      code: 'opencode_runtime_failed',
    });
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(consoleError).toHaveBeenCalledTimes(1);
  });

  it('leaves a test send to an unregistered device to the notification control', async () => {
    const api = await mountApi();

    // `/api/web-push/test` answers a device the instance has no row for with a
    // bare string error; the control turns it into "still registering".
    apiFetch.mockResolvedValue(Response.json({ ok: false, error: 'no_subscription' }, { status: 404 }));
    await expect(api.sendWebPushTest({ endpoint: 'https://avibe.bot/api/push/apns/kid' })).rejects.toMatchObject({
      status: 404,
      code: 'no_subscription',
    });
    expect(showToast).not.toHaveBeenCalled();
    expect(consoleError).not.toHaveBeenCalled();

    apiFetch.mockResolvedValue(Response.json({ ok: false, error: 'endpoint_required' }, { status: 400 }));
    await expect(api.sendWebPushTest({})).rejects.toMatchObject({ code: 'endpoint_required' });
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(consoleError).toHaveBeenCalledTimes(1);
  });

  it('answers an absent Show Page silently on every read that shares the owner', async () => {
    // The members are DERIVED from the product source rather than restated here, so a read
    // added to `readShowPageJson` later is covered without editing this test — the panel
    // fires several of these in parallel and the reviewer found the second one exactly
    // because the property had been declared per call site instead of owned once.
    // Both directions are asserted per member: an absent page still REJECTS (no caller can
    // mistake an error body for a payload) yet is neither toasted nor logged, while any
    // other failure of the very same read still reaches the user. That pairing is what
    // stops the shared owner from quietly becoming "these reads never report anything".
    const reads = [
      ...showPagesApiSource().matchAll(
        /(\w+):\s*\(sessionId(?::\s*string)?\)(?::\s*Promise<[^>]+>)?\s*=>\s*(?:transport\.)?readShowPageJson(?:<[^>]+>)?\(/g,
      ),
    ].map(([, name]) => name);
    expect(reads.length).toBeGreaterThan(1);

    const api = await mountApi();
    for (const name of reads) {
      const read = api[name as keyof typeof api] as (sessionId: string) => Promise<unknown>;

      apiFetch.mockResolvedValue(codedError('show_page_not_found', 404));
      await expect(read('ses1')).rejects.toMatchObject({ code: 'show_page_not_found' });
      expect(showToast, name).not.toHaveBeenCalled();
      expect(consoleError, name).not.toHaveBeenCalled();

      apiFetch.mockResolvedValue(codedError('resource_access_forbidden', 403));
      await expect(read('ses1')).rejects.toMatchObject({ code: 'resource_access_forbidden' });
      expect(showToast, name).toHaveBeenCalledTimes(1);
      expect(consoleError, name).toHaveBeenCalledTimes(1);

      showToast.mockClear();
      consoleError.mockClear();
    }
  });

  it('keeps every single-session Show Page GET on that owner', () => {
    // The behavioural test above can only exercise reads that already went through the
    // owner. This is the half that makes a NEW one fail: a GET of one session's page
    // written against raw `getJson` is a violation by construction, whatever it is named.
    // The list read (`/api/show-pages`, no session segment) cannot report a missing page
    // and is excluded by the same shape.
    const violations = [...allApiSources().matchAll(/^.*\bgetJson(?:<[^>]+>)?\(`\/api\/show-pages\/\$\{.*$/gm)]
      .map(([line]) => line.trim());

    expect(violations).toEqual([]);
  });

  it.each([
    ['assistant_disabled', "Local {{Qwen}} is turned off, so this session can't continue on it. Start a new session with another assistant."],
    ['assistant_removed', '这个会话的助手已被移除，没法继续。可以新开一个会话，换一个助手。'],
    ['agent_assistant_unavailable', 'Reviewer runs on an assistant that was removed. Choose another Agent.'],
  ] as const)('surfaces HTTP 409 _coded_error_response %s through real ApiError and toast verbatim', async (code, message) => {
    const api = await mountApi();
    apiFetch.mockResolvedValueOnce(new Response(
      JSON.stringify({ ok: false, code, message, error: { code, message } }),
      { status: 409, headers: { 'Content-Type': 'application/json' } },
    ));

    let caught: unknown = null;
    try {
      await api.sendSessionMessage('ses1', { text: 'hello' });
    } catch (error) {
      caught = error;
    }

    expect(caught).toBeInstanceOf(ApiError);
    expect(caught).toMatchObject({ status: 409, code, message });
    expect(showToast).toHaveBeenCalledExactlyOnceWith(message, 'error');
  });

  const spoken = { input: 'voice' };
  const pet = { input_surface: 'mini' };
  it.each([
    [{ error: 'service_unavailable' }, 503, undefined, 'chat.queue.sendFailed'],
    [null, 502, undefined, 'chat.queue.sendFailed'],
    // The card of a spoken message says it already; a reason is still told.
    [{ error: 'service_unavailable' }, 503, spoken, null],
    [null, 502, spoken, null],
    [{ error: { code: 'x_y', message: 'The file is too large.' } }, 413, spoken, 'The file is too large.'],
    // The pet says itself that it does not know whether it arrived; a refusal it does not explain.
    [{ error: 'service_unavailable' }, 503, pet, null],
    [null, 429, pet, null],
    [{ error: 'x_y' }, 409, { ...spoken, ...pet }, 'chat.queue.sendFailed'],
  ])('tells in words, and once, that a message was not sent: %j %i %j', async (body, status, metadata, words) => {
    const api = await mountApi();
    apiFetch.mockResolvedValueOnce(body ? Response.json(body, { status }) : new Response('<html>', { status }));
    await expect(api.sendSessionMessage('ses1', { text: 'hello', metadata })).rejects.toBeInstanceOf(ApiError);
    if (words) expect(showToast).toHaveBeenCalledExactlyOnceWith(words, 'error');
    else expect(showToast).not.toHaveBeenCalled();
  });

  it('handles 200, silent 404 not_found, and transient 503 on single-definition Harness GETs', async () => {
    const api = await mountApi();

    for (const [method, segment, key] of [
      ['getHarnessTask', 'tasks', 'task'],
      ['getHarnessWatch', 'watches', 'watch'],
    ] as const) {
      const read = api[method] as (
        id: string,
        opts?: { handleError?: boolean },
      ) => Promise<Record<string, unknown>>;

      apiFetch.mockResolvedValueOnce(Response.json({ ok: true, [key]: { id: 'def/1' } }));
      await expect(read('def/1')).resolves.toEqual({ ok: true, [key]: { id: 'def/1' } });
      expect(apiFetch).toHaveBeenLastCalledWith(`/api/harness/${segment}/def%2F1`);

      // 404 not_found rejects with ApiError(404) without global toast or console.error
      // on both interactive initial loads and silent background polls.
      apiFetch.mockResolvedValueOnce(codedError('not_found', 404));
      await expect(read('def-1')).rejects.toMatchObject({ status: 404, code: 'not_found' });
      expect(showToast, `${method} initial 404`).not.toHaveBeenCalled();
      expect(consoleError, `${method} initial 404`).not.toHaveBeenCalled();

      apiFetch.mockResolvedValueOnce(codedError('not_found', 404));
      await expect(read('def-1', { handleError: false })).rejects.toMatchObject({
        status: 404,
        code: 'not_found',
      });
      expect(showToast, `${method} silent 404`).not.toHaveBeenCalled();
      expect(consoleError, `${method} silent 404`).not.toHaveBeenCalled();

      // Transient 503 on a silent background poll MUST still reject with status 503
      // (never silently resolve with an error body) while staying quiet.
      apiFetch.mockResolvedValueOnce(
        Response.json({ ok: false, error: 'database busy' }, { status: 503 }),
      );
      await expect(read('def-1', { handleError: false })).rejects.toMatchObject({ status: 503 });
      expect(showToast, `${method} silent 503`).not.toHaveBeenCalled();
      expect(consoleError, `${method} silent 503`).not.toHaveBeenCalled();

      // Interactive initial 503 still surfaces one toast and console.error.
      apiFetch.mockResolvedValueOnce(
        Response.json({ ok: false, error: 'database busy' }, { status: 503 }),
      );
      await expect(read('def-1')).rejects.toMatchObject({ status: 503 });
      expect(showToast, `${method} initial 503`).toHaveBeenCalledTimes(1);
      expect(consoleError, `${method} initial 503`).toHaveBeenCalledTimes(1);

      showToast.mockClear();
      consoleError.mockClear();
    }
  });
});
