/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { DEVICES_WAITING_EVENT } from '@/lib/devicesWaiting';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import { devicesApi } from './api';
import { DevicesPage } from './DevicesPage';
import type { Device } from './types';

const toasts = vi.hoisted(() => ({ show: vi.fn() }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: toasts.show }) }));

const device = (extra: Partial<Device>): Device => ({
  id: 'iphone', group: 'mine', kind: 'iphone', name: 'iPhone 15 Pro', account: 'max@example.test', client: { kind: 'app' }, functions: [], ...extra,
});
const waiting = (extra: Partial<Device> = {}) => device({
  id: 'k1', kind: 'browser', name: 'Safari · iPhone', client: { kind: 'browser' }, waiting: { until: '2099-12-31T13:00:00.000Z' },
  record: { at: '2026-12-30T13:00:00.000Z', country: 'CN' }, ...extra,
});
const mine = [device({ self: true }), device({ id: 'mini', kind: 'desktop', name: 'Mac mini' })];
/** What this Avibe says when it is asked. */
let home: { on: boolean; devices: Device[] };
const theSwitch = () => screen.getByRole('switch', { name: '新设备需要我确认' });
const stands = () => theSwitch().getAttribute('aria-checked');

beforeEach(async () => {
  await i18n.changeLanguage('zh');
  toasts.show.mockReset();
  home = { on: false, devices: mine };
  vi.spyOn(devicesApi, 'devices').mockImplementation(async () => ({
    devices: home.devices, unlinkedHealth: [], signedOut: [], bulk: null, deviceClearAction: null, guard: { on: home.on, canChange: true },
  }));
  vi.spyOn(devicesApi, 'status').mockResolvedValue({ ok: true, enabled: true, paired: true, running: true, public_url: 'https://max-app.avibe.bot' } as never);
  vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [], nextCursor: null });
  vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(false);
  vi.spyOn(devicesApi, 'address').mockResolvedValue(null);
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

async function mount() {
  render(
    <InstanceAuthorizationContext.Provider
      value={{ remote: true, instanceKind: 'personal', instanceRole: 'owner', capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: true } }}
    >
      <MemoryRouter initialEntries={['/settings/remote-access']}>
        <Routes><Route path="/settings/remote-access" element={<DevicesPage />} /></Routes>
      </MemoryRouter>
    </InstanceAuthorizationContext.Provider>,
  );
  await screen.findByRole('switch', { name: '新设备需要我确认' });
}

it.each([true, false])('shows how it stands when the answer to turning it (on: %s) was lost on its way', async (on) => {
  home.on = !on;
  vi.spyOn(devicesApi, 'setGuard').mockImplementation(async (wanted) => { home.on = wanted; throw new Error('lost'); });
  await mount();
  fireEvent.click(theSwitch());
  await waitFor(() => expect((theSwitch() as HTMLButtonElement).disabled).toBe(false));
  expect(stands()).toBe(String(on));
  expect(screen.queryByText('没有完成，请再试一次。')).toBeNull();
  // On, he is asked to look through the list all the same.
  expect(document.querySelector('[data-guard-just-on]')?.textContent ?? null).toEqual(on ? expect.stringContaining('下面这 2 台算已确认') : null);
});

it('says that it did not go through, until it is seen to have changed after all', async () => {
  vi.spyOn(devicesApi, 'setGuard').mockRejectedValue(new Error('offline'));
  await mount();
  fireEvent.click(theSwitch());
  expect(await screen.findByText('没有完成，请再试一次。')).toBeTruthy();
  expect(stands()).toBe('false');
  home.on = true;
  window.dispatchEvent(new Event(DEVICES_WAITING_EVENT));
  await waitFor(() => expect(stands()).toBe('true'));
  expect(screen.queryByText('没有完成，请再试一次。')).toBeNull();
});

it.each([['mine', true], ['others', false]] as const)('keeps a refused device (%s) open, with what to do next where the account is his', async (group, next) => {
  home = { on: true, devices: [...mine, waiting({ group, ...(group === 'others' ? { account: 'sara@example.test', person: 'sara@example.test' } : {}) })] };
  vi.spyOn(devicesApi, 'answerWaiting').mockImplementation(async () => { home.devices = mine; return 'no'; });
  await mount();
  fireEvent.click(document.querySelector('[data-device-waiting]')!.closest('button')!);
  fireEvent.click(within(screen.getByRole('dialog')).getByText(group === 'mine' ? '不是我' : '不允许'));
  expect(await within(screen.getByRole('dialog')).findByText('已拒绝。')).toBeTruthy();
  await waitFor(() => expect(document.querySelector('[data-device-waiting]')).toBeNull());
  expect(within(screen.getByRole('dialog')).queryByRole('link', { name: '账号安全' }) !== null).toBe(next);
  expect(toasts.show).not.toHaveBeenCalled();
});

it.each([['mine', '是我', '已确认。'], ['others', '允许', '已允许。']] as const)('says that a device (%s) was let in', async (group, press, words) => {
  home = { on: true, devices: [...mine, waiting({ group })] };
  vi.spyOn(devicesApi, 'answerWaiting').mockImplementation(async () => { home.devices = mine; return 'yes'; });
  await mount();
  fireEvent.click(document.querySelector('[data-device-waiting]')!.closest('button')!);
  fireEvent.click(within(screen.getByRole('dialog')).getByText(press));
  await waitFor(() => expect(toasts.show).toHaveBeenCalledWith(words, 'success'));
  expect(screen.queryByRole('dialog')).toBeNull();
});

it('says so in passing when he has closed the refused device before the answer came', async () => {
  home = { on: true, devices: [...mine, waiting()] };
  let done!: (state: 'no') => void;
  vi.spyOn(devicesApi, 'answerWaiting').mockImplementation(() => new Promise((resolve) => { done = resolve; }));
  await mount();
  fireEvent.click(document.querySelector('[data-device-waiting]')!.closest('button')!);
  fireEvent.click(within(screen.getByRole('dialog')).getByText('不是我'));
  fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  done('no');
  await waitFor(() => expect(toasts.show).toHaveBeenCalledWith('已拒绝。', 'success'));
  expect(screen.queryByRole('dialog')).toBeNull();
});
