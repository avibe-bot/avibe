/** @vitest-environment jsdom */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import { DEVICES_WAITING_EVENT } from '@/lib/devicesWaiting';
import { devicesApi } from './api';
import { DevicesPage } from './DevicesPage';
import * as way from './passkeyWay';
import type { PasskeyWay } from './types';

const toast = vi.hoisted(() => vi.fn());
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: toast }) }));
const external = vi.hoisted(() => vi.fn());
vi.mock('@/lib/pwaNavigation', async (real) => ({ ...await real<object>(), openLinkInNewContext: external }));
const here = vi.hoisted(() => ({ able: true }));
const touch = vi.hoisted(() => vi.fn());
vi.mock('./passkeyWay', async (real) => {
  const all = await real<typeof way>();
  return { ...all, touch, touchesHere: () => here.able, madeFromHere: (remote: boolean) => !remote || here.able };
});

const question = (what: way.Question['do']) => ({ do: what, n: 'bg', ...(what === 'touch' ? { id: 'dQ' } : {}) });
const KEPT: PasskeyWay = { state: 'counts', keeper: '1password', madeAt: '2026-12-29T04:00:00.000Z' };
let home: { on: boolean; key: PasskeyWay | null };

beforeEach(async () => {
  await i18n.changeLanguage('zh');
  vi.clearAllMocks();
  here.able = true;
  home = { on: true, key: { state: 'none' } };
  touch.mockResolvedValue({ id: 'k' });
  vi.spyOn(devicesApi, 'devices').mockImplementation(async () => ({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, deviceClearAction: null, guard: { on: home.on, canChange: true } }));
  vi.spyOn(devicesApi, 'status').mockResolvedValue({ ok: true, enabled: true, paired: true, running: true, public_url: 'https://max-app.avibe.bot' } as never);
  vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [], nextCursor: null });
  vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(false);
  vi.spyOn(devicesApi, 'address').mockResolvedValue(null);
  vi.spyOn(devicesApi, 'passkey').mockImplementation(async () => home.key && { ...home.key });
  vi.spyOn(devicesApi, 'askPasskey').mockImplementation(async (what) => ({ question: question(what) }));
  vi.spyOn(devicesApi, 'answerPasskey').mockImplementation(async () => { home.key = KEPT; return true; });
  vi.spyOn(devicesApi, 'removePasskey').mockImplementation(async () => { home.key = { state: 'none' }; });
  vi.spyOn(devicesApi, 'setGuard').mockImplementation(async (on) => { home.on = on; return { known: 2, touch: on }; });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const row = () => document.querySelector<HTMLElement>('[data-passkey-row]');
const button = (name: RegExp) => screen.getByRole('button', { name });
const lines = () => document.querySelector<HTMLElement>('[data-guard-just-on]');
async function mount(remote = true) {
  const router = createMemoryRouter([{ path: '/settings/remote-access', element: <DevicesPage /> }], { initialEntries: ['/settings/remote-access'] });
  render(
    <InstanceAuthorizationContext.Provider value={{ remote, instanceKind: 'personal', instanceRole: 'owner', capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: true } }}>
      <RouterProvider router={router} />
    </InstanceAuthorizationContext.Provider>,
  );
  await screen.findByRole('switch', { name: '新设备需要我确认' });
  await act(async () => { await Promise.resolve(); });
}

it('says nothing of it where there is no such way, and asks nobody while the switch is off', async () => {
  home.key = null;
  await mount();
  await waitFor(() => expect(devicesApi.passkey).toHaveBeenCalled());
  expect(document.body.textContent).not.toContain('通行密钥');
  cleanup();
  vi.mocked(devicesApi.passkey).mockClear();
  home = { on: false, key: KEPT };
  await mount();
  expect(devicesApi.passkey).not.toHaveBeenCalled();
  expect(row()).toBeNull();
});

it('makes it where he stands: asked before the press, and the row says where it is kept', async () => {
  await mount();
  await waitFor(() => expect(row()?.textContent).toBe('通行密钥未创建创建'));
  expect(document.body.textContent).toContain('其他设备都用不了时，只能在运行 Avibe 的电脑上确认新设备。');
  await waitFor(() => expect(devicesApi.askPasskey).toHaveBeenCalledExactlyOnceWith('make'));
  button(/^创建$/).focus();
  fireEvent.click(button(/^创建$/));
  await waitFor(() => expect(screen.getByRole('status').textContent).toBe('1Password · 12月29日创建'));
  await waitFor(() => expect(document.activeElement, 'the button is gone, the focus stays here').toBe(row()));
  expect(touch).toHaveBeenCalledExactlyOnceWith(question('make'), expect.stringContaining('确认新设备'));
  expect(devicesApi.answerPasskey).toHaveBeenCalledExactlyOnceWith({ id: 'k' });
  expect(devicesApi.askPasskey, 'nothing more to ask').toHaveBeenCalledTimes(1);
  expect(document.body.textContent).toContain('其他设备都用不了时，可以在运行 Avibe 的电脑上确认，或者用通行密钥。');
});

it.each([
  ['he breaks it off', () => touch.mockRejectedValueOnce(new DOMException('', 'NotAllowedError'))],
  ['it is not taken', () => vi.mocked(devicesApi.answerPasskey).mockResolvedValueOnce(false)],
])('says so and lets him press again, with a question of its own (%s)', async (_how, goesWrong) => {
  goesWrong();
  await mount();
  await waitFor(() => expect(devicesApi.askPasskey).toHaveBeenCalledTimes(1));
  button(/^创建$/).focus();
  fireEvent.click(button(/^创建$/));
  await waitFor(() => expect(row()?.querySelector('[role="alert"]')?.textContent).toBe('没有完成，请再试一次。'));
  expect(document.activeElement, 'the focus stays on it').toBe(button(/^创建$/));
  await waitFor(() => expect(devicesApi.askPasskey).toHaveBeenCalledTimes(2));
  fireEvent.click(button(/^创建$/));
  expect(await screen.findByText(/^1Password/)).toBeTruthy();
});

it('believes how it stands where the word of it was lost', async () => {
  vi.mocked(devicesApi.answerPasskey).mockImplementation(async () => { home.key = KEPT; throw new Error('lost'); });
  await mount();
  await waitFor(() => expect(row()).toBeTruthy());
  fireEvent.click(button(/^创建$/));
  await waitFor(() => expect(screen.getByRole('status').textContent).toContain('1Password'));
  expect(row()!.querySelector('[role="alert"]')).toBeNull();
});

it('at the computer itself opens the browser beside it, and sees it made there', async () => {
  here.able = false;
  vi.mocked(devicesApi.askPasskey).mockResolvedValue({ go: 'https://max-app.avibe.bot/new-device/passkey#make.bg.dQ' });
  await mount(false);
  await waitFor(() => expect(devicesApi.askPasskey).toHaveBeenCalled());
  fireEvent.click(button(/^创建$/));
  await waitFor(() => expect(external).toHaveBeenCalledWith('https://max-app.avibe.bot/new-device/passkey#make.bg.dQ', undefined));
  expect(touch).not.toHaveBeenCalled();
  // The browser kept it from opening: he reads that, and the next press opens it.
  await waitFor(() => expect(row()?.querySelector('[role="alert"]')).toBeTruthy());
  const page = { opener: window };
  external.mockReturnValue(page);
  fireEvent.click(button(/^创建$/));
  await waitFor(() => expect(external).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(row()?.querySelector('[role="alert"]')).toBeNull());
  expect(page.opener).toBeNull();
  await waitFor(() => expect(button(/^创建$/).getAttribute('aria-disabled')).not.toBe('true'));
  home.key = KEPT;
  act(() => { window.dispatchEvent(new Event(DEVICES_WAITING_EVENT)); });
  expect(await screen.findByText(/^1Password/)).toBeTruthy();
});

it('says where it can be done in a place that cannot ask for it, and does not use up the one question after the switch', async () => {
  here.able = false;
  await mount();
  await waitFor(() => expect(row()?.textContent).toBe('通行密钥未创建 · 在浏览器里创建'));
  expect(screen.queryByRole('button', { name: /^创建/ })).toBeNull();
  expect(devicesApi.askPasskey).not.toHaveBeenCalled();
  home.key = { ...KEPT, state: 'stopped', stopped: 'iPhone 17 Pro' };
  act(() => { window.dispatchEvent(new Event(DEVICES_WAITING_EVENT)); });
  await waitFor(() => expect(row()?.textContent).toMatch(/删除在浏览器里启用$/));
  fireEvent.click(screen.getByRole('switch', { name: '新设备需要我确认' }));
  await waitFor(() => expect(devicesApi.setGuard).toHaveBeenCalledWith(false, false));
});

it('says which device stopped it, and one touch of the same key ends that', async () => {
  home.key = { ...KEPT, state: 'stopped', stopped: 'iPhone 17 Pro' };
  await mount();
  await waitFor(() => expect(row()?.textContent).toContain('退出「iPhone 17 Pro」以后停用了。那台要是丢了，删除这一把，再创建新的。'));
  expect(document.body.textContent).toContain('只能在运行 Avibe 的电脑上确认新设备。');
  await waitFor(() => expect(devicesApi.askPasskey).toHaveBeenCalledExactlyOnceWith('touch'));
  fireEvent.click(button(/^启用$/));
  await waitFor(() => expect(row()?.dataset.passkeyRow).toBe('counts'));
  expect(touch).toHaveBeenCalledWith(question('touch'), expect.anything());
});

it('asks for a new one once the address has changed', async () => {
  home.key = { state: 'moved' };
  await mount();
  await waitFor(() => expect(row()?.textContent).toBe('通行密钥Avibe 的地址变了，需要重新创建。创建'));
  await waitFor(() => expect(devicesApi.askPasskey).toHaveBeenCalledWith('make'));
});

it('takes it away after one question in the same place', async () => {
  home.key = KEPT;
  await mount();
  fireEvent.click(await screen.findByRole('button', { name: '删除' }));
  expect(row()?.textContent).toBe('通行密钥删除后，不能再用它确认新设备。取消删除');
  fireEvent.click(button(/^取消$/));
  expect(devicesApi.removePasskey).not.toHaveBeenCalled();
  fireEvent.click(button(/^删除$/));
  fireEvent.click(button(/^删除$/));
  expect(devicesApi.removePasskey, 'a double click is no answer').not.toHaveBeenCalled();
  const later = new MouseEvent('click', { bubbles: true, cancelable: true });
  Object.defineProperty(later, 'timeStamp', { value: later.timeStamp + 600 });
  fireEvent(button(/^删除$/), later);
  await waitFor(() => expect(row()?.textContent).toBe('通行密钥未创建创建'));
  expect(devicesApi.removePasskey).toHaveBeenCalledTimes(1);
});

it('asks for it in the lines after the switch, in one place, and the row keeps the way when he skips', async () => {
  home.on = false;
  await mount();
  fireEvent.click(screen.getByRole('switch', { name: '新设备需要我确认' }));
  await waitFor(() => expect(lines()?.textContent).toContain('其他设备都用不了时，可以用一把通行密钥确认新设备。这一把专门用来确认新设备，和登录用的、保险库用的都分开，只由你自己的 Avibe 保管和核对。'));
  expect(devicesApi.setGuard).toHaveBeenCalledWith(true, true);
  expect(row(), 'asked in one place').toBeNull();
  touch.mockRejectedValueOnce(new DOMException('', 'NotAllowedError'));
  fireEvent.click(button(/^创建通行密钥$/));
  await waitFor(() => expect(lines()?.querySelector('[role="alert"]')).toBeTruthy());
  fireEvent.click(button(/^知道了$/));
  await waitFor(() => expect(row()?.textContent).toContain('创建'));
  fireEvent.click(button(/^创建$/));
  expect(await screen.findByText(/^1Password/)).toBeTruthy();
  await waitFor(() => expect(document.activeElement).toBe(row()));
  // Changed on another page later, with the focus nowhere: the row does not take it.
  (document.activeElement as HTMLElement).blur();
  home.key = { ...KEPT, state: 'stopped', stopped: 'iPhone 17 Pro' };
  act(() => { window.dispatchEvent(new Event(DEVICES_WAITING_EVENT)); });
  await waitFor(() => expect(row()?.dataset.passkeyRow).toBe('stopped'));
  expect(document.activeElement).toBe(document.body);
});

it('asks anew once a device was signed out, for that ends what was asked before', async () => {
  const device = { id: 'iphone', group: 'mine', kind: 'iphone', name: 'iPhone 17 Pro', account: 'max@example.test', client: { kind: 'app' }, functions: [] } as never;
  let devices = [device];
  vi.mocked(devicesApi.devices).mockImplementation(async () => ({ devices, unlinkedHealth: [], signedOut: [], bulk: null, deviceClearAction: null, guard: { on: true, canChange: true } }));
  await mount();
  await waitFor(() => expect(devicesApi.askPasskey).toHaveBeenCalledTimes(1));
  devices = [];
  act(() => { window.dispatchEvent(new Event(DEVICES_WAITING_EVENT)); });
  await waitFor(() => expect(devicesApi.askPasskey).toHaveBeenCalledTimes(2));
});

it('reads again until it can, and leaves the last try behind when the switch goes off and on', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.mocked(devicesApi.passkey).mockRejectedValueOnce(new Error('lost'));
  await mount();
  await act(async () => { await vi.advanceTimersByTimeAsync(5_100); });
  await waitFor(() => expect(row()).toBeTruthy());
  touch.mockRejectedValueOnce(new DOMException('', 'NotAllowedError'));
  fireEvent.click(button(/^创建$/));
  await waitFor(() => expect(row()?.querySelector('[role="alert"]')).toBeTruthy());
  vi.mocked(devicesApi.setGuard).mockImplementation(async (on) => { home.on = on; return { known: 0, touch: false }; });
  fireEvent.click(screen.getByRole('switch', { name: '新设备需要我确认' }));
  await waitFor(() => expect(row()).toBeNull());
  fireEvent.click(screen.getByRole('switch', { name: '新设备需要我确认' }));
  await waitFor(() => expect(row()).toBeTruthy());
  expect(row()!.querySelector('[role="alert"]')).toBeNull();
  vi.useRealTimers();
});

it('offers none to make while remote access is off, for there is no address to make it at', async () => {
  vi.mocked(devicesApi.status).mockResolvedValue({ ok: true, enabled: false, paired: true, running: false, public_url: 'https://max-app.avibe.bot' } as never);
  await mount(false);
  await waitFor(() => expect(devicesApi.passkey).toHaveBeenCalled());
  await act(async () => { await Promise.resolve(); });
  expect(row()).toBeNull();
});

it('says in every state of the row why there is one more, at a tap', async () => {
  await mount();
  for (const key of [{ state: 'none' }, KEPT, { ...KEPT, state: 'stopped', stopped: 'iPhone 17 Pro' }, { state: 'moved' }] as PasskeyWay[]) {
    home.key = key;
    act(() => { window.dispatchEvent(new Event(DEVICES_WAITING_EVENT)); });
    await waitFor(() => expect(row()?.dataset.passkeyRow).toBe(key.state));
    fireEvent.click(button(/^为什么单独一把$/));
    expect(await screen.findByText(/^这一把专门用来确认新设备/)).toBeTruthy();
    fireEvent.click(button(/^为什么单独一把$/));
    await waitFor(() => expect(screen.queryByText(/^这一把专门用来确认新设备/)).toBeNull());
  }
});

it('asks after the switch in the same words as it explains beside the row', () => {
  for (const language of ['zh', 'en']) {
    const say = i18n.getFixedT(language);
    expect(say('devices.guard.passkey.ask').endsWith(say('devices.guard.passkey.why'))).toBe(true);
  }
});
