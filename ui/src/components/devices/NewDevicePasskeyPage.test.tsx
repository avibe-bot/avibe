// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '../../i18n';
import { NewDevicePasskeyPage } from './NewDevicePasskeyPage';
import { NewDeviceWaitPage } from './NewDeviceWaitPage';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('@/lib/apiFetch', async (real) => ({ ...await real<object>(), apiFetch }));

const device = { name: 'Safari · iPhone', kind: 'browser', at: 1_798_704_000, ip: '203.0.113.24', country: 'CN', via: 'tunnel' };
const answer = { id: 'k', response: { signature: 'ü' } };
const behind = `#${btoa(String.fromCharCode(...new TextEncoder().encode(JSON.stringify(answer)))).replaceAll('+', '-').replaceAll('/', '_').replaceAll('=', '')}`;
const went: string[] = [];
let stand: Record<string, unknown>;
let said: () => Promise<unknown>;
const sent = (path: string) => apiFetch.mock.calls.filter(([asked]) => asked === path);
const go = 'https://confirm.avibe.bot/#do=prove';
const press = async () => { fireEvent.click(await screen.findByRole('button', { name: '使用通行密钥' })); await act(async () => { await vi.advanceTimersByTimeAsync(50); }); };

beforeEach(async () => {
  await i18n.changeLanguage('zh');
  went.length = 0;
  window.sessionStorage.clear();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }));
  stand = { state: 'waiting', device, until: Math.floor(Date.now() / 1000) + 86_400, known: true, passkey: 'ask' };
  said = async () => ({ state: 'yes' });
  apiFetch.mockReset().mockImplementation(async (path: string) => ({
    ok: true, status: 200,
    json: async () => (path === '/auth/new-device/wait' ? stand : path === '/auth/new-device/passkey/ask' ? { state: 'ask', go } : said()),
  }));
  const real = window.location;
  vi.stubGlobal('location', {
    get hash() { return real.hash; }, get pathname() { return real.pathname; }, get search() { return real.search; }, get href() { return real.href; }, origin: real.origin, host: 'max-app.avibe.bot',
    replace: (to: string) => went.push(to), assign: (to: string) => went.push(to),
  });
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); window.history.replaceState(null, '', '/'); });

describe('the third way on the waiting page', () => {
  it('leads to the page that asks for the key, and says when that did not open', async () => {
    window.history.replaceState(null, '', '/new-device/wait?next=%2Finbox');
    render(<NewDeviceWaitPage />);
    await press();
    expect(went).toEqual([go]);
    const busy = screen.getByRole('button', { name: '正在确认…' });
    expect(busy.getAttribute('aria-disabled')).toBe('true');
    fireEvent.click(busy);
    expect(sent('/auth/new-device/passkey/ask')).toHaveLength(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(12_100); });
    expect(screen.getByText('确认页没有打开，请再试一次。')).toBeTruthy();
    await press();
    expect(went).toEqual([go, go]);
    // Back by the browser's own way, the page as it was kept can be pressed again.
    await act(async () => { window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true })); });
    expect(screen.getByRole('button', { name: '使用通行密钥' })).toBeTruthy();
  });

  it('does not call a slow answer of this Avibe a page that did not open', async () => {
    let told!: () => void;
    const answers = apiFetch.getMockImplementation()!;
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/auth/new-device/passkey/ask') await new Promise<void>((resolve) => { told = resolve; });
      return answers(path);
    });
    render(<NewDeviceWaitPage />);
    await press();
    await act(async () => { await vi.advanceTimersByTimeAsync(11_000); told(); await vi.advanceTimersByTimeAsync(5_000); });
    expect(went).toEqual([go]);
    expect(screen.queryByText('确认页没有打开，请再试一次。')).toBeNull();
  });

  it('goes nowhere else, whatever it is told', async () => {
    render(<NewDeviceWaitPage />);
    await screen.findByText('这是一台新设备');
    apiFetch.mockImplementationOnce(async () => ({ ok: true, status: 200, json: async () => ({ state: 'ask', go: 'https://evil.example/#do=prove' }) }));
    await press();
    expect(went).toEqual([]);
    expect(screen.getByText('确认页没有打开，请再试一次。')).toBeTruthy();
  });

  it.each([
    ['no key', undefined, undefined, false], ['the iPhone App before it can', 'ask', { platform: 'ios', capabilities: {} }, false],
    ['the iPhone App that can', 'ask', { platform: 'ios', capabilities: { newDevicePasskey: 1 } }, true],
  ])('is there only where it works: %s', async (_name, passkey, avibeNative, there) => {
    stand = { ...stand, passkey };
    vi.stubGlobal('avibeNative', avibeNative);
    render(<NewDeviceWaitPage />);
    await screen.findByText('这是一台新设备');
    expect(screen.queryByRole('button', { name: '使用通行密钥' }) !== null).toBe(there);
    expect(document.body.textContent?.includes('通行密钥')).toBe(there);
  });

  it('is not there on the home screen, and grey after the fifth', async () => {
    vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener: () => {}, removeEventListener: () => {} }));
    const { unmount } = render(<NewDeviceWaitPage />);
    await screen.findByText('这是一台新设备');
    expect(document.body.textContent).not.toContain('通行密钥');
    unmount();
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }));
    stand = { ...stand, passkey: 'spent' };
    render(<NewDeviceWaitPage />);
    expect(await screen.findByText('这次不能再用通行密钥。')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '使用通行密钥' })).toBeNull();
  });
});

it('leads nobody to where the one who signed out here was going', async () => {
  window.sessionStorage.setItem('avibe-new-device-next', '/chat/1');
  window.history.replaceState(null, '', '/new-device/wait?left');
  render(<NewDeviceWaitPage />);
  fireEvent.click(await screen.findByRole('button', { name: '重新登录' }));
  expect(went).toEqual(['/auth/login?next=%2F']);
  expect(window.sessionStorage.getItem('avibe-new-device-next')).toBeNull();
});

describe('back from the page that asks for the key', () => {
  beforeEach(() => {
    window.sessionStorage.setItem('avibe-new-device-next', '/inbox');
    window.history.replaceState(null, '', `/new-device/passkey${behind}`);
  });

  it('hands the answer over, out of the address bar first, and goes on to where he wanted', async () => {
    let judged!: (said: unknown) => void;
    said = () => new Promise((resolve) => { judged = resolve; });
    render(<NewDevicePasskeyPage />);
    expect(window.location.hash).toBe('');
    expect(await screen.findByRole('button', { name: '正在确认…' })).toBeTruthy();
    expect(JSON.parse(sent('/auth/new-device/passkey')[0][1].body)).toEqual({ answer });
    // This Avibe has let it in, but the word of it is still on its way: nothing goes on by itself.
    stand = { state: 'in', device };
    await act(async () => { await vi.advanceTimersByTimeAsync(3_100); });
    expect(went).toEqual([]);
    expect(screen.queryByText('已确认，正在打开…')).toBeNull();
    await act(async () => { judged({ state: 'yes' }); await vi.advanceTimersByTimeAsync(50); });
    expect(went).toEqual(['/auth/login?next=%2Finbox']);
    expect(screen.getByText('已确认，正在打开…')).toBeTruthy();
  });

  it.each([['again', '验证没有通过，请再试一次。'], ['late', '没有完成，请再试一次。']])('says that it did not pass, or was not judged (%s), and can be pressed again', async (state, line) => {
    said = async () => ({ state });
    render(<NewDevicePasskeyPage />);
    expect(await screen.findByText(line)).toBeTruthy();
    await press();
    expect(went).toEqual([go]);
    expect(screen.queryByText(line)).toBeNull();
  });

  it('says that it is over where the passkey is gone by now', async () => {
    said = async () => ({ state: 'spent' });
    delete stand.passkey;
    render(<NewDevicePasskeyPage />);
    expect(await screen.findByText('这次不能再用通行密钥。')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '使用通行密钥' })).toBeNull();
  });

  it('brings the answer again until the word of it is heard, and goes nowhere without it', async () => {
    // His own browser, which is in: without the word the page would send him on, and the warning would be lost.
    stand = { state: 'in', device };
    let times = 0;
    said = async () => { times += 1; if (times < 3) throw new Error('lost'); return { state: 'stray' }; };
    render(<NewDevicePasskeyPage />);
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect([times, went.length]).toEqual([2, 0]);
    expect(screen.queryByText('已确认，正在打开…')).toBeNull();
    expect(screen.getByRole('status')).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
    expect(document.activeElement).toBe(screen.getByRole('heading', { name: '这次确认不是这个浏览器要的，已经拒绝。' }));
    expect(went).toEqual([]);
  });

  it('never has an answer judged twice', async () => {
    said = async () => ({ state: 'late' });
    for (let loaded = 0; loaded < 3; loaded += 1) {
      render(<NewDevicePasskeyPage />);
      expect(await screen.findByText('没有完成，请再试一次。')).toBeTruthy();
      cleanup();
    }
    expect(sent('/auth/new-device/passkey')).toHaveLength(1);
  });

  it('warns whoever asked for nothing here, names what was refused, and no network address', async () => {
    stand = { state: 'none' };
    said = async () => ({ state: 'stray', device: { ...device, name: '<img src=x>', account: 'max@example.test' } });
    render(<NewDevicePasskeyPage />);
    expect(await screen.findByText('这次确认不是这个浏览器要的，已经拒绝。')).toBeTruthy();
    for (const words of ['被拒绝的请求', '<img src=x>', 'max@example.test', '中国']) expect(screen.getByText(words)).toBeTruthy();
    expect(document.body.textContent).not.toContain('203.0.113');
    expect(document.querySelector('img')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '查看所有设备' }));
    expect(went).toEqual(['/settings/remote-access']);
    // Loaded again, or come back to: the warning stands, also where this browser is in by now, and the facts are not told twice.
    cleanup();
    stand = { state: 'in', device };
    render(<NewDevicePasskeyPage />);
    await act(async () => { await vi.advanceTimersByTimeAsync(3_100); });
    expect(screen.getByText('这次确认不是这个浏览器要的，已经拒绝。')).toBeTruthy();
    expect(sent('/auth/new-device/passkey')).toHaveLength(1);
    expect(went).toHaveLength(1);
    expect(screen.queryByText('被拒绝的请求')).toBeNull();
  });

  it('sends nothing where nothing was brought back', async () => {
    window.history.replaceState(null, '', '/new-device/passkey#nonsense');
    stand = { state: 'none' };
    render(<NewDevicePasskeyPage />);
    await act(async () => { await vi.advanceTimersByTimeAsync(50); });
    expect(sent('/auth/new-device/passkey')).toEqual([]);
    expect(went).toEqual(['/auth/login?next=%2Finbox']);
  });
});
