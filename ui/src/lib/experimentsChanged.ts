// An experiment was turned on or off, in this window or another one. Which ones are
// on is `/api/session`'s to say, and the route guard owns that read, so whoever
// learns of a change only says that there was one.

export const EXPERIMENTS_CHANGED_EVENT = 'avibe.experiments-changed';

export type ShownExperiments = {
  revise_latest: boolean;
  topic_list: boolean;
};

let shown: ShownExperiments | null = null;

export const getShownExperiments = (): ShownExperiments | null => shown;

export function setShownExperiments(next: ShownExperiments | null): void {
  shown = next;
}

export function announceExperimentsChanged(): void {
  window.dispatchEvent(new Event(EXPERIMENTS_CHANGED_EVENT));
}
