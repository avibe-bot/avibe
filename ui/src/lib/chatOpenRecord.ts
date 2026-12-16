import { apiFetch } from './apiFetch';

// What names the cause when a chat opens away from its latest message.
//
// The page keeps a small record of each open while it settles, in memory only:
// which code wrote the scroll position, in what order, every change of "the
// page follows the latest message" with its reason, and the scroller's height
// changes. When an open settles away from the bottom with no input from the
// person and no deliberate jump, one line of numbers and names (no message text,
// no titles, no message ids) goes to the instance's log through
// `/api/ui/chat-open`. A normal open sends nothing and stores nothing.
//
// This is a diagnostic for one defect (the page left the bottom on its own on
// the phone). If a week of use after its fix shows no line, it comes out.

/** The code that moved the transcript. */
export type OpenWriteSite =
  | 'open-pin'
  | 'restore-pin'
  | 'bounce-pin'
  | 'anchor-hold'
  | 'takeback'
  | 'glide'
  | 'jump'
  | 'unread-jump'
  | 'find'
  | 'reveal';

/** Why "the page follows the latest message" changed. */
export type OpenFlagReason =
  | 'open'
  | 'person-scroll'
  | 'scroll-without-input'
  | 'person-upward-input'
  | 'person-touch-end'
  | 'person-disclosure'
  | 'reached-bottom'
  | 'glide'
  | 'jump'
  | 'unread-jump'
  | 'find'
  | 'older-page'
  | 'sent'
  | 'historical';

export type OpenInput = 'touch' | 'wheel' | 'key' | 'pointer';

type Write = { t: number; site: OpenWriteSite; from: number; to: number; sh: number; ch: number };
type Flag = { t: number; on: boolean; reason: OpenFlagReason };
type Resize = { t: number; sh: number; ch: number };

export type OpenMeasure = {
  fromBottom: number;
  newestInView: boolean;
  pinned: boolean;
  rows: number;
  hasOlder: boolean;
  historical: boolean;
};

export const OPEN_RECORD_CAPS = { writes: 16, flags: 12, resizes: 10 } as const;
/** The open is settled after this long without a write, flag change or resize. */
export const OPEN_QUIET_MS = 1500;
/** Whatever is still moving this long after the open is read as it stands. */
export const OPEN_SETTLE_CAP_MS = 8000;
/** Farther than this from the bottom at settle is "away from the bottom". */
export const OPEN_ANOMALY_PX = 8;
const MIN_SEND_GAP_MS = 60_000;
const MAX_SENDS_PER_PAGE = 5;

type Active = {
  sessionId: string;
  startedAt: number;
  wallAt: number;
  visible: boolean;
  sinceVisibleMs: number;
  measure: () => OpenMeasure | null;
  writes: Write[];
  flags: Flag[];
  resizes: Resize[];
  overflow: { writes: number; flags: number; resizes: number };
  inputs: number;
  /** Writes that held or restored the position while the platform was moving the transcript. */
  movingWrites: number;
  deliberate: boolean;
  lastEventAt: number;
  quietTimer: number;
  capTimer: number;
};

let active: Active | null = null;
let lastSentAt = Number.NEGATIVE_INFINITY;
let sends = 0;
let visibleSince = typeof performance === 'undefined' ? 0 : performance.now();

if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') visibleSince = performance.now();
  });
}

const now = () => performance.now();
const ms = (a: Active) => Math.round(now() - a.startedAt);
const int = (value: number) => (Number.isFinite(value) ? Math.round(value) : 0);

function push<T>(list: T[], cap: number, item: T, overflow: keyof Active['overflow'], a: Active) {
  if (list.length < cap) list.push(item);
  else a.overflow[overflow] += 1;
}

function bump(a: Active) {
  a.lastEventAt = now();
  window.clearTimeout(a.quietTimer);
  a.quietTimer = window.setTimeout(() => settle(a), OPEN_QUIET_MS);
}

/** A chat opened (or the transcript moved to another chat): start a record, drop the last unsettled one. */
export function beginOpenRecord(sessionId: string, measure: () => OpenMeasure | null): void {
  if (typeof window === 'undefined') return;
  endOpenRecord();
  const a: Active = {
    sessionId,
    startedAt: now(),
    wallAt: Date.now(),
    visible: typeof document === 'undefined' || document.visibilityState === 'visible',
    sinceVisibleMs: int(now() - visibleSince),
    measure,
    writes: [],
    flags: [],
    resizes: [],
    overflow: { writes: 0, flags: 0, resizes: 0 },
    inputs: 0,
    movingWrites: 0,
    deliberate: false,
    lastEventAt: now(),
    quietTimer: 0,
    capTimer: 0,
  };
  active = a;
  a.quietTimer = window.setTimeout(() => settle(a), OPEN_QUIET_MS);
  a.capTimer = window.setTimeout(() => settle(a), OPEN_SETTLE_CAP_MS);
}

/** Drop the open without a verdict (the chat was left, or the page unmounted). */
export function endOpenRecord(): void {
  if (!active) return;
  window.clearTimeout(active.quietTimer);
  window.clearTimeout(active.capTimer);
  active = null;
}

/** ``moving``: the platform was moving the transcript when the page wrote (a write iOS takes back). */
export function noteOpenWrite(site: OpenWriteSite, el: HTMLElement, from: number, to: number, moving = false): void {
  const a = active;
  if (!a) return;
  if (moving && Math.abs(to - from) >= 1) a.movingWrites += 1;
  push(a.writes, OPEN_RECORD_CAPS.writes, { t: ms(a), site, from: int(from), to: int(to), sh: int(el.scrollHeight), ch: int(el.clientHeight) }, 'writes', a);
  bump(a);
}

export function noteOpenFlag(on: boolean, reason: OpenFlagReason): void {
  const a = active;
  if (!a) return;
  const last = a.flags[a.flags.length - 1];
  if (last && last.on === on && last.reason === reason) return;
  push(a.flags, OPEN_RECORD_CAPS.flags, { t: ms(a), on, reason }, 'flags', a);
  bump(a);
}

export function noteOpenResize(el: HTMLElement): void {
  const a = active;
  if (!a) return;
  const last = a.resizes[a.resizes.length - 1];
  const sh = int(el.scrollHeight);
  const ch = int(el.clientHeight);
  if (last && last.sh === sh && last.ch === ch) return;
  push(a.resizes, OPEN_RECORD_CAPS.resizes, { t: ms(a), sh, ch }, 'resizes', a);
  bump(a);
}

/** The person touched, wheeled, typed or pressed in the page: whatever follows is theirs. */
export function noteOpenInput(): void {
  if (active) active.inputs += 1;
}

/** A jump the person or a link asked for (message link, unread chip, Find, latest button). */
export function noteOpenDeliberate(): void {
  if (active) active.deliberate = true;
}

/** An open is an anomaly when it settled away from the bottom (or with the newest row out of view) and nobody asked for it. */
export function isOpenAnomaly(a: { inputs: number; deliberate: boolean }, m: OpenMeasure | null): boolean {
  if (!m || a.inputs > 0 || a.deliberate || m.historical) return false;
  return m.fromBottom > OPEN_ANOMALY_PX || !m.newestInView;
}

function settle(a: Active) {
  if (active !== a) return;
  endOpenRecord();
  if (typeof document !== 'undefined' && document.visibilityState !== 'visible') return;
  const m = a.measure();
  // A write made while the transcript moved is reported on its own: iOS takes such a write back.
  if (!m || !(isOpenAnomaly(a, m) || a.movingWrites > 0)) return;
  const at = now();
  if (sends >= MAX_SENDS_PER_PAGE || at - lastSentAt < MIN_SEND_GAP_MS) return;
  lastSentAt = at;
  sends += 1;
  const family = typeof navigator === 'undefined' ? 'unknown' : /Chrome\/|CriOS\//.test(navigator.userAgent) ? 'chrome' : /Safari\//.test(navigator.userAgent) ? 'safari' : 'other';
  void apiFetch('/api/ui/chat-open', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      sessionId: a.sessionId,
      openedAt: a.wallAt,
      browserFamily: family,
      visibleAtOpen: a.visible,
      sinceVisibleMs: a.sinceVisibleMs,
      settleMs: int(at - a.startedAt),
      fromBottom: int(m.fromBottom),
      newestInView: m.newestInView,
      pinned: m.pinned,
      rows: int(m.rows),
      hasOlder: m.hasOlder,
      writes: a.writes,
      flags: a.flags,
      resizes: a.resizes,
      overflow: a.overflow,
      movingWrites: a.movingWrites,
    }),
    keepalive: true,
  }).catch(() => {
    // A diagnostic never disturbs the page.
  });
}
