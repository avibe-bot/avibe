/** @vitest-environment jsdom */
// Remote access that once worked here and cannot start again (`local_reconnect_available`): the line
// asks for off and on again, so the switch beside it must stand on and turning it off must work.
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { devicesApi } from './api';
import { DevicesPage } from './DevicesPage';

const toastMock = vi.hoisted(() => ({ showToast: vi.fn() }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => toastMock }));

const STUCK = {
  ok: true,
  enabled: true,
  paired: true,
  running: false,
  pid_state: 'none',
  connector_presence: 'stopped',
  public_url: 'https://max-app.avibe.bot',
  local_reconnect_available: true,
};

const open = (status: Record<string, unknown>, remote = false) => {
  vi.spyOn(devicesApi, 'status').mockResolvedValue(status as never);
  return render(
    <InstanceAuthorizationContext.Provider
      value={{
        remote,
        instanceKind: 'personal',
        instanceRole: 'owner',
        capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: true },
      }}
    >
      <MemoryRouter initialEntries={['/settings/remote-access']}><DevicesPage /></MemoryRouter>
    </InstanceAuthorizationContext.Provider>,
  );
};

describe('Remote access that cannot start again by itself', () => {
  beforeEach(async () => {
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: vi.fn() } });
    document.execCommand = vi.fn(() => true);
    await i18n.changeLanguage('zh');
    vi.spyOn(devicesApi, 'devices').mockResolvedValue({
      devices: [{ id: 'host', group: 'mine', kind: 'host', name: 'MacBook', client: { kind: 'runtime' }, self: true, functions: [] }],
      unlinkedHealth: [], signedOut: [], bulk: null, deviceClearAction: null,
    } as never);
    vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [], nextCursor: null });
    vi.spyOn(devicesApi, 'address').mockResolvedValue(null);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(false);
    vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(false);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'ready', rejected: false, tunnelRunning: false } as never);
  });
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it.each([['zh', zh], ['en', en]] as const)('asks for off and on again in %s, with the switch on and no button of its own', async (lang, words) => {
    await i18n.changeLanguage(lang);
    open(STUCK);
    expect(await screen.findByText(words.devices.reach.stuck)).toBeTruthy();
    expect(screen.getByRole('switch', { name: words.devices.reach.title }).getAttribute('aria-checked')).toBe('true');
    expect(screen.queryByText(words.devices.reach.paused)).toBeNull();
    expect(screen.queryByRole('button', { name: words.common.retry })).toBeNull();
    // Nothing beside it that needs the connection, and nothing that says it is off.
    for (const name of [words.devices.reach.copyAddress, words.devices.reach.openAddress]) expect(screen.queryByRole('button', { name })).toBeNull();
    expect(screen.queryByText(words.devices.list.add)).toBeNull();
    expect(screen.queryByText(words.devices.list.emptyOff)).toBeNull();
  });

  it('turns off by the switch beside it', async () => {
    const turn = vi.spyOn(devicesApi, 'stop').mockResolvedValue({ ...STUCK, enabled: false } as never);
    open(STUCK);
    await screen.findByText(zh.devices.reach.stuck);
    fireEvent.click(screen.getByRole('switch', { name: zh.devices.reach.title }));
    await waitFor(() => expect(turn).toHaveBeenCalled());
  });

  it.each([
    ['an older Avibe', { local_reconnect_available: undefined }],
    ['another value', { local_reconnect_available: 'true' }],
    ['switched off', { enabled: false }],
    ['a browser elsewhere, which turning it off would shut out', {}, true],
  ])('says what it said before with %s', async (_name, change, remote = false) => {
    open({ ...STUCK, ...change }, remote);
    expect(await screen.findByText(zh.devices.reach.paused)).toBeTruthy();
    expect(screen.queryByText(zh.devices.reach.stuck)).toBeNull();
  });
});
