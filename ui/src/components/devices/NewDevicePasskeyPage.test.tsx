/** @vitest-environment jsdom */
// The waiting page with his passkey, and the page the browser beside the computer opens: what each asks of the browser, and what it makes of the answer.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import i18n from '../../i18n';
import { NewDevicePasskeyPage } from './NewDevicePasskeyPage';
import { NewDeviceWaitPage } from './NewDeviceWaitPage';
import { touchesHere } from './passkeyWay';

const fetched = vi.hoisted(() => vi.fn());
vi.mock('@/lib/apiFetch', async (real) => ({ ...await real<object>(), apiFetch: fetched }));
const raw = (...bytes: number[]) => new Uint8Array(bytes).buffer;
const create = vi.fn();
const get = vi.fn();
const replace = vi.fn();
let home: { state: string; passkey?: string; says: string };

beforeEach(async () => {
  await i18n.changeLanguage('zh');
  vi.clearAllMocks();
  home = { state: 'waiting', passkey: 'ask', says: 'yes' };
  const real = window.location;
  vi.stubGlobal('location', { ...real, protocol: 'https:', hostname: 'max-app.avibe.bot', host: 'max-app.avibe.bot', pathname: '/new-device/wait', search: '?next=%2Finbox', hash: '', replace });
  vi.stubGlobal('PublicKeyCredential', class {});
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }));
  Object.defineProperty(navigator, 'credentials', { configurable: true, value: { create, get } });
  create.mockResolvedValue({ rawId: raw(1, 2), type: 'public-key', response: { clientDataJSON: raw(3), attestationObject: raw(4), getTransports: () => ['internal'] } });
  get.mockResolvedValue({ rawId: raw(1, 2), type: 'public-key', response: { clientDataJSON: raw(3), authenticatorData: raw(4), signature: raw(5), userHandle: raw(6) } });
  fetched.mockImplementation(async (path: string) => {
    if (path === '/auth/new-device/wait') return Response.json({ ...home, says: undefined, known: true, until: 1_798_790_400, device: { name: 'Safari · iPhone', kind: 'browser', at: 1_798_704_000 } });
    if (path === '/auth/new-device/passkey/ask') return Response.json(home.passkey === 'ask' ? { state: 'ask', question: { do: 'touch', n: '-_8', id: 'AQI' } } : { state: 'none' });
    return Response.json({ state: home.says });
  });
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); delete window.__AVIBE_DESKTOP_SHELL__; delete window.avibeNative; Reflect.deleteProperty(navigator, 'userActivation'); window.history.replaceState(null, '', '/'); });

const asks = () => fetched.mock.calls.filter(([path]) => path === '/auth/new-device/passkey/ask').length;
const sent = () => JSON.parse(fetched.mock.calls.find(([path]) => path === '/auth/new-device/passkey')![1].body);
const press = () => screen.getByRole('button', { name: '使用通行密钥' });

it('asks the browser for his passkey where he stands, and goes on through the ordinary door', async () => {
  render(<NewDeviceWaitPage />);
  await screen.findByText('在这台设备上验证');
  await waitFor(() => expect(asks()).toBe(1));
  fireEvent.click(press());
  await waitFor(() => expect(replace).toHaveBeenCalledWith('/auth/login?next=%2Finbox'));
  expect(get.mock.calls[0][0].publicKey).toMatchObject({ rpId: 'max-app.avibe.bot', userVerification: 'required' });
  expect([...get.mock.calls[0][0].publicKey.challenge]).toEqual([251, 255]);
  expect(get.mock.calls[0][0].publicKey.allowCredentials.map((each: { id: Uint8Array }) => [...each.id]), 'this one and no other of his').toEqual([[1, 2]]);
  expect(sent()).toEqual({ answer: { rawId: 'AQI', type: 'public-key', response: { clientDataJSON: 'Aw', authenticatorData: 'BA', signature: 'BQ' } } });
});

it('goes through the sign-in once, though it hears a moment later that he is in', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  render(<NewDeviceWaitPage />);
  await screen.findByText('在这台设备上验证');
  await waitFor(() => expect(asks()).toBe(1));
  fireEvent.click(press());
  await waitFor(() => expect(replace).toHaveBeenCalledTimes(1));
  const heard = fetched.mock.calls.filter(([path]) => path === '/auth/new-device/wait').length;
  home.state = 'in';
  await act(() => vi.advanceTimersByTimeAsync(4_000));
  expect(fetched.mock.calls.filter(([path]) => path === '/auth/new-device/wait').length).toBe(heard + 1);
  // The page is still there, and the sign-in that is under way is not begun anew.
  expect(replace).toHaveBeenCalledTimes(1);
});

it.each([['again', '验证没有通过，请再试一次。'], ['late', '没有完成，请再试一次。'], ['broken off', '没有完成，请再试一次。']])('says it, and has a new question for the next press (%s)', async (what, words) => {
  if (what === 'broken off') get.mockRejectedValueOnce(new DOMException('', 'NotAllowedError')); else home.says = what;
  render(<NewDeviceWaitPage />);
  await screen.findByText('在这台设备上验证');
  await waitFor(() => expect(asks()).toBe(1));
  fireEvent.click(press());
  expect((await screen.findByRole('alert')).textContent).toBe(words);
  await waitFor(() => expect(asks()).toBe(2));
  home.says = 'yes';
  fireEvent.click(press());
  await waitFor(() => expect(replace).toHaveBeenCalled());
});

it.each([['at once', 0, 'App 没能打开通行密钥。请用浏览器打开 Avibe 再试。'], ['after a while', 900, '没有完成，请再试一次。']])('in the iPhone App it tells a sheet that never came from one he closed (%s)', async (_when, wait, words) => {
  window.avibeNative = { capabilities: { homePasskey: 1 } } as never;
  get.mockImplementationOnce(() => new Promise((_, no) => { window.setTimeout(() => no(new DOMException('not associated', 'NotAllowedError')), wait); }));
  render(<NewDeviceWaitPage />);
  await screen.findByText('在这台设备上验证');
  await waitFor(() => expect(asks()).toBe(1));
  fireEvent.click(press());
  expect((await screen.findByRole('alert', {}, { timeout: 3_000 })).textContent).toBe(words);
  const { broken } = JSON.parse(fetched.mock.calls.find(([path]) => path === '/auth/new-device/passkey')![1].body);
  expect(broken).toMatchObject({ name: 'NotAllowedError', do: 'touch' });
  expect(broken.after >= 700).toBe(wait > 0);
});

it('in the iPhone App a press that was too long ago is asked for again', async () => {
  window.avibeNative = { capabilities: { homePasskey: 1 } } as never;
  Object.defineProperty(navigator, 'userActivation', { configurable: true, value: { isActive: false } });
  get.mockRejectedValueOnce(new DOMException('no press', 'NotAllowedError'));
  render(<NewDeviceWaitPage />);
  await screen.findByText('在这台设备上验证');
  await waitFor(() => expect(asks()).toBe(1));
  fireEvent.click(press());
  expect((await screen.findByRole('alert')).textContent).toBe('没有完成，请再试一次。');
  expect(JSON.parse(fetched.mock.calls.find(([path]) => path === '/auth/new-device/passkey')![1].body).broken.pressed).toBe(false);
});

it('offers it no more after the fifth wrong one', async () => {
  home.says = 'spent';
  render(<NewDeviceWaitPage />);
  await screen.findByText('在这台设备上验证');
  fireEvent.click(press());
  const over = await screen.findByText('这次不能再用通行密钥。');
  expect(over.getAttribute('role')).toBe('alert');
  await waitFor(() => expect(document.activeElement).toBe(over));
  expect(screen.queryByRole('button', { name: /通行密钥/ })).toBeNull();
});

it('keeps a question at hand that is not too old', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  render(<NewDeviceWaitPage />);
  await screen.findByText('在这台设备上验证');
  await waitFor(() => expect(asks()).toBe(1));
  await act(async () => { await vi.advanceTimersByTimeAsync(80_000); });
  expect(asks()).toBe(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(16_000); });
  expect(asks()).toBe(2);
});

it.each([
  ['the Desktop app', () => { window.__AVIBE_DESKTOP_SHELL__ = true; }, false],
  ['an iPhone App that does not say it can', () => { window.avibeNative = { capabilities: { newDevicePasskey: 1 } } as never; }, false],
  ['an iPhone App that says so', () => { window.avibeNative = { capabilities: { homePasskey: 1 } } as never; }, true],
  ['the same App at an address of his own', () => { window.avibeNative = { capabilities: { homePasskey: 1 } } as never; window.location.hostname = 'ai.firm.example'; }, false],
  ['the computer itself', () => { Object.assign(window.location, { protocol: 'http:', hostname: '127.0.0.1' }); }, false],
  ['a browser without passkeys', () => { Reflect.deleteProperty(window, 'PublicKeyCredential'); }, false],
])('speaks of it only where it can be asked for (%s)', async (_where, set, able) => {
  set();
  expect(touchesHere()).toBe(able);
  render(<NewDeviceWaitPage />);
  await screen.findByText('Safari · iPhone');
  expect(screen.queryAllByText('通行密钥')).toHaveLength(able ? 1 : 0);
});

const soon = () => Math.round(Date.now() / 1000) + 300;
const opened = (hash: string) => { Object.assign(window.location, { pathname: '/new-device/passkey', search: '', hash }); };

it('beside the computer: one button makes it, and the question leaves the address first', async () => {
  home.says = 'made';
  opened(`#${soon()}.make.-_8`);
  const written = vi.spyOn(window.history, 'replaceState');
  render(<NewDevicePasskeyPage />);
  expect(written.mock.calls[0][2]).toBe('/new-device/passkey');
  expect(screen.getByText('max-app.avibe.bot')).toBeTruthy();
  expect(screen.getAllByRole('button')).toHaveLength(1);
  fireEvent.click(screen.getByRole('button', { name: '创建通行密钥' }));
  expect((await screen.findByRole('heading', { name: '通行密钥已创建' }))).toBeTruthy();
  const asked = create.mock.calls[0][0].publicKey;
  expect(asked).toMatchObject({ rp: { id: 'max-app.avibe.bot' }, attestation: 'none', authenticatorSelection: { residentKey: 'required', userVerification: 'required' } });
  expect([[...asked.challenge], asked.user.id.length, asked.user.name]).toEqual([[251, 255], 16, '确认新设备 · max-app.avibe.bot']);
  expect(sent()).toEqual({ answer: { rawId: 'AQI', type: 'public-key', response: { clientDataJSON: 'Aw', attestationObject: 'BA', transports: ['internal'] } } });
  expect(screen.queryByRole('button')).toBeNull();
});

it('beside the computer: the one that was stopped is touched, not made', async () => {
  home.says = 'counts';
  opened(`#${soon()}.touch.-_8.BwgJ`);
  render(<NewDevicePasskeyPage />);
  fireEvent.click(screen.getByRole('button', { name: '启用通行密钥' }));
  expect(await screen.findByRole('heading', { name: '通行密钥已启用' })).toBeTruthy();
  expect(create).not.toHaveBeenCalled();
  expect(get).toHaveBeenCalledTimes(1);
});

it('makes each key under a holder of its own, also from the same question pressed twice', async () => {
  opened(`#${soon()}.make.-_8`);
  create.mockRejectedValueOnce(new DOMException('', 'NotAllowedError'));
  render(<NewDevicePasskeyPage />);
  fireEvent.click(screen.getByRole('button'));
  await screen.findByRole('alert');
  fireEvent.click(screen.getByRole('button'));
  await waitFor(() => expect(create).toHaveBeenCalledTimes(2));
  const [one, two] = create.mock.calls.map(([asked]) => [...asked.publicKey.user.id].join());
  expect(one).not.toBe(two);
});

it('beside the computer: broken off he presses again, and too late it says where to ask anew', async () => {
  home.says = 'late';
  opened(`#${soon()}.make.-_8`);
  create.mockRejectedValueOnce(new DOMException('', 'NotAllowedError'));
  render(<NewDevicePasskeyPage />);
  fireEvent.click(screen.getByRole('button'));
  expect((await screen.findByRole('alert')).textContent).toBe('没有完成，请再试一次。');
  fireEvent.click(screen.getByRole('button'));
  expect(await screen.findByRole('heading', { name: '这个请求已过期' })).toBeTruthy();
});

it.each(['', '#', '#make', '#9999999999.drop.a', '#9999999999.make', '#9999999999.touch.-_8', '#make.-_8', '#1798704000.make.-_8'])('beside the computer: without a question, or with one that is over, no key is made (%s)', (hash) => {
  opened(hash);
  render(<NewDevicePasskeyPage />);
  expect(screen.getByRole('heading', { name: '这个请求已过期' })).toBeTruthy();
  expect(screen.queryByRole('button')).toBeNull();
});

it('beside the computer: the button goes when the question is over, and a lost answer is not called late', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  opened(`#${soon()}.make.-_8`);
  render(<NewDevicePasskeyPage />);
  expect(screen.getByRole('button')).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(301_000); });
  expect(screen.getByRole('heading', { name: '这个请求已过期' })).toBeTruthy();
  expect(screen.queryByRole('button')).toBeNull();
  cleanup();
  opened(`#${soon()}.make.-_8`);
  fetched.mockRejectedValue(new Error('offline'));
  render(<NewDevicePasskeyPage />);
  fireEvent.click(screen.getByRole('button'));
  expect(await screen.findByRole('heading', { name: '没有收到回应' })).toBeTruthy();
});

it('goes in when somebody confirmed it during the touch, also after a sign-out that did not go through', async () => {
  home.says = 'in';
  const answers = fetched.getMockImplementation()!;
  fetched.mockImplementation(async (path: string) => { if (path === '/auth/new-device/leave') throw new Error('offline'); return answers(path); });
  render(<NewDeviceWaitPage />);
  await screen.findByText('在这台设备上验证');
  fireEvent.click(screen.getByRole('button', { name: '退出登录' }));
  expect(await screen.findByRole('alert')).toBeTruthy();
  fireEvent.click(press());
  await waitFor(() => expect(replace).toHaveBeenCalledWith('/auth/login?next=%2Finbox'));
});
