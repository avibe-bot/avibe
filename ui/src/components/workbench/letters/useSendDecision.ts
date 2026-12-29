// His answer to a letter of ours that waits for 「发送」, the same in the open thread and on the card in the partner's chat.
import { useCallback, useRef, useState } from 'react';

import type { MailLetter } from '../contacts/threads/threadsModel';
import { FriendsApiError } from './friendsApi';
import { decideLetter } from './threadsApi';

type Answer = 'send' | 'decline';

export function useSendDecision(refresh: () => Promise<void>) {
  const [deciding, setDeciding] = useState<{ letterId: string; answer: Answer } | null>(null);
  const [changedLetterId, setChangedLetterId] = useState<string | null>(null);
  /** The letter about which neither a yes nor a no came back. What is read then shows whether it was done. */
  const [failedLetterId, setFailedLetterId] = useState<string | null>(null);
  /** The address he had chosen and that this partner does not have any more: nothing was sent, and which one goes out next is another. */
  const [failedFrom, setFailedFrom] = useState<string | null>(null);
  const busy = useRef(false);
  const decide = useCallback(async (letter: MailLetter | undefined, answer: Answer, from?: string) => {
    if (busy.current || !letter?.digest) return;
    busy.current = true;
    setDeciding({ letterId: letter.id, answer });
    setChangedLetterId(null);
    setFailedLetterId(null);
    setFailedFrom(null);
    try {
      await decideLetter(letter.id, answer, letter.digest, from);
    } catch (err) {
      if (err instanceof FriendsApiError && err.refusal.error === 'changed') setChangedLetterId(letter.id);
      else setFailedLetterId(letter.id);
      if (err instanceof FriendsApiError && err.refusal.error === 'not_your_address') setFailedFrom(from ?? null);
    }
    // Both buttons rest until the page knows what stands there now.
    await refresh().catch(() => undefined);
    busy.current = false;
    setDeciding(null);
  }, [refresh]);
  return { deciding, changedLetterId, failedLetterId, failedFrom, decide };
}
