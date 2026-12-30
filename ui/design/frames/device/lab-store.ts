// SCRATCH (a new device), never merged. What a server would hold, for the lab: whether new devices need his
// yes, where the one new device stands, which mail was written, and the record. One reducer; a picture runs
// it on a state of its own, the page to hold shares one state between its panes (the known device, the new
// device, the mail), which are separate frames of the same address: they tell one another over a channel,
// the page around them is always there to answer a pane that opens later, and the tab's own storage keeps
// the state over a reload.
import { useMemo, useReducer, useSyncExternalStore } from 'react';

import type { ActivityEvent } from '@/components/devices/types';

export type Stage = 'idle' | 'waiting' | 'in' | 'out';
export type LogEntry = { n: number; deviceId?: string; device: string | null; event: ActivityEvent };
export type LabState = {
  /** 「新设备需要我确认」. */
  guard: boolean;
  /** Turned on a moment ago: the devices that were signed in at that moment and still are, for the lines
   *  under the switch. They speak of that moment only, and go with his first answer to a card. */
  justOn: string[] | null;
  /** He has a passkey this Avibe knows. */
  passkey: boolean;
  stage: Stage;
  /** It has been inside at some time. */
  wasIn: boolean;
  /** Who said yes. */
  yes: null | { by: 'device'; device: string } | { by: 'passkey' } | { by: 'host' } | { by: 'guardOn' };
  /** The step at which it signed in: its time in the record. */
  cameAt: number;
  cardClosed: boolean;
  cardAnswer: null | 'yes' | 'no';
  mail: null | 'asks' | 'signedIn';
  /** The sign-in whose letter he has opened the mailbox for: the bar of the page to hold marks a newer one. */
  mailSeenAt: number;
  linkUsed: boolean;
  /** Devices of the list he signed out, by id. */
  signedOut: string[];
  log: LogEntry[];
  /** The step: every recorded thing has its own, and its time in the lab follows from it. */
  n: number;
  /** How often the state was changed, by any pane: the newer one wins. */
  rev: number;
};

export type LabAction =
  | { type: 'guard'; on: boolean; actor: string; known: string[] }
  | { type: 'dismissJustOn' }
  | { type: 'passkeyOwned'; owned: boolean }
  | { type: 'signIn'; device: string; city: string; ip: string }
  | { type: 'answer'; yes: boolean; actor: string; host: boolean; device: string }
  | { type: 'passkey'; device: string }
  | { type: 'strike'; device: string }
  | { type: 'signOut'; id: string; name: string; actor: string; isNew: boolean }
  | { type: 'leave' }
  | { type: 'closeCard' }
  | { type: 'seeMail' }
  | { type: 'reset' };

export const NEW_ID = 'new-device';
export const FRESH: LabState = {
  guard: false, justOn: null, passkey: false, stage: 'idle', wasIn: false, yes: null, cameAt: 0,
  cardClosed: false, cardAnswer: null, mail: null, mailSeenAt: 0, linkUsed: false, signedOut: [], log: [], n: 560, rev: 0,
};

/** The lines under the switch count only what was signed in then and still is. */
const without = (ids: string[] | null, id: string): string[] | null => {
  const left = ids?.filter((each) => each !== id) ?? [];
  return left.length ? left : null;
};

export function reduce(state: LabState, action: LabAction): LabState {
  const n = state.n + 1;
  const logged = (device: string | null, event: ActivityEvent, deviceId?: string): LogEntry[] => [...state.log, { n, device, deviceId, event }];
  switch (action.type) {
    case 'guard':
      if (state.guard === action.on) return state;
      return {
        ...state, n, guard: action.on, justOn: action.on && action.known.length ? action.known : null,
        // What is inside at that moment is known from that moment.
        yes: action.on && state.stage === 'in' && !state.yes ? { by: 'guardOn' } : state.yes,
        log: logged(null, { kind: action.on ? 'guardOn' : 'guardOff', actor: action.actor }),
      };
    case 'dismissJustOn':
      return { ...state, justOn: null };
    case 'passkeyOwned':
      return { ...state, passkey: action.owned };
    case 'signIn': {
      const base = { ...state, n, cameAt: n, wasIn: false, yes: null, cardClosed: false, cardAnswer: null, linkUsed: false, justOn: without(state.justOn, NEW_ID) } as LabState;
      const from = { city: action.city, ip: action.ip };
      return state.guard
        ? { ...base, stage: 'waiting', mail: 'asks', log: logged(action.device, { kind: 'asked', ...from }, NEW_ID) }
        : { ...base, stage: 'in', wasIn: true, mail: 'signedIn', log: logged(action.device, { kind: 'firstSignedIn', ...from }, NEW_ID) };
    }
    case 'answer':
      if (state.stage !== 'waiting') return state;
      return action.yes
        ? { ...state, n, stage: 'in', wasIn: true, justOn: null, cardAnswer: 'yes', cardClosed: false, yes: action.host ? { by: 'host' } : { by: 'device', device: action.actor }, log: logged(action.device, { kind: 'letIn', actor: action.actor }, NEW_ID) }
        : { ...state, n, stage: 'out', justOn: null, cardAnswer: 'no', cardClosed: false, log: logged(action.device, { kind: 'keptOut', actor: action.actor }) };
    case 'passkey':
      if (state.stage !== 'waiting') return state;
      return { ...state, n, stage: 'in', wasIn: true, yes: { by: 'passkey' }, cardAnswer: null, log: logged(action.device, { kind: 'letIn', passkey: true }, NEW_ID) };
    case 'strike':
      if (state.stage === 'waiting') return { ...state, n, stage: 'out', linkUsed: true, cardAnswer: null, log: logged(action.device, { kind: 'keptOut', link: true }) };
      if (state.stage === 'in') return { ...state, n, stage: 'out', linkUsed: true, justOn: without(state.justOn, NEW_ID), log: logged(action.device, { kind: 'signedOut', link: true }) };
      return { ...state, linkUsed: true };
    case 'signOut':
      if (action.isNew) return state.stage === 'in' ? { ...state, n, stage: 'out', justOn: without(state.justOn, NEW_ID), log: logged(action.name, { kind: 'signedOut', actor: action.actor }) } : state;
      return { ...state, n, signedOut: [...state.signedOut, action.id], justOn: without(state.justOn, action.id), log: logged(action.name, { kind: 'signedOut', actor: action.actor }) };
    case 'leave':
      return { ...state, stage: 'idle', cardAnswer: null, mail: state.mail };
    case 'closeCard':
      return { ...state, cardClosed: true, cardAnswer: null };
    case 'seeMail':
      return state.mailSeenAt === state.cameAt ? state : { ...state, mailSeenAt: state.cameAt };
    case 'reset':
      return FRESH;
  }
}

export type Lab = { state: LabState; act: (action: LabAction) => void };

/** A state of its own: a picture. */
export function useOwnLab(initial: Partial<LabState> = {}): Lab {
  const [state, act] = useReducer(reduce, { ...FRESH, ...initial });
  return useMemo(() => ({ state, act }), [state]);
}

// ----- One state for every pane of the page to hold -----

export const LAB_KEY = 'avibe.lab.newDevice.v2';
const HELLO = 'hello';
let shared: LabState = FRESH;
let begun = false;
const listeners = new Set<() => void>();
const channel = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel(LAB_KEY);
const told = () => listeners.forEach((each) => each());
/** The design canvas gives every document a storage of its own, kept in memory, so that a frame's state comes
 *  from its fixtures alone; it replaces the window's own accessor, and a window has no other. The lab's
 *  documents keep their one state over a reload in the tab's real session storage, which an empty frame of
 *  the same address still reaches; it is gone when the tab closes. Without it the channel alone holds. */
let place: Storage | null | undefined;
function meetingPlace(): Storage | null {
  if (place !== undefined) return place;
  try {
    const door = document.createElement('iframe');
    door.hidden = true;
    door.tabIndex = -1;
    door.setAttribute('aria-hidden', 'true');
    document.body.append(door);
    const storage = door.contentWindow?.sessionStorage ?? null;
    // Asked once, so that a browser that refuses says so here and not at every change.
    storage?.getItem(LAB_KEY);
    place = storage;
  } catch {
    place = null;
  }
  return place;
}
function take(raw: string | null) {
  if (!raw) return;
  try {
    const next = { ...FRESH, ...(JSON.parse(raw) as Partial<LabState>) };
    if (next.rev < shared.rev) return;
    shared = next;
    told();
  } catch {
    // What cannot be read changes nothing.
  }
}
function begin() {
  if (begun || typeof window === 'undefined') return;
  begun = true;
  take(meetingPlace()?.getItem(LAB_KEY) ?? null);
  // Another pane changed it, or has just opened and asks where things stand.
  channel?.addEventListener('message', (event) => {
    if (event.data === HELLO) {
      if (shared.rev > 0) channel.postMessage(JSON.stringify(shared));
    } else if (typeof event.data === 'string') take(event.data);
  });
  window.addEventListener('storage', (event) => {
    if (event.key === LAB_KEY) take(event.newValue);
  });
  channel?.postMessage(HELLO);
}
function actShared(action: LabAction) {
  shared = { ...reduce(shared, action), rev: shared.rev + 1 };
  const raw = JSON.stringify(shared);
  try {
    meetingPlace()?.setItem(LAB_KEY, raw);
  } catch {
    // A browser that keeps nothing: the channel still tells the other panes.
  }
  channel?.postMessage(raw);
  told();
}
const subscribe = (listener: () => void) => {
  listeners.add(listener);
  begin();
  return () => {
    listeners.delete(listener);
  };
};

export function useSharedLab(): Lab {
  const state = useSyncExternalStore(subscribe, () => shared, () => FRESH);
  return useMemo(() => ({ state, act: actShared }), [state]);
}

// For the walk over the built page: what a person would do with the control beside the panes.
if (typeof window !== 'undefined') (window as unknown as { __lab?: unknown }).__lab = { act: actShared, state: () => shared };
