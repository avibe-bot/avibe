/** @vitest-environment jsdom */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import { devicesApi } from './api';
import { DevicesPage } from './DevicesPage';
import { LEAVES_WITHIN_MS } from './passkeyWay';
import type { PasskeySnapshot } from './wire';

const toast = vi.hoisted(() => vi.fn());
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: toast }) }));
const external = vi.hoisted(() => vi.fn());
vi.mock('@/lib/pwaNavigation', async (real) => ({ ...await real<object>(), openLinkInNewContext: external }));

const go = 'https://confirm.avibe.bot/#do=count';
const answer = { id: 'k' };
const went = vi.fn();
let home: PasskeySnapshot & { on: boolean };

beforeEach(async () => {
  await i18n.changeLanguage('zh');
  went.mockReset();
  external.mockReset();
  toast.mockReset();
  home = { on: true, state: 'there', names: [], more: true, here: true };
  window.sessionStorage.clear();
  const real = window.location;
  vi.stubGlobal('location', { ...real, hash: '', pathname: real.pathname, search: '', href: real.href, origin: real.origin, assign: went });
  vi.spyOn(devicesApi, 'devices').mockImplementation(async () => ({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, deviceClearAction: null, guard: { on: home.on, canChange: true } }));
  vi.spyOn(devicesApi, 'status').mockResolvedValue({ ok: true, enabled: true, paired: true, running: true, public_url: 'https://max-app.avibe.bot' } as never);
  vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [], nextCursor: null });
  vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(false);
  vi.spyOn(devicesApi, 'address').mockResolvedValue(null);
  vi.spyOn(devicesApi, 'passkey').mockImplementation(async () => ({ ...home }));
  vi.spyOn(devicesApi, 'askPasskey').mockResolvedValue(go);
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); delete window.__AVIBE_DESKTOP_SHELL__; delete window.avibeNative; });

const row = () => document.querySelector<HTMLElement>('[data-passkey-row]');
const enable = () => screen.getByRole('button', { name: /^启用/ });
const back = `/settings/devices/passkey#${btoa(JSON.stringify(answer)).replaceAll('=', '')}`;
const counts = () => { home = { ...home, state: 'counts', names: ['iPhone · Safari'], more: false }; return true; };
async function mount(at = '/settings/remote-access') {
  const router = createMemoryRouter([
    // Mounted anew at each address, as the app does it.
    { path: '/settings/remote-access', element: <DevicesPage key="own" /> }, { path: '/settings/devices/passkey', element: <DevicesPage key="back" /> },
  ], { initialEntries: [at] });
  render(
    <InstanceAuthorizationContext.Provider value={{ remote: true, instanceKind: 'personal', instanceRole: 'owner', capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: true } }}>
      <RouterProvider router={router} />
    </InstanceAuthorizationContext.Provider>,
  );
  await screen.findByRole('switch', { name: '新设备需要我确认' });
  await act(async () => { await Promise.resolve(); });
  return router;
}

it.each(['off', 'unread'] as const)('says nothing of it where there is no such way, or avibe.bot does not answer (%s)', async (state) => {
  home = { ...home, state };
  await mount();
  await waitFor(() => expect(devicesApi.passkey).toHaveBeenCalled());
  expect(row()).toBeNull();
  expect(document.body.textContent).not.toContain('通行密钥');
});

it('asks nobody while the switch is off', async () => {
  home.on = false;
  await mount();
  expect(devicesApi.passkey).not.toHaveBeenCalled();
  expect(row()).toBeNull();
});

it('leads to his account where it has none', async () => {
  home = { ...home, state: 'none', more: false };
  await mount();
  const link = await screen.findByRole('link', { name: /账号里还没有/ });
  expect(link.getAttribute('href')).toMatch(/^https:\/\/avibe\.bot\//);
  expect(screen.queryByRole('button', { name: /^启用/ })).toBeNull();
});

it('goes to the page for the touch, and says when it did not open', async () => {
  await mount();
  await waitFor(() => expect(row()?.textContent).toBe('通行密钥未启用启用'));
  expect(document.body.textContent).toContain('其他设备都用不了时，只能在运行 Avibe 的电脑上确认新设备。');
  vi.useFakeTimers({ shouldAdvanceTime: true });
  fireEvent.click(enable());
  await waitFor(() => expect(went).toHaveBeenCalledExactlyOnceWith(go));
  expect(external).not.toHaveBeenCalled();
  await act(async () => { await vi.advanceTimersByTimeAsync(LEAVES_WITHIN_MS + 10); });
  expect(row()!.querySelector('[role="alert"]')?.textContent).toBe('没有完成，请再试一次。');
  expect(enable()).toBeTruthy();
});

it('takes the touch in the browser beside the Desktop app, and sees it when he is back', async () => {
  window.__AVIBE_DESKTOP_SHELL__ = true;
  await mount();
  await waitFor(() => expect(row()).toBeTruthy());
  fireEvent.click(enable());
  await waitFor(() => expect(external).toHaveBeenCalledWith(go, 'noopener,noreferrer'));
  expect(went).not.toHaveBeenCalled();
  counts();
  fireEvent.focus(window);
  expect(await screen.findByText('iPhone · Safari')).toBeTruthy();
});

it.each(['the Desktop app at another computer', 'an iPhone App of before'])('says how it stands and offers no touch where that page cannot be opened (%s)', async (where) => {
  if (where.startsWith('the Desktop')) { window.__AVIBE_DESKTOP_SHELL__ = true; home.here = false; } else window.avibeNative = { capabilities: {} } as never;
  await mount();
  await waitFor(() => expect(row()?.textContent).toBe('通行密钥未启用'));
  expect(screen.queryByRole('button', { name: /^启用/ })).toBeNull();
});

it('hands over what that page brings back, and says its name', async () => {
  const touch = vi.spyOn(devicesApi, 'touchPasskey').mockImplementation(async () => counts());
  const router = await mount(back);
  const name = await screen.findByText('iPhone · Safari');
  expect(name.className).toContain('text-mint-ink');
  expect(touch.mock.calls).toEqual([[answer]]);
  expect(router.state.location.pathname + router.state.location.hash).toBe('/settings/remote-access');
  expect(router.state.location.state).toBeNull();
  expect(document.body.textContent).toContain('其他设备都用不了时，可以在运行 Avibe 的电脑上确认，或者用通行密钥。');
});

it('hands it over once more where the word of it was lost', async () => {
  const touch = vi.spyOn(devicesApi, 'touchPasskey').mockRejectedValueOnce(new Error('lost')).mockImplementationOnce(async () => counts());
  await mount(back);
  expect(await screen.findByText('iPhone · Safari')).toBeTruthy();
  expect(touch).toHaveBeenCalledTimes(2);
});

it.each([['refused', async () => false], ['lost', async () => { throw new Error('lost'); }]])('says when it was not taken (%s)', async (_name, what) => {
  vi.spyOn(devicesApi, 'touchPasskey').mockImplementation(what);
  await mount(back);
  await waitFor(() => expect(row()?.querySelector('[role="alert"]')?.textContent).toBe('没有完成，请再试一次。'));
  expect(enable()).toBeTruthy();
  expect(toast).not.toHaveBeenCalled();
});

it('says it where he is when there is no row to say it in', async () => {
  home.state = 'unread';
  vi.spyOn(devicesApi, 'touchPasskey').mockRejectedValue(new Error('503'));
  await mount(back);
  await waitFor(() => expect(toast).toHaveBeenCalledWith('没有完成，请再试一次。', 'error'));
});

it('says which device turned it off, and what to do if that one is lost', async () => {
  home.stopped = 'iPhone 17 Pro';
  await mount();
  await waitFor(() => expect(row()?.textContent).toBe('通行密钥退出「iPhone 17 Pro」以后停用了。那台要是丢了，先在 avibe.bot 换一把新的通行密钥，再启用。启用'));
});

it('asks for the touch in the lines after the switch, once, and there again when he is back', async () => {
  home.on = false;
  vi.spyOn(devicesApi, 'setGuard').mockImplementation(async (on) => { home.on = on; return { known: 2, touch: on }; });
  const touch = vi.spyOn(devicesApi, 'touchPasskey').mockResolvedValueOnce(false);
  const router = await mount();
  fireEvent.click(screen.getByRole('switch', { name: '新设备需要我确认' }));
  const lines = () => document.querySelector<HTMLElement>('[data-guard-just-on]');
  await waitFor(() => expect(lines()?.textContent).toContain('你登录 avibe.bot 的通行密钥，也可以用来确认新设备。'));
  expect(row(), 'asked in one place').toBeNull();
  fireEvent.click(enable());
  await waitFor(() => expect(went).toHaveBeenCalledWith(go));
  await act(() => router.navigate(back));
  await waitFor(() => expect(lines()?.querySelector('[role="alert"]')).toBeTruthy());
  expect(touch).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole('button', { name: '知道了' }));
  await waitFor(() => expect(row()?.textContent).toContain('启用'));
  expect(lines()).toBeNull();
});

it('asks nothing after the switch where that press does not', async () => {
  home.on = false;
  vi.spyOn(devicesApi, 'setGuard').mockImplementation(async (on) => { home.on = on; return { known: 2, touch: false }; });
  await mount();
  fireEvent.click(screen.getByRole('switch', { name: '新设备需要我确认' }));
  await waitFor(() => expect(document.querySelector('[data-guard-just-on]')).toBeTruthy());
  expect(document.querySelector('[data-guard-passkey-ask]')).toBeNull();
  await waitFor(() => expect(row()?.textContent).toBe('通行密钥未启用启用'));
});
