import { takeSound } from './oneSound';
import { appVoiceEnabled } from './appVoice';
import { hasDesktopNativeVoiceCapture } from './desktopShell';
import { listDesktopVoiceInputDevices, sanitizeDesktopDeviceUid } from './desktopVoiceCapture';

const VOICE_INPUT_STORAGE_KEY = 'avibe.voiceInput.deviceId';
const DESKTOP_VOICE_INPUT_STORAGE_KEY = 'avibe.voiceInput.desktopDeviceUid';

export const SYSTEM_DEFAULT_VOICE_INPUT = 'default' as const;

export type VoiceInputSelection = typeof SYSTEM_DEFAULT_VOICE_INPUT | string;

export type VoiceInputDevice = {
  deviceId: string;
  label: string;
};

export type VoiceInputStreamOptions = {
  /** Takes the fallback notice itself; otherwise `VOICE_INPUT_FALLBACK_EVENT` announces it. */
  onDeviceFallback?: () => void;
};

/**
 * Dispatched on `window` once per recording that falls back from an
 * unavailable selected microphone to the system input, unless the caller took
 * the notice (`onDeviceFallback`). One app-level listener tells the user, so
 * every recording path keeps the setting's promise without its own UI.
 */
export const VOICE_INPUT_FALLBACK_EVENT = 'avibe:voice-input-fallback';

const storage = (): Storage | null => {
  if (typeof window === 'undefined') return null;
  try {
    return window.localStorage;
  } catch {
    return null;
  }
};

const isDesktopNativeVoiceInput = (): boolean => (
  hasDesktopNativeVoiceCapture() && appVoiceEnabled()
);

const activeStorageKey = (): string => (
  isDesktopNativeVoiceInput() ? DESKTOP_VOICE_INPUT_STORAGE_KEY : VOICE_INPUT_STORAGE_KEY
);

export const readVoiceInputSelection = (): VoiceInputSelection => {
  const value = storage()?.getItem(activeStorageKey());
  if (!value) return SYSTEM_DEFAULT_VOICE_INPUT;
  if (isDesktopNativeVoiceInput()) {
    return sanitizeDesktopDeviceUid(value) ?? SYSTEM_DEFAULT_VOICE_INPUT;
  }
  return value;
};

export const writeVoiceInputSelection = (selection: VoiceInputSelection): boolean => {
  const target = storage();
  if (!target) return false;
  const key = activeStorageKey();
  try {
    if (selection === SYSTEM_DEFAULT_VOICE_INPUT) target.removeItem(key);
    else target.setItem(key, selection);
    return true;
  } catch {
    return false;
  }
};

const mediaDevices = (): MediaDevices | null => (
  typeof navigator !== 'undefined' && navigator.mediaDevices ? navigator.mediaDevices : null
);

export const listVoiceInputDevices = async (): Promise<VoiceInputDevice[]> => {
  if (hasDesktopNativeVoiceCapture() && appVoiceEnabled()) {
    return listDesktopVoiceInputDevices();
  }
  const devices = await mediaDevices()?.enumerateDevices?.();
  if (!devices) return [];
  return devices
    .filter((device) => device.kind === 'audioinput' && device.deviceId)
    .map((device) => ({
      deviceId: device.deviceId,
      label: device.label,
    }));
};

const isUnavailableSelectedDevice = (error: unknown): boolean => (
  error instanceof DOMException
    ? error.name === 'NotFoundError' || error.name === 'OverconstrainedError'
    : error instanceof Error && (error.name === 'NotFoundError' || error.name === 'OverconstrainedError')
);

/**
 * Opens the input selected in this browser profile. A missing saved device is
 * retried with the system input before the new recording starts; a live stream
 * is never switched after capture has begun.
 */
export const requestVoiceInputStream = async (
  options: VoiceInputStreamOptions = {},
): Promise<MediaStream> => {
  const devices = mediaDevices();
  if (!devices?.getUserMedia) throw new Error('Microphone capture unavailable');
  // What is being read aloud must not be heard as his words.
  takeSound();

  const selection = readVoiceInputSelection();
  if (selection === SYSTEM_DEFAULT_VOICE_INPUT) {
    return devices.getUserMedia({ audio: true });
  }

  try {
    return await devices.getUserMedia({ audio: { deviceId: { exact: selection } } });
  } catch (error) {
    if (!isUnavailableSelectedDevice(error)) throw error;
    if (options.onDeviceFallback) {
      options.onDeviceFallback();
      return devices.getUserMedia({ audio: true });
    }
    const stream = await devices.getUserMedia({ audio: true });
    window.dispatchEvent(new Event(VOICE_INPUT_FALLBACK_EVENT));
    return stream;
  }
};

export const voiceInputStorageKey = VOICE_INPUT_STORAGE_KEY;
export const desktopVoiceInputStorageKey = DESKTOP_VOICE_INPUT_STORAGE_KEY;
