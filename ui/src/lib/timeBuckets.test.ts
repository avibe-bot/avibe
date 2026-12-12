import { describe, expect, it } from 'vitest';

import { localDayKey, relativeTimeBucket } from './timeBuckets';

describe('localDayKey', () => {
  it('stays constant within the same local calendar day and flips across local midnight', () => {
    const morning = new Date(2026, 11, 11, 8, 15, 0).getTime();
    const lateNight = new Date(2026, 11, 11, 23, 59, 59).getTime();
    const nextMidnight = new Date(2026, 11, 12, 0, 0, 0).getTime();

    expect(localDayKey(morning)).toBe(localDayKey(lateNight));
    expect(localDayKey(nextMidnight)).not.toBe(localDayKey(lateNight));
  });
});

describe('relativeTimeBucket', () => {
  const base = Date.UTC(2026, 11, 12, 12, 0, 0);
  const ago = (ms: number) => new Date(base - ms).toISOString();

  it('returns empty string for missing or unparseable timestamps', () => {
    expect(relativeTimeBucket(null, base)).toBe('');
    expect(relativeTimeBucket(undefined, base)).toBe('');
    expect(relativeTimeBucket('', base)).toBe('');
    expect(relativeTimeBucket('not-a-date', base)).toBe('');
  });

  it('matches relative-time rounding boundaries across seconds, minutes, hours, days, and >7d', () => {
    const sec = 1000;
    const min = 60 * sec;
    const hour = 60 * min;
    const day = 24 * hour;

    expect(relativeTimeBucket(ago(0), base)).toBe('now');
    expect(relativeTimeBucket(ago(59 * sec), base)).toBe('now');
    expect(relativeTimeBucket(ago(60 * sec), base)).toBe('m:1');
    expect(relativeTimeBucket(ago(89 * sec), base)).toBe('m:1');
    expect(relativeTimeBucket(ago(90 * sec), base)).toBe('m:2');
    expect(relativeTimeBucket(ago(59 * min), base)).toBe('m:59');
    expect(relativeTimeBucket(ago(60 * min), base)).toBe('h:1');
    expect(relativeTimeBucket(ago(23 * hour), base)).toBe('h:23');
    expect(relativeTimeBucket(ago(24 * hour), base)).toBe('d:1');
    expect(relativeTimeBucket(ago(6 * day), base)).toBe('d:6');
    expect(relativeTimeBucket(ago(7 * day), base)).toBe('d:7');
    expect(relativeTimeBucket(ago(8 * day), base)).toBe('old');
  });
});
