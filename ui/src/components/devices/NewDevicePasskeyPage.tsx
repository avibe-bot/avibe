// Opened by the browser beside the computer itself: there this Avibe's pages stand at 127.0.0.1, and a passkey is made only at
// its own address. One button. What is asked stands behind the `#`, which no server and no log sees; it leaves the address bar first.
import { useEffect, useLayoutEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { apiFetch, withApiDeadline } from '@/lib/apiFetch';
import { PasskeyPage, type PasskeyPageState } from './NewDevice';
import { touch, type Question } from './passkeyWay';

/** `until`: in seconds, by the clock of the same computer. A key made later would count for nothing and still stand in his store. */
type Asked = Question & { until: number };
const left = (asked: Asked) => asked.until * 1_000 - Date.now();
/** In the tab's own history entry, for a reload. */
const kept = (): Asked | null => (window.history.state as { passkey?: Asked } | null)?.passkey ?? null;
const keep = (passkey: Asked | null) => window.history.replaceState({ ...window.history.state, passkey }, '', window.location.pathname);

export function NewDevicePasskeyPage() {
  const { t } = useTranslation();
  const [question] = useState<Asked | null>(() => {
    const [until, what, n, id] = window.location.hash.slice(1).split('.');
    const asked = n && (what === 'make' || what === 'touch' && id) ? { do: what, n, id, until: Number(until) || 0 } as const : kept();
    return asked && left(asked) > 0 ? asked : null;
  });
  const [state, setState] = useState<PasskeyPageState>(question ? 'ready' : 'late');
  useLayoutEffect(() => keep(question), [question]);
  useEffect(() => {
    if (!question) return undefined;
    // While the browser is asking, its answer may still come in time: then this Avibe says so.
    const timer = window.setTimeout(() => setState((now) => (now === 'ready' || now === 'failed' ? 'late' : now)), left(question));
    return () => window.clearTimeout(timer);
  }, [question]);

  const make = async () => {
    if (!question) return;
    setState('busy');
    let answer: Record<string, unknown>;
    try {
      answer = await touch(question, t('devices.guard.passkey.keptAs', { host: window.location.hostname }));
    } catch {
      return setState(left(question) > 0 ? 'failed' : 'late');  // Broken off: the question still stands.
    }
    const judge = () => withApiDeadline(20_000, undefined, async (signal) => {
      const response = await apiFetch('/auth/new-device/passkey', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ answer }), signal });
      if (!response.ok) throw new Error(String(response.status));
      return (await response.json() as { state?: string }).state;
    });
    const said = await judge().catch(() => null);
    // Whatever was said, the question is used up. With the word of it lost, the page he came from shows how it stands.
    keep(null);
    setState(said === null ? 'lost' : said === 'made' || said === 'counts' ? 'done' : 'late');
    return undefined;
  };

  return <PasskeyPage again={question?.do === 'touch'} host={window.location.hostname} state={state} onMake={() => void make()} />;
}
