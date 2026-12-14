import { describe, expect, it } from 'vitest';

import i18n from '../i18n';
import { appDirectWhileOnTunnel, deviceUsingText, directCertificateDate, type DeviceUsing } from './remoteAccessDirect';

// ui/design: settings/devices-connection/app*
describe('deviceUsingText', () => {
  const text = async (lang: 'zh' | 'en', using: DeviceUsing) => {
    await i18n.changeLanguage(lang);
    return deviceUsingText(i18n.t, using);
  };

  it("writes Product's words, with the family and the measured round trip", async () => {
    expect(await text('zh', { kind: 'tunnel', relayUp: false })).toBe('本设备：Cloudflare 隧道');
    expect(await text('zh', { kind: 'tunnel', relayUp: true })).toBe('本设备：Cloudflare 隧道（中继可用，但更慢）');
    expect(await text('zh', { kind: 'relay', rttMs: null })).toBe('本设备：中继');
    expect(await text('zh', { kind: 'relay', rttMs: 140 })).toBe('本设备：中继 · 140 ms');
    expect(await text('zh', { kind: 'punched', family: 'ipv6', rttMs: 85 })).toBe('本设备：打洞直连 · IPv6 · 85 ms');
    expect(await text('zh', { kind: 'lan', family: 'ipv4', rttMs: null })).toBe('本设备：局域网直连 · IPv4');
    expect(await text('zh', { kind: 'direct', family: 'ipv6', rttMs: null })).toBe('本设备：直连 · IPv6');
  });

  it('follows the same pattern in English', async () => {
    expect(await text('en', { kind: 'tunnel', relayUp: true }))
      .toBe('This device: Cloudflare tunnel (relay available, but slower)');
    expect(await text('en', { kind: 'punched', family: 'ipv4', rttMs: 85 }))
      .toBe('This device: Direct (hole punching) · IPv4 · 85 ms');
    expect(await text('en', { kind: 'lan', family: 'ipv6', rttMs: 2 })).toBe('This device: Direct (local network) · IPv6 · 2 ms');
    await i18n.changeLanguage('zh');
  });
});

describe('appDirectWhileOnTunnel', () => {
  it('returns the live App direct/relay path only when the page is still on tunnel while App prefers direct', () => {
    expect(appDirectWhileOnTunnel(
      { preferred: 'direct', path: 'ipv4', scope: 'local', rttMs: 6, lastConnection: null },
      'other',
      true,
    )).toEqual({ kind: 'lan', family: 'ipv4', rttMs: 6 });
    expect(appDirectWhileOnTunnel(
      { preferred: 'direct', path: 'ipv6', scope: 'global', rttMs: 38, lastConnection: null },
      'other',
      true,
    )).toEqual({ kind: 'punched', family: 'ipv6', rttMs: 38 });
    expect(appDirectWhileOnTunnel(
      { preferred: 'direct', path: 'relay', scope: null, rttMs: 85, lastConnection: null },
      'other',
      true,
    )).toEqual({ kind: 'relay', rttMs: 85 });
    expect(appDirectWhileOnTunnel(
      { preferred: 'direct', path: 'ipv4', scope: 'local', rttMs: 6, lastConnection: null },
      'direct',
      true,
    )).toBeNull();
    expect(appDirectWhileOnTunnel(
      { preferred: 'tunnel', path: 'ipv4', scope: 'local', rttMs: 6, lastConnection: null },
      'other',
      true,
    )).toBeNull();
    expect(appDirectWhileOnTunnel(
      { preferred: 'direct', path: 'ipv4', scope: 'local', rttMs: 6, lastConnection: null },
      'other',
      false,
    )).toBeNull();
  });
});

// ui/design: settings/devices-connection/diagnostics-direct*
describe('direct details', () => {
  it('shows a certificate date only while the certificate is valid', () => {
    const now = Date.parse('2026-11-22T00:00:00Z');
    expect(directCertificateDate('2027-02-14T00:00:00Z', now)?.toISOString()).toBe('2027-02-14T00:00:00.000Z');
    expect(directCertificateDate('2026-11-01T00:00:00Z', now)).toBeNull();
    expect(directCertificateDate('not a date', now)).toBeNull();
    expect(directCertificateDate(null, now)).toBeNull();
  });

});
