// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '../../i18n';
import { NewDeviceLinkPage } from './NewDeviceLinkPage';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));

const TOKEN = 'T'.repeat(43);
const device = { name: 'Safari · iPhone', kind: 'browser', account: 'sara@example.test', at: 1_798_704_000, ip: '203.0.113.24', country: 'CN', via: 'tunnel' };
const says = (body: unknown, ok = true) => Promise.resolve({ ok, status: ok ? 200 : 503, json: async () => body });
let router: ReturnType<typeof createMemoryRouter>;
const open = (entry: string | { pathname: string; state: unknown } = `/new-device#${TOKEN}`) => {
  router = createMemoryRouter([{ path: '/new-device', element: <NewDeviceLinkPage /> }], { initialEntries: [entry] });
  render(<RouterProvider router={router} />);
};

describe('the page behind the link in the mail about a new device', () => {
  beforeEach(async () => { apiFetch.mockReset(); await i18n.changeLanguage('zh'); });
  afterEach(cleanup);

  it('takes the secret out of the address before it asks, and does nothing by being opened', async () => {
    const hashes: string[] = [];
    apiFetch.mockImplementation(() => { hashes.push(router.state.location.hash); return says({ state: 'ask', device }); });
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
  });

  it('keeps the button when it did not go through', async () => {
    apiFetch.mockImplementation((path: string) => says({ state: 'ask', device }, !path.endsWith('/end')));
    open();
    fireEvent.click(await screen.findByRole('button', { name: '让它退出' }));
    expect(await screen.findByRole('alert')).toBeTruthy();
    expect((screen.getByRole('button', { name: '让它退出' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it.each([['used', '这个链接已经用过了。'], ['expired', '这个链接已经过期。要退出一台设备，请打开 Avibe 的「设置 › 设备」。'], ['gone', '这台设备已经不在了。']])(
    'says %s, with nothing to press', async (state, words) => {
      apiFetch.mockImplementation(() => says({ state, device: state === 'gone' ? null : device }));
      open();
      expect(await screen.findByText(words)).toBeTruthy();
      expect(screen.queryByRole('button')).toBeNull();
    });

  it('finds the secret again after a reload, and can be asked again when nobody answered', async () => {
    apiFetch.mockImplementationOnce(() => Promise.reject(new Error('offline'))).mockImplementation(() => says({ state: 'ask', device }));
    open({ pathname: '/new-device', state: { newDevice: TOKEN } });
    fireEvent.click(await screen.findByRole('button', { name: '重试' }));
    await waitFor(() => expect(screen.getByText('让这台设备退出？')).toBeTruthy());
    expect(JSON.parse(apiFetch.mock.calls[1][1].body)).toEqual({ token: TOKEN });
  });
});
