// SCRATCH (the voice lab), a proposal: the voice a partner speaks with, as its settings show it. Whoever holds
// the page says, partner by partner, which voice is in force and how its sheet opens; a partner on another
// Avibe has none.
import { createContext, useContext } from 'react';

export interface PartnerVoiceEntry {
  /** The name of the voice in force: the default's until another was chosen. */
  name: string;
  onOpen: () => void;
}

export const PartnerVoiceContext = createContext<(handle: string) => PartnerVoiceEntry | null>(() => null);

export function usePartnerVoice(handle: string | null): PartnerVoiceEntry | null {
  const of = useContext(PartnerVoiceContext);
  return handle ? of(handle) : null;
}
