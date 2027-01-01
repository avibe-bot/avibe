// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '../../i18n';
import { markSignedOut, signedOutHere } from '@/lib/signedOutHere';
import { NewDeviceWaitPage } from './NewDeviceWaitPage';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('@/lib/apiFetch', async (real) => ({ ...await real<object>(), apiFetch }));

const device = { name: 'Safari · iPhone', kind: 'browser', at: 1_798_704_000, ip: '203.0.113.24', country: 'CN', via: 'tunnel' };
let stand: Record<string, unknown>;
const replaced: string[] = [];
const later = () => act(async () => { await vi.advanceTimersByTimeAsync(3_100); });

describe('a new device that waits', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    replaced.length = 0;
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.stubGlobal('location', { ...window.location, search: '?next=%2Finbox', replace: (to: string) => replaced.push(to) });
    stand = { state: 'waiting', device, until: Math.floor(Date.now() / 1000) + 86_400, known: true };
    apiFetch.mockReset().mockImplementation(async () => ({ ok: true, status: 200, json: async () => stand }));
  });
  afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); markSignedOut(false); });

  it('says that it is new and who can let it in, and nothing about whose Avibe this is', async () => {
    render(<NewDeviceWaitPage />);
    expect(await screen.findByText('这是一台新设备')).toBeTruthy();
    for (const words of ['常用的设备', '运行 Avibe 的电脑', 'vibe remote allow', 'Safari · iPhone · 中国']) expect(screen.getByText(words)).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/@|203\.0\.113/);
  });

  it('goes in by itself once somebody said yes', async () => {
    render(<NewDeviceWaitPage />);
    await screen.findByText('这是一台新设备');
    stand = { state: 'in', device };
    await later();
    expect(replaced).toEqual(['/auth/login?next=%2Finbox']);
    // That way takes seconds: until the next page is there, this one no longer says that it waits.
    expect(screen.getByRole('heading').textContent).toBe('已确认，正在打开…');
    expect(screen.queryByRole('button')).toBeNull();
    await later();
    expect(replaced).toHaveLength(1);
  });

  it('is not empty when the first answer is already a yes', async () => {
    stand = { state: 'in', device };
    render(<NewDeviceWaitPage />);
    expect(await screen.findByText('已确认，正在打开…')).toBeTruthy();
    expect(replaced).toHaveLength(1);
  });

  it('says that he signed out, and signs in again only when he presses', async () => {
    vi.stubGlobal('location', { ...window.location, search: '?left', replace: (to: string) => replaced.push(to) });
    markSignedOut(true);
    stand = { remote: true, authenticated: false };
    render(<NewDeviceWaitPage />);
    const said = screen.getByRole('heading');
    expect(said.textContent).toBe('这台设备已退出登录。');
    expect(document.activeElement, 'it is read out').toBe(said);
    await later();
    expect(apiFetch.mock.calls.map(([path]) => path)).toEqual(['/api/session']);
    expect(replaced).toEqual([]);
    expect(signedOutHere()).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: '重新登录' }));
    expect(replaced).toEqual(['/auth/login?next=%2F']);
    expect(signedOutHere()).toBe(false);
  });

  it.each(['pageshow', 'focus'])('does not go on saying it where he is in again (%s)', async (event) => {
    vi.stubGlobal('location', { ...window.location, search: '?left', replace: (to: string) => replaced.push(to) });
    stand = { remote: true, authenticated: false };
    render(<NewDeviceWaitPage />);
    await later();
    stand = { remote: true, authenticated: true };
    act(() => { window.dispatchEvent(new Event(event)); });
    await later();
    expect(replaced).toEqual(['/']);
  });

  it.each([['refused', '这台设备没有获准进入这个 Avibe。', false], ['expired', '这个请求已过期，没有人确认。', true]])('stops at %s', async (state, words, again) => {
    render(<NewDeviceWaitPage />);
    await screen.findByText('这是一台新设备');
    stand = { ...stand, state };
    await later();
    expect(screen.getByText(words)).toBeTruthy();
    expect(screen.queryByRole('button', { name: '重新登录' }) !== null).toBe(again);
    const asked = apiFetch.mock.calls.length;
    await later();
    expect(apiFetch.mock.calls.length).toBe(asked);
  });

  it('says when the Avibe cannot be reached, and goes on by itself', async () => {
    render(<NewDeviceWaitPage />);
    await screen.findByText('这是一台新设备');
    apiFetch.mockRejectedValueOnce(new Error('offline'));
    await later();
    expect(screen.getByRole('alert').textContent).toContain('无法连接');
    await later();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('does not sign in again by itself after it was signed out here', async () => {
    render(<NewDeviceWaitPage />);
    fireEvent.click(await screen.findByRole('button', { name: '退出登录' }));
    expect(await screen.findByText('这台设备已退出登录。')).toBeTruthy();
    expect(apiFetch.mock.calls.at(-1)?.[0]).toBe('/auth/new-device/leave');
    stand = { state: 'none' };
    await later();
    expect(replaced).toEqual([]);
    fireEvent.click(screen.getByRole('button', { name: '重新登录' }));
    expect(replaced).toEqual(['/auth/login?next=%2Finbox']);
  });

  it('tells somebody who was invited that the owner has to allow it', async () => {
    stand = { ...stand, known: false, invited: true };
    render(<NewDeviceWaitPage />);
    expect(await screen.findByText('需要所有者允许，它才能打开这个 Avibe。')).toBeTruthy();
    expect(screen.getByText('这个 Avibe 的所有者')).toBeTruthy();
    expect(screen.getByText('在等所有者允许')).toBeTruthy();
    for (const words of ['运行 Avibe 的电脑', '常用的设备', 'vibe remote allow', '下面任何一种方式都可以']) expect(screen.queryByText(words)).toBeNull();
    stand = { ...stand, known: true };
    await later();
    // With a device of his own he needs nobody, and the page says one thing only.
    for (const words of ['常用的设备', '下面任何一种方式都可以', '需要你确认，它才能打开这个 Avibe。', '在等你确认', '这个 Avibe 的所有者']) expect(screen.getByText(words)).toBeTruthy();
  });

  it('says why it cannot come in when too many wait, and asks for nothing', async () => {
    vi.stubGlobal('location', { ...window.location, search: '?full=1&next=%2Finbox', replace: (to: string) => replaced.push(to) });
    render(<NewDeviceWaitPage />);
    expect(screen.getByRole('heading').textContent).toContain('等待确认的新设备太多了');
    await later();
    expect(apiFetch).not.toHaveBeenCalled();
    expect(replaced).toEqual([]);
    fireEvent.click(screen.getByRole('button', { name: '重新登录' }));
    expect(replaced).toEqual(['/auth/login?next=%2Finbox']);
  });

  it('is not empty when the very first answer does not come', async () => {
    apiFetch.mockImplementationOnce((_path: string, init: RequestInit) => new Promise((_, reject) => {
      init.signal!.addEventListener('abort', () => reject(init.signal!.reason));
    }));
    render(<NewDeviceWaitPage />);
    await act(async () => { await vi.advanceTimersByTimeAsync(12_100); });
    expect(screen.getByRole('alert').textContent).toContain('无法连接');
    await later();
    expect(await screen.findByText('这是一台新设备')).toBeTruthy();
  });

  it('reads out what became of it, and stops saying that it waits without a connection', async () => {
    render(<NewDeviceWaitPage />);
    await screen.findByText('在等你确认');
    apiFetch.mockRejectedValueOnce(new Error('offline'));
    await later();
    expect(screen.queryByText('在等你确认')).toBeNull();
    stand = { ...stand, state: 'refused' };
    await later();
    expect(document.activeElement).toBe(screen.getByRole('heading'));
  });

  it('never signs in again by itself once he has pressed, when home did it and the answer was lost', async () => {
    render(<NewDeviceWaitPage />);
    await screen.findByText('这是一台新设备');
    apiFetch.mockImplementation(async (path: string) => {
      if (path.endsWith('/leave')) { stand = { state: 'none' }; throw new Error('lost'); }
      return { ok: true, status: 200, json: async () => stand };
    });
    fireEvent.click(screen.getByRole('button', { name: '退出登录' }));
    await later();
    expect(await screen.findByText('这台设备已退出登录。')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(replaced).toEqual([]);
  });

  it('does not say that it is signed out when that did not go through', async () => {
    render(<NewDeviceWaitPage />);
    await screen.findByText('这是一台新设备');
    apiFetch.mockImplementation(async (path: string) => ({ ok: !path.endsWith('/leave'), status: path.endsWith('/leave') ? 429 : 200, json: async () => stand }));
    fireEvent.click(screen.getByRole('button', { name: '退出登录' }));
    expect((await screen.findByRole('alert')).textContent).toBe('没有完成，请再试一次。');
    expect(screen.queryByText('这台设备已退出登录。')).toBeNull();
  });
});
