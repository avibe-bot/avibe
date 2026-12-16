import { type ChannelEvent, type LiveTransport, type OffscreenEvent, type OffscreenRequest } from '../../lib/channel-messages';
import { encryptedFixture } from '../../config';

const transports = new Map<string, LiveTransport & { worker: Worker; ready: boolean }>();

function remove(id: string) {
  transports.get(id)?.worker.terminate();
  transports.delete(id);
}

if (encryptedFixture) chrome.runtime.onMessage.addListener((message: OffscreenRequest, sender, respond) => {
  if (message?.to !== 'avibe-offscreen' || sender.id !== chrome.runtime.id ||
      sender.url !== chrome.runtime.getURL('background.js')) return;
  const { command } = message;
  if (command.type === 'list') {
    respond([...transports.values()].filter(({ ready }) => ready).map(({ channelId, pin }) => ({ channelId, pin })));
    return;
  }
  if (!('channelId' in message)) return;
  const id = message.channelId;
  if (command.type === 'open') {
    if (transports.has(id) || transports.size >= 32) { respond(false); return; }
    const worker = new Worker(new URL('./transport.worker.ts', import.meta.url), { type: 'module' });
    const transport = { channelId: id, worker, pin: command.pin, ready: false };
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
    transport?.worker.postMessage(command);
    respond(Boolean(transport));
  }
});
