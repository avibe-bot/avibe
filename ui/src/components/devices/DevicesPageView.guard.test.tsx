// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeAll, expect, it, vi } from 'vitest';

import i18n from '../../i18n';
import { DevicesPageView, type DevicesPageViewProps } from './DevicesPageView';
import type { Device } from './types';

const zh = (key: string, values: Record<string, unknown> = {}) => i18n.getFixedT('zh')(key as never, values as never) as string;
const device = (extra: Partial<Device>): Device => ({
  id: 'iphone', group: 'mine', kind: 'iphone', name: 'iPhone 15 Pro', account: 'max@example.test', client: { kind: 'app' }, functions: [], ...extra,
});
const mine = [device({ self: true }), device({ id: 'mini', kind: 'desktop', name: 'Mac mini', client: { kind: 'desktop' } })];
const waiting = device({
  id: 'k1', kind: 'browser', name: 'Safari · iPhone', client: { kind: 'browser' }, waiting: { until: '2026-12-31T13:00:00.000Z' },
  record: { at: '2026-12-30T13:00:00.000Z', country: 'CN', ip: '203.0.113.24', seen: 'tunnel' },
});
const page = (props: Partial<DevicesPageViewProps>) => render(
  <MemoryRouter>
    <DevicesPageView reach={{ state: 'on', host: 'max-app.avibe.bot', tunnel: 'up' }} viewerAccount="max@example.test" bulk="other_sessions" devices={mine} {...props} />
  </MemoryRouter>,
);

beforeAll(async () => { await i18n.changeLanguage('zh'); });
afterEach(cleanup);

it('shows the switch to whoever may turn it, and to nobody else', () => {
  const turned = vi.fn();
  page({ guard: { on: false }, onGuardChange: turned });
  // One line says what it does. The other stands there only while one of his desktop apps is too old for it.
  expect(document.querySelector('[data-guard]')!.textContent).toBe(['title', 'lead', 'desktopFirst'].map((each) => zh(`devices.guard.${each}`)).join(''));
  fireEvent.click(screen.getByRole('switch', { name: zh('devices.guard.title') }));
  expect(turned).toHaveBeenCalledWith(true);
  cleanup();
  page({});
  expect(document.querySelector('[data-guard]')).toBeNull();
});

it('says before he turns it on that a Desktop app has to be updated first, only while one is too old', () => {
  const line = () => document.querySelector('[data-guard]')!.textContent!.includes(zh('devices.guard.desktopFirst'));
  for (const [version, said] of [['3.3.0', true], ['3.2.14', true], [undefined, true], ['3.3.1-rc.1', false], ['3.4.0', false]] as const) {
    page({ guard: { on: false }, devices: [mine[0], device({ id: 'mini', kind: 'desktop', name: 'Mac mini', client: { kind: 'desktop', version } })] });
    expect([version, line()]).toEqual([version, said]);
    cleanup();
  }
  page({ guard: { on: false }, devices: [mine[0]] });
  expect(line()).toBe(false);
});

it('asks him to look through the list once it is on, until he has', () => {
  const read = vi.fn();
  page({ guard: { on: true, justOn: { known: 2 } }, guardOn: true, onDismissGuardNote: read });
  expect(document.querySelector('[data-guard-just-on]')!.textContent).toContain(zh('devices.guard.justOn', { count: 2 }));
  fireEvent.click(screen.getByRole('button', { name: zh('devices.guard.justOnDismiss') }));
  expect(read).toHaveBeenCalledOnce();
});

it('lists who waits, says so, and takes both answers where it is opened', () => {
  const answered = vi.fn();
  const opened = vi.fn();
  page({ devices: [...mine, waiting], guard: { on: true }, guardOn: true, onOpenDevice: opened, onAnswerWaiting: answered });
  const row = document.querySelector('[data-device-waiting]')!.closest('button')!;
  expect(row.textContent).toContain('Safari · iPhone');
  fireEvent.click(row);
  expect(opened).toHaveBeenCalledWith('k1');
  cleanup();
  page({ devices: [...mine, waiting], guard: { on: true }, guardOn: true, detail: 'k1', onAnswerWaiting: answered });
  const dialog = within(screen.getByRole('dialog'));
  expect(dialog.queryByText(zh('devices.detail.signOut'))).toBeNull();
  fireEvent.click(dialog.getByRole('button', { name: zh('devices.guard.card.no') }));
  fireEvent.click(dialog.getByRole('button', { name: zh('devices.guard.card.yes') }));
  expect(answered.mock.calls).toEqual([['k1', false], ['k1', true]]);
});

it('says that a device signed out has to be confirmed again only while the switch is on', () => {
  const again = zh('devices.guard.detail.signOutOwn', { account: 'max@example.test' });
  page({ detail: 'mini', guard: { on: true }, guardOn: true });
  expect(screen.getByRole('dialog').textContent).toContain(again);
  cleanup();
  page({ detail: 'mini', guard: { on: false }, guardOn: false });
  expect(screen.getByRole('dialog').textContent).not.toContain(again);
});
