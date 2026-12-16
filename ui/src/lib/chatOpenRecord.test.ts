// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn(() => Promise.resolve(new Response('{}'))) }));
vi.mock('./apiFetch', () => ({ apiFetch }));

import type { OpenMeasure } from './chatOpenRecord';

// Each case gets a fresh module: the send budget is the page's, kept in module state.
let record: typeof import('./chatOpenRecord');

const settledAt = (over: Partial<OpenMeasure> = {}): OpenMeasure => ({
  fromBottom: 0,
  newestInView: true,
  pinned: true,
  rows: 50,
  hasOlder: true,
  historical: false,
  ...over,
});

const el = (sh = 9000, ch = 500) => ({ scrollHeight: sh, clientHeight: ch }) as HTMLElement;

describe('open record', () => {
  beforeEach(async () => {
    vi.resetModules();
    record = await import('./chatOpenRecord');
    vi.useFakeTimers();
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' });
    apiFetch.mockClear();
  });
  afterEach(() => {
    record.endOpenRecord();
    vi.useRealTimers();
  });

  it('says nothing about an open that settled at the bottom', async () => {
    record.beginOpenRecord('sesabc', () => settledAt());
    record.noteOpenWrite('open-pin', el(), 0, 8500);
    await vi.advanceTimersByTimeAsync(record.OPEN_QUIET_MS + 100);
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it('sends one line of numbers and names for an open that settled away with nobody asking', async () => {
    record.beginOpenRecord('sesabc', () => settledAt({ fromBottom: 3200, newestInView: false, pinned: false }));
    record.noteOpenFlag(true, 'open');
    record.noteOpenWrite('open-pin', el(), 0, 8500);
    record.noteOpenFlag(false, 'person-scroll');
    record.noteOpenResize(el(9000, 500));
    await vi.advanceTimersByTimeAsync(record.OPEN_QUIET_MS + 100);
    expect(apiFetch).toHaveBeenCalledTimes(1);
    const [path, init] = apiFetch.mock.calls[0] as unknown as [string, { method: string; body: string }];
    expect(path).toBe('/api/ui/chat-open');
    const body = JSON.parse(init.body);
    expect(body.sessionId).toBe('sesabc');
    expect(body.fromBottom).toBe(3200);
    expect(body.writes).toEqual([expect.objectContaining({ site: 'open-pin', from: 0, to: 8500, sh: 9000, ch: 500 })]);
    expect(body.flags.map((f: { reason: string }) => f.reason)).toEqual(['open', 'person-scroll']);
    // Numbers, booleans and names only: no text of any message.
    expect(JSON.stringify(body)).not.toMatch(/msg_|text|title/);
  });

  it('reports an open in which the page wrote while the transcript moved, even with the person scrolling', async () => {
    record.beginOpenRecord('sesabc', () => settledAt());
    record.noteOpenInput();
    record.noteOpenWrite('anchor-hold', el(), 5000, 5190, true);
    record.noteOpenWrite('anchor-hold', el(), 5190, 5191, false);
    await vi.advanceTimersByTimeAsync(record.OPEN_QUIET_MS + 100);
    expect(apiFetch).toHaveBeenCalledTimes(1);
    const body = JSON.parse((apiFetch.mock.calls[0] as unknown as [string, { body: string }])[1].body);
    expect(body.movingWrites).toBe(1);
  });

  it.each([
    ['the person gave input', () => record.noteOpenInput()],
    ['a jump was asked for', () => record.noteOpenDeliberate()],
  ])('is not an anomaly when %s', async (_name, act) => {
    record.beginOpenRecord('sesabc', () => settledAt({ fromBottom: 3200 }));
    act();
    await vi.advanceTimersByTimeAsync(record.OPEN_QUIET_MS + 100);
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it('keeps each list to its cap and counts what did not fit', async () => {
    record.beginOpenRecord('sesabc', () => settledAt({ fromBottom: 900 }));
    for (let i = 0; i < record.OPEN_RECORD_CAPS.writes + 5; i += 1) record.noteOpenWrite('restore-pin', el(), i, i + 1);
    await vi.advanceTimersByTimeAsync(record.OPEN_QUIET_MS + 100);
    const body = JSON.parse((apiFetch.mock.calls[0] as unknown as [string, { body: string }])[1].body);
    expect(body.writes).toHaveLength(record.OPEN_RECORD_CAPS.writes);
    expect(body.overflow.writes).toBe(5);
  });

  it('judges an open by distance and visibility of the newest row', () => {
    const quiet = { inputs: 0, deliberate: false };
    expect(record.isOpenAnomaly(quiet, settledAt({ fromBottom: record.OPEN_ANOMALY_PX }))).toBe(false);
    expect(record.isOpenAnomaly(quiet, settledAt({ fromBottom: record.OPEN_ANOMALY_PX + 1 }))).toBe(true);
    expect(record.isOpenAnomaly(quiet, settledAt({ newestInView: false }))).toBe(true);
    expect(record.isOpenAnomaly(quiet, settledAt({ fromBottom: 900, historical: true }))).toBe(false);
    expect(record.isOpenAnomaly({ inputs: 1, deliberate: false }, settledAt({ fromBottom: 900 }))).toBe(false);
    expect(record.isOpenAnomaly(quiet, null)).toBe(false);
  });

  it('sends at most one a minute from a page', async () => {
    for (let i = 0; i < 3; i += 1) {
      record.beginOpenRecord(`ses${i}`, () => settledAt({ fromBottom: 900 }));
      await vi.advanceTimersByTimeAsync(record.OPEN_QUIET_MS + 100);
    }
    expect(apiFetch).toHaveBeenCalledTimes(1);
  });
});
