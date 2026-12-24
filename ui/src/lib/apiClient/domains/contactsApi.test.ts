import { afterEach, describe, expect, it, vi } from 'vitest';

import { apiFetch } from '../../apiFetch';
import { createApiTransport } from '../transport';
import { createBotsAgentsApi } from './botsAgentsApi';
import { createHarnessApi } from './harnessApi';

vi.mock('../../apiFetch', () => ({ apiFetch: vi.fn() }));
const fetched = vi.mocked(apiFetch);
const answers = (status: number, body: unknown) =>
  fetched.mockResolvedValueOnce(new Response(JSON.stringify(body), { status }));

function clients() {
  const showToast = vi.fn();
  const t = ((key: string) => key) as never;
  const transport = createApiTransport({ showToast, tRef: { current: t } });
  return {
    botsApi: createBotsAgentsApi(transport),
    harnessApi: createHarnessApi(transport),
    showToast,
  };
}

afterEach(() => {
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe('getBotCard', () => {
  it('reads GET /api/bots/<handle>/card and keeps omitted fields undefined (not known)', async () => {
    const { botsApi } = clients();
    answers(200, {
      ok: true,
      card: {
        handle: 'release',
        display_name: 'Release lead',
        avatar: { kind: 'emoji', emoji: '🚀', hue: 262 },
        role: 'Releases and sign-off',
        agent_name: 'release',
        session_id: 'ses_release',
        builtin: false,
        hide_details: true,
        line: 'Checking the Windows build',
        line_set_at: '2026-12-24T04:00:00Z',
        last_turn_failed: false,
        last_turn_error: null,
        when: null,
        waits: [
          {
            kind: 'task',
            id: 'task_1',
            name: 'Nightly build check',
            owner: { session_id: 'ses_release', title: 'Release lead', handle: 'release', deleted: false },
            lifecycle_state: 'waiting',
            health: 'healthy',
            consecutive_failures: 0,
            problem: false,
            next_run_at: '2026-12-24T09:00:00Z',
            waiting_since: null,
            finished_at: null,
            runtime: null,
          },
        ],
        wait_count: 14,
        running_count: 3,
        directory: '/Users/demo/.avibe/bots/release',
      },
    });

    const full = await botsApi.getBotCard('release', { cache: false });
    expect(fetched).toHaveBeenCalledWith('/api/bots/release/card', expect.objectContaining({ method: 'GET' }));
    expect(full.line).toBe('Checking the Windows build');
    expect(full.when).toBeNull();
    expect(full.wait_count).toBe(14);
    expect(full.running_count).toBe(3);
    expect(full.waits).toHaveLength(1);
    expect(full.waits?.[0].kind).toBe('task');

    // Viewer/older-server card omits privileged or unimplemented fields -> stay undefined
    answers(200, {
      ok: true,
      card: {
        handle: 'release',
        display_name: 'Release lead',
        avatar: null,
        session_id: 'ses_release',
        builtin: false,
      },
    });
    const minimal = await botsApi.getBotCard('release', { cache: false });
    expect(minimal.waits).toBeUndefined();
    expect(minimal.wait_count).toBeUndefined();
    expect(minimal.running_count).toBeUndefined();
    expect(minimal.directory).toBeUndefined();
    expect(minimal.line).toBeUndefined();
    expect(minimal.last_turn_failed).toBeUndefined();
  });

  it('rejects cleanly without a global toast on 404/error responses', async () => {
    const { botsApi, showToast } = clients();
    answers(404, { ok: false, error: { code: 'bot_not_found', message: 'Not found' } });
    await expect(botsApi.getBotCard('missing', { cache: false })).rejects.toMatchObject({
      status: 404,
      code: 'bot_not_found',
    });
    expect(showToast).not.toHaveBeenCalled();
  });
});

describe('getHarnessWaitsCounts', () => {
  it('reads GET /api/harness/waits/counts and returns null for missing counts rather than 0', async () => {
    const { harnessApi } = clients();
    answers(200, { ok: true, counts: { waiting: 274, problem: 2 } });
    expect(await harnessApi.getHarnessWaitsCounts({ cache: false })).toEqual({
      ok: true,
      counts: { waiting: 274, problem: 2 },
    });
    expect(fetched).toHaveBeenCalledWith('/api/harness/waits/counts');

    answers(200, { ok: true, counts: {} });
    expect(await harnessApi.getHarnessWaitsCounts({ cache: false })).toEqual({
      ok: true,
      counts: { waiting: null, problem: null },
    });
  });
});
