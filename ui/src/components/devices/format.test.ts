import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { timeParts } from './format';

describe('device timestamp day labels', () => {
  beforeEach(() => vi.stubEnv('TZ', 'America/New_York'));
  afterEach(() => vi.unstubAllEnvs());

  it('labels early timestamps from a 25-hour day as yesterday', () => {
    const now = Date.parse('2026-11-02T12:00:00-05:00');

    expect(timeParts('2026-11-01T00:30:00-04:00', 'en-US', now)?.day).toBe('yesterday');
  });

  it('keeps the day before a 23-hour day out of yesterday', () => {
    const now = Date.parse('2026-03-09T12:00:00-04:00');

    expect(timeParts('2026-03-07T23:30:00-05:00', 'en-US', now)?.day).toBe('other');
  });
});
