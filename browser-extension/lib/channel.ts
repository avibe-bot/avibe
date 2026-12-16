import { offscreenPage, type ChannelCommand, type ChannelEvent, type LiveTransport, type OffscreenEvent, type OffscreenRequest } from './channel-messages';
import type { InstancePin } from './manifest-trust';
import { ChannelError, type Frame } from './secure-frame';

let creating: Promise<void> | undefined;

async function ensureOffscreen() {
  creating ??= (async () => {
    if (!await chrome.offscreen.hasDocument()) await chrome.offscreen.createDocument({
      url: offscreenPage, reasons: [chrome.offscreen.Reason.WORKERS],
      justification: 'A dedicated worker maintains the encrypted browser connection.',
    });
  })().finally(() => { creating = undefined; });
  await creating;
}

type Waiter = { expected: string; resolve(frame: Frame): void; reject(error: ChannelError): void };

export class BrowserChannel {
  private pending?: Waiter;
  private opening?: { resolve(): void; reject(error: ChannelError): void };
  private stopped = false;
  private receive?: (frame: Frame) => void;
  private disconnected?: () => void;
  private buffered: Frame[] = [];

  private constructor(readonly id: string) {
    chrome.runtime.onMessage.addListener(this.onMessage);
  }

  static async open(pin: InstancePin) {
    await ensureOffscreen();
    const channel = new BrowserChannel(crypto.randomUUID());
    let timeout: ReturnType<typeof setTimeout> | undefined;
    try {
      await new Promise<void>((resolve, reject) => {
        timeout = setTimeout(() => channel.close('handshake_timeout'), 10_000);
        channel.opening = { resolve, reject };
        void channel.command({ type: 'open', pin }).catch(() => channel.close());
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

  static adopt(id: string) { return new BrowserChannel(id); }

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
        this.pending = { expected, resolve, reject };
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
    chrome.runtime.onMessage.removeListener(this.onMessage);
    void this.command({ type: 'close' }).catch(() => {});
    this.disconnected?.();
  }

  private async command(command: ChannelCommand) {
    const accepted = await chrome.runtime.sendMessage({ to: 'avibe-offscreen', channelId: this.id, command } satisfies OffscreenRequest);
    if (accepted !== true) throw new ChannelError('connection_closed');
  }

  private onMessage = (message: OffscreenEvent, sender: chrome.runtime.MessageSender) => {
    if (message?.to !== 'avibe-background' || message.channelId !== this.id || sender.id !== chrome.runtime.id ||
        sender.url !== chrome.runtime.getURL(offscreenPage)) return;
    const { event } = message;
    if (event.type === 'open') this.opening?.resolve();
    else if (event.type === 'closed') this.close(event.code);
    else {
      const { frame } = event;
      if (this.pending && frame.type === 'error' && typeof frame.code === 'string') this.pending.reject(new ChannelError(frame.code));
      else if (this.pending?.expected === frame.type) this.pending.resolve(frame);
      else if (this.receive) this.receive(frame);
      else if (this.buffered.length < 8) this.buffered.push(frame);
      else this.close('receive_queue_full');
    }
  };
}
