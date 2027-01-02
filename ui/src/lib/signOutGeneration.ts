// A counter every tab of this origin shares through localStorage, bumped when a
// reader's local snapshots are forgotten (sign-out, revocation). A tab captures
// it when it learns its reader and refuses to write snapshots once it has
// moved: a document-local flag cannot fence another tab, and another tab's
// pending write would restore what the sign-out removed.

export const SIGN_OUT_GENERATION_KEY = 'avibe.sign-out-generation.v1';
export const SIGN_OUT_HOME_KEY = 'avibe.sign-out-home.v1';
export const HOME_VOICE_SIGNOUT_GEN_PREFIX = 'avibe.voice-signout-gen.v1.';

export function readSignOutGeneration(): number {
  try {
    const raw = window.localStorage.getItem(SIGN_OUT_GENERATION_KEY);
    const value = raw === null ? 0 : Number(raw);
    return Number.isFinite(value) ? value : 0;
  } catch {
    return 0;
  }
}

export function bumpSignOutGeneration(departingHomeMark?: string | null): void {
  const next = readSignOutGeneration() + 1;
  // Store home metadata in its own try/catch so QuotaExceededError on the
  // auxiliary key can NEVER prevent advancing the sign-out generation fence.
  try {
    if (departingHomeMark) {
      window.localStorage.setItem(SIGN_OUT_HOME_KEY, `${next}:${departingHomeMark}`);
    } else {
      window.localStorage.removeItem(SIGN_OUT_HOME_KEY);
    }
  } catch {
    try {
      window.localStorage.removeItem(SIGN_OUT_HOME_KEY);
    } catch {
      // Ignore storage error; proceed to advance the generation counter.
    }
  }
  try {
    window.localStorage.setItem(SIGN_OUT_GENERATION_KEY, String(next));
  } catch {
    // Without storage there is nothing persisted to fence either.
  }
}

export function readSignOutHomeMarkForGeneration(generation: number = readSignOutGeneration()): string | null {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return null;
    const raw = window.localStorage.getItem(SIGN_OUT_HOME_KEY);
    if (!raw) return null;
    const sep = raw.indexOf(':');
    if (sep <= 0) return null;
    const storedGen = Number(raw.slice(0, sep));
    if (!Number.isFinite(storedGen) || storedGen !== generation) return null;
    const homeMark = raw.slice(sep + 1);
    return homeMark || null;
  } catch {
    return null;
  }
}

export function readHomeVoiceSignOutGeneration(homeMark: string): number {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return 0;
    const raw = window.localStorage.getItem(`${HOME_VOICE_SIGNOUT_GEN_PREFIX}${encodeURIComponent(homeMark)}`);
    const value = raw === null ? 0 : Number(raw);
    return Number.isFinite(value) && value >= 0 ? value : 0;
  } catch {
    return 0;
  }
}

export function bumpHomeVoiceSignOutGeneration(homeMark: string): { generation: number; persisted: boolean } {
  const next = readHomeVoiceSignOutGeneration(homeMark) + 1;
  try {
    if (typeof window !== 'undefined' && window.localStorage) {
      window.localStorage.setItem(`${HOME_VOICE_SIGNOUT_GEN_PREFIX}${encodeURIComponent(homeMark)}`, String(next));
      return { generation: next, persisted: true };
    }
  } catch {
    // Caller awaits direct IndexedDB cleanup when storage cannot persist the fence.
  }
  return { generation: next, persisted: false };
}
