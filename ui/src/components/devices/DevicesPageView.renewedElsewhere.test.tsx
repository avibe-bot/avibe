/** @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  InstanceAuthorizationContext,
  type InstanceAuthorizationValue,
} from '../../context/InstanceAuthorizationContext';
import i18n from '../../i18n';
import { OWNER_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
import { devicesApi } from './api';
import { ConnectionPage } from './ConnectionPage';
import { DevicesPage } from './DevicesPage';
import { DevicesPageView } from './DevicesPageView';
import { RebindDialogs, RebindRow } from './RebindViews';
import { said } from './testText';
import type { Device, Reach } from './types';
import type { DevicesSnapshot } from './wire';

vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));

// Notice on Devices, warning line on Connection, confirm dialog without `copiedData`,
// organization suppression, and mounted DevicesPage / ConnectionPage wiring.

const host = 'max-app.avibe.bot';
const on: Reach = { state: 'on', host, tunnel: 'up', ms: 120 };
const macbook: Device = { id: 'host', group: 'mine', kind: 'host', name: 'MacBook', client: { kind: 'runtime' }, self: true, functions: [] };

const COPY = {
  zh: {
    title: '这里的远程访问钥匙已经过时',
    body: '这个 Avibe 的钥匙已经换过新的，这里还是旧的。常见的原因有两种：这里恢复过以前的备份，或者同一个 Avibe 还在另一台电脑上。远程访问只要断开一次，这里就连不回来了。',
    atComputer: '要继续用这一台，请在这里重新绑定。如果另一台电脑上的那一份不是你自己拷过去的，也请马上重新绑定，它的远程访问就会停止。',
    fromElsewhere: '要继续用这一台，请到运行它的电脑上打开「设备」里的「连接方式」，重新绑定。如果另一台电脑上的那一份不是你自己拷过去的，也请马上这样做，它的远程访问就会停止。',
    organization: '要继续用这一台，请这个 Avibe 的所有者在它所在的电脑上打开终端，运行 vibe remote login，重新绑定。如果另一台电脑上的那一份不是你自己拷过去的，也请马上这样做，它的远程访问就会停止。',
    rebindLine: '这里的远程访问钥匙已经过时，断开一次就连不回来。重新绑定就好；别处如果还有一份，它的远程访问会停止。',
    copiedData: '如果这台电脑上的 Avibe 数据可能被人整个复制走过，请在 avibe.bot 上删除这个 Avibe，重新绑定后再把名字拿回来。',
    confirmBody: '这台电脑会重新向 avibe.bot 登记，用你接下来在 avibe.bot 登录的账号。完成后，旧的设备密钥作废；这台电脑上的页面不受影响。重新绑定后，已登录的设备会自动重新连上。地址通常不变；如果变了，完成后这里会显示新地址，旧名字可以在「更改域名」里拿回。',
    action: '重新绑定',
    rejected: 'avibe.bot 已经连续至少两次拒绝这台电脑的绑定。这个 Avibe 可能在 avibe.bot 上被删除了，也可能被另一台电脑重新绑定了；这台电脑看不出原因。',
  },
  en: {
    title: 'The remote access key here is out of date',
    body: 'This Avibe\'s key has been renewed, and the one here is the old one. There are two usual reasons: an earlier backup was restored here, or the same Avibe is also on another computer. Once remote access here disconnects, it cannot come back.',
    atComputer: 'To go on using this computer, bind again here. If the copy on another computer was not made by you, bind again right away too: its remote access then stops.',
    fromElsewhere: 'To go on using this one, go to the computer it runs on, open Connection under Devices, and bind again. If the copy on another computer was not made by you, do this right away too: its remote access then stops.',
    organization: 'To go on using this one, the owner of this Avibe opens a terminal on the computer it runs on, runs vibe remote login, and binds it again. If the copy on another computer was not made by you, do this right away too: its remote access then stops.',
    rebindLine: 'The remote access key here is out of date; once it disconnects it cannot come back. Bind again; if there is another copy, its remote access stops.',
    copiedData: 'If someone may have copied this computer\'s Avibe data as a whole, delete this Avibe at avibe.bot, bind it again, then take your name back.',
    confirmBody: 'This computer registers with avibe.bot again, under the account you sign in with at avibe.bot next. When it is done, the old device key stops working; pages on this computer are not affected. After binding again, devices that are signed in reconnect by themselves. The address usually stays; if it changes, the new address is shown here when it is done, and the old name can be taken back under Change the domain.',
    action: 'Bind again',
    rejected: 'avibe.bot has refused this computer\'s binding at least twice in a row. This Avibe may have been deleted on avibe.bot, or bound again from another computer. This computer cannot tell why.',
  },
} as const;

const makeAuth = (over: Partial<InstanceAuthorizationValue> = {}): InstanceAuthorizationValue => ({
  remote: false,
  provisional: false,
  instanceKind: 'personal',
  instanceRole: 'owner',
  capabilities: OWNER_INSTANCE_CAPABILITIES,
  ...over,
});

const pairedStatus = {
  ok: true,
  enabled: true,
  paired: true,
  running: true,
  public_url: `https://${host}`,
};

function LocationProbe() {
  const { pathname, hash } = useLocation();
  return <div data-testid="location">{`${pathname}${hash}`}</div>;
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe.each(['zh', 'en'] as const)('renewed elsewhere view (%s)', (lang) => {
  it('shows the Devices notice and button at this computer, and opens binding again', async () => {
    await i18n.changeLanguage(lang);
    const onOpenRebind = vi.fn();
    render(
      <DevicesPageView
        reach={on}
        devices={[macbook]}
        tunnelRenewedElsewhere
        remote={false}
        rebindOffered
        onOpenRebind={onOpenRebind}
      />,
    );
    expect(screen.getByText(COPY[lang].title)).toBeTruthy();
    expect(screen.getByText(said(COPY[lang].body))).toBeTruthy();
    expect(screen.getByText(said(COPY[lang].atComputer))).toBeTruthy();
    expect(screen.queryByText(said(COPY[lang].fromElsewhere))).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: COPY[lang].action }));
    expect(onOpenRebind).toHaveBeenCalledTimes(1);
  });

  it('keeps the computer sentence and never shows the phone sentence when local and rebindOffered is false', async () => {
    await i18n.changeLanguage(lang);
    render(
      <DevicesPageView
        reach={on}
        devices={[macbook]}
        tunnelRenewedElsewhere
        remote={false}
        rebindOffered={false}
      />,
    );
    expect(screen.getByText(said(COPY[lang].atComputer))).toBeTruthy();
    expect(screen.queryByText(said(COPY[lang].fromElsewhere))).toBeNull();
    expect(screen.queryByRole('button', { name: COPY[lang].action })).toBeNull();
  });

  it('omits the button and uses the phone sentence when opened from a phone or another computer', async () => {
    await i18n.changeLanguage(lang);
    render(
      <DevicesPageView
        reach={on}
        devices={[macbook]}
        tunnelRenewedElsewhere
        remote
        rebindOffered={false}
      />,
    );
    expect(screen.getByText(COPY[lang].title)).toBeTruthy();
    expect(screen.getByText(said(COPY[lang].body))).toBeTruthy();
    expect(screen.getByText(said(COPY[lang].fromElsewhere))).toBeTruthy();
    expect(screen.queryByText(said(COPY[lang].atComputer))).toBeNull();
    expect(screen.queryByRole('button', { name: COPY[lang].action })).toBeNull();
  });

  it('shows the organization second paragraph with no button on an organization Avibe', async () => {
    await i18n.changeLanguage(lang);
    render(
      <DevicesPageView
        reach={on}
        devices={[macbook]}
        tunnelRenewedElsewhere
        organization
        rebindOffered
      />,
    );
    expect(screen.getByText(COPY[lang].title)).toBeTruthy();
    expect(screen.getByText(said(COPY[lang].body))).toBeTruthy();
    expect(screen.getByText(said(COPY[lang].organization))).toBeTruthy();
    expect(screen.queryByText(said(COPY[lang].atComputer))).toBeNull();
    expect(screen.queryByText(said(COPY[lang].fromElsewhere))).toBeNull();
    expect(screen.queryByRole('button', { name: COPY[lang].action })).toBeNull();
  });

  it('shows nothing on Devices for a non-owner member', async () => {
    await i18n.changeLanguage(lang);
    render(
      <DevicesPageView
        reach={on}
        devices={[macbook]}
        viewer="member"
        tunnelRenewedElsewhere
        rebindOffered
      />,
    );
    expect(screen.queryByText(COPY[lang].title)).toBeNull();
    expect(screen.queryByText(said(COPY[lang].body))).toBeNull();
  });

  it('shows the short reason line on RebindRow, lets rejected win, and hides it on organizations', async () => {
    await i18n.changeLanguage(lang);
    const onRebind = vi.fn();
    const { rerender } = render(
      <RebindRow state={{ state: 'ready', tunnelRenewedElsewhere: true }} actions={{ onRebind }} />,
    );
    expect(screen.getByRole('alert').textContent).toBe(COPY[lang].rebindLine);
    fireEvent.click(screen.getByRole('button', { name: COPY[lang].action }));
    expect(onRebind).toHaveBeenCalledTimes(1);

    // When avibe.bot refuses the binding altogether, rejected wins and renewedElsewhere is not shown beside it.
    rerender(
      <RebindRow state={{ state: 'ready', rejected: true, tunnelRenewedElsewhere: true }} actions={{ onRebind }} />,
    );
    expect(screen.getByText(said(COPY[lang].rejected))).toBeTruthy();
    expect(screen.queryByText(said(COPY[lang].rebindLine))).toBeNull();

    // On an organization Avibe, rebindLine is suppressed.
    rerender(
      <RebindRow state={{ state: 'ready', organization: true, tunnelRenewedElsewhere: true }} actions={{ onRebind }} />,
    );
    expect(screen.queryByText(said(COPY[lang].rebindLine))).toBeNull();
  });

  it('omits copiedData in the confirm dialog only when tunnelRenewedElsewhere holds', async () => {
    await i18n.changeLanguage(lang);
    const { rerender } = render(
      <RebindDialogs dialog={{ kind: 'confirm' }} state={{ state: 'ready', tunnelRenewedElsewhere: true }} actions={{}} />,
    );
    expect(screen.getByText(said(COPY[lang].confirmBody))).toBeTruthy();
    expect(screen.queryByText(said(COPY[lang].copiedData))).toBeNull();

    // Ordinary ready keeps copiedData.
    rerender(
      <RebindDialogs dialog={{ kind: 'confirm' }} state={{ state: 'ready' }} actions={{}} />,
    );
    expect(screen.getByText(said(COPY[lang].copiedData))).toBeTruthy();

    // Rejected keeps copiedData too.
    rerender(
      <RebindDialogs dialog={{ kind: 'confirm' }} state={{ state: 'ready', rejected: true, tunnelRenewedElsewhere: true }} actions={{}} />,
    );
    expect(screen.getByText(said(COPY[lang].copiedData))).toBeTruthy();
  });
});

describe('DevicesPage & ConnectionPage · renewed elsewhere mounted wiring', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    window.sessionStorage.clear();
  });

  function mountDevices(auth: InstanceAuthorizationValue, snapshot: DevicesSnapshot) {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot);
    vi.spyOn(devicesApi, 'status').mockResolvedValue(pairedStatus as never);
    vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [], nextCursor: null });
    vi.spyOn(devicesApi, 'address').mockResolvedValue(null);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(false);
    return render(
      <InstanceAuthorizationContext.Provider value={auth}>
        <MemoryRouter initialEntries={['/settings/remote-access']}>
          <Routes>
            <Route path="/settings/remote-access" element={<DevicesPage />} />
            <Route path="/settings/remote-access/connection" element={<LocationProbe />} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );
  }

  const baseSnapshot = (extra: Partial<DevicesSnapshot> = {}): DevicesSnapshot => ({
    devices: [macbook],
    unlinkedHealth: [],
    signedOut: [],
    bulk: null,
    deviceClearAction: null,
    tunnelRenewedElsewhere: true,
    ...extra,
  });

  it('at this computer keeps the computer sentence while rebindOffered is pending, then shows the button once answered', async () => {
    let settleRebindOffered!: (value: boolean) => void;
    vi.spyOn(devicesApi, 'rebindOffered').mockImplementation(
      () => new Promise<boolean>((resolve) => { settleRebindOffered = resolve; }),
    );
    mountDevices(makeAuth({ remote: false }), baseSnapshot());

    expect(await screen.findByText(COPY.zh.title)).toBeTruthy();
    expect(screen.getByText(said(COPY.zh.atComputer))).toBeTruthy();
    expect(screen.queryByText(said(COPY.zh.fromElsewhere))).toBeNull();
    expect(screen.queryByRole('button', { name: COPY.zh.action })).toBeNull();

    settleRebindOffered(true);
    const button = await screen.findByRole('button', { name: COPY.zh.action });
    expect(screen.getByText(said(COPY.zh.atComputer))).toBeTruthy();
    expect(screen.queryByText(said(COPY.zh.fromElsewhere))).toBeNull();
    fireEvent.click(button);
    expect(await screen.findByTestId('location')).toHaveProperty('textContent', '/settings/remote-access/connection#rebind');
  });

  it('at this computer keeps the computer sentence and never shows the phone sentence when rebindOffered fails/is false', async () => {
    vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(false);
    mountDevices(makeAuth({ remote: false }), baseSnapshot());

    expect(await screen.findByText(COPY.zh.title)).toBeTruthy();
    await waitFor(() => expect(devicesApi.rebindOffered).toHaveBeenCalledTimes(1));
    expect(screen.getByText(said(COPY.zh.atComputer))).toBeTruthy();
    expect(screen.queryByText(said(COPY.zh.fromElsewhere))).toBeNull();
    expect(screen.queryByRole('button', { name: COPY.zh.action })).toBeNull();
  });

  it('from a phone or another computer shows the phone sentence, no button, and never calls rebindOffered', async () => {
    const offeredSpy = vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(true);
    mountDevices(makeAuth({ remote: true }), baseSnapshot());

    expect(await screen.findByText(COPY.zh.title)).toBeTruthy();
    expect(screen.getByText(said(COPY.zh.fromElsewhere))).toBeTruthy();
    expect(screen.queryByText(said(COPY.zh.atComputer))).toBeNull();
    expect(screen.queryByRole('button', { name: COPY.zh.action })).toBeNull();
    expect(offeredSpy).not.toHaveBeenCalled();
  });

  it('on an organization Avibe shows the organization paragraph and no button', async () => {
    vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(true);
    mountDevices(makeAuth({ remote: false, instanceKind: 'organization' }), baseSnapshot());

    expect(await screen.findByText(COPY.zh.title)).toBeTruthy();
    expect(screen.getByText(said(COPY.zh.body))).toBeTruthy();
    expect(screen.getByText(said(COPY.zh.organization))).toBeTruthy();
    await waitFor(() => expect(devicesApi.rebindOffered).toHaveBeenCalledTimes(1));
    expect(screen.queryByText(said(COPY.zh.atComputer))).toBeNull();
    expect(screen.queryByText(said(COPY.zh.fromElsewhere))).toBeNull();
    expect(screen.queryByRole('button', { name: COPY.zh.action })).toBeNull();
  });

  it('hides the notice while unbinding is running', async () => {
    vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(true);
    mountDevices(makeAuth({ remote: false }), baseSnapshot({ unbind: { state: 'unbinding' } }));

    expect(await screen.findByText('正在解除绑定，会自动继续。')).toBeTruthy();
    expect(screen.queryByText(COPY.zh.title)).toBeNull();
    expect(screen.queryByText(said(COPY.zh.body))).toBeNull();
  });

  it('suppresses rebindLine on ConnectionPage for an organization Avibe while keeping the terminal instruction', async () => {
    vi.spyOn(devicesApi, 'interfaces').mockResolvedValue([]);
    vi.spyOn(devicesApi, 'connection').mockResolvedValue({
      settings: { transport_protocol: 'auto', auto_recovery: true, optimization_profile: 'balanced', edge_ip_version: 'auto', edge_bind_address: '' },
      interfaces: [],
      direct: 'ready',
    });
    vi.spyOn(devicesApi, 'status').mockResolvedValue(pairedStatus as never);
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(baseSnapshot());
    vi.spyOn(devicesApi, 'address').mockResolvedValue(null);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'ready', tunnelRenewedElsewhere: true });

    render(
      <InstanceAuthorizationContext.Provider value={makeAuth({ remote: false, instanceKind: 'organization' })}>
        <MemoryRouter initialEntries={['/settings/remote-access/connection']}>
          <Routes>
            <Route path="/settings/remote-access/connection" element={<ConnectionPage />} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );

    expect(await screen.findByText('重新绑定远程访问')).toBeTruthy();
    expect(screen.getByText(said('这个 Avibe 属于一个组织，要在终端里重新绑定：在运行 Avibe 的那台电脑上打开终端，运行 vibe remote login，用拥有这个 Avibe 的账号登录。'))).toBeTruthy();
    expect(screen.queryByText(said(COPY.zh.rebindLine))).toBeNull();
    expect(screen.queryByRole('button', { name: COPY.zh.action })).toBeNull();
  });
});
