// Whether the one list of topics is on, for the code that stands above the
// authorization boundary and so cannot read its context: the provider that holds
// the list. The boundary tells it, in a layout effect, before anything asks for
// the list's first read. Components read `useTopicListEnabled`.

let on = false;
// The server answered 409 `topic_list_disabled`: the switch went off under an open
// page, whose last `/api/session` still says on. Holds until that answer changes.
let refused = false;
let teller = 0;
const listeners = new Set<() => void>();

const set = (next: boolean) => {
  if (next === on) return;
  on = next;
  refused = false;
  for (const listener of [...listeners]) listener();
};

export const isTopicListOn = (): boolean => on && !refused;
export const isTopicListRefused = (): boolean => refused;

/** What the current reader's session says. Undone when the boundary goes away (a
 *  sign-out, a revocation), but not when another one takes its place at once. */
export function tellTopicListSwitch(next: boolean): () => void {
  teller += 1;
  const mine = teller;
  set(next);
  return () => {
    queueMicrotask(() => {
      if (mine === teller) set(false);
    });
  };
}

export function refuseTopicList(): void {
  if (refused || !on) return;
  refused = true;
  for (const listener of [...listeners]) listener();
}

export function subscribeTopicListSwitch(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}
