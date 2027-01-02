/** @vitest-environment jsdom */

import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { StrictMode } from 'react';
import { MemoryRouter, Route, RouterProvider, Routes, createMemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import { DevicesApiError, LostAnswer, devicesApi, type ClaimForm } from './api';
// Copied from tests/fixtures/device_storage/answers.json (merged in #4903).
import deviceStorageAnswers from './__fixtures__/device_storage_answers.json';
import { awayOnClaim, readClaimMarker, writeClaimMarker } from './claimFlow';
import { DevicesPage } from './DevicesPage';
import { DevicesPageView } from './DevicesPageView';
import { functionControl, lockedOutCount } from './rules';
import { defaultFriendsClient } from '../workbench/letters/friendsApi';
import { said } from './testText';
import type { Device, Reach } from './types';
import { activityFromWire, devicesFromWire, type DevicesSnapshot } from './wire';

// ui/design: settings/devices/*
const toasts = vi.hoisted(() => ({ show: vi.fn() }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: toasts.show }) }));

const host = 'max-app.avibe.bot';
const account = 'max@example.test';
const on: Reach = { state: 'on', host, account, tunnel: 'good', ms: 120 };

const macbook: Device = {
  id: 'host', group: 'mine', kind: 'host', name: 'MacBook', client: { kind: 'runtime' }, self: true,
  functions: [{ kind: 'computerUse', status: 'ready' }, { kind: 'notifications', on: true, canChange: true }],
};
const iphone: Device = {
  id: 'iphone', group: 'mine', kind: 'iphone', name: 'iPhone', account, client: { kind: 'app' }, online: { path: 'punched', ms: 38 },
  functions: [{ kind: 'notifications', on: true, canChange: true }, { kind: 'health', on: true, canChange: true, data: ['steps'] }],
};
const chrome: Device = { id: 'chrome', group: 'mine', kind: 'browser', name: 'Chrome', account, client: { kind: 'browser' }, functions: [] };
const sara: Device = { ...chrome, id: 'sara', group: 'others', name: 'Sara Chrome', account: 'sara@example.test', person: 'sara@example.test', functions: [{ kind: 'notifications', on: true, canChange: false }] };

const snapshot = (devices: Device[], extra: Partial<DevicesSnapshot> = {}): DevicesSnapshot => ({ devices, unlinkedHealth: [], signedOut: [], bulk: null, deviceClearAction: 'health', ...extra });
const paired = { ok: true, enabled: true, paired: true, running: true, public_url: `https://${host}` };
const unpaired = { ok: true, enabled: false, paired: false, running: false };

function Where() {
  const location = useLocation();
  return <div data-testid="where">{`${location.pathname}${location.search}`}</div>;
}

function mount(path = '/settings/remote-access', who: 'owner' | 'member' | 'guest' = 'owner', away?: boolean, letters?: boolean) {
  const owner = who === 'owner';
  // A Member may operate the instance (`can_manage_instance`) without being its owner.
  const capabilities = { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: who !== 'guest', is_instance_owner: owner };
  return render(
    <InstanceAuthorizationContext.Provider value={{ remote: away ?? !owner, instanceKind: 'personal', instanceRole: owner ? 'owner' : 'member', capabilities, letters }}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/settings/remote-access" element={<><DevicesPage /><Where /></>} />
          <Route path="/settings/remote-access/activity" element={<DevicesPage />} />
          <Route path="/settings/remote-access/connection" element={<Where />} />
        </Routes>
      </MemoryRouter>
    </InstanceAuthorizationContext.Provider>,
  );
}

const api = vi.mocked(devicesApi, { partial: true });
let submitted: { action: string; fields: Record<string, string>; policy: string | undefined } | null;

beforeEach(async () => {
  await i18n.changeLanguage('zh');
  window.sessionStorage.clear();
  submitted = null;
  vi.spyOn(HTMLFormElement.prototype, 'submit').mockImplementation(function submit(this: HTMLFormElement) {
    submitted = {
      action: this.action,
      fields: Object.fromEntries(Array.from(this.querySelectorAll('input')).map((input) => [input.name, input.value])),
      policy: document.querySelector<HTMLMetaElement>('meta[name="referrer"]')?.content,
    };
  });
  vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook]));
  vi.spyOn(devicesApi, 'status').mockResolvedValue(unpaired as never);
  vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [], nextCursor: null });
  // The build these pages ship in first has no binding again; a test that needs it says so.
  vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(false);
  vi.spyOn(devicesApi, 'address').mockResolvedValue(null);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('DevicesPage · turning remote access on', () => {
  it('in the Desktop App asks the shell for its claim dialog once, and starts no claim here', async () => {
    vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
    const assign = vi.fn();
    vi.stubGlobal('location', { ...window.location, assign });
    const start = vi.spyOn(devicesApi, 'startClaim');
    try {
      mount();
      const turnOn = await screen.findByRole('button', { name: '开启远程访问' });
      // One action: no sign-in button, no name field on this page (ui/design: desktop/bind-home/devices-off).
      expect(screen.queryByRole('textbox')).toBeNull();
      expect(document.body.textContent).toContain(i18n.t('devices.reach.desktopHint'));
      fireEvent.click(turnOn);
      expect(assign).toHaveBeenCalledExactlyOnceWith('avibe://desktop/claim?locale=zh');
      // Off after the press, so requests never stack.
      await waitFor(() => expect((turnOn as HTMLButtonElement).disabled).toBe(true));
      fireEvent.click(turnOn);
      expect(assign).toHaveBeenCalledTimes(1);
      expect(start).not.toHaveBeenCalled();
      expect(submitted).toBeNull();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('has no pairing-key field, and takes the user code and state only from the local API\'s answer', async () => {
    const form: ClaimForm = {
      claimId: 'claim-1', action: 'https://avibe.bot/api/v1/claims/redirect-entry', method: 'POST',
      fields: { user_code: 'FROM-API', redirect_state: 'state-from-api' }, referrerPolicy: 'strict-origin',
    };
    vi.spyOn(devicesApi, 'startClaim').mockResolvedValue(form);
    vi.spyOn(devicesApi, 'claim').mockResolvedValue({ state: 'pending' });
    // Whatever the address bar carries is not a source of either value.
    mount('/settings/remote-access?user_code=EVIL&redirect_state=EVIL&claim_id=EVIL');

    const turnOn = await screen.findByRole('button', { name: '开启远程访问' });
    expect(screen.queryByRole('textbox')).toBeNull();
    // No pairing key, and no word about one, anywhere on the page.
    expect(document.body.textContent).not.toContain('配对密钥');
    expect(document.body.textContent).not.toContain('vibe remote pair');
    fireEvent.click(turnOn);

    await waitFor(() => expect(submitted).not.toBeNull());
    expect(api.startClaim).toHaveBeenCalledWith('zh');
    expect(submitted).toEqual({ action: form.action, fields: form.fields, policy: 'strict-origin' });
    expect(readClaimMarker()).toMatchObject({ kind: 'claim', id: 'claim-1' });
    expect(JSON.stringify(window.sessionStorage)).not.toContain('EVIL');
  });

  it('asks for the claim in a language the instance speaks, whatever region the browser detected', async () => {
    const start = vi.spyOn(devicesApi, 'startClaim').mockRejectedValue(new DevicesApiError(503, 'control_plane_unreachable', {}));
    for (const [detected, sent] of [['zh-CN', 'zh'], ['en-US', 'en'], ['fr', 'en']] as const) {
      await i18n.changeLanguage(detected);
      const { unmount } = mount();
      fireEvent.click(await screen.findByRole('button', { name: /开启远程访问|Turn on remote access/ }));
      await waitFor(() => expect(start).toHaveBeenLastCalledWith(sent));
      unmount();
    }
  });

  it('shows "open the new address" when the status read fails because this browser lost admission', async () => {
    writeClaimMarker({ kind: 'claim', id: 'claim-1', at: Date.now() });
    vi.spyOn(devicesApi, 'claim')
      .mockResolvedValueOnce({ state: 'accepting', hostname: host })
      .mockRejectedValue(new DevicesApiError(503, 'remote_access_host_mismatch', {}));
    mount();

    expect(await screen.findByText('远程访问已开启', {}, { timeout: 4000 })).toBeTruthy();
    // The address is the one the local API reported while it was accepting, nothing else.
    expect(screen.getByRole('link', { name: `https://${host}` }).getAttribute('href')).toBe(`https://${host}`);
    expect(screen.getByText(said('这个页面是从局域网地址打开的，绑定后需要登录，所以不再更新。'))).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('points to avibe.bot when the new address was never read', async () => {
    writeClaimMarker({ kind: 'claim', id: 'claim-1', at: Date.now() });
    vi.spyOn(devicesApi, 'claim').mockRejectedValue(new DevicesApiError(503, 'remote_access_host_mismatch', {}));
    mount();

    expect(await screen.findByText(said('从现在起，请用新地址打开这个 Avibe。登录 avibe.bot 就能看到并打开它。'))).toBeTruthy();
    expect(screen.getByRole('link', { name: '打开 avibe.bot' }).getAttribute('href')).toBe('https://avibe.bot/app');
  });

  it('says a refused return in one sentence and drops the word from the address', async () => {
    mount('/settings/remote-access?claim_error=invalid_return');
    expect(await screen.findByText(said('没有开启：从 avibe.bot 回来的这一步没有通过验证，什么都没有绑定。请再开启一次。'))).toBeTruthy();
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/settings/remote-access'));
  });

  it('follows an open request with a way to cancel it, and says an unknown refusal with its code', async () => {
    writeClaimMarker({ kind: 'claim', id: 'claim-1', at: Date.now() });
    const claim = vi.spyOn(devicesApi, 'claim').mockResolvedValue({ state: 'pending' });
    vi.spyOn(devicesApi, 'cancelClaim').mockResolvedValue();
    mount();

    expect(await screen.findByText(said('正在等待 avibe.bot 上的确认…'))).toBeTruthy();
    claim.mockResolvedValue({ state: 'error', code: 'local_claim_unavailable' });
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    await waitFor(() => expect(api.cancelClaim).toHaveBeenCalledWith('claim-1'));
    expect(await screen.findByText(said('avibe.bot 没有完成这次请求，什么都没有绑定。（代码：local_claim_unavailable）'), {}, { timeout: 4000 })).toBeTruthy();
    expect(readClaimMarker()).toBeNull();
  });

  it.each([
    ['b@example.test', '这台电脑原来的 Avibe 不在 b@example.test 这个账号下。请用拥有它的账号登录 avibe.bot，再试一次。'],
    [undefined, 'avibe.bot 拒绝了这次请求，没有给出原因。什么都没有绑定。'],
    ['b@example.test\u202e', 'avibe.bot 拒绝了这次请求，没有给出原因。什么都没有绑定。'],
  ])('names only the account that confirmed another account\'s refusal (%s), and offers no new binding', async (email, sentence) => {
    writeClaimMarker({ kind: 'claim', id: 'claim-1', at: Date.now() });
    vi.spyOn(devicesApi, 'claim').mockResolvedValue({ state: 'error', code: 'other_account', confirmingEmail: email });
    mount();

    expect(await screen.findByText(said(sentence))).toBeTruthy();
    expect(screen.queryByText(/新电脑/)).toBeNull();
  });

  it('hands a bind-again that comes back here to the connection page, that once and not on any later visit', async () => {
    writeClaimMarker({ kind: 'rebind', id: 'rebind-1', at: Date.now(), away: true });
    const first = mount();
    expect(await screen.findByText('/settings/remote-access/connection')).toBeTruthy();
    first.unmount();

    // The attempt is still kept (only its starter may confirm binding as a new computer), and the
    // same tab can open Devices again like any other page.
    expect(readClaimMarker()).toMatchObject({ kind: 'rebind', id: 'rebind-1' });
    mount();
    expect(await screen.findByRole('button', { name: '开启远程访问' })).toBeTruthy();
    expect(screen.getByTestId('where').textContent).toBe('/settings/remote-access');
  });

  it('offers no personal claim on an Avibe this computer records as an organization\'s', async () => {
    const start = vi.spyOn(devicesApi, 'startClaim');
    const capabilities = { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: true };
    render(
      <InstanceAuthorizationContext.Provider value={{ remote: false, instanceKind: 'organization', instanceRole: 'owner', capabilities }}>
        <MemoryRouter initialEntries={['/settings/remote-access']}>
          <Routes><Route path="/settings/remote-access" element={<DevicesPage />} /></Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );
    expect(await screen.findByText(said('这个 Avibe 属于一个组织，远程访问不在这里开启。'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: '开启远程访问' })).toBeNull();
    expect(document.body.textContent).not.toContain('配对密钥');
    expect(start).not.toHaveBeenCalled();
  });

  it('reads the trip without ending it, so a render that is thrown away cannot lose the hand-over', async () => {
    writeClaimMarker({ kind: 'rebind', id: 'rebind-1', at: Date.now(), away: true });
    // Asking is only a read, however often a render asks.
    expect(awayOnClaim('rebind')).toBe(true);
    expect(awayOnClaim('rebind')).toBe(true);
    expect(awayOnClaim('claim')).toBe(false);
    expect(readClaimMarker()).toMatchObject({ away: true });
    // React renders twice here before any effect runs: the hand-over still happens, and the
    // trip is over only once the page has been shown.
    const capabilities = { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: true };
    render(
      <StrictMode>
        <InstanceAuthorizationContext.Provider value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities }}>
          <MemoryRouter initialEntries={['/settings/remote-access']}>
            <Routes>
              <Route path="/settings/remote-access" element={<DevicesPage />} />
              <Route path="/settings/remote-access/connection" element={<Where />} />
            </Routes>
          </MemoryRouter>
        </InstanceAuthorizationContext.Provider>
      </StrictMode>,
    );
    expect(await screen.findByText('/settings/remote-access/connection')).toBeTruthy();
    expect(readClaimMarker()).toMatchObject({ kind: 'rebind', id: 'rebind-1' });
    expect(readClaimMarker()?.away).toBeUndefined();
  });

  // With the product's own router (a data router), where two navigations in one tick do not both
  // happen: the later one wins. One navigation carries the bind-again on, with the callback's word.
  it('hands a refused bind-again return on in one navigation, and is never left loading', async () => {
    writeClaimMarker({ kind: 'rebind', id: 'rebind-1', at: Date.now(), away: true });
    const capabilities = { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: true };
    const router = createMemoryRouter([
      { path: '/settings/remote-access', element: <DevicesPage /> },
      { path: '/settings/remote-access/connection', element: <Where /> },
    ], { initialEntries: ['/settings/remote-access?claim_error=claim_unavailable'] });
    render(
      <InstanceAuthorizationContext.Provider value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities }}>
        <RouterProvider router={router} />
      </InstanceAuthorizationContext.Provider>,
    );
    expect((await screen.findByTestId('where')).textContent).toBe('/settings/remote-access/connection?claim_error=claim_unavailable');
    expect(router.state.location.pathname).toBe('/settings/remote-access/connection');
    // The marker is the connection page's to settle: it is still there for it.
    expect(readClaimMarker()).toMatchObject({ kind: 'rebind', id: 'rebind-1' });
  });

  it('does not hide a refused return behind "waiting": the request this tab kept is withdrawn', async () => {
    writeClaimMarker({ kind: 'claim', id: 'claim-1', at: Date.now() });
    const claim = vi.spyOn(devicesApi, 'claim').mockResolvedValue({ state: 'pending' });
    const cancel = vi.spyOn(devicesApi, 'cancelClaim').mockResolvedValue();
    mount('/settings/remote-access?claim_error=invalid_return');

    expect(await screen.findByText(said('没有开启：从 avibe.bot 回来的这一步没有通过验证，什么都没有绑定。请再开启一次。'))).toBeTruthy();
    expect(screen.getByRole('button', { name: '开启远程访问' })).toBeTruthy();
    expect(screen.queryByText(said('正在等待 avibe.bot 上的确认…'))).toBeNull();
    await waitFor(() => expect(cancel).toHaveBeenCalledWith('claim-1'));
    expect(claim).not.toHaveBeenCalled();
    expect(readClaimMarker()).toBeNull();
  });

  it('keeps following a request whose state it does not know, and says a retry as a retry', async () => {
    writeClaimMarker({ kind: 'claim', id: 'claim-1', at: Date.now() });
    const claim = vi.spyOn(devicesApi, 'claim').mockResolvedValue({ state: 'approving_elsewhere' });
    mount();

    // Unknown is not "nothing was bound": the request is still followed, and still cancellable.
    expect(await screen.findByText(said('正在等待 avibe.bot 上的确认…'))).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(readClaimMarker()).toMatchObject({ id: 'claim-1' });
    claim.mockResolvedValue({ state: 'waiting', code: 'control_plane_unreachable', retryAfterSeconds: 5 });
    expect(await screen.findByText(said('暂时连不上 avibe.bot，这次请求还开着，Avibe 在重试…'), {}, { timeout: 4000 })).toBeTruthy();
    expect(screen.getByRole('button', { name: '取消' })).toBeTruthy();
  });
});

describe('DevicesPage · devices', () => {
  beforeEach(() => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue(paired as never);
  });

  it('signs a device out with one toast, its name only, and takes the row away at once', async () => {
    toasts.show.mockClear();
    let signedOut = false;
    vi.spyOn(devicesApi, 'devices').mockImplementation(() => (signedOut ? new Promise(() => {}) : Promise.resolve(snapshot([macbook, chrome]))));
    vi.spyOn(devicesApi, 'signOut').mockImplementation(async () => { signedOut = true; return {
      signedOut: [{ device: 'Chrome · Windows' }], healthCleanupPending: true,
    }; });
    mount();

    fireEvent.click(await screen.findByText('Chrome'));
    fireEvent.click(await screen.findByRole('button', { name: '退出这台设备' }));
    await waitFor(() => expect(api.signOut).toHaveBeenCalledWith('chrome'));
    // One line where the App says such things; nothing about avibe.bot, a queue or Health.
    await waitFor(() => expect(toasts.show).toHaveBeenCalledExactlyOnceWith('已退出「Chrome」', 'success'));
    // Gone from the list before the reload answers.
    await waitFor(() => expect(screen.queryByText('Chrome')).toBeNull());
    expect(screen.queryByRole('status')).toBeNull();
    for (const word of ['通知到 avibe.bot', '排队', '休眠', '健康', '在这个 Avibe 上退出']) expect(document.body.textContent).not.toContain(word);
  });

  it('signing out my other devices takes away only the ones the instance signed out, never someone else\'s', async () => {
    toasts.show.mockClear();
    const mine = [{ ...macbook, self: undefined }, { ...iphone, self: true }, chrome, { ...chrome, id: 'safari', name: 'Safari' }, sara];
    let signedOut = false;
    // The reload after the sign-out does not answer: what the list shows is the page's own removal.
    vi.spyOn(devicesApi, 'devices').mockImplementation(() => (signedOut ? new Promise(() => {}) : Promise.resolve(snapshot(mine, { bulk: 'other_sessions' }))));
    vi.spyOn(devicesApi, 'signOutOthers').mockImplementation(async () => { signedOut = true; return {
      signedOut: [{ deviceId: 'chrome', device: 'Chrome' },
        { deviceId: 'safari', device: 'Safari' },
        // A sibling sign-in on the device in use: the row of the device in use stays.
        { deviceId: 'iphone', device: 'iPhone' }], healthCleanupPending: false,
    }; });
    mount();
    await screen.findByText('Sara Chrome');
    fireEvent.click(screen.getByRole('button', { name: '退出其他所有设备' }));
    fireEvent.click(await screen.findByRole('button', { name: '全部退出' }));
    await waitFor(() => expect(toasts.show).toHaveBeenCalledExactlyOnceWith('已退出其他设备', 'success'));
    await waitFor(() => expect(screen.queryByText('Chrome')).toBeNull());
    expect(screen.queryByText('Safari')).toBeNull();
    expect(screen.getByText('Sara Chrome')).toBeTruthy();
    expect(screen.getByText('本设备')).toBeTruthy();
  });

  it('names a device with no name of its own as an unrecognized client', async () => {
    toasts.show.mockClear();
    const nameless: Device = { ...chrome, id: 'nameless', name: null, client: { kind: 'browser' } };
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook, nameless]));
    vi.spyOn(devicesApi, 'signOut').mockResolvedValue({
      signedOut: [{ device: null }], healthCleanupPending: false,
    });
    mount();
    fireEvent.click(await screen.findByText('未识别的客户端'));
    fireEvent.click(await screen.findByRole('button', { name: '退出这台设备' }));
    await waitFor(() => expect(toasts.show).toHaveBeenCalledExactlyOnceWith('已退出「未识别的客户端」', 'success'));
  });

  it('says only 已退出, and the toast leaves by itself', async () => {
    toasts.show.mockClear();
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook, chrome]));
    vi.spyOn(devicesApi, 'signOut').mockResolvedValue({ signedOut: [{ device: 'Chrome' }], healthCleanupPending: true });
    mount();
    fireEvent.click(await screen.findByText('Chrome'));
    fireEvent.click(await screen.findByRole('button', { name: '退出这台设备' }));
    // A plain toast: no action, nothing that keeps it on screen, no card above the list.
    await waitFor(() => expect(toasts.show).toHaveBeenCalledExactlyOnceWith('已退出「Chrome」', 'success'));
    expect(screen.queryByRole('status')).toBeNull();
  });
  it('names a device signed out lately in the activity as its sign-out receipt does', async () => {
    const receipt = { deviceId: 'gone', device: 'Chrome · macOS' };
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook], { signedOut: [receipt] }));
    vi.spyOn(devicesApi, 'status').mockResolvedValue(paired as never);
    vi.spyOn(devicesApi, 'activity').mockImplementation(async (nameOf) => ({
      items: [{ id: 'e1', deviceId: 'gone', at: new Date().toISOString(), device: nameOf('gone'), event: { kind: 'signedIn' } }],
      nextCursor: null,
    }));
    mount();
    const panel = (await screen.findByText('最近活动')).closest('section') ?? document.body;
    await waitFor(() => expect(panel.textContent).toContain('Chrome · macOS'));
    expect(document.body.textContent).not.toContain('一台已不在列表里的设备');
  });

  it('signs out a device that synced Health at once, like any device, then says only 已退出', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook, iphone, sara]));
    const signOut = vi.spyOn(devicesApi, 'signOut').mockResolvedValue({
      signedOut: [{ device: 'iPhone' }], healthCleanupPending: true,
    });
    mount();

    fireEvent.click(await screen.findByText('iPhone'));
    toasts.show.mockClear();
    // Nothing is lost: the history it synced stays, so there is nothing to ask.
    fireEvent.click(await screen.findByRole('button', { name: '退出这台设备' }));
    await waitFor(() => expect(signOut).toHaveBeenCalledWith('iphone'));
    expect(screen.queryByRole('dialog', { name: /退出 iPhone/ })).toBeNull();
    await waitFor(() => expect(toasts.show).toHaveBeenCalledExactlyOnceWith('已退出「iPhone」', 'success'));
  });

  it('turns Health off only after a confirmation, and disconnects an unproven pairing by its own id', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook, iphone], { unlinkedHealth: [{ id: 'pairing-9', device: 'iPhone 13', data: ['sleep'] }] }));
    const revoke = vi.spyOn(devicesApi, 'revokeHealth').mockResolvedValue();
    const revokeUnlinked = vi.spyOn(devicesApi, 'revokeUnlinkedHealth').mockResolvedValue();
    mount();

    fireEvent.click(await screen.findByText('iPhone'));
    fireEvent.click(await screen.findByRole('switch', { name: '健康' }));
    expect(revoke).not.toHaveBeenCalled();
    expect(screen.getByText(said('同步会停止，已同步的健康数据会保留。要再同步，在 iPhone 上重新连接健康。'))).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '关闭健康' }));
    await waitFor(() => expect(revoke).toHaveBeenCalledWith('iphone'));

    // Back on the device's detail; the unproven pairing is a row of the page itself.
    fireEvent.click(await screen.findByRole('button', { name: '关闭' }));
    fireEvent.click(await screen.findByRole('button', { name: '断开' }));
    fireEvent.click(await screen.findByRole('button', { name: '关闭健康' }));
    await waitFor(() => expect(revokeUnlinked).toHaveBeenCalledWith('pairing-9'));
  });

  it('clears all Health data from a device detail after one plain confirmation and shows the off state plus toast', async () => {
    toasts.show.mockClear();
    const iphoneOff: Device = { ...iphone, functions: [{ kind: 'notifications', on: true, canChange: true }] };
    let cleared = false;
    vi.spyOn(devicesApi, 'devices').mockImplementation(async () => (
      cleared ? snapshot([macbook, iphoneOff], { healthHistory: false }) : snapshot([macbook, iphone], { healthHistory: true })
    ));
    const clear = vi.spyOn(devicesApi, 'clearHealth').mockImplementation(async () => { cleared = true; });
    mount();

    fireEvent.click(await screen.findByText('iPhone'));
    fireEvent.click(await screen.findByRole('button', { name: '清空健康数据' }));
    expect(clear).not.toHaveBeenCalled();
    expect(screen.getByText(said('你在这台 Avibe 上的健康数据会全部删除，同步也会停止。iPhone 里「健康」的记录不受影响。'))).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: '清空' }));
    await waitFor(() => expect(clear).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(toasts.show).toHaveBeenCalledExactlyOnceWith('已清空健康数据', 'success'));
    // Back on the device detail: Health shows off with no history and no Clear action.
    await waitFor(() => expect(screen.queryByRole('button', { name: '清空健康数据' })).toBeNull());
    expect(screen.getByText(said('没有连接。要用的话，在 iPhone 的 Avibe App 里连接健康。'))).toBeTruthy();
  });

  it('offers Clear Health data on the page when history exists with no phone linked, and removes it once cleared', async () => {
    toasts.show.mockClear();
    const iphoneOff: Device = { ...iphone, functions: [{ kind: 'notifications', on: true, canChange: true }] };
    let cleared = false;
    vi.spyOn(devicesApi, 'devices').mockImplementation(async () => (
      snapshot([macbook, iphoneOff], { healthHistory: !cleared })
    ));
    const clear = vi.spyOn(devicesApi, 'clearHealth').mockImplementation(async () => { cleared = true; });
    mount();

    fireEvent.click(await screen.findByRole('button', { name: '清空健康数据' }));
    fireEvent.click(await screen.findByRole('button', { name: '清空' }));
    await waitFor(() => expect(clear).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(toasts.show).toHaveBeenCalledExactlyOnceWith('已清空健康数据', 'success'));
    await waitFor(() => expect(screen.queryByRole('button', { name: '清空健康数据' })).toBeNull());
  });

  it.each(['member', 'guest'] as const)('offers Clear Health data to a signed-in %s when healthHistory is reported, and clears after confirmation', async (who) => {
    toasts.show.mockClear();
    let cleared = false;
    vi.spyOn(devicesApi, 'devices').mockImplementation(async () => (
      snapshot([{ ...chrome, self: true }], { healthHistory: !cleared })
    ));
    const clear = vi.spyOn(devicesApi, 'clearHealth').mockImplementation(async () => { cleared = true; });
    mount('/settings/remote-access', who);

    fireEvent.click(await screen.findByRole('button', { name: '清空健康数据' }));
    expect(clear).not.toHaveBeenCalled();
    expect(screen.getByText(said('你在这台 Avibe 上的健康数据会全部删除，同步也会停止。iPhone 里「健康」的记录不受影响。'))).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: '清空' }));
    await waitFor(() => expect(clear).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(toasts.show).toHaveBeenCalledExactlyOnceWith('已清空健康数据', 'success'));
    await waitFor(() => expect(screen.queryByRole('button', { name: '清空健康数据' })).toBeNull());
  });

  it('offers Clear Health data to a member in device detail and UnlinkedHealthPanel when healthHistory is reported (including null)', async () => {
    toasts.show.mockClear();
    const clear = vi.spyOn(devicesApi, 'clearHealth').mockResolvedValue();

    // 1. Device detail with an active changeable Health function when health_history is null (read failed, clear still allowed).
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([iphone], { healthHistory: null }));
    const detailView = mount('/settings/remote-access', 'member');
    fireEvent.click(await screen.findByText('iPhone'));
    fireEvent.click(await screen.findByRole('button', { name: '清空健康数据' }));
    fireEvent.click(screen.getByRole('button', { name: '清空' }));
    await waitFor(() => expect(clear).toHaveBeenCalledTimes(1));
    detailView.unmount();

    // 2. UnlinkedHealthPanel footer when health_history is null.
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(
      snapshot([chrome], { healthHistory: null, unlinkedHealth: [{ id: 'pairing-9', device: 'iPhone 13', data: ['sleep'] }] }),
    );
    const unlinkedView = mount('/settings/remote-access', 'member');
    fireEvent.click(await screen.findByRole('button', { name: '清空健康数据' }));
    fireEvent.click(screen.getByRole('button', { name: '清空' }));
    await waitFor(() => expect(clear).toHaveBeenCalledTimes(2));
    unlinkedView.unmount();

    // 3. Standalone no-phone card stays hidden when health_history is null (unknown history).
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([chrome], { healthHistory: null }));
    mount('/settings/remote-access', 'member');
    await screen.findByText('Chrome');
    expect(screen.queryByRole('button', { name: '清空健康数据' })).toBeNull();
  });

  it('says in a person’s own iPhone row that Health came and when, to the owner too, who can do nothing with it', async () => {
    const at = (minute: number, extra: Partial<Device>): Device => ({
      ...iphone, online: undefined, lastActiveAt: '2026-01-02T03:04:05Z', ...extra,
      functions: [
        { kind: 'notifications', on: true, canChange: extra.group !== 'others' },
        { kind: 'health', on: true, canChange: extra.group !== 'others', data: ['sleep'], syncedAt: new Date(new Date().setHours(0, minute, 0, 0)).toISOString() },
      ],
    });
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([
      macbook, at(1, {}), at(2, { id: 'his', group: 'others', name: 'iPhone 13', person: 'max@example.com', account: 'max@example.com' }),
    ], { healthHistory: true }));
    mount();

    const row = (await screen.findByText('iPhone 13')).closest('button')!;
    expect(row.textContent).toContain('健康 · 今天 00:02 同步');
    expect(row.textContent).not.toContain('睡眠');
    expect(row.textContent).not.toContain('1月2日'); // one time in a row: the last visit is in the detail
    expect(screen.getByText('健康 · 今天 00:01 同步')).toBeTruthy();

    fireEvent.click(row);
    expect((await screen.findByRole('dialog')).textContent).toContain('1月2日');
    expect(await screen.findAllByText('已开启')).toHaveLength(2); // notifications and Health, both only to read
    expect(screen.queryByRole('switch', { name: '健康' })).toBeNull();
    expect(screen.queryByRole('button', { name: '清空健康数据' })).toBeNull();
  });

  it('clears the owner’s own days alone: somebody else’s line stays, also when the list cannot be read again', async () => {
    const his: Device = {
      ...iphone, id: 'his', group: 'others', name: 'iPhone 13', person: 'max@example.com', online: undefined,
      functions: [{ kind: 'health', on: true, canChange: false, data: ['sleep'], syncedAt: new Date(new Date().setHours(0, 2, 0, 0)).toISOString() }],
    };
    // Old days and no Health of his own: a connected iPhone of somebody else does not take his way to clear them.
    const off: Device = { ...iphone, functions: [{ kind: 'notifications', on: true, canChange: true }] };
    vi.spyOn(devicesApi, 'devices').mockResolvedValueOnce(snapshot([macbook, off, his], { healthHistory: true })).mockRejectedValue(new Error('offline'));
    const clear = vi.spyOn(devicesApi, 'clearHealth').mockResolvedValue();
    mount();

    fireEvent.click(await screen.findByRole('button', { name: '清空健康数据' }));
    fireEvent.click(await screen.findByRole('button', { name: '清空' }));
    await waitFor(() => expect(clear).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.queryByRole('button', { name: '清空健康数据' })).toBeNull());
    expect(screen.getByText('健康 · 今天 00:02 同步')).toBeTruthy();
  });

  it('tells a member where to connect his own Health, and a viewer nothing', async () => {
    const off: Device = { ...iphone, functions: [{ kind: 'notifications', on: true, canChange: true }] };
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([off]));
    const member = mount('/settings/remote-access', 'member');
    fireEvent.click(await screen.findByText('iPhone'));
    expect(await screen.findByText(said('没有连接。要用的话，在 iPhone 的 Avibe App 里连接健康。'))).toBeTruthy();
    member.unmount();

    mount('/settings/remote-access', 'guest');
    fireEvent.click(await screen.findByText('iPhone'));
    await screen.findByRole('dialog');
    expect(screen.queryByText(said('没有连接。要用的话，在 iPhone 的 Avibe App 里连接健康。'))).toBeNull();
    cleanup();

    // Somebody who was a member and has days here still: his way to clear them, and not a word about connecting.
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([off], { healthHistory: true }));
    mount('/settings/remote-access', 'guest');
    expect(await screen.findByRole('button', { name: '清空健康数据' })).toBeTruthy();
    expect(screen.queryByText(said('没有连接。要用的话，在 iPhone 的 Avibe App 里连接健康。'))).toBeNull();
  });

  it('hides Clear Health data in device detail and UnlinkedHealthPanel when health_history is omitted', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(
      snapshot([macbook, iphone], { unlinkedHealth: [{ id: 'pairing-9', device: 'iPhone 13', data: ['sleep'] }] }),
    );
    mount();

    await screen.findByText('iPhone 13');
    // UnlinkedHealthPanel renders its disconnect row, but no Clear Health footer without health_history.
    expect(screen.getByRole('button', { name: '断开' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '清空健康数据' })).toBeNull();

    // Device detail with active Health also omits Clear Health when health_history is omitted.
    fireEvent.click(screen.getByText('iPhone'));
    expect(await screen.findByRole('switch', { name: '健康' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '清空健康数据' })).toBeNull();
  });

  it('cannot be cancelled or closed by Escape once a destructive confirmation is in flight', async () => {
    const iphoneOff: Device = { ...iphone, functions: [{ kind: 'notifications', on: true, canChange: true }] };
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook, iphoneOff], { healthHistory: true }));
    let finishClear: (() => void) | undefined;
    vi.spyOn(devicesApi, 'clearHealth').mockImplementation(() => new Promise<void>((resolve) => { finishClear = resolve; }));
    mount();

    fireEvent.click(await screen.findByRole('button', { name: '清空健康数据' }));
    fireEvent.click(await screen.findByRole('button', { name: '清空' }));

    const dialog = screen.getByRole('dialog');
    await waitFor(() => expect((screen.getByRole('button', { name: '取消' }) as HTMLButtonElement).disabled).toBe(true));
    expect((screen.getByRole('button', { name: '清空' }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.keyDown(dialog, { key: 'Escape' });
    expect(screen.getByRole('dialog')).toBeTruthy();

    await act(async () => { finishClear?.(); });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('says an answer that never arrived as unknown and reads again, never as a failure', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook, chrome]));
    vi.spyOn(devicesApi, 'signOut').mockRejectedValue(new LostAnswer());
    mount();

    fireEvent.click(await screen.findByText('Chrome'));
    const reads = api.devices.mock.calls.length;
    fireEvent.click(await screen.findByRole('button', { name: '退出这台设备' }));
    expect(await screen.findByText(said('没有收到结果，不确定有没有完成。下面是重新读取到的状态。'))).toBeTruthy();
    expect(screen.queryByText(said('没有完成，请再试一次。'))).toBeNull();
    expect(api.devices.mock.calls.length).toBeGreaterThan(reads);
  });

  it('says a tunnel it has just bound as connecting, with no retry, until a connection is read', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    writeClaimMarker({ kind: 'claim', id: 'claim-1', at: Date.now() });
    vi.spyOn(devicesApi, 'claim').mockResolvedValue({ state: 'bound', hostname: host } as never);
    const registering = { ...paired, tunnel_quality: {
      schema_version: 2, state: 'degraded', grade: 'unknown', sampled_at: new Date().toISOString(), protocol: 'quic',
      connector_count: 1, ha_connections: 0, rtt_ms: null, recovery: { state: 'idle', last_attempt_at: null, next_attempt_at: null },
    } };
    const status = vi.spyOn(devicesApi, 'status').mockResolvedValue(registering as never);
    mount();
    expect(await screen.findByText('正在连接…')).toBeTruthy();
    expect(screen.queryByText('连不上 Cloudflare，其他设备暂时打不开')).toBeNull();
    expect(screen.queryByRole('button', { name: '重试' })).toBeNull();
    // Registered: the next read, soon after, says so.
    status.mockResolvedValue({ ...registering, tunnel_quality: { ...registering.tunnel_quality, state: 'healthy', grade: 'good', ha_connections: 4, rtt_ms: { min: 180, median: 202, max: 240 } } } as never);
    for (let second = 0; second < 3; second += 1) {
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    }
    expect(await screen.findByText(said('连接良好'))).toBeTruthy();
  });

  it('shows starting, not off, between binding and the first read that sees it bound', async () => {
    writeClaimMarker({ kind: 'claim', id: 'claim-1', at: Date.now() });
    vi.spyOn(devicesApi, 'claim').mockResolvedValue({ state: 'bound', hostname: host } as never);
    // The read that follows still sees the state from before: not bound, not running.
    const status = vi.spyOn(devicesApi, 'status').mockResolvedValue(unpaired as never);
    mount();
    await waitFor(() => expect(status).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('正在开启…')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '开启远程访问' })).toBeNull();
    expect(document.body.textContent).not.toContain('只有第一次');
  });

  it.each([
    [{ replaces: 'MacBook Air', shared: true }, ['这个地址原来在 MacBook Air 上。', '能打开这个地址的其他人，现在能打开这台电脑'], ['如果那是另一台电脑', '现在只有你能打开', '属于组织']],
    [{ replaces: 'MacBook Pro', replacesPerhaps: true }, ['这个地址原来在 MacBook Pro 上。如果那是另一台电脑，它现在不能远程打开了', '现在只有你能打开这个地址。'], ['那台电脑现在不能']],
    [{ organization: 'Example Studio' }, ['这个 Avibe 属于组织 Example Studio。', '现在只有你能打开这个地址。'], ['原来在', '其他人']],
  ])('back from avibe.bot with more than a new address of one\'s own, says once what came of it: %o', async (more, says, not) => {
    writeClaimMarker({ kind: 'claim', id: 'claim-1', at: Date.now() });
    vi.spyOn(devicesApi, 'claim').mockResolvedValue({ state: 'bound', hostname: host, email: 'max@example.test', ...more } as never);
    mount();
    const dialog = await screen.findByRole('dialog', { name: '已绑定' });
    for (const text of [host, 'max@example.test', ...says]) expect(dialog.textContent).toContain(text);
    for (const text of not) expect(dialog.textContent).not.toContain(text);
    fireEvent.click(within(dialog).getByRole('button', { name: '完成' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('says nothing of it for a new address of one\'s own', async () => {
    writeClaimMarker({ kind: 'claim', id: 'claim-1', at: Date.now() });
    const read = vi.spyOn(devicesApi, 'claim').mockResolvedValue({ state: 'bound', hostname: host, email: 'max@example.test' } as never);
    const status = vi.spyOn(devicesApi, 'status').mockResolvedValue(paired as never);
    mount();
    await waitFor(() => expect(read).toHaveBeenCalled());
    await waitFor(() => expect(status).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('shows starting, not turned off, between switching it on and the first read that sees it running', async () => {
    const stopped = { ...paired, running: false };
    const status = vi.spyOn(devicesApi, 'status').mockResolvedValue(stopped as never);
    vi.spyOn(devicesApi, 'start').mockResolvedValue({ ...stopped, ok: true } as never);
    mount();
    fireEvent.click(await screen.findByRole('switch', { name: '远程访问' }));
    await waitFor(() => expect(status).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('正在开启…')).toBeTruthy();
    expect(screen.queryByText('已关闭，域名为你保留')).toBeNull();
  });

  it('stops saying connecting a minute after binding when the metrics still cannot be read, and stops following', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    writeClaimMarker({ kind: 'claim', id: 'claim-1', at: Date.now() });
    vi.spyOn(devicesApi, 'claim').mockResolvedValue({ state: 'bound', hostname: host } as never);
    // Running, and its metrics never read: no reading, and the zero it began with (fresh each time).
    const status = vi.spyOn(devicesApi, 'status').mockImplementation(async () => ({ ...paired, tunnel_quality: {
      schema_version: 2, state: 'unknown', grade: 'unknown', sampled_at: new Date().toISOString(), protocol: 'quic',
      connector_count: 1, ha_connections: 0, rtt_ms: null, recovery: { state: 'idle', last_attempt_at: null, next_attempt_at: null },
    } }) as never);
    mount();
    expect(await screen.findByText('正在连接…')).toBeTruthy();
    for (let second = 0; second < 80; second += 1) {
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    }
    // A minute on, this is no longer the start: said as it is, with nothing promised.
    expect(await screen.findByText('现在读不到连接的状态')).toBeTruthy();
    expect(screen.queryByText('正在连接…')).toBeNull();
    // And the page no longer reads every two seconds: only its ordinary refresh is left.
    const reads = status.mock.calls.length;
    for (let second = 0; second < 10; second += 1) {
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    }
    expect(status.mock.calls.length - reads).toBeLessThanOrEqual(1);
  });

  describe('following an evaluation', () => {
    const quality = (state: 'evaluating' | 'idle') => ({ ...paired, tunnel_quality: {
      schema_version: 2, state: 'healthy', grade: 'good', sampled_at: new Date().toISOString(), protocol: 'quic',
      connector_count: 1, ha_connections: 4, rtt_ms: { min: 180, median: 202, max: 240 },
      recovery: { state, last_attempt_at: null, next_attempt_at: null },
    } });
    const pass = async (seconds: number) => {
      for (let second = 0; second < seconds; second += 1) await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    };

    it('reads again only after the read before it answered, so a slow list still ends the follow', async () => {
      vi.useFakeTimers();
      const began = Date.now();
      // The list takes longer than the first follow step, as it did on a real instance (2.2–3.2 s).
      const devices = vi.spyOn(devicesApi, 'devices').mockImplementation(() => new Promise((resolve) => {
        setTimeout(() => resolve(snapshot([macbook])), 2500);
      }));
      vi.spyOn(devicesApi, 'status').mockImplementation(async () => quality(Date.now() - began < 20_000 ? 'evaluating' : 'idle') as never);
      mount();
      await pass(30);
      const reads = devices.mock.calls.length;
      // The evaluation ended 10 s ago and a read saw it: only the ordinary 30 s refresh is left.
      await pass(60);
      expect(devices.mock.calls.length - reads).toBeLessThanOrEqual(3);
    });

    it('follows from the start again when the reader comes back to the page', async () => {
      vi.useFakeTimers();
      const devices = vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook]));
      vi.spyOn(devicesApi, 'status').mockImplementation(async () => quality('evaluating') as never);
      mount();
      // Away for longer than the follow lasts: only the 30 s refresh is left.
      const focus = vi.spyOn(document, 'hasFocus').mockReturnValue(false);
      await act(async () => { window.dispatchEvent(new Event('blur')); });
      await pass(180);
      focus.mockReturnValue(true);
      await act(async () => { window.dispatchEvent(new Event('focus')); });
      const reads = devices.mock.calls.length;
      await pass(16);
      // The read on return, then 2, 4 and 8 s after it (before: the read on return, and none until the refresh).
      expect(devices.mock.calls.length - reads).toBeGreaterThanOrEqual(3);
    });

    it('follows less and less often, and for two minutes at most', async () => {
      vi.useFakeTimers();
      const devices = vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook]));
      vi.spyOn(devicesApi, 'status').mockImplementation(async () => quality('evaluating') as never);
      mount();
      await pass(60);
      // 2, 4, 8, then every 15 s, beside the first read and the 30 s refresh (an interval read every 2 s: 30).
      expect(devices.mock.calls.length).toBeLessThanOrEqual(9);
      expect(devices.mock.calls.length).toBeGreaterThanOrEqual(5);
      await pass(75);
      const reads = devices.mock.calls.length;
      await pass(60);
      expect(devices.mock.calls.length - reads).toBeLessThanOrEqual(2);
    });
  });

  it('says turning remote access off from afar as what it is: no answer comes back when it worked', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([{ ...macbook, self: undefined }, { ...chrome, self: true }]));
    const status = vi.spyOn(devicesApi, 'status').mockResolvedValue(paired as never);
    vi.spyOn(devicesApi, 'stop').mockImplementation(async () => {
      // The tunnel is gone before the answer leaves, and nothing can be read through it after.
      status.mockRejectedValue(new LostAnswer());
      vi.spyOn(devicesApi, 'devices').mockRejectedValue(new LostAnswer());
      throw new LostAnswer();
    });
    mount('/settings/remote-access', 'owner', true);

    fireEvent.click(await screen.findByRole('switch', { name: '远程访问' }));
    fireEvent.click(await screen.findByRole('button', { name: '关闭远程访问' }));
    expect(await screen.findByText(said('没有收到回答，这正是关闭成功时的样子'))).toBeTruthy();
    expect(screen.queryByText(said('没有完成，请再试一次。'))).toBeNull();
    expect(screen.queryByText(said('现在读不到远程访问的状态。'))).toBeNull();
  });

  it('takes "it worked" back when a later read shows remote access still on', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([{ ...macbook, self: undefined }, { ...chrome, self: true, online: { path: 'tunnel' } }]));
    vi.spyOn(devicesApi, 'status').mockResolvedValue(paired as never);
    // The request never left (the phone dropped off the network for a moment): nothing was turned off.
    const stop = vi.spyOn(devicesApi, 'stop').mockRejectedValue(new LostAnswer());
    mount('/settings/remote-access', 'owner', true);

    fireEvent.click(await screen.findByRole('switch', { name: '远程访问' }));
    fireEvent.click(await screen.findByRole('button', { name: '关闭远程访问' }));
    await waitFor(() => expect(stop).toHaveBeenCalledOnce());
    // The read that follows goes through the tunnel that was supposed to be gone.
    expect(await screen.findByText(said('没有收到结果，不确定有没有完成。下面是重新读取到的状态。'))).toBeTruthy();
    expect(screen.queryByText(said('这正是关闭成功时的样子'))).toBeNull();
    expect(screen.getByRole('switch', { name: '远程访问' }).getAttribute('aria-checked')).toBe('true');
    expect(screen.getAllByText('Cloudflare 隧道').length).toBeGreaterThan(0);
  });

  const withOwn = (...names: string[]) => vi.spyOn(defaultFriendsClient, 'getFriends').mockResolvedValue({
    available: true, cannot_check: false, friends: [], requests: [], proposals: [], sent: [], blocked: [],
    // One with a changed key writes to nobody: it is not among those that stay.
    own: [...names, 'changed'].map((name) => ({
      id: name, avibe: name, since: '', last: null, state: name === 'changed' ? ('stopped' as const) : ('friend' as const), key_changed: null, friend: false, names: [],
    })),
  });

  it('says before it goes off from afar that his other Avibes stay in 通讯录', async () => {
    withOwn('studio', 'attic');
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([{ ...macbook, self: undefined }, { ...chrome, self: true }]));
    vi.spyOn(devicesApi, 'status').mockResolvedValue(paired as never);
    mount('/settings/remote-access', 'owner', true, true);
    fireEvent.click(await screen.findByRole('switch', { name: '远程访问' }));
    await waitFor(() => expect(screen.getByRole('dialog').textContent).toContain('通讯录里你的其他 Avibe（studio 和 attic）不受影响'));
    expect(document.querySelector('[data-own-avibes-stay]')).toBeNull(); // Under the switch only while it is off.
  });

  it('goes off at the first tap at the computer itself, and says it under the switch as long as it is off', async () => {
    withOwn('studio', 'attic', 'mini', 'nas');
    const status = vi.spyOn(devicesApi, 'status').mockResolvedValue(paired as never);
    const stop = vi.spyOn(devicesApi, 'stop').mockImplementation(async () => {
      status.mockResolvedValue({ ...paired, enabled: false, running: false } as never);
      return undefined as never;
    });
    mount('/settings/remote-access', 'owner', false, true);
    fireEvent.click(await screen.findByRole('switch', { name: '远程访问' }));
    await waitFor(() => expect(stop).toHaveBeenCalledOnce());
    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() => expect(document.querySelector('[data-own-avibes-stay]')?.textContent).toBe(
      '通讯录里你的其他 Avibe（studio、attic 等 4 台）不受影响，照样能给这里的伙伴写信。有不是你的，就在它的名片上点「不是我的」。',
    ));
  });

  it('reads no friends where letters are not on', async () => {
    const friends = vi.spyOn(defaultFriendsClient, 'getFriends');
    const stop = vi.spyOn(devicesApi, 'stop').mockResolvedValue(undefined as never);
    vi.spyOn(devicesApi, 'status').mockResolvedValue(paired as never);
    mount('/settings/remote-access', 'owner', false);
    fireEvent.click(await screen.findByRole('switch', { name: '远程访问' }));
    await waitFor(() => expect(stop).toHaveBeenCalledOnce());
    expect(friends).not.toHaveBeenCalled();
  });

  it('does not call a device list it could not read empty', async () => {
    vi.spyOn(devicesApi, 'devices').mockRejectedValue(new DevicesApiError(500, 'http_500', {}));
    mount();
    expect(await screen.findByText('现在读不到设备列表。')).toBeTruthy();
    expect(screen.queryByText('还没有设备。')).toBeNull();
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook]));
    fireEvent.click(screen.getAllByRole('button', { name: '重试' })[0]);
    expect(await screen.findByText('MacBook')).toBeTruthy();
  });

  it('says so when a switch needs the device itself, and changes nothing on the page', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook, iphone]));
    vi.spyOn(devicesApi, 'setFunction').mockRejectedValue(new DevicesApiError(409, 'device_enrollment_required', {}));
    mount();

    fireEvent.click(await screen.findByText('iPhone'));
    fireEvent.click(await screen.findByRole('switch', { name: '通知' }));
    expect(await screen.findByText(said('要先在那台设备上打开这一项。'))).toBeTruthy();
    expect(screen.getByRole('switch', { name: '通知' }).getAttribute('aria-checked')).toBe('true');
  });

  it('signs out every other device only after a confirmation, through the one route that keeps the asker', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook, { ...iphone, self: true }, chrome, { ...chrome, id: 'safari', name: 'Safari' }].map((each) => (each.id === 'host' ? { ...each, self: undefined } : each)), { bulk: 'other_sessions' }));
    const others = vi.spyOn(devicesApi, 'signOutOthers').mockResolvedValue({ signedOut: [], healthCleanupPending: false });
    const one = vi.spyOn(devicesApi, 'signOut');
    mount();

    fireEvent.click(await screen.findByRole('button', { name: '退出其他所有设备' }));
    expect(others).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole('button', { name: '全部退出' }));
    await waitFor(() => expect(others).toHaveBeenCalledTimes(1));
    expect(one).not.toHaveBeenCalled();
  });

  // A Member may operate the instance (`can_manage_instance`) and still is not its owner
  // (docs/plans/member-instance-operations.md): starting, stopping and optimizing the tunnel are
  // operation; binding is identity.
  it('PERMISSIONS-018 keeps Member transport usable while pairing is disabled', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([{ ...chrome, self: true }]));
    const status = vi.spyOn(devicesApi, 'status').mockResolvedValue(paired as never);
    const stop = vi.spyOn(devicesApi, 'stop').mockImplementation(async () => {
      status.mockResolvedValue({ ...paired, running: false } as never);
      return { ...paired, running: false } as never;
    });
    const start = vi.spyOn(devicesApi, 'start').mockImplementation(async () => {
      status.mockResolvedValue(paired as never);
      return paired as never;
    });
    const optimize = vi.spyOn(devicesApi, 'optimizeRoute').mockResolvedValue(paired as never);
    const claim = vi.spyOn(devicesApi, 'startClaim');
    mount('/settings/remote-access', 'member');

    // Connection settings open to a Member; binding, domain, and other people's devices stay the owner's.
    const remoteAccess = await screen.findByRole('switch', { name: '远程访问' });
    expect(screen.queryByRole('button', { name: '开启远程访问' })).toBeNull();
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(screen.getByText('连接方式')).toBeTruthy();
    expect(screen.queryByText('其他人的设备')).toBeNull();
    await waitFor(() => expect(api.activity).toHaveBeenCalled());
    expect(api.address).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: /优化线路/ }));
    await waitFor(() => expect(optimize).toHaveBeenCalledOnce());

    // Turning it off from afar asks first, as it does for the owner.
    fireEvent.click(remoteAccess);
    expect(stop).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog').textContent).toContain('所有远程设备（包括这一台）都打不开');
    // The domain is not a member's: it is kept, not kept for them.
    expect(screen.getByRole('dialog').textContent).toContain('域名会保留。');
    expect(screen.getByRole('dialog').textContent).not.toContain('为你保留');
    fireEvent.click(screen.getByRole('button', { name: '关闭远程访问' }));
    await waitFor(() => expect(stop).toHaveBeenCalledOnce());
    await waitFor(() => expect(screen.getByRole('switch', { name: '远程访问' }).getAttribute('aria-checked')).toBe('false'));
    fireEvent.click(screen.getByRole('switch', { name: '远程访问' }));
    await waitFor(() => expect(start).toHaveBeenCalledOnce());
    expect(claim).not.toHaveBeenCalled();
  });

  it('PERMISSIONS-018 offers an unbound Member nothing to bind with', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([{ ...chrome, self: true }]));
    vi.spyOn(devicesApi, 'status').mockResolvedValue(unpaired as never);
    const claim = vi.spyOn(devicesApi, 'startClaim');
    mount('/settings/remote-access', 'member');
    expect(await screen.findByText('Chrome')).toBeTruthy();
    await waitFor(() => expect(api.status).toHaveBeenCalled());
    expect(screen.queryByRole('button', { name: '开启远程访问' })).toBeNull();
    expect(screen.queryByRole('switch', { name: '远程访问' })).toBeNull();
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(claim).not.toHaveBeenCalled();
  });

  it.each([true, false])('PERMISSIONS-018 preserves the Owner\'s controls (bound=%s)', async (bound) => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue((bound ? paired : unpaired) as never);
    mount('/settings/remote-access', 'owner');
    if (bound) {
      expect(await screen.findByRole('switch', { name: '远程访问' })).toBeTruthy();
      expect(screen.getByText('连接方式')).toBeTruthy();
    } else {
      expect(await screen.findByRole('button', { name: '开启远程访问' })).toBeTruthy();
    }
  });

  it('shows someone who may not operate the instance their own devices and nothing else', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([{ ...chrome, self: true }]));
    mount('/settings/remote-access', 'guest');

    expect(await screen.findByText('Chrome')).toBeTruthy();
    expect(screen.getByText(said('你登录了这个 Avibe 的设备。'))).toBeTruthy();
    expect(screen.queryByRole('switch', { name: '远程访问' })).toBeNull();
    expect(screen.queryByText('连接方式')).toBeNull();
    expect(api.status).not.toHaveBeenCalled();
    await waitFor(() => expect(api.activity).toHaveBeenCalled());
    expect(api.address).not.toHaveBeenCalled();
  });

  it('reads older activity a page at a time, as far as the instance keeps it', async () => {
    const entry = (id: string, minutes: number) => ({ id, deviceId: 'host', at: new Date(Date.now() - minutes * 60_000).toISOString(), device: 'MacBook', event: { kind: 'remoteAccessOn' as const } });
    const read = vi.spyOn(devicesApi, 'activity').mockImplementation(async (_names, cursor) => (
      cursor === 'page-2' ? { items: [entry('e3', 30), entry('e2', 20)], nextCursor: null } : { items: [entry('e1', 10), entry('e2', 20)], nextCursor: 'page-2' }
    ));
    mount('/settings/remote-access/activity');

    const more = await screen.findByRole('button', { name: '更早的活动' });
    expect(screen.getAllByText('远程访问已开启')).toHaveLength(2);
    fireEvent.click(more);
    // The entry both pages carry is listed once; with no cursor left, nothing more is offered.
    await waitFor(() => expect(screen.getAllByText('远程访问已开启')).toHaveLength(3));
    expect(read).toHaveBeenLastCalledWith(expect.any(Function), 'page-2');
    expect(screen.queryByRole('button', { name: '更早的活动' })).toBeNull();
  });

  it('keeps the entries a refresh pushes off the newest page once older ones were read', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const entry = (id: string, minutes: number) => ({ id, deviceId: 'host', at: new Date(Date.now() - minutes * 60_000).toISOString(), device: 'MacBook', event: { kind: 'remoteAccessOn' as const } });
    let newest = [entry('e3', 30), entry('e2', 40)];
    vi.spyOn(devicesApi, 'activity').mockImplementation(async (_names, cursor) => (
      cursor ? { items: [entry('e1', 50)], nextCursor: null } : { items: newest, nextCursor: 'older' }
    ));
    mount('/settings/remote-access/activity');
    fireEvent.click(await screen.findByRole('button', { name: '更早的活动' }));
    await waitFor(() => expect(screen.getAllByText('远程访问已开启')).toHaveLength(3));

    // A new event arrives: the newest page is now e4, e3, and e2 is no longer on it.
    newest = [entry('e4', 1), entry('e3', 30)];
    await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
    await waitFor(() => expect(screen.getAllByText('远程访问已开启')).toHaveLength(4));
    vi.useRealTimers();
  });

  it('says an address changed somewhere else with a way out that exists on an instance without binding again', async () => {
    vi.spyOn(devicesApi, 'address').mockResolvedValue({
      hostname: 'sam-app.avibe.bot', eligible: true, retired: [], healthConnected: false,
      unrecognizedChange: { previousHostname: host, hostname: 'sam-app.avibe.bot' },
    });
    // An instance without binding again (before #4133): the fact and support, no button.
    vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(false);
    mount();

    expect(await screen.findByText('这个 Avibe 的地址在别处被改了')).toBeTruthy();
    const notice = screen.getByText('这个 Avibe 的地址在别处被改了').parentElement!;
    expect(notice.textContent).toContain('现在的 sam-app.avibe.bot 不是在这台电脑上改的，可能有人拿到了它的设备密钥。请联系 support@avibe.bot。');
    expect(within(notice).getByRole('link', { name: 'support@avibe.bot' }).getAttribute('href')).toBe('mailto:support@avibe.bot');
    expect(screen.queryByRole('button', { name: '去重新绑定' })).toBeNull();
    expect(notice.textContent).not.toContain('更改域名');
    expect(notice.textContent).not.toContain('重新绑定');
  });
});

describe('DevicesPage · the full activity list', () => {
  it.each(['member', 'guest'] as const)('shows a %s their own devices activity on the page and at the direct activity route', async (viewer) => {
    const entry = {
      id: 'e1',
      deviceId: 'chrome',
      at: new Date(Date.now() - 10 * 60_000).toISOString(),
      device: 'Chrome',
      event: { kind: 'signedIn' as const },
    };
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([{ ...chrome, self: true }]));
    if (viewer === 'member') vi.spyOn(devicesApi, 'status').mockResolvedValue(paired as never);
    vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [entry], nextCursor: null });

    mount('/settings/remote-access', viewer);
    const recent = (await screen.findByText('最近活动')).closest('section') ?? document.body;
    expect(recent.textContent).toContain('Chrome 登录');
    expect(screen.getByRole('button', { name: '全部' })).toBeTruthy();
    expect(api.address).not.toHaveBeenCalled();

    cleanup();
    mount('/settings/remote-access/activity', viewer);
    expect(await screen.findByText('Chrome 登录')).toBeTruthy();
    expect(screen.getByRole('button', { name: '返回设备' })).toBeTruthy();
    expect(api.address).not.toHaveBeenCalled();
  });
});

describe('DevicesPage · an instance without binding again', () => {
  it('sends nobody to an entry or a command that is not there', async () => {
    vi.spyOn(devicesApi, 'startClaim').mockRejectedValue(new DevicesApiError(409, 'link_required', { state: 'error', code: 'link_required' }));
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '开启远程访问' }));
    expect(await screen.findByText(said('从这个地址开不了远程访问。请在运行 Avibe 的那台电脑上打开 Avibe 再开启。'))).toBeTruthy();
    expect(document.body.textContent).not.toContain('vibe remote');
    expect(document.body.textContent).not.toContain('重新绑定');
  });

  it('says the same refusals with their way out once the instance has it', async () => {
    vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'startClaim').mockRejectedValue(new DevicesApiError(409, 'link_required', { state: 'error', code: 'link_required' }));
    mount();
    await waitFor(() => expect(devicesApi.rebindOffered).toHaveBeenCalled());
    fireEvent.click(await screen.findByRole('button', { name: '开启远程访问' }));
    expect(await screen.findByText(said('服务器上没有浏览器的话，在它的终端运行 vibe remote login。'))).toBeTruthy();
  });

  it('lists no signed-out devices, even with sign-out receipts at hand: they are in 最近活动 only', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook], { signedOut: [{ deviceId: 'gone', device: 'Chrome · macOS' }] }));
    vi.spyOn(devicesApi, 'status').mockResolvedValue(paired as never);
    vi.spyOn(devicesApi, 'activity').mockImplementation(async (nameOf) => ({
      items: [{ id: 'e1', deviceId: 'gone', at: new Date().toISOString(), device: nameOf('gone'), event: { kind: 'signedOut', actor: null } }],
      nextCursor: null,
    }));
    mount();
    const activity = (await screen.findByText('最近活动')).closest('section') ?? document.body;
    await waitFor(() => expect(activity.textContent).toContain('Chrome · macOS 已被退出'));
    expect(screen.queryByText('最近退出的设备')).toBeNull();
    expect(screen.getAllByText(/Chrome · macOS/)).toHaveLength(1);
  });
});

describe('DevicesPageView', () => {
  it('groups devices by the list each one names, and keeps other people\'s functions read-only', () => {
    const orphan: Device = { id: 'orphan', group: 'unattributed', kind: 'browser', name: null, client: { kind: 'browser' }, pushOnly: true, functions: [] };
    render(<DevicesPageView reach={on} devices={[macbook, iphone, sara, orphan]} detail="sara" />);
    expect(screen.getByText('我的设备')).toBeTruthy();
    expect(screen.getByText('其他人的设备')).toBeTruthy();
    expect(screen.getByText('认不出主人的通知设备')).toBeTruthy();
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).queryByRole('switch')).toBeNull();
    expect(within(dialog).getByText(said('这是别人的设备，功能由对方在自己的设备上开关。'))).toBeTruthy();
  });

  it('names the path of a device only where a connection is observed', () => {
    render(<DevicesPageView reach={on} devices={[macbook, iphone, { ...chrome, lastActiveAt: new Date(Date.now() - 3 * 86_400_000).toISOString() }]} />);
    expect(screen.getAllByText('打洞直连').length).toBeGreaterThan(0);
    expect(screen.queryByText('Cloudflare 隧道')).toBeNull();
  });

  it('never draws a switch that would be refused', () => {
    expect(functionControl({ kind: 'notifications', on: true, canChange: true })).toBe('switch');
    expect(functionControl({ kind: 'notifications', on: true, canChange: false })).toBe('state');
    expect(functionControl({ kind: 'health', on: false, canChange: true, data: [] })).toBe('state');
    expect(functionControl({ kind: 'computerUse', status: 'ready' })).toBe('state');
  });

  it('counts who is locked out without counting notification-only rows', () => {
    const push: Device = { ...chrome, id: 'push', pushOnly: true };
    expect(lockedOutCount([{ ...macbook, self: undefined }, { ...iphone, self: true }, chrome, push])).toBe(1);
  });
});

describe('DevicesPage · 只允许这台电脑 (an Avibe that is not bound, open to its network)', () => {
  const zh = { body: '同一网络上的设备现在不用登录就能打开这个 Avibe。开启远程访问后，它们要先登录。', action: '只允许这台电脑' };
  const closed = { body: '只有这台电脑能打开这个 Avibe。' };
  const openHost: Device = { ...macbook, networkOpen: true };
  const closedHost: Device = { ...macbook, networkOpen: false };
  const fromPhone: Device = { ...openHost, self: undefined };
  const lan = () => mount('/settings/remote-access', 'owner', false);

  it.each([
    ['says nothing of it (not known, not Avibe\'s to close, or loopback only)', macbook],
    ['says nothing of it on a row that is not the computer', { ...iphone, networkOpen: true } as Device],
  ])('%s', async (_label, device) => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([device]));
    mount();
    await screen.findByText(device.name!);
    expect(screen.queryByText(said(zh.body))).toBeNull();
    expect(screen.queryByRole('button', { name: zh.action })).toBeNull();
  });

  it('on the computer itself: one press, one request, and the row is read again', async () => {
    const devices = vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([openHost]));
    const restrict = vi.spyOn(devicesApi, 'restrictToThisComputer').mockImplementation(async () => {
      devices.mockResolvedValue(snapshot([closedHost]));
    });
    mount();
    expect(await screen.findByText(said(zh.body))).toBeTruthy();
    const reads = devices.mock.calls.length;

    fireEvent.click(screen.getByRole('button', { name: zh.action }));

    // Nothing is lost on the computer itself, so nothing is asked.
    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() => expect(restrict).toHaveBeenCalledOnce());
    expect(restrict).toHaveBeenCalledWith();
    // The row now says the other position, and no longer offers the button.
    expect(await screen.findByText(said(closed.body))).toBeTruthy();
    expect(screen.queryByText(said(zh.body))).toBeNull();
    expect(screen.queryByRole('button', { name: zh.action })).toBeNull();
    expect(devices.mock.calls.length).toBeGreaterThan(reads);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('on the computer itself, closed: says the fact and offers nothing to press under the row', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([closedHost]));
    mount();
    const line = (await screen.findByText(said(closed.body))).closest('p')!;
    // One way to let other devices in is offered on this page, remote access: no second one here.
    expect(line.textContent).toBe(closed.body);
    expect(line.querySelector('button, a')).toBeNull();
    expect(screen.queryByRole('button', { name: zh.action })).toBeNull();
    // The buttons the page has are the ones it had: turning remote access on, and the row itself.
    expect(screen.getAllByRole('button').map((each) => each.textContent)).toEqual(
      expect.arrayContaining([i18n.t('devices.reach.turnOn')]),
    );
    expect(screen.queryByRole('button', { name: /服务|Service/ })).toBeNull();
  });

  it.each([
    ['the instance does not say (null, or bound)', macbook],
    ['the row is not the device the page is open on', { ...closedHost, self: undefined } as Device],
  ])('says nothing about "only this computer" when %s', async (_label, device) => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([device]));
    mount();
    await screen.findByText(device.name!);
    expect(screen.queryByText(said(closed.body))).toBeNull();
  });

  it('from another device: asks first, and cancelling changes nothing', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([fromPhone]));
    const restrict = vi.spyOn(devicesApi, 'restrictToThisComputer').mockResolvedValue();
    lan();
    fireEvent.click(await screen.findByRole('button', { name: zh.action }));

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('只允许这台电脑？')).toBeTruthy();
    expect(within(dialog).getByText(said('改了之后，这台设备也打不开了，要到那台电脑上才能再改回来。'))).toBeTruthy();
    expect(restrict).not.toHaveBeenCalled();

    fireEvent.click(within(dialog).getByRole('button', { name: i18n.t('common.cancel') }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(restrict).not.toHaveBeenCalled();
    expect(screen.getByText(said(zh.body))).toBeTruthy();
  });

  it('from another device: once confirmed and answered, this device is shut out, and the page says so', async () => {
    const devices = vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([fromPhone]));
    const status = vi.spyOn(devicesApi, 'status');
    vi.spyOn(devicesApi, 'restrictToThisComputer').mockImplementation(async () => {
      // In force: this device is answered nothing any more.
      devices.mockRejectedValue(new DevicesApiError(503, 'remote_access_host_mismatch', {}));
      status.mockRejectedValue(new DevicesApiError(503, 'remote_access_host_mismatch', {}));
    });
    lan();
    // Before the change the page offers to turn remote access on, as on any Avibe that is not bound.
    expect(await screen.findByRole('button', { name: i18n.t('devices.reach.turnOn') })).toBeTruthy();
    fireEvent.click(await screen.findByRole('button', { name: zh.action }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: zh.action }));

    expect(await screen.findByText(said('已经改了。这台设备打不开这个 Avibe 了，要到那台电脑上才能再改回来。'))).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
    // The offer is gone, and the page does not add "cannot read remote access" to what it just said.
    expect(screen.queryByRole('button', { name: zh.action })).toBeNull();
    expect(screen.queryByText(said(i18n.t('devices.reach.unknown')))).toBeNull();
    // Nor does it keep offering what was last read: turning remote access on would ask an
    // instance that no longer answers this device.
    expect(screen.queryByRole('button', { name: i18n.t('devices.reach.turnOn') })).toBeNull();
  });

  it.each([
    ['refused by the instance', new DevicesApiError(409, 'network_access_proxy_managed', {}), 'devices.problem.failed'],
    ['never answered', new LostAnswer(), 'devices.problem.lost'],
  ] as const)('from another device, %s: says that, never that it was changed', async (_label, error, key) => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([fromPhone]));
    vi.spyOn(devicesApi, 'restrictToThisComputer').mockRejectedValue(error);
    lan();
    fireEvent.click(await screen.findByRole('button', { name: zh.action }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: zh.action }));

    expect(await screen.findByText(said(i18n.t(key)))).toBeTruthy();
    expect(screen.queryByText(said('已经改了。'))).toBeNull();
    // Still readable, still open: the offer stays.
    expect(screen.getByRole('button', { name: zh.action })).toBeTruthy();
  });

  it('on the computer itself, a refusal is said and the offer stays', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([openHost]));
    vi.spyOn(devicesApi, 'restrictToThisComputer').mockRejectedValue(new DevicesApiError(503, 'network_access_listener_unavailable', {}));
    mount();
    fireEvent.click(await screen.findByRole('button', { name: zh.action }));

    expect(await screen.findByText(said(i18n.t('devices.problem.failed')))).toBeTruthy();
    expect(screen.getByRole('button', { name: zh.action })).toBeTruthy();
  });
});

describe('DevicesPage · a declared reverse proxy', () => {
  const proxy = { origins: ['https://avibe.example.com'], peerScope: 'single_address' as const };
  const body = '经 https://avibe.example.com 打开的浏览器不用登录，就是这个 Avibe 的所有者；它们不在这张名单里，也不能在这里退出。';
  const range = '受信任的代理写的是一段地址，这段地址里的每一台机器都能这样进来。';

  it('names the origins to the owner, as text, and adds the range sentence only for a range', async () => {
    const devices = vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook, iphone], { proxyAccess: proxy }));
    vi.spyOn(devicesApi, 'status').mockResolvedValue(paired as never);
    const view = mount();
    expect(await screen.findByText(said(body))).toBeTruthy();
    expect(screen.queryByText(said(range))).toBeNull();
    expect(screen.queryByRole('link', { name: /avibe\.example\.com/ })).toBeNull();
    view.unmount();

    devices.mockResolvedValue(snapshot([macbook, iphone], { proxyAccess: { origins: ['https://a.example.test', 'https://b.example.test'], peerScope: 'range' } }));
    mount();
    expect(await screen.findByText(said('经 https://a.example.test、https://b.example.test 打开的浏览器'))).toBeTruthy();
    expect(screen.getByText(said(range))).toBeTruthy();
  });

  it('says nothing without the fact, and nothing to a member', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue(paired as never);
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook, iphone]));
    const view = mount();
    await screen.findByText('iPhone');
    expect(screen.queryByText(said('不用登录，就是这个 Avibe 的所有者'))).toBeNull();
    view.unmount();

    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([iphone], { proxyAccess: proxy }));
    mount('/settings/remote-access', 'member');
    await screen.findByText('iPhone');
    expect(screen.queryByText(said('不用登录，就是这个 Avibe 的所有者'))).toBeNull();
  });
});

describe('DevicesPage · 解除绑定 done', () => {
  it('shows the kept-name line before the day, hides it after the day, and uses the undated sentence without a day', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue({ ...snapshot([macbook]), unbind: { state: 'unbound', host, releaseAt: '2028-12-25T00:00:00.000Z' } });
    const future = mount();
    expect(await screen.findByText('这台电脑已解除绑定')).toBeTruthy();
    expect(screen.getByText(said(`${host} 给你留到 12月25日，这期间只有你能拿回来。之后，它可能会通到别人那里。`))).toBeTruthy();
    expect(screen.getByRole('button', { name: '开启远程访问' })).toBeTruthy();
    future.unmount();

    // Past the stored release day: show no name line at all (do not promise the name or say it can still be taken back).
    vi.spyOn(devicesApi, 'devices').mockResolvedValue({ ...snapshot([macbook]), unbind: { state: 'unbound', host, releaseAt: '2026-12-25T00:00:00.000Z' } });
    const past = mount();
    expect(await screen.findByText('这台电脑已解除绑定')).toBeTruthy();
    expect(document.body.textContent).not.toContain('12月25日');
    expect(document.body.textContent).not.toContain('给你留到');
    expect(document.body.textContent).not.toContain('现在还能拿回来');
    past.unmount();

    // Without a release day: undated sentence (never "30 天").
    vi.spyOn(devicesApi, 'devices').mockResolvedValue({ ...snapshot([macbook]), unbind: { state: 'unbound', host } });
    mount();
    expect(await screen.findByText(said(`${host} 先给你留一段时间，这期间只有你能拿回来。之后，它可能会通到别人那里。`))).toBeTruthy();
    expect(document.body.textContent).not.toContain('30 天');
  });
});


describe('Devices health metric consumers in both languages', () => {
  it.each([
    ['en', ['heart rate', 'resting heart rate', 'heart rate variability']],
    ['zh', ['心率', '静息心率', '心率变异性']],
  ] as const)('renders real wire scopes in linked detail, unlinked summary and HRV-only activity (%s)', async (language, labels) => {
    await i18n.changeLanguage(language);
    const data = ['steps', 'activity', 'workouts', 'sleep', 'heart_rate', 'resting_heart_rate', 'hrv', 'future_metric'];
    const parsed = devicesFromWire({ mine: [{ id: 'phone', group: 'mine', kind: 'iphone_app', display_name: 'Synthetic iPhone',
      functions: [{ kind: 'health', on: true, can_change: true, data }] }],
      unlinked_health: [{ pairing_id: 'p1', device_name: 'Unlinked iPhone', data }],
    });
    const linked = render(<DevicesPageView reach={on} devices={parsed.devices} detail="phone" />);
    for (const label of labels) expect(screen.getByRole('dialog').textContent?.toLowerCase()).toContain(label);
    expect(linked.container.textContent).not.toContain('future_metric');
    linked.unmount();
    const unlinked = render(<DevicesPageView reach={on} devices={[]} unlinkedHealth={parsed.unlinkedHealth} />);
    for (const label of labels) expect(unlinked.container.textContent?.toLowerCase()).toContain(label);
    unlinked.unmount();
    const entry = activityFromWire({ id: 'r1', kind: 'healthRead', at: '2026-11-27T01:00:00Z', data: ['hrv'],
      from_day: '2026-11-27', to_day: '2026-11-27' }, () => 'Synthetic iPhone')!;
    const activity = render(<DevicesPageView reach={on} devices={[]} activity={[entry]} />);
    expect(activity.container.textContent?.toLowerCase()).toContain(labels[2]);
    expect(activity.container.textContent).not.toContain('devices.health.');
  });
});

describe('DevicesPageView · health update required line', () => {
  it.each([
    [
      'zh',
      '请在这台 iPhone 上更新并打开一次 Avibe，才能继续同步。',
      '步数、活动、锻炼和睡眠 · 今天 00:12 同步',
      '健康',
      '清空健康数据',
      '没有连接。要用的话，在 iPhone 的 Avibe App 里连接健康。',
    ],
    [
      'en',
      'Update Avibe on this iPhone and open it once to keep syncing.',
      'Steps, activity, workouts, and sleep · synced today at 00:12',
      'Health',
      'Clear Health data',
      'Not connected. To use it, connect Health in the Avibe App on the iPhone.',
    ],
  ] as const)('replaces the stale sync line with plain secondary copy when legacy_health_awaiting_adoption is true, and leaves omitted/false verbatim (%s)', async (
    language, updateLine, syncedLine, healthLabel, clearLabel, offLine,
  ) => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(2026, 10, 30, 12, 0, 0));
    const syncedAt = new Date(2026, 10, 30, 0, 12, 0).toISOString();
    await i18n.changeLanguage(language);

    const parsePhone = (healthExtra: Record<string, unknown> = {}) => devicesFromWire({
      mine: [{
        id: 'phone',
        group: 'mine',
        kind: 'iphone_app',
        display_name: 'iPhone 15 Pro',
        app_version: '3.2.8',
        functions: [
          { kind: 'notifications', on: true, can_change: true },
          { kind: 'health', on: true, can_change: true, data: ['steps', 'activity', 'workouts', 'sleep'], syncedAt, ...healthExtra },
          { kind: 'schedule', on: true, can_change: true },
        ],
      }],
    }).devices;

    // 1. Flag true: replaces the stale sync text with plain muted text, no badge/red/button; switch and clear-link rules unchanged.
    const flagged = render(<DevicesPageView reach={on} devices={parsePhone({ legacy_health_awaiting_adoption: true })} detail="phone" />);
    expect(flagged.baseElement.querySelector('[data-device-health]')).toBeNull(); // nor in the row behind it
    const dialog = screen.getByRole('dialog');
    const detailNode = within(dialog).getByText(said(updateLine));
    expect(detailNode.textContent).toBe(updateLine);
    expect(detailNode.className).toContain('text-muted');
    expect(detailNode.className).not.toContain('destructive');
    expect(detailNode.querySelector('button, a')).toBeNull();
    expect(within(dialog).queryByText(said(syncedLine))).toBeNull();
    expect(dialog.textContent).not.toContain('00:12');
    expect(within(dialog).getByRole('switch', { name: healthLabel }).getAttribute('aria-checked')).toBe('true');
    expect(within(dialog).queryByRole('button', { name: clearLabel })).toBeNull();
    flagged.unmount();

    // Clear link still follows healthHistory untouched.
    const withHistory = render(<DevicesPageView reach={on} devices={parsePhone({ legacy_health_awaiting_adoption: true })} detail="phone" healthHistory deviceClearAction="health" />);
    expect(within(screen.getByRole('dialog')).getByText(said(updateLine))).toBeTruthy();
    expect(within(screen.getByRole('dialog')).getByRole('button', { name: clearLabel })).toBeTruthy();
    withHistory.unmount();

    // 2. Omitted, false, or non-boolean: verbatim match to today's synced line, with zero new copy (never inferred from app_version or syncedAt).
    for (const extra of [{}, { legacy_health_awaiting_adoption: false }, { legacy_health_awaiting_adoption: 'true' }, { legacy_health_awaiting_adoption: 1 }]) {
      const normal = render(<DevicesPageView reach={on} devices={parsePhone(extra)} detail="phone" />);
      const d = screen.getByRole('dialog');
      expect(within(d).getByText(said(syncedLine)).textContent).toBe(syncedLine);
      expect(within(d).queryByText(said(updateLine))).toBeNull();
      normal.unmount();
    }

    // 3. Disconnected Health (on: false) still shows the off copy even if the flag is set.
    const off = render(<DevicesPageView reach={on} devices={parsePhone({ on: false, legacy_health_awaiting_adoption: true })} detail="phone" />);
    const dOff = screen.getByRole('dialog');
    expect(within(dOff).getByText(said(offLine)).textContent).toBe(offLine);
    expect(within(dOff).queryByText(said(updateLine))).toBeNull();
    off.unmount();
  });
});

describe('DevicesPageView · device_channel_wait line', () => {
  it.each([
    [
      'zh',
      '我的设备',
      '设备功能在等另一个程序结束后才能完成更新：python main.py（进程 41827）。',
    ],
    [
      'en',
      'My devices',
      'Device features are waiting for another program to end before the update can finish: python main.py (PID 41827).',
    ],
  ] as const)('shows one secondary text line with no badge, button, or icon when device_channel_wait is present, for both owner and member (%s)', async (
    language, heading, expectedLine,
  ) => {
    await i18n.changeLanguage(language);
    const parsed = devicesFromWire({
      mine: [
        { id: 'host', group: 'mine', kind: 'host', display_name: 'MacBook Pro', current: true, functions: [] },
        { id: 'iphone', group: 'mine', kind: 'iphone_app', display_name: 'iPhone 15 Pro', functions: [] },
      ],
      device_channel_wait: { pid: 41827, label: 'python main.py', since: '2026-12-01T03:00:00Z' },
    });

    for (const viewer of ['owner', 'member'] as const) {
      const view = render(
        <DevicesPageView
          reach={on}
          devices={parsed.devices}
          viewer={viewer}
          deviceChannelWait={parsed.deviceChannelWait}
        />,
      );
      const section = screen.getByRole('heading', { name: heading }).closest('section')!;
      const headingEl = within(section).getByRole('heading', { name: heading });
      const titleRow = headingEl.parentElement!;
      const addLabel = language === 'zh' ? '添加设备' : 'Add a device';
      const addButton = within(section).getByRole('button', { name: addLabel });
      const textNode = within(section).getByText(expectedLine);
      expect(textNode.className).toContain('[overflow-wrap:anywhere]');
      const line = textNode.closest('p')!;
      expect(line.className).toContain('text-muted');
      expect(line.querySelector('button, a, svg, [data-badge]')).toBeNull();
      // Title and "Add device" share one row; wait line sits directly below at full panel width.
      expect(titleRow.contains(addButton)).toBe(true);
      expect(line.parentElement).toBe(titleRow.parentElement);
      expect(line.parentElement!.className).toBe('flex flex-col gap-1 border-b border-border px-5 py-4');
      view.unmount();
    }

    // Absent field: header renders master's exact markup and class list (no full-width column wrapper, no <p>).
    const withoutWait = render(<DevicesPageView reach={on} devices={parsed.devices} />);
    const absentHeading = screen.getByRole('heading', { name: heading });
    const titleColumn = absentHeading.parentElement!;
    const absentHeader = titleColumn.parentElement!;
    expect(titleColumn.className).toBe('flex min-w-0 flex-col gap-1');
    expect(absentHeader.className).toBe('flex justify-between items-start gap-4 border-b border-border px-5 py-4');
    expect(absentHeader.querySelector('p')).toBeNull();
    expect(withoutWait.container.textContent).not.toContain('python main.py');
    withoutWait.unmount();
  });

  it('shows the longest legal vocabulary label with overflow-wrap anywhere', async () => {
    await i18n.changeLanguage('en');
    const longestLegal = 'process module vibe.service_main';
    const parsed = devicesFromWire({
      mine: [{ id: 'host', group: 'mine', kind: 'host', display_name: 'MacBook Pro', current: true, functions: [] }],
      device_channel_wait: { pid: 41827, label: longestLegal, since: '2026-12-01T03:00:00Z' },
    });
    const view = render(
      <DevicesPageView reach={on} devices={parsed.devices} deviceChannelWait={parsed.deviceChannelWait} />,
    );
    const expected = `Device features are waiting for another program to end before the update can finish: ${longestLegal} (PID 41827).`;
    const node = screen.getByText(expected);
    expect(node.className).toContain('[overflow-wrap:anywhere]');
    view.unmount();
  });

  it.each([
    ['path-like label', '/Users/example/.local/share/uv/tools/avibe-os/bin/python3.15'],
    ['markup', '<img src=x onerror=alert(1)>'],
    ['unknown word', 'celery worker'],
  ])('normalizes an out-of-vocabulary %s to the generic "process" label', async (_kind, rawLabel) => {
    await i18n.changeLanguage('en');
    const parsed = devicesFromWire({
      mine: [{ id: 'host', group: 'mine', kind: 'host', display_name: 'MacBook Pro', current: true, functions: [] }],
      device_channel_wait: { pid: 99, label: rawLabel, since: '2026-12-01T03:00:00Z' },
    });
    const view = render(
      <DevicesPageView reach={on} devices={parsed.devices} deviceChannelWait={parsed.deviceChannelWait} />,
    );
    const expected = 'Device features are waiting for another program to end before the update can finish: process (PID 99).';
    expect(screen.getByText(expected)).toBeTruthy();
    expect(view.container.textContent).not.toContain(rawLabel);
    expect(view.container.querySelector('img')).toBeNull();
    view.unmount();

    // Direct view props outside the vocabulary also sanitize to "process".
    const direct = render(
      <DevicesPageView
        reach={on}
        devices={parsed.devices}
        deviceChannelWait={{ pid: 99, label: rawLabel, since: '2026-12-01T03:00:00.000Z' }}
      />,
    );
    expect(screen.getByText(expected)).toBeTruthy();
    expect(direct.container.textContent).not.toContain(rawLabel);
    direct.unmount();
  });
});

describe('DevicesPage · device_storage states from backend fixture', () => {
  it('keeps the copied fixture byte-identical to tests/fixtures/device_storage/answers.json', () => {
    const here = dirname(fileURLToPath(import.meta.url));
    const uiCopy = readFileSync(resolve(here, '__fixtures__/device_storage_answers.json'), 'utf8');
    const backendFixture = readFileSync(resolve(here, '../../../../tests/fixtures/device_storage/answers.json'), 'utf8');
    expect(uiCopy).toBe(backendFixture);
  });

  it.each(['zh', 'en'] as const)('renders ready, waiting, unusable (with separate Clear device data), and reset_pending (%s)', async (lang) => {
    await i18n.changeLanguage(lang);
    const storageClearLabel = i18n.t('devices.storage.clearAction');
    const healthClearLabel = i18n.t('devices.health.clearAction');

    // 1. ready: ordinary page, no storage notice, no whole-device Clear button; existing Health-only clear stays untouched.
    const readySnap = devicesFromWire({
      ...deviceStorageAnswers.ready.devices_page[lang],
      health_history: true,
    });
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(readySnap);
    let view = mount();
    await screen.findByText('Fixture host');
    expect(screen.queryByRole('button', { name: storageClearLabel })).toBeNull();
    expect(screen.getByRole('button', { name: healthClearLabel })).toBeTruthy();
    expect(screen.queryByText(said(deviceStorageAnswers.waiting.devices_page[lang].device_storage.next))).toBeNull();
    expect(screen.queryByText(said(deviceStorageAnswers.unusable.devices_page[lang].device_storage.next))).toBeNull();
    view.unmount();

    // 2. waiting: shows the localized sentence; hides both Clear device data and Health-only Clear.
    const waitingSnap = devicesFromWire({
      ...deviceStorageAnswers.waiting.devices_page[lang],
      health_history: true,
    });
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(waitingSnap);
    view = mount();
    expect(await screen.findByText(said(deviceStorageAnswers.waiting.devices_page[lang].device_storage.next))).toBeTruthy();
    expect(screen.queryByRole('button', { name: storageClearLabel })).toBeNull();
    expect(screen.queryByRole('button', { name: healthClearLabel })).toBeNull();
    view.unmount();

    // 3. unusable (with next): shows the localized sentence with Clear device data beside it (hides Health-only Clear);
    //    confirmation uses its own whole-device copy, calls POST /api/devices/storage/clear (never /health/clear),
    //    and reloads into the backend's waiting ("restart once") state with no Clear action until the next start.
    toasts.show.mockClear();
    let cleared = false;
    vi.spyOn(devicesApi, 'devices').mockImplementation(async () => (
      cleared
        ? devicesFromWire(deviceStorageAnswers.waiting.devices_page[lang])
        : devicesFromWire({ ...deviceStorageAnswers.unusable.devices_page[lang], health_history: true })
    ));
    const clearStorage = vi.spyOn(devicesApi, 'clearStorage').mockImplementation(async () => { cleared = true; });
    const clearHealth = vi.spyOn(devicesApi, 'clearHealth').mockResolvedValue(undefined);
    view = mount();
    expect(await screen.findByText(said(deviceStorageAnswers.unusable.devices_page[lang].device_storage.next))).toBeTruthy();
    expect(screen.queryByRole('button', { name: healthClearLabel })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: storageClearLabel }));
    expect(clearStorage).not.toHaveBeenCalled();
    expect(screen.getByText(said(i18n.t('devices.confirm.storageClearTitle')))).toBeTruthy();
    expect(screen.getByText(said(i18n.t('devices.confirm.storageClearBody')))).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: i18n.t('devices.confirm.storageClearAction') }));
    await waitFor(() => expect(clearStorage).toHaveBeenCalledTimes(1));
    expect(clearHealth).not.toHaveBeenCalled();
    await waitFor(() => expect(toasts.show).toHaveBeenCalledExactlyOnceWith(i18n.t('devices.storage.clearedToast'), 'success'));
    expect(await screen.findByText(said(deviceStorageAnswers.waiting.devices_page[lang].device_storage.next))).toBeTruthy();
    expect(screen.queryByRole('button', { name: storageClearLabel })).toBeNull();
    expect(screen.queryByRole('button', { name: healthClearLabel })).toBeNull();
    view.unmount();

    // 4. reset_pending (unusable without next, device_clear_action: null): neither Clear action is shown; keeps unbinding notice intact.
    const resetSnap = devicesFromWire({
      ...deviceStorageAnswers.reset_pending.devices_page[lang],
      health_history: true,
      unbind: { state: 'unbinding' },
    });
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(resetSnap);
    view = mount();
    expect(await screen.findByText(i18n.t('devices.unbind.unbinding'))).toBeTruthy();
    expect(screen.queryByText(said(deviceStorageAnswers.unusable.devices_page[lang].device_storage.next))).toBeNull();
    expect(screen.queryByRole('button', { name: storageClearLabel })).toBeNull();
    expect(screen.queryByRole('button', { name: healthClearLabel })).toBeNull();
    view.unmount();

    // 5. unusable with next when device_clear_action is null OR absent: shows the notice with no Clear control of either kind.
    for (const clearActionField of [{ device_clear_action: null }, {}]) {
      const { device_clear_action: _omitted, ...withoutClearAction } = deviceStorageAnswers.unusable.devices_page[lang];
      const noActionSnap = devicesFromWire({
        ...withoutClearAction,
        health_history: true,
        ...clearActionField,
      });
      vi.spyOn(devicesApi, 'devices').mockResolvedValue(noActionSnap);
      view = mount();
      expect(await screen.findByText(said(deviceStorageAnswers.unusable.devices_page[lang].device_storage.next))).toBeTruthy();
      expect(screen.queryByRole('button', { name: storageClearLabel })).toBeNull();
      expect(screen.queryByRole('button', { name: healthClearLabel })).toBeNull();
      view.unmount();
    }
  });

  it('drops the unusable sentence immediately after a successful Clear, even if the follow-up read rejects or is slow', async () => {
    await i18n.changeLanguage('en');
    const unusableSnap = devicesFromWire(deviceStorageAnswers.unusable.devices_page.en);
    const waitingSnap = devicesFromWire(deviceStorageAnswers.waiting.devices_page.en);

    // (a) Follow-up read rejects: toast shows and no "Clear it" unusable sentence remains on screen.
    toasts.show.mockClear();
    vi.spyOn(devicesApi, 'devices')
      .mockResolvedValueOnce(unusableSnap)
      .mockRejectedValueOnce(new LostAnswer());
    vi.spyOn(devicesApi, 'clearStorage').mockResolvedValueOnce(undefined);
    let view = mount();
    fireEvent.click(await screen.findByRole('button', { name: 'Clear device data' }));
    fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
    await waitFor(() => expect(toasts.show).toHaveBeenCalledWith('Cleared device data', 'success'));
    expect(screen.queryByText(said(deviceStorageAnswers.unusable.devices_page.en.device_storage.next))).toBeNull();
    expect(screen.queryByRole('button', { name: 'Clear device data' })).toBeNull();
    view.unmount();

    // (b) Slow follow-up read: no unusable sentence between the toast and the real server answer.
    toasts.show.mockClear();
    let resolveFollowUp: ((snap: typeof waitingSnap) => void) | undefined;
    const followUp = new Promise<typeof waitingSnap>((resolve) => { resolveFollowUp = resolve; });
    vi.spyOn(devicesApi, 'devices')
      .mockResolvedValueOnce(unusableSnap)
      .mockReturnValueOnce(followUp);
    vi.spyOn(devicesApi, 'clearStorage').mockResolvedValueOnce(undefined);
    view = mount();
    fireEvent.click(await screen.findByRole('button', { name: 'Clear device data' }));
    fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
    await waitFor(() => expect(toasts.show).toHaveBeenCalledWith('Cleared device data', 'success'));
    expect(screen.queryByText(said(deviceStorageAnswers.unusable.devices_page.en.device_storage.next))).toBeNull();
    expect(screen.queryByRole('button', { name: 'Clear device data' })).toBeNull();

    await act(async () => { resolveFollowUp?.(waitingSnap); });
    expect(await screen.findByText(said(deviceStorageAnswers.waiting.devices_page.en.device_storage.next))).toBeTruthy();
    view.unmount();
  });

  it('dismisses an open Clear confirmation if a refresh withdraws its action (storage and Health)', async () => {
    await i18n.changeLanguage('en');
    const unusableSnap = devicesFromWire(deviceStorageAnswers.unusable.devices_page.en);
    const resetSnap = devicesFromWire(deviceStorageAnswers.reset_pending.devices_page.en);
    const waitingSnap = devicesFromWire(deviceStorageAnswers.waiting.devices_page.en);

    // Storage Clear confirmation dismissed by reset_pending and by waiting.
    for (const nextSnap of [resetSnap, waitingSnap]) {
      const clearStorage = vi.spyOn(devicesApi, 'clearStorage').mockResolvedValue(undefined);
      vi.spyOn(devicesApi, 'devices')
        .mockResolvedValueOnce(unusableSnap)
        .mockResolvedValue(nextSnap);
      const view = mount();
      fireEvent.click(await screen.findByRole('button', { name: 'Clear device data' }));
      expect(await screen.findByRole('dialog')).toBeTruthy();
      expect(screen.getByText(said('This deletes everyone\'s phone links, Health data, alarms and reminders on this Avibe. Sign-ins and notifications are not affected. This cannot be undone.'))).toBeTruthy();

      fireEvent(document, new Event('visibilitychange'));
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(clearStorage).not.toHaveBeenCalled();
      view.unmount();
    }

    // Health Clear confirmation dismissed by an unusable read.
    const clearHealth = vi.spyOn(devicesApi, 'clearHealth').mockResolvedValue(undefined);
    vi.spyOn(devicesApi, 'devices')
      .mockResolvedValueOnce(snapshot([macbook], { healthHistory: true, deviceClearAction: 'health' }))
      .mockResolvedValue(unusableSnap);
    const view = mount();
    fireEvent.click(await screen.findByRole('button', { name: 'Clear Health data' }));
    expect(await screen.findByRole('dialog')).toBeTruthy();

    fireEvent(document, new Event('visibilitychange'));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(clearHealth).not.toHaveBeenCalled();
    view.unmount();
  });

  it.each(['zh', 'en'] as const)('shows iPhone and Android tabs with the waiting line in Add a device while device storage waits (%s)', async (lang) => {
    await i18n.changeLanguage(lang);
    vi.spyOn(devicesApi, 'status').mockResolvedValue(paired);
    const waitingLine = lang === 'zh'
      ? '现在就能打开和聊天。闹钟、提醒和健康数据要等设备连接好了才能用。'
      : 'You can open Avibe and chat right away. Alarms, reminders and Health data work once the device link is ready.';
    const iphoneLabel = lang === 'zh' ? 'iPhone' : 'iPhone';
    const androidLabel = lang === 'zh' ? '安卓手机' : 'Android phone';
    const computerLabel = lang === 'zh' ? '另一台电脑' : 'Another computer';
    const addButtonLabel = lang === 'zh' ? '添加设备' : 'Add a device';

    // Inline Add a device (host only): both fixture waiting (with top notice) and bare waiting (without next).
    for (const snap of [
      devicesFromWire(deviceStorageAnswers.waiting.devices_page[lang]),
      { ...devicesFromWire(deviceStorageAnswers.waiting.devices_page[lang]), deviceStorage: { state: 'waiting' as const } },
    ]) {
      vi.spyOn(devicesApi, 'devices').mockResolvedValue(snap);
      const view = mount();
      const iphoneTab = await screen.findByRole('radio', { name: iphoneLabel });
      const androidTab = screen.getByRole('radio', { name: androidLabel });
      const computerTab = screen.getByRole('radio', { name: computerLabel });
      expect(iphoneTab.getAttribute('aria-checked')).toBe('true');
      expect(screen.getByTestId('add-device-code').getAttribute('data-code')).toBe('https://testflight.apple.com/join/HXqwMqeX');
      expect(screen.getByText(said(waitingLine))).toBeTruthy();

      fireEvent.click(androidTab);
      expect(androidTab.getAttribute('aria-checked')).toBe('true');
      expect(screen.getByTestId('add-device-code').getAttribute('data-code')).toBe('https://max-app.avibe.bot');
      expect(screen.getByText(said(waitingLine))).toBeTruthy();

      fireEvent.click(computerTab);
      expect(computerTab.getAttribute('aria-checked')).toBe('true');
      expect(screen.queryByTestId('add-device-code')).toBeNull();
      expect(screen.queryByText(said(waitingLine))).toBeNull();
      view.unmount();
    }

    // Dialog Add a device (with another device already listed): opens on iPhone with the waiting line on both phone tabs.
    const waitingWithPhone = {
      ...devicesFromWire(deviceStorageAnswers.waiting.devices_page[lang]),
      devices: [macbook, iphone],
    };
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(waitingWithPhone);
    const dialogView = mount();
    fireEvent.click(await screen.findByRole('button', { name: addButtonLabel }));
    expect((await screen.findByRole('radio', { name: iphoneLabel })).getAttribute('aria-checked')).toBe('true');
    expect(screen.getByTestId('add-device-code').getAttribute('data-code')).toBe('https://testflight.apple.com/join/HXqwMqeX');
    expect(screen.getByText(said(waitingLine))).toBeTruthy();

    fireEvent.click(screen.getByRole('radio', { name: androidLabel }));
    expect(screen.getByTestId('add-device-code').getAttribute('data-code')).toBe('https://max-app.avibe.bot');
    expect(screen.getByText(said(waitingLine))).toBeTruthy();

    fireEvent.click(screen.getByRole('radio', { name: computerLabel }));
    expect(screen.queryByText(said(waitingLine))).toBeNull();
    dialogView.unmount();

    // Ready state: phone tabs stay visible without the waiting line.
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(devicesFromWire(deviceStorageAnswers.ready.devices_page[lang]));
    const readyView = mount();
    expect(await screen.findByRole('radio', { name: iphoneLabel })).toBeTruthy();
    expect(screen.queryByText(said(waitingLine))).toBeNull();
    fireEvent.click(screen.getByRole('radio', { name: androidLabel }));
    expect(screen.queryByText(said(waitingLine))).toBeNull();
    readyView.unmount();
  });

  it('offers only Another computer in Add a device while device storage is unusable or reset_pending', async () => {
    await i18n.changeLanguage('en');
    vi.spyOn(devicesApi, 'status').mockResolvedValue(paired);
    const waitingLine = 'You can open Avibe and chat right away. Alarms, reminders and Health data work once the device link is ready.';
    for (const key of ['unusable', 'reset_pending'] as const) {
      const snap = devicesFromWire(deviceStorageAnswers[key].devices_page.en);
      vi.spyOn(devicesApi, 'devices').mockResolvedValue(snap);
      const view = mount();
      expect(await screen.findByRole('button', { name: 'Downloads' })).toBeTruthy();
      expect(screen.queryByTestId('add-device-code')).toBeNull();
      expect(screen.queryByRole('radio', { name: 'iPhone' })).toBeNull();
      expect(screen.queryByRole('radio', { name: 'Android phone' })).toBeNull();
      expect(screen.queryByText(said(waitingLine))).toBeNull();
      view.unmount();
    }

    // With a linked phone present in unusable state, the header "+ Add" opens the computer-only dialog.
    const unusableWithPhone = {
      ...devicesFromWire(deviceStorageAnswers.unusable.devices_page.en),
      devices: [macbook, iphone],
    };
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(unusableWithPhone);
    const view = mount();
    fireEvent.click(await screen.findByRole('button', { name: 'Add a device' }));
    expect(await screen.findByRole('button', { name: 'Downloads' })).toBeTruthy();
    expect(screen.queryByTestId('add-device-code')).toBeNull();
    expect(screen.queryByRole('radio', { name: 'iPhone' })).toBeNull();
    expect(screen.queryByRole('radio', { name: 'Android phone' })).toBeNull();
    expect(screen.queryByText(said(waitingLine))).toBeNull();
    view.unmount();
  });

  it('sends the selected UI language to /api/devices and re-fetches when the language changes', async () => {
    await i18n.changeLanguage('zh');
    const devicesSpy = vi.spyOn(devicesApi, 'devices').mockImplementation(async (lang) =>
      devicesFromWire(deviceStorageAnswers.waiting.devices_page[lang?.startsWith('en') ? 'en' : 'zh']),
    );
    const view = mount();
    expect(await screen.findByText(said(deviceStorageAnswers.waiting.devices_page.zh.device_storage.next))).toBeTruthy();
    expect(devicesSpy).toHaveBeenCalledWith('zh');

    await i18n.changeLanguage('en');
    expect(await screen.findByText(said(deviceStorageAnswers.waiting.devices_page.en.device_storage.next))).toBeTruthy();
    expect(devicesSpy).toHaveBeenCalledWith('en');
    view.unmount();
  });

  it.each(['zh', 'en'] as const)('shows the approved clear-failed line (%s) and reloads the current state', async (lang) => {
    toasts.show.mockClear();
    await i18n.changeLanguage(lang);
    const unusableSnap = devicesFromWire(deviceStorageAnswers.unusable.devices_page[lang]);
    const devicesSpy = vi.spyOn(devicesApi, 'devices').mockResolvedValue(unusableSnap);
    vi.spyOn(devicesApi, 'clearStorage').mockRejectedValueOnce(
      new DevicesApiError(503, 'private_storage_unavailable', { error: 'private_storage_unavailable' }),
    );
    const view = mount();

    const clearBtnLabel = lang === 'zh' ? '清空设备数据' : 'Clear device data';
    const confirmBtnLabel = lang === 'zh' ? '清空' : 'Clear';
    const expectedError = lang === 'zh'
      ? '没能清空设备数据。请稍后再试。'
      : "Couldn't clear the device data. Try again in a moment.";

    fireEvent.click(await screen.findByRole('button', { name: clearBtnLabel }));
    fireEvent.click(screen.getByRole('button', { name: confirmBtnLabel }));

    expect(await screen.findByText(said(expectedError))).toBeTruthy();
    expect(toasts.show).not.toHaveBeenCalled();
    expect(devicesSpy.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText(said(deviceStorageAnswers.unusable.devices_page[lang].device_storage.next))).toBeTruthy();
    expect(screen.getByRole('button', { name: clearBtnLabel })).toBeTruthy();
    view.unmount();
  });

  it('shows loadErrorInitial and retry on /settings/remote-access/activity when activity fails instead of empty', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook]));
    vi.spyOn(devicesApi, 'status').mockResolvedValue(paired as never);
    const activitySpy = vi.spyOn(devicesApi, 'activity')
      .mockRejectedValueOnce(new DevicesApiError(500, 'internal', {}))
      .mockResolvedValueOnce({
        items: [{ id: 'a1', deviceId: 'host', at: new Date().toISOString(), device: 'MacBook', event: { kind: 'signedOut', actor: null } }],
        nextCursor: null,
      });

    mount('/settings/remote-access/activity');
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('暂时读不到列表');
    expect(screen.queryByText('还没有活动。')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    await waitFor(() => expect(activitySpy).toHaveBeenCalledTimes(2));
    expect(await screen.findByText(/MacBook 已被退出/)).toBeTruthy();
  });
});
