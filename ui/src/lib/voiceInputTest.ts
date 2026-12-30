import { appVoiceEnabled } from './appVoice';
import { hasDesktopNativeVoiceCapture } from './desktopShell';
import {
  desktopVoiceStart,
  desktopVoiceStop,
  onDesktopVoiceEvent,
  sanitizeDesktopDeviceUid,
} from './desktopVoiceCapture';
import {
  hasNativeVoiceCapture,
  hasNativeVoicePermissionRequest,
  isAndroidNativeShell,
  nativeVoiceCaptureStart,
  nativeVoiceCaptureStop,
  nativeVoicePermission,
  nativeVoiceRequestPermission,
  onNativeVoiceCapture,
} from './native';
import { createVoiceLevel, type VoiceLevel } from './voiceLevel';
import {
  readVoiceInputSelection,
  requestVoiceInputStream,
  SYSTEM_DEFAULT_VOICE_INPUT,
  VOICE_INPUT_FALLBACK_EVENT,
  type VoiceInputStreamOptions,
} from './voiceInput';

export type VoiceInputTest = {
  level: VoiceLevel;
  stream: MediaStream;
  stop: () => void;
};

export type VoiceInputTestOptions = VoiceInputStreamOptions & {
  onStreamEnded?: () => void;
};

type AudioContextConstructor = new () => AudioContext;

const audioContextConstructor = (): AudioContextConstructor | null => {
  const candidate = globalThis.AudioContext;
  return typeof candidate === 'function' ? candidate : null;
};

const emptyDesktopStream = (): MediaStream => (
  typeof MediaStream === 'function'
    ? new MediaStream()
    : { getTracks: () => [], getAudioTracks: () => [] } as unknown as MediaStream
);

const decodeChunkRms = (base64: string): number | null => {
  try {
    const binary = atob(base64);
    const sampleCount = Math.floor(binary.length / 2);
    if (sampleCount === 0) return null;
    let sum = 0;
    for (let index = 0; index < sampleCount; index += 1) {
      const raw = binary.charCodeAt(index * 2) | (binary.charCodeAt(index * 2 + 1) << 8);
      const sample = (raw >= 0x8000 ? raw - 0x10000 : raw) / 0x8000;
      sum += sample * sample;
    }
    return Math.sqrt(sum / sampleCount);
  } catch {
    return null;
  }
};

const desktopStartError = (error: unknown): Error => {
  const message = typeof error === 'string'
    ? error
    : error && typeof error === 'object' && typeof (error as { message?: unknown }).message === 'string'
      ? (error as { message: string }).message
      : 'Microphone test unavailable';
  const mapped = new Error(message);
  if (message === 'permission') mapped.name = 'NotAllowedError';
  else if (message === 'no_device') mapped.name = 'NotFoundError';
  else if (message === 'busy') mapped.name = 'NotReadableError';
  else if (message === 'locked') mapped.name = 'AbortError';
  return mapped;
};

const startDesktopVoiceInputTest = async (
  options: VoiceInputTestOptions,
): Promise<VoiceInputTest> => {
  const take = `t${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`;
  const selection = readVoiceInputSelection();
  const deviceUid = sanitizeDesktopDeviceUid(selection !== SYSTEM_DEFAULT_VOICE_INPUT ? selection : undefined);
  const level = createVoiceLevel();
  const stream = emptyDesktopStream();
  let stopped = false;

  const onVisibilityChange = () => {
    if (stopped || typeof document === 'undefined' || document.visibilityState !== 'hidden') return;
    stop();
    options.onStreamEnded?.();
  };

  const cleanupListeners = () => {
    unsubscribe();
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibilityChange);
    }
  };

  const unsubscribe = onDesktopVoiceEvent((event) => {
    if (event.take !== take || stopped) return;
    if (event.pcm) {
      const rms = decodeChunkRms(event.pcm);
      if (rms !== null) level.set(rms);
    }
    if (event.ended) {
      stopped = true;
      cleanupListeners();
      options.onStreamEnded?.();
    }
  });

  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibilityChange);
  }

  const stop = () => {
    if (stopped) return;
    stopped = true;
    cleanupListeners();
    void desktopVoiceStop(take);
  };

  try {
    const started = await desktopVoiceStart(take, deviceUid ? { deviceUid } : undefined);
    if (stopped) {
      void desktopVoiceStop(take);
      return { level, stream, stop };
    }
    if (started.deviceFallback === true) {
      if (options.onDeviceFallback) options.onDeviceFallback();
      else if (typeof window !== 'undefined') window.dispatchEvent(new Event(VOICE_INPUT_FALLBACK_EVENT));
    }
    return { level, stream, stop };
  } catch (error) {
    stopped = true;
    cleanupListeners();
    throw desktopStartError(error);
  }
};

const startIosNativeVoiceInputTest = async (
  options: VoiceInputTestOptions,
): Promise<VoiceInputTest> => {
  const take = `m${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`;
  const level = createVoiceLevel();
  const stream = emptyDesktopStream();
  let stopped = false;

  const onPageLeave = () => {
    if (stopped) return;
    stop();
    options.onStreamEnded?.();
  };

  const onVisibilityChange = () => {
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
      onPageLeave();
    }
  };

  const cleanupListeners = () => {
    unsubscribe();
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibilityChange);
    }
    if (typeof window !== 'undefined') {
      window.removeEventListener('pagehide', onPageLeave);
    }
  };

  const unsubscribe = onNativeVoiceCapture((event) => {
    if (event.take !== take || stopped) return;
    if (event.pcm) {
      const rms = decodeChunkRms(event.pcm);
      if (rms !== null) level.set(rms);
    }
    if (event.ended) {
      stopped = true;
      cleanupListeners();
      options.onStreamEnded?.();
    }
  }) ?? (() => undefined);

  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibilityChange);
  }
  if (typeof window !== 'undefined') {
    window.addEventListener('pagehide', onPageLeave);
  }

  const stop = () => {
    if (stopped) return;
    stopped = true;
    cleanupListeners();
    void nativeVoiceCaptureStop(take);
  };

  try {
    await nativeVoiceCaptureStart(take);
    if (stopped) {
      void nativeVoiceCaptureStop(take);
      return { level, stream, stop };
    }
    return { level, stream, stop };
  } catch (error) {
    stopped = true;
    cleanupListeners();
    throw desktopStartError(error);
  }
};

/**
 * Opens the selected input for a local-only level test. The stream is never
 * connected to an output, encoded, persisted, or sent to the network.
 */
export const startVoiceInputTest = async (
  options: VoiceInputTestOptions = {},
): Promise<VoiceInputTest> => {
  if (hasDesktopNativeVoiceCapture() && appVoiceEnabled()) {
    return startDesktopVoiceInputTest(options);
  }
  if (hasNativeVoiceCapture() && !hasDesktopNativeVoiceCapture() && appVoiceEnabled()) {
    if (isAndroidNativeShell()) {
      return startIosNativeVoiceInputTest(options);
    }
    const current = await nativeVoicePermission();
    if (current === 'granted') {
      return startIosNativeVoiceInputTest(options);
    }
    if (current === 'denied') {
      throw new DOMException('Microphone permission denied', 'NotAllowedError');
    }
    if (hasNativeVoicePermissionRequest()) {
      const requested = await nativeVoiceRequestPermission();
      if (requested === 'granted') {
        return startIosNativeVoiceInputTest(options);
      }
      if (requested === 'denied') {
        throw new DOMException('Microphone permission denied', 'NotAllowedError');
      }
      throw new Error('Microphone permission unavailable');
    }
    // Older iOS App without `voicePermissionRequest`: keep WebKit's prompt + AudioContext path.
  }
  const stream = await requestVoiceInputStream(options);
  const AudioContext = audioContextConstructor();
  if (!AudioContext) {
    stream.getTracks().forEach((track) => track.stop());
    throw new Error('Audio level testing unavailable');
  }

  let context: AudioContext | null = null;
  let analyser: AnalyserNode | null = null;
  let source: MediaStreamAudioSourceNode | null = null;
  let frame = 0;
  let stopped = false;
  const onEnded = () => {
    if (!stopped) options.onStreamEnded?.();
  };
  const stop = () => {
    if (stopped) return;
    stopped = true;
    // Partial construction must release every acquired resource and preserve the
    // original initialization error even if a cleanup operation itself fails.
    const release = (action: () => void) => { try { action(); } catch { /* Continue cleanup. */ } };
    release(() => cancelAnimationFrame(frame));
    release(() => source?.disconnect());
    release(() => analyser?.disconnect());
    for (const track of stream.getTracks()) {
      release(() => track.removeEventListener('ended', onEnded));
      release(() => track.stop());
    }
    release(() => { void context?.close().catch(() => undefined); });
  };

  try {
    context = new AudioContext();
    const inputAnalyser = context.createAnalyser();
    analyser = inputAnalyser;
    inputAnalyser.fftSize = 2048;
    source = context.createMediaStreamSource(stream);
    source.connect(inputAnalyser);
    const samples = new Float32Array(inputAnalyser.fftSize);
    const level = createVoiceLevel();
    stream.getTracks().forEach((track) => track.addEventListener('ended', onEnded, { once: true }));

    const read = () => {
      if (stopped) return;
      inputAnalyser.getFloatTimeDomainData(samples);
      let sum = 0;
      for (const sample of samples) sum += sample * sample;
      level.set(Math.sqrt(sum / samples.length));
      frame = requestAnimationFrame(read);
    };

    try {
      await context.resume();
    } catch {
      // A context can still begin rendering after the stream has opened.
    }
    read();
    return { level, stream, stop };
  } catch (error) {
    stop();
    throw error;
  }
};
