/* @vitest-environment jsdom */

import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError, type PendingDeviceRequest, type WorkbenchEventHandlers } from './ApiContext';
import { usePendingDeviceRequestsSource } from './PendingDeviceRequestsContext';
import { createInitialVaultApi } from '../lib/apiClient/domains/initialCoreApi';
import { createApiTransport } from '../lib/apiClient/transport';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('../lib/apiFetch', () => ({ apiFetch }));

const api = vi.hoisted(() => ({
  getPendingDeviceRequests: vi.fn(),
  connectWorkbenchEvents: vi.fn(),
}));
const authorization = vi.hoisted(() => ({ capabilities: { can_read_instance: true } }));
vi.mock('./ApiContext', async (original) => ({
  ...(await original<typeof import('./ApiContext')>()),
  useApi: () => api,
}));
vi.mock('./InstanceAuthorizationContext', () => ({ useInstanceAuthorization: () => authorization }));

const deviceRequest = (id: string): PendingDeviceRequest => ({
  id,
  kind: 'alarm',
  device_id: 'dev_1',
  device_name: 'iPhone',
  title: 'Wake up',
  fire_at: '2026-12-30T08:00:00Z',
  expires_at: '2026-12-30T08:30:00Z',
  session_id: 'ses_1',
  session_title: 'Chat',
  created_at: '2026-12-27T10:00:00Z',
} as unknown as PendingDeviceRequest);

beforeEach(() => {
  authorization.capabilities.can_read_instance = true;
  api.connectWorkbenchEvents.mockImplementation((_next: WorkbenchEventHandlers) => () => {});
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

describe('PendingDeviceRequestsContext', () => {
  it('keeps previously loaded device requests when the server answers 400 through the real transport', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const showToast = vi.fn();
    const realVault = createInitialVaultApi(createApiTransport({
      showToast,
      tRef: { current: ((k: string) => k) as never },
    }));
    api.getPendingDeviceRequests.mockImplementation((opts) => realVault.getPendingDeviceRequests(opts));

    apiFetch.mockResolvedValueOnce(
      new Response(JSON.stringify({ requests: [deviceRequest('drq_1')] }), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      }),
    );
    const { result } = renderHook(() => usePendingDeviceRequestsSource());
    await waitFor(() => expect(result.current.requests.map((r) => r.id)).toEqual(['drq_1']));

    apiFetch.mockResolvedValueOnce(
      new Response(JSON.stringify({ ok: false, error: 'bad request' }), {
        status: 400,
        headers: { 'content-type': 'application/json' },
      }),
    );
    await act(async () => { result.current.refresh(); });
    expect(result.current.requests.map((r) => r.id)).toEqual(['drq_1']);
    expect(showToast).not.toHaveBeenCalled();
  });

  it('clears previously loaded device requests on 401 or 403 refusal', async () => {
    api.getPendingDeviceRequests.mockResolvedValueOnce({ requests: [deviceRequest('drq_1')] });
    const { result } = renderHook(() => usePendingDeviceRequestsSource());
    await waitFor(() => expect(result.current.requests).toHaveLength(1));

    api.getPendingDeviceRequests.mockRejectedValueOnce(new ApiError('unauthorized', 401, 'unauthorized'));
    await act(async () => { result.current.refresh(); });
    await waitFor(() => expect(result.current.requests).toEqual([]));
  });
});
