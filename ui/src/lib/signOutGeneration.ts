// Counter every tab of this origin shares through localStorage, bumped on sign-out/revocation.

export const SIGN_OUT_GENERATION_KEY = 'avibe.sign-out-generation.v1';
export const SIGN_OUT_HOME_KEY = 'avibe.sign-out-home.v1';
export const KNOWN_SIGNOUT_GEN_KEY = 'avibe.sign-out-known-gen.v1';
export const HOME_VOICE_SIGNOUT_GEN_PREFIX = 'avibe.voice-signout-gen.v1.';

function readCounter(key: string, fallback = 0): number {
  try {
    const raw = typeof window !== 'undefined' ? window.localStorage.getItem(key) : null;
    if (raw === null) return fallback;
    const value = Number(raw);
    return Number.isFinite(value) && value >= 0 ? value : 0;
  } catch {
    return fallback;
  }
}

export const readSignOutGeneration = (): number => readCounter(SIGN_OUT_GENERATION_KEY, 0);

/** Highest SIGN_OUT_GENERATION_KEY bumped by a build that knows about `avibe-voice-takes-v2`. */
export const readKnownSignOutGeneration = (): number =>
  readCounter(KNOWN_SIGNOUT_GEN_KEY, readSignOutGeneration());

export function syncKnownSignOutGeneration(gen: number = readSignOutGeneration()): void {
  try { window.localStorage.setItem(KNOWN_SIGNOUT_GEN_KEY, String(gen)); } catch { /* best-effort */ }
}

export function bumpSignOutGeneration(departingHomeMark?: string | null): void {
  const next = readSignOutGeneration() + 1;
  try {
    if (departingHomeMark) window.localStorage.setItem(SIGN_OUT_HOME_KEY, `${next}:${departingHomeMark}`);
    else window.localStorage.removeItem(SIGN_OUT_HOME_KEY);
  } catch {
    try { window.localStorage.removeItem(SIGN_OUT_HOME_KEY); } catch { /* proceed */ }
  }
  try { window.localStorage.setItem(SIGN_OUT_GENERATION_KEY, String(next)); } catch { /* best-effort */ }
  syncKnownSignOutGeneration(next);
}

export function readSignOutHomeMarkForGeneration(generation: number = readSignOutGeneration()): string | null {
  try {
    const raw = typeof window !== 'undefined' ? window.localStorage.getItem(SIGN_OUT_HOME_KEY) : null;
    if (!raw) return null;
    const sep = raw.indexOf(':');
    if (sep <= 0) return null;
    const storedGen = Number(raw.slice(0, sep));
    return Number.isFinite(storedGen) && storedGen === generation ? (raw.slice(sep + 1) || null) : null;
  } catch {
    return null;
  }
}

export const readHomeVoiceSignOutGeneration = (homeMark: string): number =>
  readCounter(`${HOME_VOICE_SIGNOUT_GEN_PREFIX}${encodeURIComponent(homeMark)}`, 0);

export function bumpHomeVoiceSignOutGeneration(homeMark: string): number {
  const next = readHomeVoiceSignOutGeneration(homeMark) + 1;
  try {
    window.localStorage.setItem(`${HOME_VOICE_SIGNOUT_GEN_PREFIX}${encodeURIComponent(homeMark)}`, String(next));
  } catch { /* best-effort */ }
  return next;
}
