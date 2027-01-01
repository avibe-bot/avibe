// Where confirm.avibe.bot comes back to with what the owner's passkey signed. In the browser that waits it is the waiting
// page, busy until this Avibe has judged the answer. In a browser that asked for none it is the warning: somebody led him
// to that page, and this Avibe has ended that request. The answer leaves the address bar before anything is sent.
import { useEffect, useLayoutEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { apiFetch, withApiDeadline } from '@/lib/apiFetch';
import { DEVICES_PATH } from './paths';
import { StrayConfirmPage, type NewDevice } from './NewDevice';
import { NewDeviceWaitPage } from './NewDeviceWaitPage';
import { readAnswer } from './passkeyWay';
import { deviceKindFromWire, recordFromWire } from './wire';

type Said = { state: string; device?: Record<string, unknown> };
/** In the tab's own history entry: the answer until it is judged, then what was said of it. Loaded again, or come back
 *  to, the page says the same once more, without the facts, and an answer is never judged twice. */
type Kept = { answer?: Record<string, unknown>; judged?: string };
const DEADLINE_MS = 20_000;
const AGAIN_MS = 3_000;

const kept = (): Kept => (window.history.state as { passkey?: Kept } | null)?.passkey ?? {};
const keep = (passkey: Kept) => window.history.replaceState({ ...window.history.state, passkey }, '', window.location.pathname);

export function NewDevicePasskeyPage() {
  const { t } = useTranslation();
  const [brought] = useState<Kept>(() => (window.location.hash ? { answer: readAnswer(window.location.hash) ?? undefined } : kept()));
  const [said, setSaid] = useState<Said | null>(() => (brought.answer ? null : { state: brought.judged ?? 'none' }));

  // Before the effect that sends.
  useLayoutEffect(() => {
    if (window.location.hash) keep(brought);
  }, [brought]);
  useEffect(() => {
    const { answer } = brought;
    if (!answer) return undefined;
    let over = false;
    let timer: number | undefined;
    // Until it is judged, however often the word of it is lost: in a browser that asked for nothing, going on without
    // it would leave the warning out.
    const send = async () => {
      try {
        const what = await withApiDeadline(DEADLINE_MS, undefined, async (signal): Promise<Said> => {
          const response = await apiFetch('/auth/new-device/passkey', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ answer }), signal });
          if (response.status === 429 || response.status >= 500) throw new Error(String(response.status));
          return response.ok ? await response.json() as Said : { state: 'again' };
        });
        if (over) return;
        keep({ judged: what.state });
        setSaid(what);
      } catch {
        if (!over) timer = window.setTimeout(() => void send(), AGAIN_MS);
      }
    };
    void send();
    return () => {
      over = true;
      window.clearTimeout(timer);
    };
  }, [brought]);

  if (said?.state === 'stray') {
    const record = recordFromWire(said.device);
    const device: NewDevice | null = said.device && record
      ? { name: String(said.device.name || t('devices.kindName.other')), kind: deviceKindFromWire(said.device.kind), account: String(said.device.account ?? ''), record }
      : null;
    return <StrayConfirmPage device={device} host={window.location.host} onOpenDevices={() => window.location.assign(DEVICES_PATH)} />;
  }
  return <NewDeviceWaitPage confirming={!said} became={({ again: 'failed', late: 'missed', spent: 'ended' } as const)[said?.state ?? '']} />;
}
