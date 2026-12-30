/* @vitest-environment jsdom */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { noteAppVoice } from './appVoice';
import { DESKTOP_VOICE_EVENT } from './desktopVoiceCapture';
import { startVoiceInputTest } from './voiceInputTest';

import {
  desktopVoiceInputStorageKey,
  listVoiceInputDevices,
  readVoiceInputSelection,
  requestVoiceInputStream,
  SYSTEM_DEFAULT_VOICE_INPUT,
  VOICE_INPUT_FALLBACK_EVENT,
  voiceInputStorageKey,
  writeVoiceInputSelection,
} from './voiceInput';

const stream = () => ({ getTracks: () => [] }) as unknown as MediaStream;

beforeEach(() => {
  window.localStorage.clear();
  Object.defineProperty(navigator, 'mediaDevices', {
    configurable: true,
    value: {
      getUserMedia: vi.fn(async () => stream()),
      enumerateDevices: vi.fn(async () => []),
    },
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('voice input selection', () => {
  it('keeps the system default outside local storage', () => {
    expect(readVoiceInputSelection()).toBe(SYSTEM_DEFAULT_VOICE_INPUT);
    expect(writeVoiceInputSelection('usb')).toBe(true);
    expect(readVoiceInputSelection()).toBe('usb');
    expect(writeVoiceInputSelection(SYSTEM_DEFAULT_VOICE_INPUT)).toBe(true);
    expect(readVoiceInputSelection()).toBe(SYSTEM_DEFAULT_VOICE_INPUT);
  });

  it('requests the selected device for a new capture', async () => {
    writeVoiceInputSelection('usb');

    await requestVoiceInputStream();

    expect(navigator.mediaDevices.getUserMedia).toHaveBeenCalledWith({
      audio: { deviceId: { exact: 'usb' } },
    });
  });

  it('falls back before capture begins when the saved device is unavailable', async () => {
    writeVoiceInputSelection('usb');
    const getUserMedia = vi.mocked(navigator.mediaDevices.getUserMedia);
    getUserMedia
      .mockRejectedValueOnce(new DOMException('missing', 'NotFoundError'))
      .mockResolvedValueOnce(stream());
    const onDeviceFallback = vi.fn();

    await requestVoiceInputStream({ onDeviceFallback });

    expect(onDeviceFallback).toHaveBeenCalledOnce();
    expect(getUserMedia).toHaveBeenNthCalledWith(2, { audio: true });
  });

  it('announces a recording fallback once, only after the system input opens', async () => {
    writeVoiceInputSelection('usb');
    const getUserMedia = vi.mocked(navigator.mediaDevices.getUserMedia);
    const announced = vi.fn();
    window.addEventListener(VOICE_INPUT_FALLBACK_EVENT, announced);
    try {
      getUserMedia
        .mockRejectedValueOnce(new DOMException('missing', 'OverconstrainedError'))
        .mockResolvedValueOnce(stream());
      await requestVoiceInputStream();
      expect(announced).toHaveBeenCalledOnce();
      expect(readVoiceInputSelection()).toBe('usb');

      const blocked = new DOMException('blocked', 'NotAllowedError');
      getUserMedia
        .mockRejectedValueOnce(new DOMException('missing', 'NotFoundError'))
        .mockRejectedValueOnce(blocked);
      await expect(requestVoiceInputStream()).rejects.toBe(blocked);
      getUserMedia
        .mockRejectedValueOnce(new DOMException('missing', 'NotFoundError'))
        .mockResolvedValueOnce(stream());
      await requestVoiceInputStream({ onDeviceFallback: vi.fn() });
      expect(announced).toHaveBeenCalledOnce();
    } finally {
      window.removeEventListener(VOICE_INPUT_FALLBACK_EVENT, announced);
    }
  });

  it('does not replace permission or busy errors with another device', async () => {
    writeVoiceInputSelection('usb');
    const error = new DOMException('blocked', 'NotAllowedError');
    vi.mocked(navigator.mediaDevices.getUserMedia).mockRejectedValueOnce(error);

    await expect(requestVoiceInputStream()).rejects.toBe(error);
    expect(navigator.mediaDevices.getUserMedia).toHaveBeenCalledOnce();
  });

  it('lists only audio input devices', async () => {
    vi.mocked(navigator.mediaDevices.enumerateDevices).mockResolvedValueOnce([
      { kind: 'audioinput', deviceId: 'builtin', label: 'Built-in' },
      { kind: 'videoinput', deviceId: 'camera', label: 'Camera' },
      { kind: 'audioinput', deviceId: '', label: 'Unnamed' },
    ] as MediaDeviceInfo[]);

    await expect(listVoiceInputDevices()).resolves.toEqual([
      { deviceId: 'builtin', label: 'Built-in' },
    ]);
  });
});

// Local-test acquisition owns its stream even when the audio graph cannot be created.
// Existing selection tests stop at getUserMedia and cannot observe graph cleanup.
describe('local microphone test initialization', () => {
  it.each(['constructor', 'analyser', 'source', 'connect'] as const)(
    'releases the acquired stream when %s fails', async (failure) => {
      const stop = vi.fn();
      const close = vi.fn(async () => undefined);
      const disconnect = vi.fn();
      const error = new Error('Synthetic graph initialization failure');
      vi.mocked(navigator.mediaDevices.getUserMedia).mockResolvedValue({
        getTracks: () => [{ stop }],
      } as unknown as MediaStream);
      vi.stubGlobal('AudioContext', class {
        constructor() { if (failure === 'constructor') throw error; }
        close = close;
        createAnalyser() {
          if (failure === 'analyser') throw error;
          return { fftSize: 2048, disconnect };
        }
        createMediaStreamSource() {
          if (failure === 'source') throw error;
          return { disconnect, connect: () => { throw error; } };
        }
      });
      await expect(startVoiceInputTest()).rejects.toBe(error);
      expect(stop).toHaveBeenCalledOnce();
      expect(close).toHaveBeenCalledTimes(failure === 'constructor' ? 0 : 1);
    },
  );
});

describe('macOS Desktop native voice input listing and testing', () => {
  type DesktopWindow = Window & {
    __AVIBE_DESKTOP_SHELL__?: true;
    __AVIBE_DESKTOP_VOICE__?: 1;
    __TAURI_INTERNALS__?: { invoke?: ReturnType<typeof vi.fn> };
  };

  afterEach(() => {
    const win = window as DesktopWindow;
    delete win.__AVIBE_DESKTOP_SHELL__;
    delete win.__AVIBE_DESKTOP_VOICE__;
    delete win.__TAURI_INTERNALS__;
    noteAppVoice({ app_hold: true });
  });

  const pcmBase64 = (samples: number[]): string => {
    const bytes = new Uint8Array(samples.length * 2);
    samples.forEach((sample, i) => {
      const value = sample < 0 ? sample + 0x10000 : sample;
      bytes[i * 2] = value & 0xff;
      bytes[i * 2 + 1] = (value >> 8) & 0xff;
    });
    return btoa(String.fromCharCode(...bytes));
  };

  it('lists CoreAudio devices on macOS Desktop and falls back to Web Audio when disabled', async () => {
    const win = window as DesktopWindow;
    const invoke = vi.fn(async (cmd: string) => {
      if (cmd === 'desktop_voice_list_devices') {
        return [{ uid: 'CoreAudio-USB', label: 'Studio Mic' }];
      }
      return null;
    });
    win.__AVIBE_DESKTOP_SHELL__ = true;
    win.__AVIBE_DESKTOP_VOICE__ = 1;
    win.__TAURI_INTERNALS__ = { invoke };

    await expect(listVoiceInputDevices()).resolves.toEqual([
      { deviceId: 'CoreAudio-USB', label: 'Studio Mic' },
    ]);
    expect(navigator.mediaDevices.enumerateDevices).not.toHaveBeenCalled();

    noteAppVoice({ app_hold: false });
    vi.mocked(navigator.mediaDevices.enumerateDevices).mockResolvedValueOnce([
      { kind: 'audioinput', deviceId: 'web-mic', label: 'Web Mic' },
    ] as MediaDeviceInfo[]);
    await expect(listVoiceInputDevices()).resolves.toEqual([
      { deviceId: 'web-mic', label: 'Web Mic' },
    ]);
  });

  it('runs startVoiceInputTest through macOS Desktop native capture with RMS levels, fallback, and stop', async () => {
    const win = window as DesktopWindow;
    const invoke = vi.fn(async (cmd: string) => {
      if (cmd === 'desktop_voice_start') {
        return { sampleRate: 16_000, engineMs: 15, firstBufferMs: 32, deviceFallback: true };
      }
      if (cmd === 'desktop_voice_stop') return null;
      return null;
    });
    win.__AVIBE_DESKTOP_SHELL__ = true;
    win.__AVIBE_DESKTOP_VOICE__ = 1;
    win.__TAURI_INTERNALS__ = { invoke };
    writeVoiceInputSelection('CoreAudio-USB');

    const onDeviceFallback = vi.fn();
    const onStreamEnded = vi.fn();
    const test = await startVoiceInputTest({ onDeviceFallback, onStreamEnded });
    expect(onDeviceFallback).toHaveBeenCalledOnce();
    expect(invoke).toHaveBeenCalledWith('desktop_voice_start', expect.objectContaining({
      deviceUid: 'CoreAudio-USB',
    }));

    const take = String((invoke.mock.calls[0]?.[1] as { take?: string })?.take ?? '');
    window.dispatchEvent(new CustomEvent(DESKTOP_VOICE_EVENT, {
      detail: { take, pcm: pcmBase64([16_384, -16_384, 16_384, -16_384]) },
    }));
    expect(test.level.read()).toBeCloseTo(0.5, 2);

    window.dispatchEvent(new CustomEvent(DESKTOP_VOICE_EVENT, {
      detail: { take, ended: true, reason: 'route' },
    }));
    expect(onStreamEnded).toHaveBeenCalledOnce();

    // Explicit stop calls desktop_voice_stop when still live.
    const test2 = await startVoiceInputTest();
    const take2 = String((invoke.mock.calls[1]?.[1] as { take?: string })?.take ?? '');
    test2.stop();
    expect(invoke).toHaveBeenCalledWith('desktop_voice_stop', { take: take2 });

    // Permission and no_device errors map to DOMException-equivalent names for Settings.
    invoke.mockRejectedValueOnce('permission');
    await expect(startVoiceInputTest()).rejects.toMatchObject({ name: 'NotAllowedError' });

    invoke.mockRejectedValueOnce('no_device');
    await expect(startVoiceInputTest()).rejects.toMatchObject({ name: 'NotFoundError' });

    // Hiding the document stops an active native test and notifies onStreamEnded.
    const onHiddenEnded = vi.fn();
    const hiddenTest = await startVoiceInputTest({ onStreamEnded: onHiddenEnded });
    const hiddenTake = String(
      (invoke.mock.calls.filter(([cmd]) => cmd === 'desktop_voice_start').at(-1)?.[1] as { take?: string })?.take ?? '',
    );
    const vis = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    try {
      document.dispatchEvent(new Event('visibilitychange'));
      expect(invoke).toHaveBeenCalledWith('desktop_voice_stop', { take: hiddenTake });
      expect(onHiddenEnded).toHaveBeenCalledOnce();
    } finally {
      vis.mockRestore();
      hiddenTest.stop();
    }
  });

  it('isolates CoreAudio device selection from WebRTC deviceId storage and sanitizes invalid stored UIDs', () => {
    // WebRTC hash stored before macOS Desktop native capture enabled.
    window.localStorage.setItem(voiceInputStorageKey, 'webrtc-opaque-hash-123');
    expect(readVoiceInputSelection()).toBe('webrtc-opaque-hash-123');

    const win = window as DesktopWindow;
    win.__AVIBE_DESKTOP_SHELL__ = true;
    win.__AVIBE_DESKTOP_VOICE__ = 1;
    win.__TAURI_INTERNALS__ = { invoke: vi.fn() };

    // On macOS Desktop native capture, the old WebRTC hash is NOT read as a CoreAudio UID.
    expect(readVoiceInputSelection()).toBe(SYSTEM_DEFAULT_VOICE_INPUT);
    expect(writeVoiceInputSelection('AppleUSBAudioEngine:Mic:1')).toBe(true);
    expect(window.localStorage.getItem(desktopVoiceInputStorageKey)).toBe('AppleUSBAudioEngine:Mic:1');
    expect(window.localStorage.getItem(voiceInputStorageKey)).toBe('webrtc-opaque-hash-123');

    // Invalid stored CoreAudio UIDs safely degrade to system default.
    window.localStorage.setItem(desktopVoiceInputStorageKey, 'corrupt\nuid');
    expect(readVoiceInputSelection()).toBe(SYSTEM_DEFAULT_VOICE_INPUT);
    window.localStorage.setItem(desktopVoiceInputStorageKey, 'x'.repeat(300));
    expect(readVoiceInputSelection()).toBe(SYSTEM_DEFAULT_VOICE_INPUT);

    // Turning app_hold off returns to the WebRTC key without leaking CoreAudio UID.
    window.localStorage.setItem(desktopVoiceInputStorageKey, 'AppleUSBAudioEngine:Mic:1');
    noteAppVoice({ app_hold: false });
    expect(readVoiceInputSelection()).toBe('webrtc-opaque-hash-123');
  });
});

describe('iOS native microphone test under Lockdown Mode and normal mode', () => {
  const originalMediaDevices = Object.getOwnPropertyDescriptor(navigator, 'mediaDevices');
  const originalAudioContext = Object.getOwnPropertyDescriptor(globalThis, 'AudioContext');

  afterEach(() => {
    Reflect.deleteProperty(window, 'avibeNative');
    noteAppVoice({ app_hold: true });
    if (originalMediaDevices) Object.defineProperty(navigator, 'mediaDevices', originalMediaDevices);
    if (originalAudioContext) Object.defineProperty(globalThis, 'AudioContext', originalAudioContext);
    else Reflect.deleteProperty(globalThis, 'AudioContext');
  });

  const pcmBase64 = (samples: number[]): string => {
    const bytes = new Uint8Array(samples.length * 2);
    samples.forEach((sample, i) => {
      const value = sample < 0 ? sample + 0x10000 : sample;
      bytes[i * 2] = value & 0xff;
      bytes[i * 2 + 1] = (value >> 8) & 0xff;
    });
    return btoa(String.fromCharCode(...bytes));
  };

  const installIosBridge = (
    capabilities: Record<string, number>,
    handler: (method: string, params?: Record<string, unknown>) => Promise<unknown>,
  ) => {
    const listeners = new Map<string, Set<(payload: unknown) => void>>();
    const call = vi.fn(handler);
    Object.defineProperty(window, 'avibeNative', {
      configurable: true,
      writable: true,
      value: {
        contract: 1,
        platform: 'ios',
        shellVersion: '1.0 (102)',
        capabilities,
        call,
        on: (event: string, fn: (payload: unknown) => void) => {
          const set = listeners.get(event) ?? new Set();
          set.add(fn);
          listeners.set(event, set);
          return () => { set.delete(fn); };
        },
      },
    });
    const emit = (event: string, payload: unknown) => {
      for (const fn of listeners.get(event) ?? []) fn(payload);
    };
    return { call, emit };
  };

  it('requests permission natively, reads RMS from voice.captureStart PCM, and stops on stop/visibilitychange/pagehide without mediaDevices or AudioContext', async () => {
    // Simulate WebKit Lockdown Mode: no navigator.mediaDevices, no AudioContext.
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: undefined });
    Object.defineProperty(globalThis, 'AudioContext', { configurable: true, value: undefined });

    let perm: 'prompt' | 'granted' | 'denied' = 'prompt';
    const { call, emit } = installIosBridge(
      { voice: 1, voicePermissionRequest: 1, voiceCapture: 2 },
      async (method) => {
        if (method === 'voice.permission') return { state: perm };
        if (method === 'voice.requestPermission') {
          perm = 'granted';
          return { state: 'granted' };
        }
        if (method === 'voice.captureStart') return { sampleRate: 16_000, inputPort: 'built_in' };
        if (method === 'voice.captureStop') return null;
        return null;
      },
    );

    const onStreamEnded = vi.fn();
    const test = await startVoiceInputTest({ onStreamEnded });
    expect(call).toHaveBeenCalledWith('voice.requestPermission', {});
    const startCall = call.mock.calls.find(([m]) => m === 'voice.captureStart');
    const take = String((startCall?.[1] as { take?: string })?.take ?? '');
    expect(take).toMatch(/^m[a-z0-9]+$/i);

    emit('voice.capture', { take, pcm: pcmBase64([16_384, -16_384, 16_384, -16_384]) });
    expect(test.level.read()).toBeCloseTo(0.5, 2);

    // Explicit stop calls voice.captureStop once.
    test.stop();
    test.stop();
    expect(call.mock.calls.filter(([m]) => m === 'voice.captureStop')).toEqual([
      ['voice.captureStop', { take }],
    ]);

    // Leaving via pagehide stops the native capture surely and calls onStreamEnded.
    call.mockClear();
    const onPageHideEnded = vi.fn();
    const pageHideTest = await startVoiceInputTest({ onStreamEnded: onPageHideEnded });
    const hideTake = String((call.mock.calls.find(([m]) => m === 'voice.captureStart')?.[1] as { take?: string })?.take ?? '');
    window.dispatchEvent(new Event('pagehide'));
    expect(call).toHaveBeenCalledWith('voice.captureStop', { take: hideTake });
    expect(onPageHideEnded).toHaveBeenCalledOnce();
    pageHideTest.stop();

    // Leaving via visibilitychange while voice.captureStart is still in flight stops it as soon as start resolves.
    call.mockClear();
    let resolveStart!: (value: unknown) => void;
    let notifyStartCalled!: () => void;
    const startCalled = new Promise<void>((resolve) => { notifyStartCalled = resolve; });
    call.mockImplementation(async (method) => {
      if (method === 'voice.permission') return { state: 'granted' };
      if (method === 'voice.captureStart') {
        notifyStartCalled();
        return new Promise((resolve) => { resolveStart = resolve; });
      }
      if (method === 'voice.captureStop') return null;
      return null;
    });
    const onInFlightEnded = vi.fn();
    const inFlightPromise = startVoiceInputTest({ onStreamEnded: onInFlightEnded });
    await startCalled;
    const inFlightTake = String((call.mock.calls.find(([m]) => m === 'voice.captureStart')?.[1] as { take?: string })?.take ?? '');
    const vis = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    try {
      document.dispatchEvent(new Event('visibilitychange'));
      resolveStart({ sampleRate: 16_000, inputPort: 'built_in' });
      await inFlightPromise;
      expect(call).toHaveBeenCalledWith('voice.captureStop', { take: inFlightTake });
      expect(onInFlightEnded).toHaveBeenCalledOnce();
    } finally {
      vis.mockRestore();
    }
  });

  it('maps native permission denial to NotAllowedError without falling back to getUserMedia, and preserves old-App fallback', async () => {
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: undefined });
    Object.defineProperty(globalThis, 'AudioContext', { configurable: true, value: undefined });

    installIosBridge(
      { voice: 1, voicePermissionRequest: 1, voiceCapture: 2 },
      async (method) => {
        if (method === 'voice.permission') return { state: 'prompt' };
        if (method === 'voice.requestPermission') return { state: 'denied' };
        return null;
      },
    );
    await expect(startVoiceInputTest()).rejects.toMatchObject({ name: 'NotAllowedError' });

    // Inactive/App Lock returning prompt throws a non-NotAllowedError (stays prompt, never starts capture).
    const { call } = installIosBridge(
      { voice: 1, voicePermissionRequest: 1, voiceCapture: 2 },
      async (method) => {
        if (method === 'voice.permission') return { state: 'prompt' };
        if (method === 'voice.requestPermission') return { state: 'prompt' };
        return null;
      },
    );
    await expect(startVoiceInputTest()).rejects.toThrow('Microphone permission unavailable');
    expect(call).not.toHaveBeenCalledWith('voice.captureStart', expect.anything());

    // Old App (no voicePermissionRequest, permission prompt): falls back to WebKit getUserMedia.
    const getUserMedia = vi.fn().mockRejectedValue(new DOMException('Denied', 'NotAllowedError'));
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia } });
    installIosBridge(
      { voice: 1, voiceCapture: 2 },
      async (method) => (method === 'voice.permission' ? { state: 'prompt' } : null),
    );
    await expect(startVoiceInputTest()).rejects.toMatchObject({ name: 'NotAllowedError' });
    expect(getUserMedia).toHaveBeenCalledOnce();

    // Android shell stays on the selected-device WebKit path so non-default picker selections are honored.
    getUserMedia.mockClear();
    writeVoiceInputSelection('android-usb-mic');
    const androidCall = vi.fn(async () => null);
    Object.defineProperty(window, 'avibeNative', {
      configurable: true,
      writable: true,
      value: {
        contract: 1,
        platform: 'android',
        shellVersion: '1.0 (1)',
        capabilities: { voice: 1, voiceCapture: 1 },
        call: androidCall,
        on: () => () => undefined,
      },
    });
    await expect(startVoiceInputTest()).rejects.toMatchObject({ name: 'NotAllowedError' });
    expect(getUserMedia).toHaveBeenCalledWith({ audio: { deviceId: { exact: 'android-usb-mic' } } });
    expect(androidCall).not.toHaveBeenCalledWith('voice.captureStart', expect.anything());
    writeVoiceInputSelection(SYSTEM_DEFAULT_VOICE_INPUT);
  });
});
