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
const DEADLINE_MS = 20_000;

export function NewDevicePasskeyPage() {
  const { t } = useTranslation();
  const [answer] = useState(() => readAnswer(window.location.hash) ?? (window.history.state as { confirmed?: Record<string, unknown> } | null)?.confirmed ?? null);
  const [said, setSaid] = useState<Said | null>(answer ? null : { state: 'none' });

  // Before the effect that sends. Loaded again, the tab's own history entry still has it: then this Avibe says once more
  // how it stands, without the facts it told the first time.
  useLayoutEffect(() => {
    if (window.location.hash) window.history.replaceState({ ...window.history.state, confirmed: answer }, '', window.location.pathname);
  }, [answer]);
  useEffect(() => {
    if (!answer) return undefined;
    let over = false;
    withApiDeadline(DEADLINE_MS, undefined, async (signal) => {
      const response = await apiFetch('/auth/new-device/passkey', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ answer }), signal });
      if (!response.ok) throw new Error(String(response.status));
      return await response.json() as Said;
    // Lost on its way, there or back: the waiting page asks how it stands, and he can press again.
    }).catch((): Said => ({ state: 'again' })).then((what) => { if (!over) setSaid(what); });
    return () => { over = true; };
  }, [answer]);

  if (said?.state === 'stray') {
    const record = recordFromWire(said.device);
    const device: NewDevice | null = said.device && record
      ? { name: String(said.device.name || t('devices.kindName.other')), kind: deviceKindFromWire(said.device.kind), account: String(said.device.account ?? ''), record }
      : null;
    return <StrayConfirmPage device={device} host={window.location.host} onOpenDevices={() => window.location.assign(DEVICES_PATH)} />;
  }
  return <NewDeviceWaitPage confirming={!said} refused={said?.state === 'again' || said?.state === 'late'} />;
}
