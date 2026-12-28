import type { Passage } from '../../../lib/letters';
import { lightUp } from '../../../lib/lightUp';

let pendingLightTimer: number | null = null;

/** The words he chose light up once where they stand, once the chat has landed on their message. */
export function lightWhenThere(messageId: string, words: string, passage: Passage | null): void {
  if (typeof window === 'undefined' || typeof document === 'undefined') return;
  if (pendingLightTimer !== null) {
    window.clearTimeout(pendingLightTimer);
    pendingLightTimer = null;
  }
  let tries = 0;
  const look = () => {
    pendingLightTimer = null;
    tries += 1;
    const row = document.querySelector(`[data-message-id="${CSS.escape(messageId)}"]`);
    const bubble = row?.querySelector<HTMLElement>('[data-message-bubble], [data-own-bubble]');
    if (bubble) {
      // After the page has come to rest on the message.
      pendingLightTimer = window.setTimeout(() => {
        pendingLightTimer = null;
        if (bubble.isConnected) lightUp(bubble, words, passage ?? undefined);
      }, 650);
      return;
    }
    if (tries < 30) pendingLightTimer = window.setTimeout(look, 120);
  };
  pendingLightTimer = window.setTimeout(look, 120);
}
