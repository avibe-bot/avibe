/* @vitest-environment jsdom */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ANDROID_COMPAT_BRIDGE_READY } from '../native';
import { createWorkbenchEventsController } from './workbenchEvents';
import type { ApiTransport } from './transport';

vi.mock('../workbenchEventSource', () => ({
  createWorkbenchEventSource: () => {
    const stream = new Stream();
    streams.push(stream);
    return stream;
  },
}));

class Stream extends EventTarget {
  readyState = EventSource.OPEN;
  close = vi.fn(() => { this.readyState = EventSource.CLOSED; });

  heartbeat(): void {
    this.dispatchEvent(new MessageEvent('heartbeat', { data: '{}' }));
  }
}

const streams: Stream[] = [];
const event = 'android.workbenchRouteReady';
const ready = (generation: number, direct = true) => ({ generation, direct });

function nativeBridge(platform: string) {
  const listeners = new Map<string, Set<(payload: unknown) => void>>();
  const native = {
    contract: 1, platform, capabilities: {}, call: vi.fn(),
    on(name: string, handler: (payload: unknown) => void) {
      const handlers = listeners.get(name) ?? new Set();
      listeners.set(name, handlers);
      handlers.add(handler);
      return () => { handlers.delete(handler); };
    },
  };
  return {
    native,
    emit: (name: string, payload: unknown) => listeners.get(name)?.forEach((handler) => handler(payload)),
  };
}

function startEvents() {
  vi.stubGlobal('EventSource', { OPEN: 1, CLOSED: 2 });
  const controller = createWorkbenchEventsController({
    transport: {} as ApiTransport,
    clearSessionDraftCaches: vi.fn(),
    syncSessionDrafts: vi.fn(),
  });
  const stop = controller.mount();
  const disconnect = controller.connectWorkbenchEvents({});
  handshake(streams[0], 'other');
  return () => { disconnect(); stop(); };
}

function handshake(stream: Stream, via: 'direct' | 'other') {
  stream.dispatchEvent(new MessageEvent('connected', { data: JSON.stringify({ sub_id: 1, via }) }));
}

afterEach(() => {
  streams.length = 0;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('Android Workbench route acknowledgements', () => {
  it.each(['standard', 'late compatibility'])('rebuilds the healthy stream once via the %s bridge', (mode) => {
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
    const bridge = nativeBridge('android');
    if (mode === 'standard') vi.stubGlobal('avibeNative', bridge.native);
    else vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue('AvibeAndroidCompat/1');
    const stop = startEvents();
    try {
      if (mode === 'late compatibility') {
        vi.stubGlobal('avibeAndroidVoice', bridge.native);
        window.dispatchEvent(new Event(ANDROID_COMPAT_BRIDGE_READY));
        window.dispatchEvent(new Event(ANDROID_COMPAT_BRIDGE_READY));
      }
      const old = streams[0];
      old.heartbeat();
      bridge.emit('direct.transportChanged', 1);
      bridge.emit(event, { generation: 1, direct: 'yes' });
      bridge.emit(event, ready(1, false));
      expect(streams).toHaveLength(1);
      expect(old.close).not.toHaveBeenCalled();

      bridge.emit(event, ready(2));
      bridge.emit(event, ready(2));
      bridge.emit(event, ready(1));
      expect(old.close).toHaveBeenCalledTimes(1);
      expect(streams).toHaveLength(2);
      expect(streams[1].close).not.toHaveBeenCalled();
      handshake(streams[1], 'direct');
      bridge.emit(event, ready(3));
      expect(streams[1].close).not.toHaveBeenCalled();

      vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
      bridge.emit(event, ready(4, false));
      expect(streams[1].close).not.toHaveBeenCalled();
    } finally {
      stop();
    }
    bridge.emit(event, ready(5, false));
    expect(streams).toHaveLength(2);
  });

  it('rebuilds only when fallback and then direct differ from the existing stream', () => {
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
    const bridge = nativeBridge('android');
    vi.stubGlobal('avibeNative', bridge.native);
    const stop = startEvents();
    try {
      handshake(streams[0], 'direct');
      bridge.emit(event, ready(2, false));
      expect(streams).toHaveLength(2);
      handshake(streams[1], 'other');
      bridge.emit(event, ready(3, false));
      expect(streams).toHaveLength(2);
      bridge.emit(event, ready(4));
      expect(streams).toHaveLength(3);
      expect(streams[0].close).toHaveBeenCalledTimes(1);
      expect(streams[1].close).toHaveBeenCalledTimes(1);
    } finally {
      stop();
    }
  });

  it('does not attach the Android listener to iOS', () => {
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
    const bridge = nativeBridge('ios');
    vi.stubGlobal('avibeNative', bridge.native);
    const stop = startEvents();
    try {
      bridge.emit(event, ready(1));
      expect(streams).toHaveLength(1);
      expect(streams[0].close).not.toHaveBeenCalled();
    } finally {
      stop();
    }
  });
});
