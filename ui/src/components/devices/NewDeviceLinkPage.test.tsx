// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '../../i18n';
import { NewDeviceLinkPage } from './NewDeviceLinkPage';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('@/lib/apiFetch', async (real) => ({ ...await real<object>(), apiFetch }));

const TOKEN = 'T'.repeat(43);
const device = { name: 'Safari · iPhone', kind: 'browser', account: 'sara@example.test', at: 1_798_704_000, ip: '203.0.113.24', country: 'CN', via: 'tunnel' };
const says = (body: unknown, ok = true) => Promise.resolve({ ok, status: ok ? 200 : 503, json: async () => body });
const open = (hash = `#${TOKEN}`, state: unknown = null) => {
  window.history.replaceState(state, '', `/new-device${hash}`);
  render(<NewDeviceLinkPage />);
};

describe('the page behind the link in the mail about a new device', () => {
  beforeEach(async () => { apiFetch.mockReset(); await i18n.changeLanguage('zh'); });
  afterEach(cleanup);

  it('takes the secret out of the address before it asks, and does nothing by being opened', async () => {
    const hashes: string[] = [];
    apiFetch.mockImplementation(() => { hashes.push(window.location.hash); return says({ state: 'ask', device }); });
    open();
    expect(await screen.findByText('让这台设备退出？')).toBeTruthy();
    for (const words of ['Safari · iPhone', 'sara@example.test', '中国 · 203.0.113.24', '经隧道，由 Cloudflare 提供']) expect(screen.getByText(words)).toBeTruthy();
    expect(hashes).toEqual(['']);
    expect(apiFetch.mock.calls.map(([path]) => path)).toEqual(['/auth/new-device']);
    expect(JSON.parse(apiFetch.mock.calls[0][1].body)).toEqual({ token: TOKEN });
  });

  it('signs the device out when the button is pressed, and says what to do next', async () => {
    apiFetch.mockImplementation((path: string) => says({ state: path.endsWith('/end') ? 'done' : 'ask', device }));
    open();
    fireEvent.click(await screen.findByRole('button', { name: '让它退出' }));
    expect(await screen.findByText('已退出。')).toBeTruthy();
    expect(screen.getByRole('link', { name: '账号安全' }).getAttribute('href')).toBe('https://avibe.bot/app/account/security');
    expect(screen.queryByRole('button')).toBeNull();
    await waitFor(() => expect(document.activeElement?.textContent).toBe('已退出。'));
  });

  it('says nothing about his own account when the device is somebody else’s', async () => {
    apiFetch.mockImplementation(() => says({ state: 'ask', device }));
    open();
    apiFetch.mockImplementation(() => says({ state: 'done', device: { ...device, other: true } }));
    fireEvent.click(await screen.findByRole('button', { name: '让它退出' }));
    expect(await screen.findByText('已退出。')).toBeTruthy();
    expect(screen.queryByRole('link')).toBeNull();
  });

  it('says that it is out when the answer to the press was lost, also after a reload', async () => {
    let ended = false;
    apiFetch.mockImplementation((path: string) => {
      if (!path.endsWith('/end') || ended) return says({ state: ended ? 'used' : 'ask', device });
      ended = true;
      return Promise.reject(new Error('lost'));
    });
    open();
    fireEvent.click(await screen.findByRole('button', { name: '让它退出' }));
    expect(await screen.findByRole('alert')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '让它退出' }));
    expect(await screen.findByText('已退出。')).toBeTruthy();
    cleanup();
    render(<NewDeviceLinkPage />);
    expect(await screen.findByText('已退出。')).toBeTruthy();
  });

  it('says that a waiting device is refused when that answer was lost', async () => {
    let ended = false;
    apiFetch.mockImplementation((path: string) => {
      if (!path.endsWith('/end') || ended) return says(ended ? { state: 'used', device } : { state: 'ask', waiting: true, device });
      ended = true;
      return Promise.reject(new Error('lost'));
    });
    open();
    fireEvent.click(await screen.findByRole('button', { name: '拒绝它' }));
    await screen.findByRole('alert');
    fireEvent.click(screen.getByRole('button', { name: '拒绝它' }));
    expect(await screen.findByText('已拒绝。')).toBeTruthy();
  });

  it('shows that it is loading, and can be asked again when no answer comes at all', async () => {
    vi.useFakeTimers();
    try {
      apiFetch.mockImplementation((_path: string, init: RequestInit) => new Promise((_, reject) => {
        init.signal!.addEventListener('abort', () => reject(init.signal!.reason));
      }));
      open();
      expect(screen.queryByRole('status')).toBeNull();
      await act(() => vi.advanceTimersByTimeAsync(1_000));
      expect(screen.getByRole('status')).toBeTruthy();
      await act(() => vi.advanceTimersByTimeAsync(20_000));
      expect(screen.getByRole('button', { name: '重试' })).toBeTruthy();
      expect(screen.getByText('现在连不上，这个链接还没读到。')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('goes on to another mail’s link opened in the same tab', async () => {
    apiFetch.mockImplementation((_path: string, init: RequestInit) => says({
      state: 'ask', device: { ...device, name: String(init.body).includes('T') ? 'Safari · iPhone' : 'Chrome · Windows' },
    }));
    open();
    expect(await screen.findByText('Safari · iPhone')).toBeTruthy();
    window.location.hash = 'u'.repeat(43);
    expect(await screen.findByText('Chrome · Windows')).toBeTruthy();
    expect(window.location.hash).toBe('');
  });

  it('keeps the button when it did not go through', async () => {
    apiFetch.mockImplementation((path: string) => says({ state: 'ask', device }, !path.endsWith('/end')));
    open();
    fireEvent.click(await screen.findByRole('button', { name: '让它退出' }));
    expect(await screen.findByRole('alert')).toBeTruthy();
    expect((screen.getByRole('button', { name: '让它退出' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it.each([['used', '这个链接已经用过了。', device], ['expired', '这个链接已经过期。', device], ['gone', '这台设备已经不在了。', device],
    // Cut by the mail program, or the device was here again since: nobody can say that it is out.
    ['gone', '这个链接已经过期。', null]] as const)(
    'says %s (%s), with nothing to press', async (state, words, named) => {
      apiFetch.mockImplementation(() => says({ state, device: named }));
      open();
      expect(await screen.findByText(words)).toBeTruthy();
      expect(screen.queryByRole('button')).toBeNull();
    });

  it('finds the secret again after a reload, and can be asked again when nobody answered', async () => {
    apiFetch.mockImplementationOnce(() => Promise.reject(new Error('offline'))).mockImplementation(() => says({ state: 'ask', device }));
    open('', { newDevice: TOKEN });
    fireEvent.click(await screen.findByRole('button', { name: '重试' }));
    await waitFor(() => expect(screen.getByText('让这台设备退出？')).toBeTruthy());
    expect(JSON.parse(apiFetch.mock.calls[1][1].body)).toEqual({ token: TOKEN });
  });
});
