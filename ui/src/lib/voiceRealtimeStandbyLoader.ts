export type VoiceRealtimeStandbyModule = typeof import('./voiceRealtimeStandby');

let loadedStandby: VoiceRealtimeStandbyModule | null = null;
let pendingStandby: Promise<VoiceRealtimeStandbyModule> | null = null;

/** Returns the already-loaded standby module synchronously so chat-to-chat remounts
 *  retain the warm socket before the departing Composer's `setTimeout(0)` leave timer
 *  fires (in Chromium, even an already-loaded dynamic `import()` resolves after `setTimeout(0)`). */
export function getLoadedVoiceRealtimeStandby(): VoiceRealtimeStandbyModule | null {
  return loadedStandby;
}

export function loadVoiceRealtimeStandby(): Promise<VoiceRealtimeStandbyModule> {
  if (loadedStandby) return Promise.resolve(loadedStandby);
  pendingStandby ??= import('./voiceRealtimeStandby').then(
    (mod) => {
      loadedStandby = mod;
      return mod;
    },
    (error) => {
      pendingStandby = null;
      throw error;
    },
  );
  return pendingStandby;
}
