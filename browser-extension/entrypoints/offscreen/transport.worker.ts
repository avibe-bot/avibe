import init, { Handshake, type Transport } from '../../noise/generated/noise.js';
import wasmUrl from '../../noise/generated/noise_bg.wasm?url';
import type { ChannelCommand, ChannelEvent } from '../../lib/channel-messages';
import { decodeBase64url } from '../../lib/encoding';
import { HttpStream, TransportUnavailable } from '../../lib/http-stream';
import { browserRelease } from '../../config';
import { encodeProtectedFrame, frameChunks, readProtectedFrame } from '../../lib/protected-frame';
import { lanBudgetMs, loopbackBudgetMs, selectBrowserRoute } from '../../lib/select-browser-route';
import type { Frame } from '../../lib/secure-frame';

let stream: HttpStream | undefined;
let noise: Transport | undefined;
let started = false;
let stopped = false;
let heartbeat: ReturnType<typeof setInterval> | undefined;
let deadline: ReturnType<typeof setTimeout> | undefined;
let ping = 0;
let pong = 0;
const outgoing: Uint8Array[] = [];
let sending = false;
const emit = (event: ChannelEvent) => self.postMessage(event);

class IdentityFailed extends Error {}

function close(code: string) {
  if (stopped) return;
  stopped = true;
  clearTimeout(deadline);
  clearInterval(heartbeat);
  stream?.close();
  noise?.free();
  noise = undefined;
  outgoing.length = 0;
  emit({ type: 'closed', code });
}

function expectPong() {
  clearTimeout(deadline);
  deadline = setTimeout(() => close('connection_timeout'), 30_000);
}

async function send(frame: Frame) {
  if (!noise || !stream || stopped) return;
  if (outgoing.length >= 8) { close('send_queue_full'); return; }
  try {
    const bytes = encodeProtectedFrame(frame);
    if (!bytes) { close('invalid_frame'); return; }
    outgoing.push(bytes);
  } catch { close('invalid_frame'); return; }
  if (sending) return;
  sending = true;
  try {
    while (outgoing.length && !stopped) {
      for (const chunk of frameChunks(outgoing.shift()!)) {
        if (stopped) return;
        await stream.post(noise.seal(chunk));
      }
    }
  } catch { close('connection_closed'); }
  finally { sending = false; }
}

async function open({ pin }: Extract<ChannelCommand, { type: 'open' }>) {
  if (started) { close('invalid_channel'); return; }
  started = true;
  const localBudget = loopbackBudgetMs + 2 * lanBudgetMs;
  deadline = setTimeout(() => close('handshake_timeout'), browserRelease ? localBudget + 5_000 : 8_000 + loopbackBudgetMs);
  try {
    await init({ module_or_path: wasmUrl });
    const selected = await selectBrowserRoute(pin.localCandidate, async (port, signal, host) => {
      if (port === undefined && browserRelease) throw new TransportUnavailable('No local browser route');
      const opened = port === undefined
        ? await HttpStream.open(pin.origin)
        : host === undefined ? await HttpStream.openLoopback(port, signal!) : await HttpStream.openLan(host, port, signal!);
      stream = opened;
      let handshake: Handshake | undefined;
      try {
        if (stopped) throw new Error('Connection stopped');
        handshake = Handshake.initiator(decodeBase64url(pin.publicKey));
        await opened.post(handshake.write(), fetch, signal);
        const reply = await opened.read();
        try {
          handshake.read(reply);
          return handshake.finish();
        } catch { throw new IdentityFailed(); }
      } catch (error) {
        opened.close();
        stream = undefined;
        throw error;
      } finally { handshake?.free(); }
    }, () => stopped, undefined, undefined, browserRelease ? pin.lanCandidates : undefined);
    if (stopped) { selected.free(); stream?.close(); return; }
    noise = selected;
    clearTimeout(deadline);
    emit({ type: 'open' });
    while (!stopped) {
      const frame = await readProtectedFrame(async () => {
        const packet = await stream!.read();
        if (stopped) throw new Error('Connection stopped');
        return noise!.open(packet);
      });
      if (stopped) return;
      if (frame.type === 'ready' && !heartbeat) {
        expectPong();
        heartbeat = setInterval(() => { void send({ type: 'ping', seq: ++ping }); }, 10_000);
      }
      if (frame.type === 'pong') {
        if (frame.seq === pong + 1 && pong < ping) { pong++; expectPong(); }
      } else emit({ type: 'frame', frame });
    }
  } catch (error) {
    close(error instanceof IdentityFailed ? 'identity_failed'
      : error instanceof TransportUnavailable ? 'transport_unavailable' : 'connection_closed');
  }
}

self.onmessage = ({ data }: MessageEvent<ChannelCommand>) => {
  if (stopped) return;
  if (data.type === 'open') void open(data);
  else if (data.type === 'send') void send(data.frame);
};
