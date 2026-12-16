import init, { Handshake, type Transport } from '../../noise/generated/noise.js';
import wasmUrl from '../../noise/generated/noise_bg.wasm?url';
import type { ChannelCommand, ChannelEvent } from '../../lib/channel-messages';
import { decodeBase64url, decodeUtf8, utf8 } from '../../lib/encoding';
import { HttpStream } from '../../lib/http-stream';
import { parseFrame, type Frame } from '../../lib/secure-frame';

let stream: HttpStream | undefined;
let noise: Transport | undefined;
let started = false;
let stopped = false;
let heartbeat: ReturnType<typeof setInterval> | undefined;
let deadline: ReturnType<typeof setTimeout> | undefined;
let ping = 0;
let pong = 0;
const outgoing: Frame[] = [];
let sending = false;
const emit = (event: ChannelEvent) => self.postMessage(event);

function close(code: string) {
  if (stopped) return;
  stopped = true;
  clearTimeout(deadline);
  clearInterval(heartbeat);
  stream?.close();
  noise?.free();
  noise = undefined;
  emit({ type: 'closed', code });
}

function expectPong() {
  clearTimeout(deadline);
  deadline = setTimeout(() => close('connection_timeout'), 30_000);
}

async function send(frame: Frame) {
  if (!noise || !stream || stopped) return;
  if (outgoing.length >= 8) { close('send_queue_full'); return; }
  outgoing.push(frame);
  if (sending) return;
  sending = true;
  try {
    while (outgoing.length && !stopped) {
      const packet = noise.seal(utf8.encode(JSON.stringify(outgoing.shift())));
      await stream.post(packet);
    }
  } catch { close('connection_closed'); }
  finally { sending = false; }
}

async function open({ pin }: Extract<ChannelCommand, { type: 'open' }>) {
  if (started) { close('invalid_channel'); return; }
  started = true;
  deadline = setTimeout(() => close('handshake_timeout'), 8_000);
  try {
    await init({ module_or_path: wasmUrl });
    const opened = await HttpStream.open(pin.origin);
    if (stopped) { opened.close(); return; }
    stream = opened;
    const handshake = Handshake.initiator(decodeBase64url(pin.publicKey));
    try {
      await stream.post(handshake.write());
      const reply = await stream.read();
      try { handshake.read(reply); noise = handshake.finish(); }
      catch { close('identity_failed'); return; }
    } finally { handshake.free(); }
    clearTimeout(deadline);
    emit({ type: 'open' });
    while (!stopped) {
      const packet = await stream.read();
      if (stopped) return;
      const frame = parseFrame(decodeUtf8.decode(noise.open(packet)));
      if (frame.type === 'ready' && !heartbeat) {
        expectPong();
        heartbeat = setInterval(() => { void send({ type: 'ping', seq: ++ping }); }, 10_000);
      }
      if (frame.type === 'pong') {
        if (frame.seq === pong + 1 && pong < ping) { pong++; expectPong(); }
      } else emit({ type: 'frame', frame });
    }
  } catch { close('connection_closed'); }
}

self.onmessage = ({ data }: MessageEvent<ChannelCommand>) => {
  if (stopped) return;
  if (data.type === 'open') void open(data);
  else if (data.type === 'send') void send(data.frame);
};
