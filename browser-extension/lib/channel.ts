import { offscreenPage, type ChannelCommand, type ChannelEvent, type LiveTransport, type OffscreenEvent, type OffscreenRequest } from './channel-messages';
import type { InstancePin } from './manifest-trust';
import { ChannelError, type Frame } from './secure-frame';

let creating: Promise<void> | undefined;
const channels = new Map<string, BrowserChannel>();
let restoring: Map<string, ChannelEvent[]> | undefined;

async function ensureOffscreen() {
  creating ??= (async () => {
    if (!await chrome.offscreen.hasDocument()) await chrome.offscreen.createDocument({
      url: offscreenPage, reasons: [chrome.offscreen.Reason.WORKERS],
      justification: 'A dedicated worker maintains the encrypted browser connection.',
    });
  })().finally(() => { creating = undefined; });
  await creating;
}

type Waiter = { matches(frame: Frame): boolean; resolve(frame: Frame): void; reject(error: ChannelError): void };

export class BrowserChannel {
  private pending?: Waiter;
  private opening?: { resolve(): void; reject(error: ChannelError): void };
  private stopped = false;
  private receive?: (frame: Frame) => void;
  private disconnected?: () => void;
  private buffered: Frame[] = [];

  private constructor(readonly id: string) {
    channels.set(id, this);
  }

  static beginRestore() {
    restoring = new Map();
    chrome.runtime.onMessage.addListener((message: OffscreenEvent, sender) => {
      if (message?.to !== 'avibe-background' || sender.id !== chrome.runtime.id ||
          sender.url !== chrome.runtime.getURL(offscreenPage)) return;
      const { channelId, event } = message;
      const channel = channels.get(channelId);
      if (channel) { channel.dispatch(event); return; }
      if (!restoring) return;
      let events = restoring.get(channelId);
      if (!events) {
        if (restoring.size >= 32) return;
        events = [];
        restoring.set(channelId, events);
      }
      if (events[0]?.type === 'closed') return;
      if (events.length >= 8) {
        // An incomplete event history cannot safely restore the channel.
        restoring.set(channelId, [{ type: 'closed', code: 'receive_queue_full' }]);
      } else events.push(event);
    });
  }

  static finishRestore() { restoring = undefined; }

  static async open(pin: InstancePin, disposable = false) {
    await ensureOffscreen();
    const channel = new BrowserChannel(crypto.randomUUID());
    let timeout: ReturnType<typeof setTimeout> | undefined;
    try {
      await new Promise<void>((resolve, reject) => {
        timeout = setTimeout(() => channel.close('handshake_timeout'), 10_000);
        channel.opening = { resolve, reject };
        void channel.command({ type: 'open', pin, disposable }).catch(() => channel.close());
      });
      return channel;
    } catch (error) {
      channel.close();
      throw error;
    } finally {
      clearTimeout(timeout);
      channel.opening = undefined;
    }
  }

  static async existing(): Promise<LiveTransport[]> {
    if (!await chrome.offscreen.hasDocument()) return [];
    return await chrome.runtime.sendMessage({ to: 'avibe-offscreen', command: { type: 'list' } } satisfies OffscreenRequest) ?? [];
  }

  static adopt(id: string) {
    const channel = new BrowserChannel(id);
    const events = restoring?.get(id) ?? [];
    restoring?.delete(id);
    for (const event of events) channel.dispatch(event);
    return channel.stopped ? undefined : channel;
  }

  listen(receive: (frame: Frame) => void, closed: () => void) {
    this.receive = receive;
    this.disconnected = closed;
    if (this.stopped) { closed(); return; }
    for (const frame of this.buffered) receive(frame);
    this.buffered = [];
  }

  send(frame: Frame) {
    if (this.stopped) throw new ChannelError('connection_closed');
    void this.command({ type: 'send', frame }).catch(() => this.close());
  }

  async exchange(request: Frame, expected: string, timeoutMs = 8_000) {
    if (this.pending) throw new ChannelError('exchange_in_progress');
    let timeout: ReturnType<typeof setTimeout> | undefined;
    try {
      const frame = await new Promise<Frame>((resolve, reject) => {
        timeout = setTimeout(() => this.close(), timeoutMs);
        this.pending = { matches: (frame) => {
          if (frame.type !== expected) return false;
          // An unrelated terminal notification can arrive during take-back.
          // An empty hold.ended is still the acknowledgement for an unknown hold.
          if (request.type !== 'hold.take_back' || (frame.hold_id === undefined && frame.request_id === undefined)) return true;
          return request.hold_id !== undefined ? frame.hold_id === request.hold_id : frame.request_id === request.request_id;
        }, resolve, reject };
        this.send(request);
      });
      if (frame.type !== expected) throw new ChannelError('unexpected_frame');
      return frame;
    } finally {
      clearTimeout(timeout);
      this.pending = undefined;
    }
  }

  close(code = 'connection_closed') {
    if (this.stopped) return;
    this.stopped = true;
    this.opening?.reject(new ChannelError(code));
    this.pending?.reject(new ChannelError(code));
    channels.delete(this.id);
    void this.command({ type: 'close' }).catch(() => {});
    this.disconnected?.();
  }

  private async command(command: ChannelCommand) {
    const accepted = await chrome.runtime.sendMessage({ to: 'avibe-offscreen', channelId: this.id, command } satisfies OffscreenRequest);
    if (accepted !== true) throw new ChannelError('connection_closed');
  }

  private dispatch(event: ChannelEvent) {
    if (this.stopped) return;
    if (event.type === 'open') this.opening?.resolve();
    else if (event.type === 'closed') this.close(event.code);
    else {
      const { frame } = event;
      if (this.pending && frame.type === 'error' && typeof frame.code === 'string') this.pending.reject(new ChannelError(frame.code));
      else if (this.pending?.matches(frame)) this.pending.resolve(frame);
      else if (this.receive) this.receive(frame);
      else if (this.buffered.length < 8) this.buffered.push(frame);
      else this.close('receive_queue_full');
    }
  }
}
