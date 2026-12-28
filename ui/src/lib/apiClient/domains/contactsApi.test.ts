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
  it('reads GET /api/bots/<handle>/card matching vibe/ui_bot_card.py and keeps omitted fields undefined', async () => {
    const { botsApi } = clients();
    answers(200, {
      ok: true,
      card: {
        handle: 'release',
        session_id: 'ses_release',
        when: null,
        line: 'Checking the Windows build',
        line_set_at: '2026-12-24T04:00:00Z',
        last_turn_failed: false,
        last_turn_error: null,
        rooms: { groups: 2, direct: 1 },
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
            runtime: { running: null },
          },
        ],
        wait_count: 14,
        running_count: 3,
        directory: '/Users/demo/.avibe/bots/release',
      },
    });

    const full = await botsApi.getBotCard('release', { cache: false });
    expect(fetched).toHaveBeenCalledWith('/api/bots/release/card', expect.objectContaining({ method: 'GET' }));
    expect(full).toEqual({
      handle: 'release',
      session_id: 'ses_release',
      when: null,
      line: 'Checking the Windows build',
      line_set_at: '2026-12-24T04:00:00Z',
      last_turn_failed: false,
      last_turn_error: null,
      rooms: { groups: 2, direct: 1 },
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
          runtime: { running: null },
        },
      ],
      wait_count: 14,
      running_count: 3,
      directory: '/Users/demo/.avibe/bots/release',
    });

    // Unreachable controller returns running_count: null (unknown, never 0)
    answers(200, {
      ok: true,
      card: {
        handle: 'release',
        session_id: 'ses_release',
        when: null,
        running_count: null,
      },
    });
    const offline = await botsApi.getBotCard('release', { cache: false });
    expect(offline.running_count).toBeNull();

    // Viewer card without chat access omits private and privileged fields -> stay undefined
    answers(200, {
      ok: true,
      card: {
        handle: 'release',
        session_id: 'ses_release',
        when: null,
      },
    });
    const minimal = await botsApi.getBotCard('release', { cache: false });
    expect(minimal.waits).toBeUndefined();
    expect(minimal.wait_count).toBeUndefined();
    expect(minimal.running_count).toBeUndefined();
    expect(minimal.directory).toBeUndefined();
    expect(minimal.rooms).toBeUndefined();
    expect(minimal.line).toBeUndefined();
    expect(minimal.last_turn_failed).toBeUndefined();
    expect(minimal.last_turn_error).toBeUndefined();
    expect(minimal.addresses).toBeUndefined();

    // Open addresses for managers/viewers parse writer-first and drop malformed entries
    answers(200, {
      ok: true,
      card: {
        handle: 'release',
        session_id: 'ses_release',
        when: null,
        addresses: [
          { address: 'release@studio', writes_from: true },
          { address: 'qa@studio', writes_from: false },
          { address: '', writes_from: false },
          { address: 'bad@studio', writes_from: 'yes' },
        ],
      },
    });
    const withAddresses = await botsApi.getBotCard('release', { cache: false });
    expect(withAddresses.addresses).toEqual([
      { address: 'release@studio', writes_from: true },
      { address: 'qa@studio', writes_from: false },
    ]);
  });

  it('rejects cleanly without a global toast on 404/error responses', async () => {
    const { botsApi, showToast } = clients();
    answers(404, { ok: false, code: 'bot_not_found' });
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
