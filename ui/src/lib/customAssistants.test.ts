import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  AssistantApiError,
  assistantErrorKeyFrom,
  isPersistedAssistantError,
  mutateCustomAssistantJson,
  parseAssistantErrorKey,
  persistedAssistantIdFrom,
  streamAssistantTrial,
} from './customAssistants';

const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
}));

vi.mock('./apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mocks.apiFetch(...args),
}));

afterEach(() => {
  vi.clearAllMocks();
});

const jsonResponse = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });

describe('customAssistants typed non-2xx error parsing', () => {
  it('parses invalid_command (400) from POST /trial without leaking raw key into Error.message', async () => {
    mocks.apiFetch.mockResolvedValueOnce(jsonResponse(400, { ok: false, error: 'invalid_command' }));

    let caught: unknown;
    try {
      await streamAssistantTrial({ command: 'kimi "unclosed', message: 'Hi' });
    } catch (err) {
      caught = err;
    }

    expect(caught).toBeInstanceOf(AssistantApiError);
    const apiErr = caught as AssistantApiError;
    expect(apiErr.status).toBe(400);
    expect(apiErr.errorKey).toBe('invalid_command');
    expect(apiErr.message).not.toContain('invalid_command');
    expect(assistantErrorKeyFrom(apiErr)).toBe('invalid_command');
  });

  it('parses trial_busy (429) from POST /trial', async () => {
    mocks.apiFetch.mockResolvedValueOnce(jsonResponse(429, { ok: false, error: 'trial_busy' }));

    let caught: unknown;
    try {
      await streamAssistantTrial({ command: 'gemini --acp', message: 'Hi' });
    } catch (err) {
      caught = err;
    }

    expect(caught).toBeInstanceOf(AssistantApiError);
    const apiErr = caught as AssistantApiError;
    expect(apiErr.status).toBe(429);
    expect(apiErr.errorKey).toBe('trial_busy');
    expect(apiErr.message).not.toContain('trial_busy');
  });

  it('maps both trial_expired (409) and trial_required (409) on CRUD mutations to trial_expired', async () => {
    mocks.apiFetch
      .mockResolvedValueOnce(jsonResponse(409, { ok: false, error: 'trial_expired' }))
      .mockResolvedValueOnce(jsonResponse(409, { ok: false, error: 'trial_required' }));

    await expect(
      mutateCustomAssistantJson('/api/settings/assistants', { method: 'POST', body: '{}' }),
    ).rejects.toMatchObject({ status: 409, errorKey: 'trial_expired' });

    await expect(
      mutateCustomAssistantJson('/api/settings/assistants/acp_gemini', { method: 'PATCH', body: '{}' }),
    ).rejects.toMatchObject({ status: 409, errorKey: 'trial_expired' });
  });

  it('returns null errorKey for unknown error keys and never puts raw snake_case in Error.message', async () => {
    mocks.apiFetch.mockResolvedValueOnce(
      jsonResponse(503, { ok: false, error: 'backend_reconcile_unacknowledged' }),
    );

    let caught: unknown;
    try {
      await streamAssistantTrial({ command: 'gemini --acp', message: 'Hi' });
    } catch (err) {
      caught = err;
    }

    expect(caught).toBeInstanceOf(AssistantApiError);
    const apiErr = caught as AssistantApiError;
    expect(apiErr.status).toBe(503);
    expect(apiErr.errorKey).toBeNull();
    expect(apiErr.message).not.toContain('backend_reconcile_unacknowledged');
    expect(assistantErrorKeyFrom(apiErr)).toBeNull();
  });

  it('returns null errorKey when response has no error key or non-JSON body', async () => {
    mocks.apiFetch
      .mockResolvedValueOnce(jsonResponse(500, { ok: false }))
      .mockResolvedValueOnce(new Response('Internal Server Error', { status: 500 }));

    await expect(
      streamAssistantTrial({ command: 'gemini --acp', message: 'Hi' }),
    ).rejects.toMatchObject({ status: 500, errorKey: null });

    await expect(
      mutateCustomAssistantJson('/api/settings/assistants', { method: 'POST', body: '{}' }),
    ).rejects.toMatchObject({ status: 500, errorKey: null });

    expect(parseAssistantErrorKey(null)).toBeNull();
    expect(parseAssistantErrorKey({ ok: false })).toBeNull();
    expect(parseAssistantErrorKey({ error: 'settings_write_required' })).toBeNull();
  });

  it('normalizes unrecognized 200 TrialResult error keys to connection_failed', async () => {
    mocks.apiFetch.mockResolvedValueOnce(
      jsonResponse(200, {
        can_converse: false,
        can_resume: null,
        offers_models: null,
        sign_in: 'unknown',
        error: 'future_unmapped_error',
        command_name: null,
        reply: null,
        duration_ms: 10,
        trial_id: null,
      }),
    );

    const result = await streamAssistantTrial({ command: 'gemini --acp', message: 'Hi' });
    expect(result.error).toBe('connection_failed');
  });

  it('preserves persisted:true and id on 502/503 reconcile failures without leaking raw error keys', async () => {
    mocks.apiFetch.mockResolvedValueOnce(
      jsonResponse(503, {
        ok: false,
        persisted: true,
        id: 'acp_kimi',
        error: 'backend_ipc_unavailable',
      }),
    );

    let caught: unknown;
    try {
      await mutateCustomAssistantJson('/api/settings/assistants', { method: 'POST', body: '{}' });
    } catch (err) {
      caught = err;
    }

    expect(caught).toBeInstanceOf(AssistantApiError);
    const apiErr = caught as AssistantApiError;
    expect(apiErr.status).toBe(503);
    expect(apiErr.errorKey).toBeNull();
    expect(apiErr.persisted).toBe(true);
    expect(apiErr.assistantId).toBe('acp_kimi');
    expect(apiErr.message).not.toContain('backend_ipc_unavailable');
    expect(isPersistedAssistantError(apiErr)).toBe(true);
    expect(persistedAssistantIdFrom(apiErr)).toBe('acp_kimi');

    // Non-persisted errors remain false / null.
    const ordinary = new AssistantApiError(502, null);
    expect(isPersistedAssistantError(ordinary)).toBe(false);
    expect(persistedAssistantIdFrom(ordinary)).toBeNull();
    expect(isPersistedAssistantError({ payload: { persisted: true, id: 'acp_goose' } })).toBe(true);
    expect(persistedAssistantIdFrom({ payload: { persisted: true, id: 'acp_goose' } })).toBe('acp_goose');
  });
});
