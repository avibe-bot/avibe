import type { Frame } from './secure-frame';
import type { InstancePin } from './manifest-trust';

export const offscreenPage = 'offscreen.html';
export type ChannelCommand = { type: 'open'; pin: InstancePin; disposable?: boolean } | { type: 'send'; frame: Frame } | { type: 'close' };
export type ChannelEvent = { type: 'open' } | { type: 'frame'; frame: Frame } | { type: 'closed'; code: string };
export type OffscreenRequest = { to: 'avibe-offscreen'; channelId: string; command: ChannelCommand } |
  { to: 'avibe-offscreen'; command: { type: 'list' } };
export type OffscreenEvent = { to: 'avibe-background'; channelId: string; event: ChannelEvent };
export interface LiveTransport { channelId: string; pin: InstancePin; generation: string }
