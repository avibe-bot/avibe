/** @vitest-environment jsdom */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import { devicesApi } from './api';
import { DevicesPage } from './DevicesPage';
import { NO_ANSWER_MS } from './NewDevice';
import type { PasskeysSnapshot } from './wire';

const toast = vi.hoisted(() => vi.fn());
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: toast }) }));
const external = vi.hoisted(() => vi.fn());
vi.mock('@/lib/pwaNavigation', async (real) => ({ ...await real<object>(), openLinkInNewContext: external }));

const old = { id: 'old', keeper: '1password', at: '2026-10-29T08:00:00.000Z' };
const made = { id: 'new', keeper: 'apple_passwords', at: '2027-01-01T08:00:00.000Z' };
const go = 'https://confirm.avibe.bot/#do=make';
const answer = { id: 'k' };
const went = vi.fn();
let home: PasskeysSnapshot & { on: boolean };

beforeEach(async () => {
  await i18n.changeLanguage('zh');
  went.mockReset();
  external.mockReset();
  toast.mockReset();
  home = { on: true, keys: [], offered: true, here: true, makes: true };
  const real = window.location;
  vi.stubGlobal('location', { ...real, hash: '', pathname: real.pathname, search: '', href: real.href, origin: real.origin, assign: went });
  vi.spyOn(devicesApi, 'devices').mockImplementation(async () => ({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, deviceClearAction: null, guard: { on: home.on, canChange: true } }));
  vi.spyOn(devicesApi, 'status').mockResolvedValue({ ok: true, enabled: true, paired: true, running: true, public_url: 'https://max-app.avibe.bot' } as never);
  vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [], nextCursor: null });
  vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(false);
  vi.spyOn(devicesApi, 'address').mockResolvedValue(null);
  vi.spyOn(devicesApi, 'passkeys').mockImplementation(async () => ({ ...home }));
  vi.spyOn(devicesApi, 'askPasskey').mockResolvedValue(go);
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); delete window.__AVIBE_DESKTOP_SHELL__; });

const settled = () => act(async () => { await new Promise((done) => setTimeout(done, NO_ANSWER_MS + 50)); });
const door = () => document.querySelector<HTMLButtonElement>('[data-passkey-door]');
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
  await waitFor(() => expect(devicesApi.passkeys).toHaveBeenCalled());
  await act(async () => { await Promise.resolve(); });
  return router;
}

it('says nothing of a key where none is offered', async () => {
  home.offered = false;
  await mount();
  await screen.findByRole('switch', { name: '新设备需要我确认' });
  expect(door()).toBeNull();
  expect(document.body.textContent).not.toContain('通行密钥');
});

it.each([[false], [true]])('leads to the page that makes one (from the Desktop app: %s)', async (desktop) => {
  if (desktop) window.__AVIBE_DESKTOP_SHELL__ = true;
  await mount();
  await waitFor(() => expect(door()?.textContent).toContain('未创建'));
  expect(document.body.textContent).toContain('其他设备都用不了时，只能在运行 Avibe 的电脑上确认新设备。');
  fireEvent.click(door()!);
  fireEvent.click(await screen.findByRole('button', { name: '创建通行密钥' }));
  await waitFor(() => expect(desktop ? external : went).toHaveBeenCalledWith(...(desktop ? [go, 'noopener,noreferrer'] : [go])));
  expect(desktop ? went : external).not.toHaveBeenCalled();
  if (!desktop) return;
  // Made in the browser beside it: he comes back, and it is there.
  home.keys = [made];
  fireEvent.focus(window);
  expect(await screen.findByText('苹果「密码」')).toBeTruthy();
});

it('keeps the key that page brings back, and shows it first', async () => {
  home.keys = [old];
  const keep = vi.spyOn(devicesApi, 'keepPasskey').mockImplementation(async () => { home.keys = [made, old]; return 'new'; });
  const router = await mount(`/settings/devices/passkey#${btoa(JSON.stringify(answer)).replaceAll('=', '')}`);
  const sheet = within(await screen.findByRole('dialog'));
  await waitFor(() => expect(sheet.getByText('刚刚创建')).toBeTruthy());
  expect(keep.mock.calls).toEqual([[answer]]);
  expect(router.state.location.pathname + router.state.location.hash).toBe('/settings/remote-access');
  expect([...document.querySelectorAll('[data-passkey]')].map((each) => each.getAttribute('data-passkey'))).toEqual(['new', 'old']);
  expect(sheet.getByText('10月29日 创建')).toBeTruthy();
  expect(router.state.location.state).toBeNull();
  fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
  await waitFor(() => expect(door()?.textContent).toContain('2 把'));
  expect(document.body.textContent).toContain('其他设备都用不了时，可以在运行 Avibe 的电脑上确认，或者用通行密钥。');
});

it.each([['refused', async () => null], ['lost', async () => { throw new Error('lost'); }]])('says when it was not kept (%s)', async (_name, what) => {
  vi.spyOn(devicesApi, 'keepPasskey').mockImplementation(what);
  await mount(`/settings/devices/passkey#${btoa(JSON.stringify(answer)).replaceAll('=', '')}`);
  const sheet = within(await screen.findByRole('dialog'));
  expect(await sheet.findByText('没有完成，请再试一次。')).toBeTruthy();
  expect(sheet.queryByText('刚刚创建')).toBeNull();
});

it('makes none at the computer while the switch is off, and does not send him to it', async () => {
  home = { ...home, on: false, makes: false, keys: [old] };
  await mount();
  await waitFor(() => expect(door()).toBeTruthy());
  fireEvent.click(door()!);
  const sheet = within(await screen.findByRole('dialog'));
  expect(sheet.getByRole('button', { name: '删除 1Password' })).toBeTruthy();
  expect(sheet.queryByRole('button', { name: '创建通行密钥' })).toBeNull();
  expect(sheet.queryByText('只能在运行 Avibe 的电脑上创建。')).toBeNull();
});

it('takes one away from afar after asking, and makes none there', async () => {
  home = { ...home, here: false, makes: false, keys: [made, old] };
  const remove = vi.spyOn(devicesApi, 'removePasskey').mockImplementation(async (id) => { home.keys = home.keys.filter((each) => each.id !== id); });
  await mount();
  await waitFor(() => expect(door()).toBeTruthy());
  fireEvent.click(door()!);
  const sheet = within(await screen.findByRole('dialog'));
  expect(sheet.queryByRole('button', { name: '创建通行密钥' })).toBeNull();
  expect(sheet.getByText('只能在运行 Avibe 的电脑上创建。')).toBeTruthy();
  const row = () => within(document.querySelector<HTMLElement>('[data-passkey="old"]')!);
  // The sheet has the focus, not a 「删除」; and each of these says which key.
  expect(document.activeElement).toBe(screen.getByRole('dialog'));
  // A double press deletes nothing: the question was not there to be read. Nothing slow stands between the two.
  const press = () => fireEvent.click(document.querySelector('[data-passkey="old"] [data-passkey-remove]')!);
  expect(row().getByRole('button', { name: '删除 1Password' })).toBeTruthy();
  press();
  press();
  expect(row().getByText('删除后，不能再用它确认新设备。')).toBeTruthy();
  await settled();
  expect(remove).not.toHaveBeenCalled();
  fireEvent.click(row().getByRole('button', { name: '删除 1Password' }));
  await waitFor(() => expect(document.querySelector('[data-passkey="old"]')).toBeNull());
  expect(remove.mock.calls).toEqual([['old']]);
});

it('says what became of it where the word was lost: taken away, and made', async () => {
  home.keys = [made, old];
  vi.spyOn(devicesApi, 'removePasskey').mockImplementation(async (id) => { home.keys = home.keys.filter((each) => each.id !== id); throw new Error('lost'); });
  const keep = vi.spyOn(devicesApi, 'keepPasskey').mockRejectedValueOnce(new Error('lost')).mockResolvedValueOnce('new');
  await mount(`/settings/devices/passkey#${btoa(JSON.stringify(answer)).replaceAll('=', '')}`);
  const sheet = within(await screen.findByRole('dialog'));
  expect(await sheet.findByText('刚刚创建')).toBeTruthy();
  expect(keep).toHaveBeenCalledTimes(2);
  const row = within(document.querySelector<HTMLElement>('[data-passkey="old"]')!);
  fireEvent.click(row.getByRole('button', { name: '删除 1Password' }));
  await settled();
  fireEvent.click(row.getByRole('button', { name: '删除 1Password' }));
  await waitFor(() => expect(document.querySelector('[data-passkey="old"]')).toBeNull());
  expect(sheet.queryByText('没有完成，请再试一次。')).toBeNull();
  expect(sheet.getByText('刚刚创建')).toBeTruthy();
});

it('does not send him to the computer he sits at while the list is still on its way', async () => {
  vi.spyOn(devicesApi, 'keepPasskey').mockResolvedValue('new');
  vi.spyOn(devicesApi, 'passkeys').mockImplementation(() => new Promise(() => {}));
  await mount(`/settings/devices/passkey#${btoa(JSON.stringify(answer)).replaceAll('=', '')}`);
  const sheet = within(await screen.findByRole('dialog'));
  expect(sheet.queryByText('只能在运行 Avibe 的电脑上创建。')).toBeNull();
  expect(sheet.queryByRole('button', { name: '创建通行密钥' })).toBeNull();
});

it('says it where he is, if he has closed the sheet before the answer', async () => {
  let refuse!: () => void;
  vi.spyOn(devicesApi, 'keepPasskey').mockImplementation(() => new Promise((resolve) => { refuse = () => resolve(null); }));
  await mount(`/settings/devices/passkey#${btoa(JSON.stringify(answer)).replaceAll('=', '')}`);
  fireEvent.keyDown(await screen.findByRole('dialog'), { key: 'Escape' });
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  refuse();
  await waitFor(() => expect(toast).toHaveBeenCalledWith('没有完成，请再试一次。', 'error'));
});
