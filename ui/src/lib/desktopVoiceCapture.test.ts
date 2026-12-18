/* @vitest-environment jsdom */

import { afterEach, describe, expect, it, vi } from 'vitest';

import { noteAppVoice } from './appVoice';
import { hasDesktopNativeVoiceCapture } from './desktopShell';
import {
  DESKTOP_VOICE_EVENT,
  desktopVoiceAdopt,
  desktopVoiceBridge,
  desktopVoicePermission,
  desktopVoicePrepare,
  desktopVoiceStart,
  desktopVoiceStop,
  listDesktopVoiceInputDevices,
  onDesktopVoiceEvent,
  sanitizeDesktopDeviceUid,
} from './desktopVoiceCapture';
import {
  hasNativeVoiceCapture,
  hasNativeVoiceHold,
  isNativeShell,
  nativeVoiceCaptureStart,
  nativeVoicePermission,
} from './native';

type DesktopWindow = Window & {
  __AVIBE_DESKTOP_SHELL__?: true;
  __AVIBE_DESKTOP_VOICE__?: 1;
  __AVIBE_DESKTOP_VERSION__?: string;
  __TAURI_INTERNALS__?: { invoke?: ReturnType<typeof vi.fn> };
};

const clearDesktopVoiceGlobals = () => {
  const win = window as DesktopWindow;
  delete win.__AVIBE_DESKTOP_SHELL__;
  delete win.__AVIBE_DESKTOP_VOICE__;
  delete win.__AVIBE_DESKTOP_VERSION__;
  delete win.__TAURI_INTERNALS__;
};

const installDesktopVoice = (invoke = vi.fn()) => {
  const win = window as DesktopWindow;
  win.__AVIBE_DESKTOP_SHELL__ = true;
  win.__AVIBE_DESKTOP_VOICE__ = 1;
  win.__AVIBE_DESKTOP_VERSION__ = '3.3.0';
  win.__TAURI_INTERNALS__ = { invoke };
  return invoke;
};

afterEach(() => {
  clearDesktopVoiceGlobals();
  noteAppVoice({ app_hold: true });
  vi.restoreAllMocks();
});

describe('macOS Desktop native voice capture bridge', () => {
  it('requires shell marker, voice marker, and Tauri invoke, and never sets phone shell flags', () => {
    clearDesktopVoiceGlobals();
    expect(hasDesktopNativeVoiceCapture()).toBe(false);
    expect(desktopVoiceBridge()).toBeNull();
    expect(hasNativeVoiceCapture()).toBe(false);

    const win = window as DesktopWindow;
    win.__AVIBE_DESKTOP_SHELL__ = true;
    win.__TAURI_INTERNALS__ = { invoke: vi.fn() };
    // Older Desktop / Windows without __AVIBE_DESKTOP_VOICE__ falls back to Web Audio.
    expect(hasDesktopNativeVoiceCapture()).toBe(false);
    expect(desktopVoiceBridge()).toBeNull();
    expect(hasNativeVoiceCapture()).toBe(false);

    win.__AVIBE_DESKTOP_VOICE__ = 1;
    delete win.__TAURI_INTERNALS__;
    expect(hasDesktopNativeVoiceCapture()).toBe(false);

    installDesktopVoice();
    expect(hasDesktopNativeVoiceCapture()).toBe(true);
    expect(hasNativeVoiceCapture()).toBe(true);
    // Phone shell flags stay strictly false on Desktop.
    expect(isNativeShell()).toBe(false);
    expect(hasNativeVoiceHold()).toBe(false);

    const bridge = desktopVoiceBridge();
    expect(bridge).not.toBeNull();
    expect(bridge?.contract).toBe(1);
    expect(bridge?.platform).toBe('macos');
    expect(bridge?.capabilities).toEqual({ voice: 1, voiceCapture: 1 });
  });

  it('forwards permission, prepare, start, adopt, stop, and device enumeration over Tauri IPC', async () => {
    const invoke = installDesktopVoice(
      vi.fn(async (cmd: string) => {
        switch (cmd) {
          case 'desktop_voice_permission':
            return { state: 'undetermined' };
          case 'desktop_voice_prepare':
            return null;
          case 'desktop_voice_start':
            return { sampleRate: 16_000, engineMs: 22, firstBufferMs: 48, deviceFallback: false };
          case 'desktop_voice_adopt':
            return { sampleRate: 16_000, engineMs: 14, firstBufferMs: 36, bufferedBytes: 6400, deviceFallback: true };
          case 'desktop_voice_stop':
            return null;
          case 'desktop_voice_list_devices':
            return [
              { uid: 'BuiltInMic', label: 'MacBook Pro Microphone' },
              { uid: 'USB-1', label: 'Studio USB Mic' },
            ];
          default:
            throw new Error(`unexpected command ${cmd}`);
        }
      }),
    );

    expect(await desktopVoicePermission()).toBe('undetermined');
    // Voice bridge maps macOS undetermined -> NativeVoicePermission 'prompt'.
    expect(await nativeVoicePermission()).toBe('prompt');

    await desktopVoicePrepare();
    expect(invoke).toHaveBeenCalledWith('desktop_voice_prepare');

    const started = await desktopVoiceStart('take_1', { early: true, deviceUid: 'USB-1' });
    expect(started.sampleRate).toBe(16_000);
    expect(invoke).toHaveBeenCalledWith('desktop_voice_start', {
      take: 'take_1',
      early: true,
      deviceUid: 'USB-1',
    });

    const adopted = await desktopVoiceAdopt('take_1');
    expect(adopted).toMatchObject({ sampleRate: 16_000, bufferedBytes: 6400, deviceFallback: true });
    expect(invoke).toHaveBeenCalledWith('desktop_voice_adopt', { take: 'take_1' });

    await nativeVoiceCaptureStart('take_2', { deviceUid: 'BuiltInMic' });
    expect(invoke).toHaveBeenCalledWith('desktop_voice_start', {
      take: 'take_2',
      deviceUid: 'BuiltInMic',
    });

    await desktopVoiceStop('take_2');
    expect(invoke).toHaveBeenCalledWith('desktop_voice_stop', { take: 'take_2' });

    expect(await listDesktopVoiceInputDevices()).toEqual([
      { deviceId: 'BuiltInMic', label: 'MacBook Pro Microphone' },
      { deviceId: 'USB-1', label: 'Studio USB Mic' },
    ]);
  });

  it('delivers valid avibe:desktop-voice CustomEvents and ignores malformed ones', () => {
    const received: unknown[] = [];
    const unsubscribe = onDesktopVoiceEvent((event) => received.push(event));

    window.dispatchEvent(new CustomEvent(DESKTOP_VOICE_EVENT, { detail: null }));
    window.dispatchEvent(new CustomEvent(DESKTOP_VOICE_EVENT, { detail: { pcm: 'AA==' } }));
    window.dispatchEvent(new CustomEvent(DESKTOP_VOICE_EVENT, { detail: { take: 't1', pcm: 'AQID' } }));
    window.dispatchEvent(new CustomEvent(DESKTOP_VOICE_EVENT, { detail: { take: 't1', ended: true, reason: 'route' } }));

    expect(received).toEqual([
      { take: 't1', pcm: 'AQID' },
      { take: 't1', ended: true, reason: 'route' },
    ]);

    unsubscribe();
    window.dispatchEvent(new CustomEvent(DESKTOP_VOICE_EVENT, { detail: { take: 't1', pcm: 'AAAA' } }));
    expect(received).toHaveLength(2);
  });

  it('disables desktopVoiceBridge when app_hold is false and sanitizes invalid device UIDs', async () => {
    const invoke = installDesktopVoice(vi.fn(async () => ({ sampleRate: 16_000 })));

    expect(desktopVoiceBridge()).not.toBeNull();
    noteAppVoice({ app_hold: false });
    expect(desktopVoiceBridge()).toBeNull();
    expect(hasNativeVoiceCapture()).toBe(false);
    noteAppVoice({ app_hold: true });
    expect(desktopVoiceBridge()).not.toBeNull();

    expect(sanitizeDesktopDeviceUid('BuiltInMic')).toBe('BuiltInMic');
    expect(sanitizeDesktopDeviceUid('default')).toBeUndefined();
    expect(sanitizeDesktopDeviceUid('')).toBeUndefined();
    expect(sanitizeDesktopDeviceUid('bad\nuid')).toBeUndefined();
    expect(sanitizeDesktopDeviceUid('bad\0uid')).toBeUndefined();
    expect(sanitizeDesktopDeviceUid('u'.repeat(257))).toBeUndefined();

    // Passing an invalid UID silently omits deviceUid so Rust uses system default.
    await desktopVoiceStart('take_safe', { deviceUid: 'bad\nuid' });
    expect(invoke).toHaveBeenCalledWith('desktop_voice_start', { take: 'take_safe' });
  });
});
