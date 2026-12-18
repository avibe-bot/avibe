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
