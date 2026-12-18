import { type ChannelEvent, type LiveTransport, type OffscreenEvent, type OffscreenRequest } from '../../lib/channel-messages';
import { browserRelease, encryptedFixture } from '../../config';
import { credentialGeneration } from '../../lib/encoding';

interface Transport extends Omit<LiveTransport, 'generation'> {
  worker: Worker;
  ready: boolean;
  disposable: boolean;
  generation?: Promise<string | undefined>;
}
const transports = new Map<string, Transport>();

function remove(id: string) {
  transports.get(id)?.worker.terminate();
  transports.delete(id);
}

if (browserRelease || encryptedFixture) chrome.runtime.onMessage.addListener((message: OffscreenRequest, sender, respond) => {
  if (message?.to !== 'avibe-offscreen' || sender.id !== chrome.runtime.id ||
      sender.url !== chrome.runtime.getURL('background.js')) return;
  const { command } = message;
  if (command.type === 'list') {
    for (const [id, transport] of transports) if (transport.disposable) remove(id);
    void Promise.all([...transports.values()].filter(({ ready }) => ready).map(async ({ channelId, pin, generation }) => {
      const value = await generation;
      return value ? { channelId, pin, generation: value } : undefined;
    })).then((items) => respond(items.filter(Boolean)));
    return true;
  }
  if (!('channelId' in message)) return;
  const id = message.channelId;
  if (command.type === 'open') {
    if (transports.has(id) || transports.size >= 32) { respond(false); return; }
    const worker = new Worker(new URL('./transport.worker.ts', import.meta.url), { type: 'module' });
    const transport: Transport = { channelId: id, worker, pin: command.pin, ready: false, disposable: command.disposable === true };
    transports.set(id, transport);
    const forward = (event: ChannelEvent) => {
      if (transports.get(id) !== transport) return;
      if (event.type === 'frame' && event.frame.type === 'ready') transport.ready = true;
      void chrome.runtime.sendMessage({ to: 'avibe-background', channelId: id, event } satisfies OffscreenEvent).catch(() => {});
      if (event.type === 'closed') remove(id);
    };
    worker.onmessage = ({ data }: MessageEvent<ChannelEvent>) => forward(data);
    worker.onerror = () => forward({ type: 'closed', code: 'connection_closed' });
    worker.postMessage(command);
    respond(true);
  } else if (command.type === 'close') {
    remove(id);
    respond(true);
  } else {
    const transport = transports.get(id);
    if (transport && !transport.generation && command.frame.type === 'authenticate' && typeof command.frame.credential === 'string') {
      transport.generation = credentialGeneration(command.frame.credential).catch(() => undefined);
    }
    transport?.worker.postMessage(command);
    respond(Boolean(transport));
  }
});
