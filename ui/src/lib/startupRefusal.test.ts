import { createInstance } from 'i18next';
import { describe, expect, it } from 'vitest';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import {
  formatRequiredDiskSpaceGb,
  formatStartupRefusalMessage,
  isInsufficientDiskSpaceRefusal,
} from './startupRefusal';

const makeT = (lng: 'en' | 'zh') => {
  const i18n = createInstance();
  void i18n.init({
    lng,
    resources: {
      en: { translation: en },
      zh: { translation: zh },
    },
    interpolation: { escapeValue: false },
    initImmediate: false,
  });
  return i18n.t.bind(i18n);
};

describe('formatRequiredDiskSpaceGb', () => {
  it.each([
    [2_100_000_001, '2.2 GB'],
    [100_000_000, '0.1 GB'],
    [1, '0.1 GB'],
    [2_000_000_000, '2.0 GB'],
    [2_100_000_000, '2.1 GB'],
    [100_000_001, '0.2 GB'],
  ])('rounds %d bytes up to decimal %s', (bytes, expected) => {
    expect(formatRequiredDiskSpaceGb(bytes)).toBe(expected);
  });
});

describe('formatStartupRefusalMessage', () => {
  const baseRefusal = {
    kind: 'insufficient_disk_space' as const,
    need_bytes: 2_100_000_001,
    path: '/Volumes/Data/Avibe/state',
    nothing_changed: true,
  };

  it('formats the exact English sentence when nothing_changed is true', () => {
    const t = makeT('en');
    expect(formatStartupRefusalMessage({ state: 'stopped', startup_refusal: baseRefusal }, t)).toBe(
      "Not enough free disk space, so Avibe didn't start; nothing was changed. Free at least 2.2 GB on the disk that holds /Volumes/Data/Avibe/state, then choose Start.",
    );
  });

  it('drops only the nothing-was-changed clause in English when nothing_changed is false', () => {
    const t = makeT('en');
    expect(
      formatStartupRefusalMessage(
        { state: 'stopped', startup_refusal: { ...baseRefusal, nothing_changed: false } },
        t,
      ),
    ).toBe(
      "Not enough free disk space, so Avibe didn't start. Free at least 2.2 GB on the disk that holds /Volumes/Data/Avibe/state, then choose Start.",
    );
  });

  it('formats the exact Chinese sentence when nothing_changed is true', () => {
    const t = makeT('zh');
    expect(formatStartupRefusalMessage({ state: 'stopped', startup_refusal: baseRefusal }, t)).toBe(
      '磁盘空间不够，Avibe 没有启动，数据没有改动。请在 /Volumes/Data/Avibe/state 所在的磁盘上腾出至少 2.2 GB，然后点「启动」。',
    );
  });

  it('drops only the nothing-was-changed clause in Chinese when nothing_changed is false', () => {
    const t = makeT('zh');
    expect(
      formatStartupRefusalMessage(
        { state: 'stopped', startup_refusal: { ...baseRefusal, nothing_changed: false } },
        t,
      ),
    ).toBe(
      '磁盘空间不够，Avibe 没有启动。请在 /Volumes/Data/Avibe/state 所在的磁盘上腾出至少 2.2 GB，然后点「启动」。',
    );
  });

  it('returns null when startup_refusal is absent or the service is running', () => {
    const t = makeT('en');
    expect(formatStartupRefusalMessage({ state: 'stopped' }, t)).toBeNull();
    expect(formatStartupRefusalMessage({ state: 'stopped', startup_refusal: null }, t)).toBeNull();
    expect(formatStartupRefusalMessage({ state: 'running', startup_refusal: baseRefusal }, t)).toBeNull();
    expect(
      isInsufficientDiskSpaceRefusal({ kind: 'other', need_bytes: 100, path: '/tmp', nothing_changed: true }),
    ).toBe(false);
  });
});
