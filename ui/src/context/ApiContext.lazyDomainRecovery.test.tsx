/* @vitest-environment jsdom */

import { useEffect } from 'react';
import { cleanup, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  showToast: vi.fn(),
  reportNativePageReloadReason: vi.fn(),
  createSystemApi: vi.fn(),
  createVaultApi: vi.fn(),
}));

vi.mock('../lib/apiFetch', () => ({ apiFetch: mocks.apiFetch }));
vi.mock('./ToastContext', () => ({ useToast: () => ({ showToast: mocks.showToast }) }));
vi.mock('../lib/native', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/native')>()),
  reportNativePageReloadReason: mocks.reportNativePageReloadReason,
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock('../lib/apiClient/domains/systemApi', () => ({
  createSystemApi: (...args: unknown[]) => mocks.createSystemApi(...args),
}));
vi.mock('../lib/apiClient/domains/vaultApi', () => ({
  createVaultApi: (...args: unknown[]) => mocks.createVaultApi(...args),
}));

import { isChunkLoadError } from '../lib/chunkLoadError';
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
  capturedApi = null;
  mocks.apiFetch.mockReset();
  mocks.showToast.mockReset();
  mocks.reportNativePageReloadReason.mockReset();
  mocks.createSystemApi.mockReset();
  mocks.createVaultApi.mockReset();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('ApiProvider deferred domain chunk-load recovery', () => {
  it('surfaces a localized reload toast, normalizes raw browser chunk TypeError, deduplicates bursts, and retries cleanly', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const reload = vi.fn();
    const originalLocation = window.location;
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, reload },
    });
    let now = 10_000;
    vi.spyOn(Date, 'now').mockImplementation(() => now);

    const chromiumError = new TypeError('Failed to fetch dynamically imported module: /assets/systemApi-abc.js');
    const safariError = new TypeError('Importing a module script failed.');
    mocks.createSystemApi
      .mockImplementationOnce(() => Promise.reject(chromiumError))
      .mockImplementationOnce(() => ({
        doUpgrade: vi.fn().mockResolvedValue({ ok: true, message: 'done', output: null, restarting: false }),
      }));
    mocks.createVaultApi
      .mockImplementationOnce(() => Promise.reject(safariError))
      .mockImplementationOnce(() => Promise.reject(safariError));

    try {
      render(<ApiProvider><CaptureApi /></ApiProvider>);
      await waitFor(() => expect(capturedApi).not.toBeNull());

      // First failure (Chromium wording): rejects with localized Error (not raw JS TypeError),
      // preserves isChunkLoadError() classification via Error.cause, and shows reload toast.
      const firstErr = await capturedApi!.doUpgrade().catch((err: unknown) => err);
      expect(firstErr).toBeInstanceOf(Error);
      expect((firstErr as Error).message).toBe('errorBoundary.chunkLoadBody');
      expect((firstErr as Error).cause).toBe(chromiumError);
      expect(isChunkLoadError(firstErr)).toBe(true);
      expect(mocks.showToast).toHaveBeenCalledTimes(1);
      expect(mocks.showToast).toHaveBeenCalledWith(
        'errorBoundary.chunkLoadBody',
        'error',
        expect.objectContaining({
          label: 'errorBoundary.reload',
          onClick: expect.any(Function),
        }),
        { replaceKey: 'api-chunk-load' },
      );

      // Reload action on the toast reports native reload reason and reloads the page.
      const reloadAction = mocks.showToast.mock.calls[0]?.[2] as { onClick: () => void };
      reloadAction.onClick();
      expect(mocks.reportNativePageReloadReason).toHaveBeenCalledWith('error_reload');
      expect(reload).toHaveBeenCalledTimes(1);

      // Burst failure on a second deferred domain (Safari wording) within dedupe window:
      // still normalizes the rejected error, but does not spam a second toast.
      now += 500;
      const burstErr = await capturedApi!.listVaultSecrets().catch((err: unknown) => err);
      expect(burstErr).toBeInstanceOf(Error);
      expect((burstErr as Error).message).toBe('errorBoundary.chunkLoadBody');
      expect((burstErr as Error).cause).toBe(safariError);
      expect(isChunkLoadError(burstErr)).toBe(true);
      expect(mocks.showToast).toHaveBeenCalledTimes(1);

      // After the dedupe window elapses, a new chunk failure surfaces the toast again (with replaceKey).
      now += 4000;
      await expect(capturedApi!.listVaultSecrets()).rejects.toThrow('errorBoundary.chunkLoadBody');
      expect(mocks.showToast).toHaveBeenCalledTimes(2);

      // Pending load was cleared on failure, so retrying once the chunk is reachable succeeds cleanly.
      await expect(capturedApi!.doUpgrade()).resolves.toEqual({
        ok: true,
        message: 'done',
        output: null,
        restarting: false,
      });
    } finally {
      Object.defineProperty(window, 'location', {
        configurable: true,
        value: originalLocation,
      });
      consoleError.mockRestore();
    }
  });

  it('passes non-chunk domain load failures through unchanged without showing the chunk-load toast', async () => {
    const nonChunkError = new Error('unexpected domain init failure');
    mocks.createSystemApi.mockImplementationOnce(() => Promise.reject(nonChunkError));

    render(<ApiProvider><CaptureApi /></ApiProvider>);
    await waitFor(() => expect(capturedApi).not.toBeNull());

    await expect(capturedApi!.doUpgrade()).rejects.toBe(nonChunkError);
    expect(mocks.showToast).not.toHaveBeenCalled();
  });
});
