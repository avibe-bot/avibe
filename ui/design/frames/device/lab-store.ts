// SCRATCH (a new device), never merged. What a server would hold, for the lab: whether new devices need his
// yes, where the one new device stands, which mail was written, and the record. One reducer; a picture runs
// it on a state of its own, the page to hold shares one state between its panes (the known device, the new
// device, the mail), which are separate frames of the same address, through the browser's own storage.
import { useMemo, useReducer, useSyncExternalStore } from 'react';

import type { ActivityEvent } from '@/components/devices/types';

export type Stage = 'idle' | 'waiting' | 'in' | 'out';
export type LogEntry = { n: number; deviceId?: string; device: string | null; event: ActivityEvent };
export type LabState = {
  /** 「新设备要我点头」. */
  guard: boolean;
  /** Turned on a moment ago: the lines under the switch. */
  justOn: boolean;
  /** He has a passkey this Avibe knows. */
  passkey: boolean;
  stage: Stage;
  /** It has been inside at some time. */
  wasIn: boolean;
  /** Who said yes. */
  yes: null | { by: 'device'; device: string } | { by: 'passkey' } | { by: 'host' };
  /** The step at which it signed in: its time in the record. */
  cameAt: number;
  cardClosed: boolean;
  cardAnswer: null | 'yes' | 'no';
  mail: null | 'asks' | 'signedIn';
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
  | { type: 'guard'; on: boolean; actor: string }
  | { type: 'dismissJustOn' }
  | { type: 'passkeyOwned'; owned: boolean }
  | { type: 'signIn'; device: string; city: string; ip: string }
  | { type: 'answer'; yes: boolean; actor: string; host: boolean; device: string }
  | { type: 'passkey'; device: string }
  | { type: 'strike'; device: string }
  | { type: 'signOut'; id: string; name: string; actor: string; isNew: boolean }
  | { type: 'leave' }
  | { type: 'closeCard' }
  | { type: 'reset' };

export const NEW_ID = 'new-device';
export const FRESH: LabState = {
  guard: false, justOn: false, passkey: false, stage: 'idle', wasIn: false, yes: null, cameAt: 0,
  cardClosed: false, cardAnswer: null, mail: null, linkUsed: false, signedOut: [], log: [], n: 560, rev: 0,
};

export function reduce(state: LabState, action: LabAction): LabState {
  const n = state.n + 1;
  const logged = (device: string | null, event: ActivityEvent, deviceId?: string): LogEntry[] => [...state.log, { n, device, deviceId, event }];
  switch (action.type) {
    case 'guard':
      if (state.guard === action.on) return state;
      return { ...state, n, guard: action.on, justOn: action.on, log: logged(null, { kind: action.on ? 'guardOn' : 'guardOff', actor: action.actor }) };
    case 'dismissJustOn':
      return { ...state, justOn: false };
    case 'passkeyOwned':
      return { ...state, passkey: action.owned };
    case 'signIn': {
      const base = { ...state, n, cameAt: n, wasIn: false, yes: null, cardClosed: false, cardAnswer: null, linkUsed: false } as LabState;
      const from = { city: action.city, ip: action.ip };
      return state.guard
        ? { ...base, stage: 'waiting', mail: 'asks', log: logged(action.device, { kind: 'asked', ...from }, NEW_ID) }
        : { ...base, stage: 'in', wasIn: true, mail: 'signedIn', log: logged(action.device, { kind: 'firstSignedIn', ...from }, NEW_ID) };
    }
    case 'answer':
      if (state.stage !== 'waiting') return state;
      return action.yes
        ? { ...state, n, stage: 'in', wasIn: true, cardAnswer: 'yes', cardClosed: false, yes: action.host ? { by: 'host' } : { by: 'device', device: action.actor }, log: logged(action.device, { kind: 'letIn', actor: action.actor }, NEW_ID) }
        : { ...state, n, stage: 'out', cardAnswer: 'no', cardClosed: false, log: logged(action.device, { kind: 'keptOut', actor: action.actor }) };
    case 'passkey':
      if (state.stage !== 'waiting') return state;
      return { ...state, n, stage: 'in', wasIn: true, yes: { by: 'passkey' }, cardAnswer: null, log: logged(action.device, { kind: 'letIn', passkey: true }, NEW_ID) };
    case 'strike':
      if (state.stage === 'waiting') return { ...state, n, stage: 'out', linkUsed: true, cardAnswer: null, log: logged(action.device, { kind: 'keptOut', link: true }) };
      if (state.stage === 'in') return { ...state, n, stage: 'out', linkUsed: true, log: logged(action.device, { kind: 'signedOut', link: true }) };
      return { ...state, linkUsed: true };
    case 'signOut':
      if (action.isNew) return state.stage === 'in' ? { ...state, n, stage: 'out', log: logged(action.name, { kind: 'signedOut', actor: action.actor }) } : state;
      return { ...state, n, signedOut: [...state.signedOut, action.id], log: logged(action.name, { kind: 'signedOut', actor: action.actor }) };
    case 'leave':
      return { ...state, stage: 'idle', cardAnswer: null, mail: state.mail };
    case 'closeCard':
      return { ...state, cardClosed: true, cardAnswer: null };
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

export const LAB_KEY = 'avibe.lab.newDevice.v1';
const HELLO = 'hello';
let shared: LabState = FRESH;
let begun = false;
const listeners = new Set<() => void>();
const channel = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel(LAB_KEY);
const told = () => listeners.forEach((each) => each());
/** The design canvas gives every document a storage of its own, kept in memory, so that a frame's state comes
 *  from its fixtures alone. The panes of this lab are separate documents of one tab and have to meet: in the
 *  tab's real session storage, reached past that, which is gone when the tab closes. */
function meetingPlace(): Storage | null {
  try {
    return (Object.getOwnPropertyDescriptor(Window.prototype, 'sessionStorage')?.get?.call(window) as Storage | undefined) ?? null;
  } catch {
    return null;
  }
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
  // Another pane changed it, or has just opened and asks where things stand (panes of separate tabs share no
  // storage, only this channel).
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
