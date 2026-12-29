import type { TFunction } from 'i18next';

import type { TranslationKey } from '../i18n/types';
import type { LiveStreamVia } from './liveStreamVia';
import type { NativeDirectPathKind, NativeDirectPathSnapshot } from './native';
import type { MeasureLeg } from './nativeDirectMeasure';

/** What this device's page is using, in the four agreed names. */
export type DeviceUsing =
  | { kind: 'tunnel'; relayUp: boolean }
  | { kind: 'relay'; rttMs: number | null }
  | { kind: 'lan' | 'punched' | 'direct'; family: 'ipv4' | 'ipv6'; rttMs: number | null };

/** A live direct or relay path reported by the App itself. */
export type DeviceDirectPath = Exclude<DeviceUsing, { kind: 'tunnel' }>;

function snapshotDirectPath(snapshot: NativeDirectPathSnapshot): DeviceDirectPath | null {
  if (snapshot.path === 'relay') return { kind: 'relay', rttMs: snapshot.rttMs };
  if (snapshot.path === 'ipv4' || snapshot.path === 'ipv6') {
    const kind = snapshot.scope === 'local' ? 'lan' : snapshot.scope === 'global' ? 'punched' : 'direct';
    return { kind, family: snapshot.path, rttMs: snapshot.rttMs };
  }
  return null;
}

/**
 * In the App: what this page is using. Whether it is on the direct ingress
 * comes from the instance, for its live stream and its latest request
 * together (`pageVia`: `direct` only when both are); which kind of
 * direct path from the App (`direct.status()`): the relay, or an IPv4 or IPv6
 * address, on a local network (`lan`) or not (`punched`), or `direct` when
 * the App does not say. A relayed path is never called direct. Null in a
 * browser, before the page has been told, when the page is direct but the App
 * names no path for it, and unless the App keeps its path current
 * (`appReportsPath`, `direct` version 3; an older App's path can be stale).
 */
export function deviceUsing(
  snapshot: NativeDirectPathSnapshot | null,
  pageVia: LiveStreamVia,
  appReportsPath: boolean,
): DeviceUsing | null {
  if (!appReportsPath || !snapshot || pageVia === null) return null;
  if (pageVia === 'other') {
    return { kind: 'tunnel', relayUp: snapshot.preferred === 'direct' && snapshot.path === 'relay' };
  }
  return snapshotDirectPath(snapshot);
}

/**
 * When this page's own requests/stream are still going over the Cloudflare tunnel
 * (`pageVia === 'other'`) even though the App itself already has a live direct or
 * relay path (`preferred === 'direct'`), returns that App path so the Devices card
 * can say so plainly. Null otherwise.
 */
export function appDirectWhileOnTunnel(
  snapshot: NativeDirectPathSnapshot | null,
  pageVia: LiveStreamVia,
  appReportsPath: boolean,
): DeviceDirectPath | null {
  if (!appReportsPath || !snapshot || pageVia !== 'other' || snapshot.preferred !== 'direct') return null;
  return snapshotDirectPath(snapshot);
}

/**
 * Whether a measured `direct.measure` leg matches the route currently shown in `using`
 * (kind, IP family, and local/global scope). Prevents a measurement taken on an earlier
 * path (e.g. LAN IPv4) from being displayed under a newer live route (e.g. Relay or IPv6).
 * A leg that did not succeed (`ok === 0`) or carries `scope: null` matches on kind + family
 * so a failed current-route probe still surfaces as 「没能测」.
 */
export function measureLegMatchesUsing(
  leg: MeasureLeg | null | undefined,
  using: DeviceUsing,
): boolean {
  if (!leg) return false;
  if (using.kind === 'tunnel') return leg.kind === 'tunnel';
  if (using.kind === 'relay') return leg.kind === 'relay';
  if (leg.kind !== using.family) return false;
  if (leg.ok === 0 || leg.scope === null) return true;
  if (using.kind === 'lan') return leg.scope === 'local';
  if (using.kind === 'punched') return leg.scope === 'global';
  return false;
}

const usingNameKeys = {
  relay: 'remoteAccess.direct.usingRelay',
  lan: 'remoteAccess.direct.usingLan',
  punched: 'remoteAccess.direct.usingPunched',
  direct: 'remoteAccess.direct.usingDirect',
} as const satisfies Record<string, TranslationKey>;

/**
 * The device line: 「本设备：」 and the path in use by name, then its
 * address family and its round trip when the App measured one.
 */
export function deviceUsingText(t: TFunction, using: DeviceUsing): string {
  let name: string;
  if (using.kind === 'tunnel') {
    name = t(using.relayUp ? 'remoteAccess.direct.usingTunnelRelayUp' : 'remoteAccess.direct.usingTunnel');
  } else {
    name = t(usingNameKeys[using.kind]);
    if ('family' in using) {
      const family = t(using.family === 'ipv4' ? 'remoteAccess.direct.familyIpv4' : 'remoteAccess.direct.familyIpv6');
      name = t('remoteAccess.direct.withDetail', { path: name, detail: family });
    }
    if (using.rttMs !== null) {
      const rtt = t('remoteAccess.direct.legMs', { ms: using.rttMs });
      name = t('remoteAccess.direct.withDetail', { path: name, detail: rtt });
    }
  }
  return t('remoteAccess.direct.using', { path: name });
}

/**
 * The tag beside the instance name: `direct` only while this page (its stream
 * and its latest request) is on the direct ingress and the App's path is an
 * IPv4 or IPv6 address (or Android's LAN-only transport), `relay` while it is
 * there through the relay, otherwise none.
 */
export function directTagKind(
  pageVia: LiveStreamVia,
  appPath: NativeDirectPathKind | null,
  appReportsPath: boolean,
  androidLanOnly: boolean,
): 'direct' | 'relay' | null {
  if (pageVia !== 'direct') return null;
  // Android has no relay. If it adds one, it must report its path like iOS.
  if (!appReportsPath) return androidLanOnly ? 'direct' : null;
  if (appPath === 'ipv4' || appPath === 'ipv6') return 'direct';
  return appPath === 'relay' ? 'relay' : null;
}

/** The direct certificate's expiry, while it is still valid: an expired one has no date worth showing. */
export function directCertificateDate(notAfter: string | null | undefined, now: number): Date | null {
  const date = notAfter ? new Date(notAfter) : null;
  return date && Number.isFinite(date.getTime()) && date.getTime() > now ? date : null;
}
