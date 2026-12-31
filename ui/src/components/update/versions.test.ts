import { describe, expect, it } from 'vitest';
import { compareVersions, formatVersion, installRunning, keepCheckedOffer, layerBeatsAppOffer, releaseTag } from './versions';
import type { UpdateSnapshot } from './types';

describe('compareVersions', () => {
  it('orders the PEP 440 forms a Runtime reports', () => {
    const ordered = ['3.2.8.dev1', '3.2.8a1', '3.2.8b2', '3.2.8rc1', '3.2.8rc10', '3.2.8', '3.2.8.post1', '3.2.9'];
    for (let index = 1; index < ordered.length; index += 1) {
      expect(compareVersions(ordered[index - 1], ordered[index])).toBeLessThan(0);
    }
    expect(compareVersions('3.2', '3.2.0')).toBe(0);
    expect(compareVersions('3.2.8-rc.1', '3.2.8rc1')).toBe(0);
    expect(compareVersions('3.3.0rc11.post7305', '3.3.0rc12')).toBeLessThan(0);
    expect(compareVersions('3.3.0rc11.post7305', '3.3.0')).toBeLessThan(0);
    expect(compareVersions('3.3.0rc11.post7305', '3.3.0rc11')).toBeGreaterThan(0);
  });
});

describe('program layer version helpers', () => {
  it('formats .post layer versions with a middle dot and leaves other versions unchanged', () => {
    expect(formatVersion('3.3.0rc11.post7305')).toBe('3.3.0rc11 · 7305');
    expect(formatVersion('3.3.0-rc.11.post7305')).toBe('3.3.0rc11 · 7305');
    expect(formatVersion('3.3.0.post42')).toBe('3.3.0 · 42');
    expect(formatVersion('3.3.0rc11')).toBe('3.3.0rc11');
    expect(formatVersion('3.3.0')).toBe('3.3.0');
    expect(formatVersion('3.0.1.dev33+g1df6865a1.d20260608')).toBe('3.0.1.dev33+g1df6865a1.d20260608');
    // Idempotent when already formatted.
    expect(formatVersion('3.3.0rc11 · 7305')).toBe('3.3.0rc11 · 7305');
  });

  it('builds GitHub release tags for pre-releases and stable releases', () => {
    expect(releaseTag('3.3.0rc11')).toBe('gh-v3.3.0rc11');
    expect(releaseTag('3.3.0-rc.11')).toBe('gh-v3.3.0rc11');
    expect(releaseTag('3.3.0')).toBe('v3.3.0');
  });

  it('lets a ready layer beat no app offer or an older/equal app offer, while a newer app wins', () => {
    expect(layerBeatsAppOffer('3.3.0rc11.post7305', null)).toBe(true);
    expect(layerBeatsAppOffer('3.3.0rc11.post7305', '3.3.0rc11')).toBe(true);
    expect(layerBeatsAppOffer('3.3.0rc11.post7305', '3.3.0rc11.post7305')).toBe(true);
    expect(layerBeatsAppOffer('3.3.0rc11.post7305', '3.3.0rc12')).toBe(false);
    expect(layerBeatsAppOffer('3.3.0rc11.post7305', '3.3.0')).toBe(false);
    expect(layerBeatsAppOffer(null, '3.3.0rc12')).toBe(false);
  });

  it('treats program_layer.change === changing as a running install', () => {
    const base: UpdateSnapshot = { current: '3.3.0rc11', latest: null, has_update: false, error: null, managed_by: 'desktop' };
    expect(installRunning({
      ...base,
      program_layer: { active: null, sealed_version: '3.3.0rc11', ready: null, back: null, left: null, change: 'changing' },
    })).toBe(true);
    expect(installRunning({
      ...base,
      program_layer: { active: null, sealed_version: '3.3.0rc11', ready: null, back: null, left: null, change: 'failed' },
    })).toBe(false);
    expect(installRunning({
      ...base,
      program_layer: { active: null, sealed_version: '3.3.0rc11', ready: null, back: null, left: null, change: null },
    })).toBe(false);
  });
});

describe('keepCheckedOffer', () => {
  const read = (patch: Partial<UpdateSnapshot>): UpdateSnapshot => ({
    current: '3.2.7', latest: '3.2.7', has_update: false, error: null, prereleases: true, ...patch,
  });
  const checked = read({ latest: '3.2.8rc1', has_update: true });

  it.each([
    ['an unprompted read without an offer', read({}), '3.2.8rc1'],
    ['an older announced offer', read({ latest: '3.2.7.post1', has_update: true }), '3.2.8rc1'],
    ['a newer announced offer', read({ latest: '3.2.9', has_update: true }), '3.2.9'],
    ['another running version', read({ current: '3.2.8rc1', latest: '3.2.8rc1' }), '3.2.8rc1'],
    ['another channel', read({ prereleases: false }), '3.2.7'],
  ])('over %s offers %s', (_case, unprompted, latest) => {
    expect(keepCheckedOffer(unprompted, checked).latest).toBe(latest);
  });

  it('keeps nothing once the running version changes', () => {
    expect(keepCheckedOffer(read({ current: '3.2.8rc1', latest: '3.2.8rc1' }), checked).has_update).toBe(false);
  });
});
