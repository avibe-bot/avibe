/** @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { beginRequestVia, noteRequestVia, setLiveStreamVia } from '@/lib/liveStreamVia';
import type { DirectMeasurement, MeasureLeg } from '@/lib/nativeDirectMeasure';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import { devicesApi } from './api';
import { DevicesPage } from './DevicesPage';
import { DevicesPageView } from './DevicesPageView';
import type { Device, Reach } from './types';
import type { DevicesSnapshot } from './wire';

// ui/design: settings/devices-route/*
const toasts = vi.hoisted(() => ({ show: vi.fn() }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: toasts.show }) }));

const host = 'max-app.avibe.bot';
const account = 'max@example.test';

const macbook: Device = {
  id: 'host', group: 'mine', kind: 'host', name: 'Max 的 MacBook Pro', client: { kind: 'runtime' },
  functions: [{ kind: 'computerUse', status: 'ready' }],
};
const iphone: Device = {
  id: 'iphone', group: 'mine', kind: 'iphone', name: 'iPhone 15 Pro', account, client: { kind: 'app', version: '3.2.8', platform: 'iOS 26.1' },
  self: true, functions: [{ kind: 'notifications', on: true, canChange: true }],
};
const chrome: Device = {
  id: 'chrome', group: 'mine', kind: 'browser', name: 'Chrome · macOS', account, client: { kind: 'browser' },
  self: true, functions: [],
};

const snapshot = (devices: Device[]): DevicesSnapshot => ({
  devices, unlinkedHealth: [], signedOut: [], bulk: null, deviceClearAction: null,
});

const pairedStatus = (overrides: Record<string, unknown> = {}) => ({
  ok: true,
  enabled: true,
  paired: true,
  running: true,
  public_url: `https://${host}`,
  direct: { enabled: true, state: 'running' },
  tunnel_quality: {
    schema_version: 2,
    state: 'healthy',
    grade: 'good',
    sampled_at: new Date().toISOString(),
    protocol: 'quic',
    connector_count: 1,
    ha_connections: 4,
    rtt_ms: { min: 220, median: 258, max: 310 },
    baseline_median_rtt_ms: 240,
    edge_locations: [],
    window_seconds: 60,
    request_errors_per_minute: 0,
    packet_loss_per_minute: 0,
    recovery: { state: 'idle', last_attempt_at: null, next_attempt_at: null },
  },
  ...overrides,
});

type NativeDirectPayload = {
  preferred: 'direct' | 'tunnel';
  sequence: number;
  closure: number;
  path: 'ipv4' | 'ipv6' | 'relay' | null;
  path_scope?: 'local' | 'global' | null;
  rtt_ms?: number | null;
};

type RawMeasureAnswer = {
  basis: 'warm-https-health';
  measuredAt: number;
  samples: number;
  current: MeasureLeg | null;
  tunnel: MeasureLeg | null;
};

function installNativeBridge(opts: {
  status: NativeDirectPayload;
  measure?: () => Promise<unknown>;
  platform?: 'ios' | 'desktop';
  directMeasure?: number;
}) {
  const measureSpy = vi.fn(opts.measure ?? (async () => ({
    basis: 'warm-https-health',
    measuredAt: Date.now(),
    samples: 5,
    current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 7, maxMs: 12, error: null },
    tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
  } satisfies RawMeasureAnswer)));
  const statusSpy = vi.fn(async () => opts.status);
  const capabilities: Record<string, number> = { direct: 3 };
  if (opts.directMeasure !== 0) capabilities.directMeasure = opts.directMeasure ?? 1;
  Object.defineProperty(window, 'avibeNative', {
    configurable: true,
    value: {
      contract: 1,
      platform: opts.platform ?? 'ios',
      shellVersion: '3.2.13',
      capabilities,
      call: (method: string) => {
        if (method === 'direct.status') return statusSpy();
        if (method === 'direct.measure') return measureSpy();
        return Promise.resolve(null);
      },
      on: () => () => undefined,
    },
  });
  return { measureSpy, statusSpy };
}

function setPageViaBoth(via: 'direct' | 'other' | null) {
  if (via === null) {
    // Clearing `stream` while `request` is not `'other'` guarantees `pageVia() === null`.
    noteRequestVia(beginRequestVia(), 'direct');
    setLiveStreamVia(null);
    return;
  }
  setLiveStreamVia(via);
  noteRequestVia(beginRequestVia(), via);
}

function mountDevices(who: 'owner' | 'operate' | 'member' = 'owner') {
  const owner = who === 'owner';
  const capabilities = {
    ...DENIED_INSTANCE_CAPABILITIES,
    can_manage_instance: who !== 'member',
    is_instance_owner: owner,
  };
  return render(
    <InstanceAuthorizationContext.Provider
      value={{ remote: true, instanceKind: 'personal', instanceRole: owner ? 'owner' : 'member', capabilities }}
    >
      <MemoryRouter initialEntries={['/settings/remote-access']}>
        <Routes>
          <Route path="/settings/remote-access" element={<DevicesPage />} />
        </Routes>
      </MemoryRouter>
    </InstanceAuthorizationContext.Provider>,
  );
}

describe('DevicesPage · this device route & in-place speed test', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    delete (window as { avibeNative?: unknown }).avibeNative;
    setPageViaBoth(null);
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook, iphone]));
    vi.spyOn(devicesApi, 'status').mockResolvedValue(pairedStatus() as never);
    vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [], nextCursor: null });
    vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(false);
    vi.spyOn(devicesApi, 'address').mockResolvedValue(null);
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
    delete (window as { avibeNative?: unknown }).avibeNative;
    setPageViaBoth(null);
  });

  it('lan state: shows LAN direct + tunnel comparison on one scale, removes tunnel ms from line 1, and reconciles this-device row', async () => {
    setPageViaBoth('direct');
    const { measureSpy } = installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv4', path_scope: 'local', rtt_ms: 6 },
    });

    mountDevices('owner');

    const phoneBand = await screen.findByTestId('this-device-route-phone');
    const desktopBand = screen.getByTestId('this-device-route-desktop');
    await waitFor(() => {
      expect(phoneBand.textContent).toContain('局域网直连');
      expect(phoneBand.textContent).toContain('IPv4');
      expect(phoneBand.textContent).toContain('使用中');
      expect(phoneBand.textContent).toContain('7 ms');
      expect(phoneBand.textContent).toContain('中位 7 ms · 最慢 12 ms');
      expect(phoneBand.textContent).toContain('Cloudflare 隧道');
      expect(phoneBand.textContent).toContain('214 ms');
      expect(phoneBand.textContent).toContain('中位 214 ms · 最慢 268 ms');
    });
    expect(desktopBand.textContent).toContain('本设备 · 中位 7 ms · 最慢 12 ms');
    expect(desktopBand.textContent).toContain('中位 214 ms · 最慢 268 ms');
    // Computer's tunnel ms (258 ms) and 直连已开启 are off the first line in direct states.
    expect(document.body.textContent).not.toContain('258 ms');
    expect(document.body.textContent).not.toContain('直连已开启');
    expect(measureSpy).toHaveBeenCalledTimes(1);
  });

  it('punched state: shows IPv6 punched direct with its measured timing', async () => {
    setPageViaBoth('direct');
    installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv6', path_scope: 'global', rtt_ms: 38 },
      measure: async () => ({
        basis: 'warm-https-health',
        measuredAt: Date.now(),
        samples: 5,
        current: { kind: 'ipv6', scope: 'global', relayRegion: null, ok: 5, medianMs: 41, maxMs: 57, error: null },
        tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
      }),
    });

    mountDevices('owner');

    const phoneBand = await screen.findByTestId('this-device-route-phone');
    await waitFor(() => {
      expect(phoneBand.textContent).toContain('打洞直连');
      expect(phoneBand.textContent).toContain('IPv6');
      expect(phoneBand.textContent).toContain('41 ms');
      expect(phoneBand.textContent).toContain('214 ms');
    });
  });

  it('relay state: shows Relay (never called direct) with violet tint and measured timing', async () => {
    setPageViaBoth('direct');
    installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'relay', path_scope: null, rtt_ms: 85 },
      measure: async () => ({
        basis: 'warm-https-health',
        measuredAt: Date.now(),
        samples: 5,
        current: { kind: 'relay', scope: null, relayRegion: 'hkg1', ok: 5, medianMs: 92, maxMs: 131, error: null },
        tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
      }),
    });

    mountDevices('owner');

    const phoneBand = await screen.findByTestId('this-device-route-phone');
    await waitFor(() => {
      expect(phoneBand.textContent).toContain('中继');
      expect(phoneBand.textContent).toContain('92 ms');
      expect(phoneBand.textContent).toContain('214 ms');
    });
    expect(phoneBand.className).toContain('bg-violet-soft/25');
    expect(phoneBand.textContent).not.toContain('直连');
  });

  it('tunnel only state: single Cloudflare tunnel row marked in use, no self-comparison bar, keeps directOn on line 1 without tunnel ms', async () => {
    setPageViaBoth('other');
    installNativeBridge({
      status: { preferred: 'tunnel', sequence: 1, closure: 0, path: null },
      measure: async () => ({
        basis: 'warm-https-health',
        measuredAt: Date.now(),
        samples: 5,
        current: null,
        tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
      }),
    });

    mountDevices('owner');

    const phoneBand = await screen.findByTestId('this-device-route-phone');
    await waitFor(() => {
      expect(phoneBand.textContent).toContain('Cloudflare 隧道');
      expect(phoneBand.textContent).toContain('使用中');
      expect(phoneBand.textContent).toContain('214 ms');
    });
    expect(phoneBand.querySelector('.bg-field')).toBeNull();
    expect(document.body.textContent).toContain('连接良好 · 直连已开启');
    expect(document.body.textContent).not.toContain('258 ms');
  });

  it.each([
    ['lan', { path: 'ipv4' as const, path_scope: 'local' as const, rtt_ms: 6 }, 'App 已连上局域网直连 · 6 ms；这个页面还走 Cloudflare 隧道，重开 App 可回到直连。', true],
    ['punched', { path: 'ipv6' as const, path_scope: 'global' as const, rtt_ms: 38 }, 'App 已连上打洞直连 · 38 ms；这个页面还走 Cloudflare 隧道，重开 App 可回到直连。', true],
    ['relay', { path: 'relay' as const, path_scope: null, rtt_ms: 85 }, 'App 已连上中继 · 85 ms；这个页面还走 Cloudflare 隧道。', false],
  ])('app-direct-page-tunnel (%s): marks tunnel in use and shows the live App path note', async (_label, payload, expectedNote, hasReopenTail) => {
    setPageViaBoth('other');
    installNativeBridge({
      status: { preferred: 'direct', sequence: 2, closure: 0, ...payload },
      measure: async () => ({
        basis: 'warm-https-health',
        measuredAt: Date.now(),
        samples: 5,
        current: null,
        tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
      }),
    });

    mountDevices('owner');

    const phoneBand = await screen.findByTestId('this-device-route-phone');
    await waitFor(() => {
      expect(phoneBand.textContent).toContain('Cloudflare 隧道');
      expect(phoneBand.textContent).toContain('使用中');
      expect(phoneBand.textContent).toContain(expectedNote);
    });
    if (!hasReopenTail) {
      expect(phoneBand.textContent).not.toContain('重开 App');
      expect(phoneBand.textContent).not.toContain('回到直连');
    }
  });

  it('app-direct-page-tunnel renders faithful English copy for direct and relay (no reopen tail on relay)', async () => {
    await i18n.changeLanguage('en');
    const reach: Reach = { state: 'on', host, account, tunnel: 'up', ms: 258, direct: true };
    const measure: DirectMeasurement = {
      measuredAt: Date.now(),
      samples: 5,
      current: null,
      tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
    };
    const { rerender } = render(
      <DevicesPageView
        reach={reach}
        devices={[macbook, iphone]}
        thisDeviceRoute={{
          using: { kind: 'tunnel', relayUp: false },
          appDirect: { kind: 'lan', family: 'ipv4', rttMs: 6 },
        }}
        thisDeviceMeasure={{ available: true, result: measure }}
      />,
    );
    const phoneBand = screen.getByTestId('this-device-route-phone');
    expect(phoneBand.textContent).toContain(
      'The App is connected over Direct (local network) (6 ms); this page is still on the Cloudflare tunnel. Reopen the App to return to direct.',
    );

    rerender(
      <DevicesPageView
        reach={reach}
        devices={[macbook, iphone]}
        thisDeviceRoute={{
          using: { kind: 'tunnel', relayUp: true },
          appDirect: { kind: 'relay', rttMs: 85 },
        }}
        thisDeviceMeasure={{ available: true, result: measure }}
      />,
    );
    expect(phoneBand.textContent).toContain(
      'The App is connected over the relay (85 ms); this page is still on the Cloudflare tunnel.',
    );
    expect(phoneBand.textContent).not.toContain('Reopen');
    expect(phoneBand.textContent).not.toContain('direct');
  });

  it('no pop-in: reserves skeleton shape while native shell path/pageVia is pending or during handover, never flashing browser 258 ms', async () => {
    // Native shell direct >= 3, but pageVia is still null (handshake not arrived yet).
    setPageViaBoth(null);
    installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv4', path_scope: 'local', rtt_ms: 6 },
    });

    mountDevices('owner');

    const skeleton = await screen.findByTestId('this-device-route-skeleton-phone');
    expect(skeleton.getAttribute('aria-busy')).toBe('true');
    expect(screen.getByTestId('this-device-route-skeleton-desktop').getAttribute('aria-busy')).toBe('true');
    // No spinner in skeleton, and browser 258 ms / 直连已开启 never flash on line 1.
    expect(skeleton.querySelector('.motion-safe\\:animate-spin')).toBeNull();
    expect(document.body.textContent).not.toContain('258 ms');
    expect(document.body.textContent).not.toContain('直连已开启');

    // Once pageVia arrives, skeleton swaps cleanly to the real route band.
    act(() => {
      setPageViaBoth('direct');
    });
    expect(await screen.findByTestId('this-device-route-phone')).toBeTruthy();
    expect(screen.queryByTestId('this-device-route-skeleton-phone')).toBeNull();

    // During a handover (pageVia drops back to null), the skeleton holds height without flashing browser copy.
    act(() => {
      setPageViaBoth(null);
    });
    expect(await screen.findByTestId('this-device-route-skeleton-phone')).toBeTruthy();
    expect(document.body.textContent).not.toContain('258 ms');
    expect(document.body.textContent).not.toContain('直连已开启');
  });

  it('unavailable-measure state (directMeasure: 0): omits empty Cloudflare tunnel comparison row and measure button', async () => {
    setPageViaBoth('direct');
    const { measureSpy } = installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv4', path_scope: 'local', rtt_ms: 6 },
      directMeasure: 0,
    });

    mountDevices('owner');

    const phoneBand = await screen.findByTestId('this-device-route-phone');
    const desktopBand = screen.getByTestId('this-device-route-desktop');
    await waitFor(() => {
      expect(phoneBand.textContent).toContain('局域网直连');
      expect(phoneBand.textContent).toContain('6 ms');
    });
    expect(phoneBand.textContent).not.toContain('Cloudflare 隧道');
    expect(desktopBand.textContent).not.toContain('Cloudflare 隧道');
    expect(within(phoneBand).queryByRole('button', { name: '测速' })).toBeNull();
    expect(within(desktopBand).queryByRole('button', { name: '测速' })).toBeNull();
    expect(measureSpy).not.toHaveBeenCalled();
  });

  it('plain browser: keeps today’s card byte-for-byte with 258 ms and directOn, no route band, no measurement', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook, chrome]));
    mountDevices('owner');

    expect(await screen.findByText('连接良好 · 258 ms · 直连已开启')).toBeTruthy();
    expect(screen.queryByTestId('this-device-route-phone')).toBeNull();
    expect(screen.queryByTestId('this-device-route-desktop')).toBeNull();
  });

  it('operate-member without ReachCard: renders standalone route band above My devices', () => {
    render(
      <DevicesPageView
        reach={{ state: 'unknown' }}
        viewer="member"
        operate
        devices={[iphone]}
        thisDeviceRoute={{ using: { kind: 'lan', family: 'ipv4', rttMs: 6 } }}
        thisDeviceMeasure={{
          available: true,
          result: {
            measuredAt: Date.now(),
            samples: 5,
            current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 7, maxMs: 12, error: null },
            tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
          },
        }}
      />,
    );

    const phoneBand = screen.getByTestId('this-device-route-phone');
    expect(phoneBand.textContent).toContain('局域网直连');
    expect(phoneBand.textContent).toContain('7 ms');
    expect(phoneBand.textContent).toContain('214 ms');
    expect(phoneBand.className).not.toContain('border-t');
    // ReachCard is absent (no domain/switch).
    expect(screen.queryByText(host)).toBeNull();
  });

  it('measuring state: shows 正在测速… while running and replaces it with timings once finished', async () => {
    setPageViaBoth('direct');
    let resolveMeasure!: (value: RawMeasureAnswer) => void;
    installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv4', path_scope: 'local', rtt_ms: 6 },
      measure: () => new Promise((resolve) => { resolveMeasure = resolve; }),
    });

    mountDevices('owner');

    const phoneBand = await screen.findByTestId('this-device-route-phone');
    await waitFor(() => {
      expect(phoneBand.textContent).toContain('6 ms');
      expect(phoneBand.textContent).toContain('正在测速…');
    });

    await act(async () => {
      resolveMeasure({
        basis: 'warm-https-health',
        measuredAt: Date.now(),
        samples: 5,
        current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 7, maxMs: 12, error: null },
        tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
      });
    });

    await waitFor(() => {
      expect(phoneBand.textContent).not.toContain('正在测速…');
      expect(phoneBand.textContent).toContain('7 ms');
      expect(phoneBand.textContent).toContain('214 ms');
    });
  });

  it('measurement failure: shows polite status notice (not assertive alert) and allows manual retry', async () => {
    setPageViaBoth('direct');
    let attempt = 0;
    const { measureSpy } = installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv4', path_scope: 'local', rtt_ms: 6 },
      measure: async () => {
        attempt += 1;
        if (attempt === 1) throw new Error('boom');
        return {
          basis: 'warm-https-health',
          measuredAt: Date.now(),
          samples: 5,
          current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 8, maxMs: 14, error: null },
          tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 205, maxMs: 250, error: null },
        };
      },
    });

    mountDevices('owner');

    const phoneBand = await screen.findByTestId('this-device-route-phone');
    await waitFor(() => {
      expect(within(phoneBand).getByRole('status').textContent).toContain('这次测速没有结果，可以再测一次。');
    });
    expect(within(phoneBand).queryByRole('alert')).toBeNull();
    expect(measureSpy).toHaveBeenCalledTimes(1);

    fireEvent.click(within(phoneBand).getByRole('button', { name: '测速' }));
    await waitFor(() => {
      expect(phoneBand.textContent).toContain('8 ms');
      expect(phoneBand.textContent).toContain('205 ms');
      expect(within(phoneBand).queryByRole('status')).toBeNull();
    });
    expect(measureSpy).toHaveBeenCalledTimes(2);
  });

  it('one-route-failed & partial samples (3 of 5) & busy error: failed leg shows 没能测 + empty bar track while good leg keeps its own bar', async () => {
    const reach: Reach = { state: 'on', host, account, tunnel: 'up', ms: 258, direct: true };
    const { rerender } = render(
      <DevicesPageView
        reach={reach}
        devices={[macbook, iphone]}
        thisDeviceRoute={{ using: { kind: 'lan', family: 'ipv4', rttMs: 6 } }}
        thisDeviceMeasure={{
          available: true,
          result: {
            measuredAt: Date.now(),
            samples: 5,
            current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 3, medianMs: 9, maxMs: 18, error: null },
            tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 0, medianMs: null, maxMs: null, error: 'timeout' },
          },
        }}
      />,
    );
    const phoneBand = screen.getByTestId('this-device-route-phone');
    expect(phoneBand.textContent).toContain('9 ms');
    expect(phoneBand.textContent).toContain('中位 9 ms · 最慢 18 ms（5 次中 3 次完成）');
    expect(phoneBand.textContent).toContain('没能测');
    expect(phoneBand.textContent).toContain('没有完成：超时');
    // Two bar tracks: good leg filled on its own scale (100%), failed leg has an empty track.
    const tracks = phoneBand.querySelectorAll('.bg-field');
    expect(tracks).toHaveLength(2);
    expect(tracks[0].querySelector('span')?.getAttribute('style')).toContain('width: 100%');
    expect(tracks[1].querySelector('span')).toBeNull();

    // Reverse: direct leg failed, tunnel leg OK; busy error notice.
    rerender(
      <DevicesPageView
        reach={reach}
        devices={[macbook, iphone]}
        thisDeviceRoute={{ using: { kind: 'lan', family: 'ipv4', rttMs: 6 } }}
        thisDeviceMeasure={{
          available: true,
          error: 'busy',
          result: {
            measuredAt: Date.now(),
            samples: 5,
            current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 0, medianMs: null, maxMs: null, error: 'failed' },
            tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 210, maxMs: 260, error: null },
          },
        }}
      />,
    );
    expect(phoneBand.textContent).toContain('没能测');
    expect(phoneBand.textContent).toContain('没有完成：连接失败');
    expect(phoneBand.textContent).toContain('210 ms');
    expect(within(phoneBand).getByRole('status').textContent).toContain('另一次测速还在进行，请稍后再试。');
    const tracksAfter = phoneBand.querySelectorAll('.bg-field');
    expect(tracksAfter).toHaveLength(2);
    expect(tracksAfter[0].querySelector('span')).toBeNull();
    expect(tracksAfter[1].querySelector('span')?.getAttribute('style')).toContain('width: 100%');

    // English copy for Couldn't measure.
    await i18n.changeLanguage('en');
    rerender(
      <DevicesPageView
        reach={reach}
        devices={[macbook, iphone]}
        thisDeviceRoute={{ using: { kind: 'lan', family: 'ipv4', rttMs: 6 } }}
        thisDeviceMeasure={{
          available: true,
          result: {
            measuredAt: Date.now(),
            samples: 5,
            current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 7, maxMs: 12, error: null },
            tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 0, medianMs: null, maxMs: null, error: 'timeout' },
          },
        }}
      />,
    );
    expect(phoneBand.textContent).toContain("Couldn't measure");
  });

  it('unmount during measurement: ignores late resolution cleanly with zero console errors', async () => {
    setPageViaBoth('direct');
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    let resolveMeasure!: (value: RawMeasureAnswer) => void;
    const { measureSpy } = installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv4', path_scope: 'local', rtt_ms: 6 },
      measure: () => new Promise((resolve) => { resolveMeasure = resolve; }),
    });

    const view = mountDevices('owner');
    await screen.findByTestId('this-device-route-phone');
    await waitFor(() => expect(measureSpy).toHaveBeenCalledTimes(1));

    view.unmount();

    await act(async () => {
      resolveMeasure({
        basis: 'warm-https-health',
        measuredAt: Date.now(),
        samples: 5,
        current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 7, maxMs: 12, error: null },
        tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
      });
      await Promise.resolve();
    });
    expect(measureSpy).toHaveBeenCalledTimes(1);
    expect(errorSpy).not.toHaveBeenCalled();
  });

  it('no polling and one measurement in flight: fake timers prove exactly one auto-measurement per mount and ↻ guards re-entry', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'setTimeout', 'clearTimeout', 'Date'], now: Date.UTC(2026, 11, 14, 11, 0, 0) });
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    setPageViaBoth('direct');

    let pendingResolve: ((value: RawMeasureAnswer) => void) | null = null;
    let calls = 0;
    const { measureSpy } = installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv4', path_scope: 'local', rtt_ms: 6 },
      measure: () => {
        calls += 1;
        if (calls === 1) {
          return Promise.resolve({
            basis: 'warm-https-health',
            measuredAt: Date.now(),
            samples: 5,
            current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 7, maxMs: 12, error: null },
            tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
          });
        }
        return new Promise((resolve) => { pendingResolve = resolve; });
      },
    });

    mountDevices('owner');
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(measureSpy).toHaveBeenCalledTimes(1);

    // Advance 10 minutes across repeated 5s native path re-reads and 30s page refreshes: NEVER polled.
    for (let i = 0; i < 20; i += 1) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });
    }
    expect(measureSpy).toHaveBeenCalledTimes(1);

    // Manual ↻ triggers one new measurement; a second click while in flight is ignored.
    const desktopBand = screen.getByTestId('this-device-route-desktop');
    const phoneBand = screen.getByTestId('this-device-route-phone');
    const desktopRefresh = within(desktopBand).getByRole('button', { name: '测速' });
    const phoneRefresh = within(phoneBand).getByRole('button', { name: '测速' });
    fireEvent.click(desktopRefresh);
    fireEvent.click(phoneRefresh);
    expect(measureSpy).toHaveBeenCalledTimes(2);

    await act(async () => {
      pendingResolve?.({
        basis: 'warm-https-health',
        measuredAt: Date.now(),
        samples: 5,
        current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 5, maxMs: 9, error: null },
        tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 198, maxMs: 240, error: null },
      });
      await Promise.resolve();
    });
    expect(screen.getByTestId('this-device-route-phone').textContent).toContain('5 ms');
  });

  it('ignores mismatched current timings when the live route changes while keeping the tunnel leg and re-measure action', () => {
    const reach: Reach = { state: 'on', host, account, tunnel: 'up', ms: 258, direct: true };
    const staleLanMeasurement: DirectMeasurement = {
      measuredAt: Date.now(),
      samples: 5,
      current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 7, maxMs: 12, error: null },
      tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
    };

    // Route switched from LAN IPv4 (7 ms measured) to Relay (85 ms live RTT): stale LAN timing must
    // not appear, but the tunnel leg and ↻ re-measure action stay intact.
    const { rerender } = render(
      <DevicesPageView
        reach={reach}
        devices={[macbook, iphone]}
        detail="iphone"
        thisDeviceRoute={{ using: { kind: 'relay', rttMs: 85 } }}
        thisDeviceMeasure={{ available: true, result: staleLanMeasurement }}
      />,
    );
    const phoneBand = screen.getByTestId('this-device-route-phone');
    expect(phoneBand.textContent).toContain('中继');
    expect(phoneBand.textContent).toContain('85 ms');
    expect(phoneBand.textContent).not.toContain('7 ms');
    expect(phoneBand.textContent).not.toContain('中位 7 ms');
    expect(phoneBand.textContent).not.toContain('没能测');
    // Tunnel leg + timestamp + ↻ stay visible, without a misleading one-sided comparison bar.
    expect(phoneBand.textContent).toContain('214 ms');
    expect(phoneBand.textContent).toContain('中位 214 ms · 最慢 268 ms');
    expect(within(phoneBand).getByRole('button', { name: '测速', hidden: true })).toBeTruthy();
    expect(phoneBand.querySelector('div.bg-field')).toBeNull();
    // Self-device detail also falls back to Relay's live 85 ms, not stale 7 ms.
    expect(screen.getByRole('dialog').textContent).toContain('中继 · 85 ms');
    expect(screen.getByRole('dialog').textContent).not.toContain('7 ms');

    // Same when switching to Punched IPv6 (38 ms live RTT): stale LAN IPv4 measurement is rejected.
    rerender(
      <DevicesPageView
        reach={reach}
        devices={[macbook, iphone]}
        detail="iphone"
        thisDeviceRoute={{ using: { kind: 'punched', family: 'ipv6', rttMs: 38 } }}
        thisDeviceMeasure={{ available: true, result: staleLanMeasurement }}
      />,
    );
    expect(phoneBand.textContent).toContain('打洞直连');
    expect(phoneBand.textContent).toContain('38 ms');
    expect(phoneBand.textContent).not.toContain('7 ms');
    expect(phoneBand.textContent).toContain('214 ms');
    expect(screen.getByRole('dialog').textContent).toContain('打洞直连 · IPv6 · 38 ms');
  });

  it('skeleton never stays permanent: falls back to plain layout once both answers settle with null route, after 3 s timeout, and never renders for reach != on', async () => {
    // (1) Both answers settle with deviceUsing() === null (pageVia 'direct', App path null): plain layout, no skeleton.
    setPageViaBoth('direct');
    installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: null, path_scope: null, rtt_ms: null },
    });
    const first = mountDevices('owner');
    await waitFor(() => {
      expect(document.body.textContent).toContain('258 ms');
      expect(document.body.textContent).toContain('直连已开启');
      expect(screen.queryByTestId('this-device-route-skeleton-phone')).toBeNull();
      expect(screen.queryByTestId('this-device-route-phone')).toBeNull();
    });
    first.unmount();

    // (2) Standalone / reach != on (member without ReachCard, or reach paused): NEVER renders a lone skeleton card.
    setPageViaBoth(null);
    installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv4', path_scope: 'local', rtt_ms: 6 },
    });
    const memberMount = mountDevices('member');
    await waitFor(() => {
      expect(document.body.textContent).toContain('我的设备');
    });
    expect(screen.queryByTestId('this-device-route-skeleton-phone')).toBeNull();
    expect(screen.queryByTestId('this-device-route-skeleton-desktop')).toBeNull();
    memberMount.unmount();

    vi.spyOn(devicesApi, 'status').mockResolvedValue(pairedStatus({ running: false }) as never);
    const pausedMount = mountDevices('owner');
    await waitFor(() => {
      expect(document.body.textContent).toContain('已关闭');
    });
    expect(screen.queryByTestId('this-device-route-skeleton-phone')).toBeNull();
    pausedMount.unmount();

    // (3) Stream never reports pageVia (stays null): skeleton holds shape for up to 3 s, then falls back to plain layout.
    vi.spyOn(devicesApi, 'status').mockResolvedValue(pairedStatus() as never);
    vi.useFakeTimers();
    setPageViaBoth(null);
    installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv4', path_scope: 'local', rtt_ms: 6 },
    });
    mountDevices('owner');
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByTestId('this-device-route-skeleton-phone')).toBeTruthy();
    expect(document.body.textContent).not.toContain('258 ms');

    await act(async () => {
      await vi.advanceTimersByTimeAsync(3_000);
    });
    expect(screen.queryByTestId('this-device-route-skeleton-phone')).toBeNull();
    expect(document.body.textContent).toContain('258 ms');
    expect(document.body.textContent).toContain('直连已开启');
  });

  it('maps null tunnel leg, null current leg, and failed unscoped current leg to 「没能测」 with empty bar track while keeping the other leg', () => {
    const reach: Reach = { state: 'on', host, account, tunnel: 'up', ms: 258, direct: true };

    // (a) result.tunnel === null: tunnel shows 「没能测」 + empty track, LAN keeps 7 ms + filled bar.
    const { rerender } = render(
      <DevicesPageView
        reach={reach}
        devices={[macbook, iphone]}
        thisDeviceRoute={{ using: { kind: 'lan', family: 'ipv4', rttMs: 6 } }}
        thisDeviceMeasure={{
          available: true,
          result: {
            measuredAt: Date.now(),
            samples: 5,
            current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 7, maxMs: 12, error: null },
            tunnel: null,
          },
        }}
      />,
    );
    const phoneBand = screen.getByTestId('this-device-route-phone');
    expect(phoneBand.textContent).toContain('7 ms');
    expect(phoneBand.textContent).toContain('没能测');
    expect(phoneBand.textContent).toContain('没有完成：连接失败');
    const tracksA = phoneBand.querySelectorAll('div.bg-field');
    expect(tracksA).toHaveLength(2);
    expect(tracksA[0]?.querySelector('span')?.getAttribute('style')).toContain('width: 100%');
    expect(tracksA[1]?.querySelector('span')).toBeNull();

    // (b) result.current === null on live LAN route: LAN shows 「没能测」 + empty track, tunnel keeps 214 ms + filled bar + ↻.
    rerender(
      <DevicesPageView
        reach={reach}
        devices={[macbook, iphone]}
        thisDeviceRoute={{ using: { kind: 'lan', family: 'ipv4', rttMs: 6 } }}
        thisDeviceMeasure={{
          available: true,
          result: {
            measuredAt: Date.now(),
            samples: 5,
            current: null,
            tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
          },
        }}
      />,
    );
    expect(phoneBand.textContent).toContain('没能测');
    expect(phoneBand.textContent).toContain('214 ms');
    expect(within(phoneBand).getByRole('button', { name: '测速', hidden: true })).toBeTruthy();
    const tracksB = phoneBand.querySelectorAll('div.bg-field');
    expect(tracksB).toHaveLength(2);
    expect(tracksB[0]?.querySelector('span')).toBeNull();
    expect(tracksB[1]?.querySelector('span')?.getAttribute('style')).toContain('width: 100%');

    // (c) Failed current leg with scope: null still matches LAN IPv4 -> shows 「没能测」 + 「没有完成：超时」, tunnel keeps 214 ms + filled bar.
    rerender(
      <DevicesPageView
        reach={reach}
        devices={[macbook, iphone]}
        thisDeviceRoute={{ using: { kind: 'lan', family: 'ipv4', rttMs: 6 } }}
        thisDeviceMeasure={{
          available: true,
          result: {
            measuredAt: Date.now(),
            samples: 5,
            current: { kind: 'ipv4', scope: null, relayRegion: null, ok: 0, medianMs: null, maxMs: null, error: 'timeout' },
            tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
          },
        }}
      />,
    );
    expect(phoneBand.textContent).toContain('没能测');
    expect(phoneBand.textContent).toContain('没有完成：超时');
    expect(phoneBand.textContent).toContain('214 ms');
    const tracksC = phoneBand.querySelectorAll('div.bg-field');
    expect(tracksC).toHaveLength(2);
    expect(tracksC[0]?.querySelector('span')).toBeNull();
    expect(tracksC[1]?.querySelector('span')?.getAttribute('style')).toContain('width: 100%');
  });

  it('omits the app-direct-page-tunnel note when the App has not yet reported an rttMs', () => {
    const reach: Reach = { state: 'on', host, account, tunnel: 'up', ms: 258, direct: true };
    const { rerender } = render(
      <DevicesPageView
        reach={reach}
        devices={[macbook, iphone]}
        thisDeviceRoute={{
          using: { kind: 'tunnel', relayUp: false },
          appDirect: { kind: 'lan', family: 'ipv4', rttMs: null },
        }}
        thisDeviceMeasure={{ available: true }}
      />,
    );
    const phoneBand = screen.getByTestId('this-device-route-phone');
    expect(phoneBand.textContent).toContain('Cloudflare 隧道');
    expect(phoneBand.textContent).not.toContain('App 已连上');

    rerender(
      <DevicesPageView
        reach={reach}
        devices={[macbook, iphone]}
        thisDeviceRoute={{
          using: { kind: 'tunnel', relayUp: true },
          appDirect: { kind: 'relay', rttMs: null },
        }}
        thisDeviceMeasure={{ available: true }}
      />,
    );
    expect(phoneBand.textContent).not.toContain('App 已连上');
  });
});
