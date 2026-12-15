// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn(() => Promise.resolve(new Response('{}'))) }));
vi.mock('./apiFetch', () => ({ apiFetch }));

import {
  OPEN_ANOMALY_PX,
  OPEN_QUIET_MS,
  OPEN_RECORD_CAPS,
  beginOpenRecord,
  endOpenRecord,
  isOpenAnomaly,
  noteOpenDeliberate,
  noteOpenFlag,
  noteOpenInput,
  noteOpenResize,
  noteOpenWrite,
  resetOpenRecordSendBudget,
  type OpenMeasure,
} from './chatOpenRecord';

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
  beforeEach(() => {
    vi.useFakeTimers();
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' });
    apiFetch.mockClear();
    resetOpenRecordSendBudget();
  });
  afterEach(() => {
    endOpenRecord();
    vi.useRealTimers();
  });

  it('says nothing about an open that settled at the bottom', async () => {
    beginOpenRecord('sesabc', () => settledAt());
    noteOpenWrite('open-pin', el(), 0, 8500);
    await vi.advanceTimersByTimeAsync(OPEN_QUIET_MS + 100);
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it('sends one line of numbers and names for an open that settled away with nobody asking', async () => {
    beginOpenRecord('sesabc', () => settledAt({ fromBottom: 3200, newestInView: false, pinned: false }));
    noteOpenFlag(true, 'open');
    noteOpenWrite('open-pin', el(), 0, 8500);
    noteOpenFlag(false, 'person-scroll');
    noteOpenResize(el(9000, 500));
    await vi.advanceTimersByTimeAsync(OPEN_QUIET_MS + 100);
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

  it.each([
    ['the person gave input', () => noteOpenInput()],
    ['a jump was asked for', () => noteOpenDeliberate()],
  ])('is not an anomaly when %s', async (_name, act) => {
    beginOpenRecord('sesabc', () => settledAt({ fromBottom: 3200 }));
    act();
    await vi.advanceTimersByTimeAsync(OPEN_QUIET_MS + 100);
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it('keeps each list to its cap and counts what did not fit', async () => {
    beginOpenRecord('sesabc', () => settledAt({ fromBottom: 900 }));
    for (let i = 0; i < OPEN_RECORD_CAPS.writes + 5; i += 1) noteOpenWrite('restore-pin', el(), i, i + 1);
    await vi.advanceTimersByTimeAsync(OPEN_QUIET_MS + 100);
    const body = JSON.parse((apiFetch.mock.calls[0] as unknown as [string, { body: string }])[1].body);
    expect(body.writes).toHaveLength(OPEN_RECORD_CAPS.writes);
    expect(body.overflow.writes).toBe(5);
  });

  it('judges an open by distance and visibility of the newest row', () => {
    const quiet = { inputs: 0, deliberate: false };
    expect(isOpenAnomaly(quiet, settledAt({ fromBottom: OPEN_ANOMALY_PX }))).toBe(false);
    expect(isOpenAnomaly(quiet, settledAt({ fromBottom: OPEN_ANOMALY_PX + 1 }))).toBe(true);
    expect(isOpenAnomaly(quiet, settledAt({ newestInView: false }))).toBe(true);
    expect(isOpenAnomaly(quiet, settledAt({ fromBottom: 900, historical: true }))).toBe(false);
    expect(isOpenAnomaly({ inputs: 1, deliberate: false }, settledAt({ fromBottom: 900 }))).toBe(false);
    expect(isOpenAnomaly(quiet, null)).toBe(false);
  });

  it('sends at most one a minute from a page', async () => {
    for (let i = 0; i < 3; i += 1) {
      beginOpenRecord(`ses${i}`, () => settledAt({ fromBottom: 900 }));
      await vi.advanceTimersByTimeAsync(OPEN_QUIET_MS + 100);
    }
    expect(apiFetch).toHaveBeenCalledTimes(1);
  });
});
