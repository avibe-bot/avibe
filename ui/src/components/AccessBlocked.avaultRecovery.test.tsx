/** @vitest-environment jsdom */

import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiFetchMock = vi.hoisted(() => vi.fn());
vi.mock('../lib/apiFetch', () => ({ apiFetch: apiFetchMock }));

import i18n from '../i18n';
import en from '../i18n/en.json';
import zh from '../i18n/zh.json';
import { AccessBlocked } from './AccessBlocked';

describe('AccessBlocked · remote access avault 503 states', () => {
  const originalExecCommand = document.execCommand;
  const originalClipboard = navigator.clipboard;

  beforeEach(async () => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
    });
    document.execCommand = vi.fn(() => true);
    apiFetchMock.mockReset();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    await i18n.changeLanguage('zh');
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: originalClipboard,
    });
    document.execCommand = originalExecCommand;
  });

  it('renders finalized ZH and EN copy for locked, outside_gui_session (cli & desktop), and corrupt', async () => {
    const locked = render(<AccessBlocked code="remote_access_credentials_locked" />);
    expect(screen.getByText(zh.accessBlocked.remoteCredentialsLocked.title)).toBeTruthy();
    expect(screen.getByText(zh.accessBlocked.remoteCredentialsLocked.body)).toBeTruthy();
    expect(screen.getByText(zh.accessBlocked.remoteCredentialsLocked.hint)).toBeTruthy();
    locked.unmount();

    const outsideCli = render(<AccessBlocked code="remote_access_outside_gui_session" runtimeManager="cli" />);
    expect(screen.getByText(zh.accessBlocked.remoteOutsideGuiSession.body)).toBeTruthy();
    expect(screen.getByText(zh.accessBlocked.remoteOutsideGuiSession.hintCli)).toBeTruthy();
    outsideCli.unmount();

    const outsideDesktop = render(<AccessBlocked code="remote_access_outside_gui_session" runtimeManager="desktop" />);
    expect(screen.getByText(zh.accessBlocked.remoteOutsideGuiSession.hintDesktop)).toBeTruthy();
    outsideDesktop.unmount();

    await i18n.changeLanguage('en');
    render(<AccessBlocked code="remote_access_credentials_corrupt" />);
    expect(screen.getByText(en.accessBlocked.remoteCredentialsCorrupt.title)).toBeTruthy();
    expect(screen.getByText(en.accessBlocked.remoteCredentialsCorrupt.body)).toBeTruthy();
    expect(screen.getByText(en.accessBlocked.remoteCredentialsCorrupt.hint)).toBeTruthy();
  });

  it.each([
    ['remote_access_credentials_locked', false],
    ['remote_access_outside_gui_session', false],
    ['remote_access_credentials_corrupt', false],
    ['remote_access_host_mismatch', true],
  ])('shows the raw code only where the words do not give the reason: %s', (code, shown) => {
    const { container } = render(<AccessBlocked code={code} />);
    expect(container.textContent?.includes(code)).toBe(shown);
  });

  it('auto-reprobes /api/session every 15s while visible for locked & outside_gui_session, and opens once healthy', async () => {
    vi.useFakeTimers();
    const onRecovered = vi.fn();
    apiFetchMock
      .mockResolvedValueOnce(new Response(JSON.stringify({ ok: false, error: 'remote_access_credentials_locked' }), { status: 503 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ remote: true, authenticated: true }), { status: 200 }));

    render(<AccessBlocked code="remote_access_credentials_locked" onRecovered={onRecovered} />);

    // Hidden tab must not probe.
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(apiFetchMock).not.toHaveBeenCalled();

    // Visible tab probes every 15s; 503 keeps waiting, 200 triggers recovery.
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(apiFetchMock).toHaveBeenCalledTimes(1);
    expect(onRecovered).not.toHaveBeenCalled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(apiFetchMock).toHaveBeenCalledTimes(2);
    expect(onRecovered).toHaveBeenCalledTimes(1);
  });

  it('probes immediately when the tab becomes visible again instead of waiting 15s', async () => {
    vi.useFakeTimers();
    const onRecovered = vi.fn();
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    apiFetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ remote: true, authenticated: true }), { status: 200 }),
    );
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });

    render(<AccessBlocked code="remote_access_outside_gui_session" runtimeManager="desktop" onRecovered={onRecovered} />);
    expect(apiFetchMock).not.toHaveBeenCalled();

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
      await Promise.resolve();
    });
    expect(apiFetchMock).toHaveBeenCalledTimes(1);
    expect(onRecovered).toHaveBeenCalledTimes(1);
  });

  it('does not auto-reprobe for remote_access_credentials_corrupt', async () => {
    vi.useFakeTimers();
    render(<AccessBlocked code="remote_access_credentials_corrupt" onRecovered={vi.fn()} />);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(45_000);
    });
    expect(apiFetchMock).not.toHaveBeenCalled();
  });
});
