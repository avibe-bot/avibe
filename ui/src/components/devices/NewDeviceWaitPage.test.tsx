// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '../../i18n';
import { NewDeviceWaitPage } from './NewDeviceWaitPage';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));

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
  afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); });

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
    await later();
    expect(replaced).toHaveLength(1);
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
});
