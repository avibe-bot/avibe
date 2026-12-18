import { appVoiceEnabled } from './appVoice';
import { hasDesktopNativeVoiceCapture } from './desktopShell';
import type { AvibeNative } from './native';
import type { VoiceInputDevice } from './voiceInput';

export const DESKTOP_VOICE_EVENT = 'avibe:desktop-voice';
const MAX_DESKTOP_DEVICE_UID_BYTES = 256;

const hasControlChar = (value: string): boolean => {
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index);
    if (code < 0x20 || (code >= 0x7f && code <= 0x9f)) return true;
  }
  return false;
};

/**
 * Validates a CoreAudio input device UID before passing it across Tauri IPC.
 * Invalid, empty, or `'default'` values return `undefined` so Rust cleanly
 * falls back to the system default input instead of rejecting with `invalid_device`.
 */
export function sanitizeDesktopDeviceUid(uid: string | undefined | null): string | undefined {
  if (typeof uid !== 'string' || !uid || uid === 'default') return undefined;
  if (hasControlChar(uid)) return undefined;
  const byteLength = typeof TextEncoder === 'function'
    ? new TextEncoder().encode(uid).length
    : uid.length;
  if (byteLength === 0 || byteLength > MAX_DESKTOP_DEVICE_UID_BYTES) return undefined;
  return uid;
}

export type DesktopVoicePermissionState = 'granted' | 'denied' | 'undetermined';

export type DesktopVoiceStarted = {
  sampleRate: number;
  early?: boolean;
  engineMs?: number;
  firstBufferMs?: number;
  bufferedBytes?: number;
  deviceFallback?: boolean;
};

export type DesktopVoiceDevice = {
  uid: string;
  label: string;
};

export type DesktopVoiceEvent = {
  take: string;
  pcm?: string;
  ended?: boolean;
  reason?: string;
};

type ShellInvoke = (command: string, args?: Record<string, unknown>) => Promise<unknown>;

const desktopVoiceInvoke = (): ShellInvoke | null => {
  if (!hasDesktopNativeVoiceCapture()) return null;
  const internals = (window as unknown as { __TAURI_INTERNALS__?: { invoke?: ShellInvoke } }).__TAURI_INTERNALS__;
  return typeof internals?.invoke === 'function' ? internals.invoke.bind(internals) : null;
};

const normalizeDesktopVoiceError = (error: unknown): { code: string; message: string } => {
  if (typeof error === 'string') return { code: 'failed', message: error };
  if (error && typeof error === 'object') {
    const code = (error as { code?: unknown }).code;
    const message = (error as { message?: unknown }).message;
    if (typeof message === 'string') {
      return { code: typeof code === 'string' && code ? code : 'failed', message };
    }
  }
  return { code: 'failed', message: 'other' };
};

export async function desktopVoicePermission(): Promise<DesktopVoicePermissionState | null> {
  const invoke = desktopVoiceInvoke();
  if (!invoke) return null;
  try {
    const result = (await invoke('desktop_voice_permission')) as { state?: unknown } | null;
    const state = result?.state;
    if (state === 'granted' || state === 'denied' || state === 'undetermined') return state;
    return null;
  } catch {
    return null;
  }
}

export async function desktopVoicePrepare(): Promise<void> {
  const invoke = desktopVoiceInvoke();
  if (!invoke) return;
  await invoke('desktop_voice_prepare');
}

export async function desktopVoiceStart(
  take: string,
  options?: { early?: boolean; deviceUid?: string },
): Promise<DesktopVoiceStarted> {
  const invoke = desktopVoiceInvoke();
  if (!invoke) throw { code: 'unavailable', message: 'Desktop native voice capture is unavailable.' };
  const args: Record<string, unknown> = { take };
  if (options?.early) args.early = true;
  const safeDeviceUid = sanitizeDesktopDeviceUid(options?.deviceUid);
  if (safeDeviceUid) args.deviceUid = safeDeviceUid;
  try {
    return (await invoke('desktop_voice_start', args)) as DesktopVoiceStarted;
  } catch (error) {
    throw normalizeDesktopVoiceError(error);
  }
}

export async function desktopVoiceAdopt(take: string): Promise<DesktopVoiceStarted> {
  const invoke = desktopVoiceInvoke();
  if (!invoke) throw { code: 'unavailable', message: 'Desktop native voice capture is unavailable.' };
  try {
    return (await invoke('desktop_voice_adopt', { take })) as DesktopVoiceStarted;
  } catch (error) {
    throw normalizeDesktopVoiceError(error);
  }
}

export async function desktopVoiceStop(take: string): Promise<void> {
  const invoke = desktopVoiceInvoke();
  if (!invoke) return;
  try {
    await invoke('desktop_voice_stop', { take });
  } catch {
    // Capture may already have ended natively.
  }
}

export async function listDesktopVoiceInputDevices(): Promise<VoiceInputDevice[]> {
  const invoke = desktopVoiceInvoke();
  if (!invoke) return [];
  const raw = await invoke('desktop_voice_list_devices');
  if (!Array.isArray(raw)) return [];
  const devices: VoiceInputDevice[] = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const { uid, label } = item as { uid?: unknown; label?: unknown };
    if (typeof uid === 'string' && uid && typeof label === 'string') {
      devices.push({ deviceId: uid, label });
    }
  }
  return devices;
}

export function onDesktopVoiceEvent(handler: (event: DesktopVoiceEvent) => void): () => void {
  if (typeof window === 'undefined') return () => undefined;
  const listener = (raw: Event) => {
    const detail = (raw as CustomEvent<unknown>).detail;
    if (!detail || typeof detail !== 'object') return;
    const event = detail as Partial<DesktopVoiceEvent>;
    if (typeof event.take !== 'string') return;
    handler({
      take: event.take,
      ...(typeof event.pcm === 'string' ? { pcm: event.pcm } : {}),
      ...(event.ended === true ? { ended: true } : {}),
      ...(typeof event.reason === 'string' ? { reason: event.reason } : {}),
    });
  };
  window.addEventListener(DESKTOP_VOICE_EVENT, listener);
  return () => window.removeEventListener(DESKTOP_VOICE_EVENT, listener);
}

/**
 * Returns an AvibeNative-compatible voice bridge for macOS Desktop native
 * AVAudioEngine capture, or null outside macOS Desktop with the voice marker
 * or while `audio_asr.app_hold` has disabled App capture.
 */
export function desktopVoiceBridge(): AvibeNative | null {
  if (!hasDesktopNativeVoiceCapture() || !appVoiceEnabled()) return null;
  return {
    contract: 1,
    platform: 'macos',
    shellVersion: typeof window !== 'undefined' && typeof window.__AVIBE_DESKTOP_VERSION__ === 'string'
      ? window.__AVIBE_DESKTOP_VERSION__
      : '',
    capabilities: { voice: 1, voiceCapture: 1 },
    async call<T>(method: string, params: Record<string, unknown> = {}): Promise<T> {
      switch (method) {
        case 'voice.permission': {
          const state = await desktopVoicePermission();
          if (!state) return null as T;
          const mapped = state === 'undetermined' ? 'prompt' : state;
          return { state: mapped } as T;
        }
        case 'voice.capturePrepare': {
          await desktopVoicePrepare();
          return null as T;
        }
        case 'voice.captureStart': {
          const take = typeof params.take === 'string' ? params.take : '';
          const deviceUid = typeof params.deviceUid === 'string' && params.deviceUid
            ? params.deviceUid
            : undefined;
          return (await desktopVoiceStart(take, deviceUid ? { deviceUid } : undefined)) as T;
        }
        case 'voice.captureStop': {
          const take = typeof params.take === 'string' ? params.take : '';
          await desktopVoiceStop(take);
          return null as T;
        }
        default:
          throw { code: 'unavailable', message: `Unsupported desktop voice method: ${method}` };
      }
    },
    on(event: string, handler: (payload: unknown) => void): () => void {
      if (event !== 'voice.capture') return () => undefined;
      return onDesktopVoiceEvent(handler);
    },
  };
}
