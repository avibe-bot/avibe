import type { InstancePin } from './manifest-trust';

export interface Tab {
  id: number;
  title: string;
  url: string;
}

export interface Instance {
  id: string;
  name: string;
  origin: string;
  kind: 'personal' | 'organization';
}

export interface InstanceRow extends Instance {
  pin?: InstancePin;
  confirmation?: string;
  disconnectGeneration?: string;
  status: 'available' | 'unavailable' | 'route-unavailable' | 'connected' | 'waits' | 'link-ended' | 'identity-failed' | 'key-changed';
}

export interface Offer {
  requestId: string;
  target?: string;
  instanceId: string;
  instanceName: string;
  origin: string;
  agentName?: string;
  chatTitle?: string;
  expiresAt: number;
}

export interface Active extends Offer {
  holdId: string;
  startedAt: number;
}

export interface Snapshot {
  account?: { email: string };
  instances: InstanceRow[];
  confirmedSetup: boolean;
  offers: Offer[];
  active?: Active;
  staged?: Offer;
  paused?: boolean;
  waiting?: boolean;
  tabs: Tab[];
  ended?: { reason: 'taken-back' | 'group-emptied' | 'instance-ended' | 'connection-lost'; active: Active };
  tab?: Tab;
  issue?: 'tab-changed' | 'request-ended' | 'action-failed' | 'consent-lost' | 'extension-updated';
}

export type PopupCommand =
  | { type: 'snapshot'; windowId: number }
  | { type: 'sign-in' | 'sign-out' | 'not-now' | 'done' }
  | { type: 'connect'; confirmed: Pick<InstanceRow, 'id' | 'origin' | 'pin'>[] }
  | { type: 'confirm-key' | 'decline-key'; instanceId: string; confirmation: string }
  | { type: 'disconnect'; instanceId: string; generation: string }
  | { type: 'decide'; offer: Offer; windowId: number; tab?: Tab }
  | { type: 'take-back'; holdId: string };

export const isPending = (offer: Offer, now: number) => offer.expiresAt > now;

export function needsReconnectHeading(state?: Snapshot): boolean {
  if (!state?.account || !state.confirmedSetup || state.active || state.offers.length || state.ended) return false;
  return state.instances.some((row) => row.status === 'key-changed') &&
    !state.instances.some((row) => row.status === 'connected');
}

export function sameOffer(a: Offer, b: Offer) {
  return a.requestId === b.requestId && a.target === b.target && a.instanceId === b.instanceId && a.instanceName === b.instanceName &&
    a.origin === b.origin && a.expiresAt === b.expiresAt && a.agentName === b.agentName && a.chatTitle === b.chatTitle;
}
