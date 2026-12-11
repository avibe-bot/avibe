import { isVoiceCaptureActive as coreIsVoiceCaptureActive } from './voiceRuntimeCore';

export type VoiceRuntime = typeof import('./voiceRuntime');

let loadedRuntime: VoiceRuntime | null = null;
let pendingRuntime: Promise<VoiceRuntime> | null = null;

export function getLoadedVoiceRuntime(): VoiceRuntime | null {
  return loadedRuntime;
}

export function loadVoiceRuntime(): Promise<VoiceRuntime> {
  if (loadedRuntime) return Promise.resolve(loadedRuntime);
  pendingRuntime ??= import('./voiceRuntime').then(
    (runtime) => {
      loadedRuntime = runtime;
      return runtime;
    },
    (error) => {
      pendingRuntime = null;
      throw error;
    },
  );
  return pendingRuntime;
}

/** Checks active capture synchronously: uses the loaded runtime's export when available
 *  (preserving test mocks on `voiceRecording.isVoiceCaptureActive`) and the core lock otherwise. */
export function isAnyVoiceCaptureActive(): boolean {
  if (loadedRuntime) return loadedRuntime.isVoiceCaptureActive();
  return coreIsVoiceCaptureActive();
}

export const VoiceRuntimePrefetch = {
  preload: () => loadVoiceRuntime(),
};
