// One sound at a time on this page: whoever begins, a message read aloud, a voice's sample or the microphone, ends the
// one before.
let stopHolder: (() => void) | null = null;

/** This one begins. `stop` ends it when another does; the microphone, which nothing ends, gives none. */
export function takeSound(stop?: () => void): void {
  const before = stopHolder;
  stopHolder = stop ?? null;
  if (before !== stopHolder) before?.();
}

/** This one is over by itself. */
export function leaveSound(stop: () => void): void {
  if (stopHolder === stop) stopHolder = null;
}
