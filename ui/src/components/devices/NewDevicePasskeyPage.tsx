// Opened by the browser beside the computer itself: there this Avibe's pages stand at 127.0.0.1, and a passkey is made only at
// its own address. One button. What is asked stands behind the `#`, which no server and no log sees; it leaves the address bar first.
import { useLayoutEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { apiFetch, withApiDeadline } from '@/lib/apiFetch';
import { PasskeyPage, type PasskeyPageState } from './NewDevice';
import { touch, type Question } from './passkeyWay';

/** In the tab's own history entry, for a reload. */
const kept = (): Question | null => (window.history.state as { passkey?: Question } | null)?.passkey ?? null;
const keep = (passkey: Question | null) => window.history.replaceState({ ...window.history.state, passkey }, '', window.location.pathname);

export function NewDevicePasskeyPage() {
  const { t } = useTranslation();
  const [question] = useState<Question | null>(() => {
    const [what, n, user] = window.location.hash.slice(1).split('.');
    return n && user && (what === 'make' || what === 'touch') ? { do: what, n, user } : kept();
  });
  const [state, setState] = useState<PasskeyPageState>(question ? 'ready' : 'late');
  useLayoutEffect(() => keep(question), [question]);

  const make = async () => {
    if (!question) return;
    setState('busy');
    let answer: Record<string, unknown>;
    try {
      answer = await touch(question, t('devices.guard.passkey.keptAs', { host: window.location.hostname }));
    } catch {
      return setState('failed');  // Broken off: the question still stands.
    }
    const judge = () => withApiDeadline(20_000, undefined, async (signal) => {
      const response = await apiFetch('/auth/new-device/passkey', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ answer }), signal });
      if (!response.ok) throw new Error(String(response.status));
      return (await response.json() as { state?: string }).state;
    });
    const said = await judge().catch(() => null);
    // Whatever was said, the question is used up. With the word of it lost, the page he came from shows how it stands.
    keep(null);
    setState(said === 'made' || said === 'counts' ? 'done' : 'late');
    return undefined;
  };

  return <PasskeyPage again={question?.do === 'touch'} host={window.location.hostname} state={state} onMake={() => void make()} />;
}
