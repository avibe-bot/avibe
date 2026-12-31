// What a new device shows after its sign-in while nobody has confirmed it (`WaitingPage`). It holds no session: all it can
// ask is how its own request stands, by the private cookie of this browser. Confirmed, it signs in once more by itself.
import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { apiFetch } from '@/lib/apiFetch';
import { WaitingPage, type NewDevice, type WaitState } from './NewDevice';
import { deviceKindFromWire, recordFromWire } from './wire';

type Stand = { state: WaitState; device: NewDevice; until?: string; known: boolean };
const ASK_MS = 3_000;
/** Nobody answers a page left open all day every three seconds. */
const ASK_LATER_MS = 15_000;
const SOON = 100;

export function NewDeviceWaitPage() {
  const { t } = useTranslation();
  const [stand, setStand] = useState<Stand | null>(null);
  const [offline, setOffline] = useState(false);
  const [left, setLeft] = useState(false);
  const unnamed = t('devices.kindName.other');

  const signIn = useCallback(() => {
    const next = new URLSearchParams(window.location.search).get('next') ?? '/';
    window.location.replace(`/auth/login?${new URLSearchParams({ next }).toString()}`);
  }, []);

  useEffect(() => {
    if (left) return undefined;
    let over = false;
    let timer: number | undefined;
    let asked = 0;
    const ask = async () => {
      window.clearTimeout(timer);
      try {
        const response = await apiFetch('/auth/new-device/wait', { cache: 'no-store' });
        if (!response.ok) throw new Error(String(response.status));
        const body = await response.json() as Record<string, unknown> & { device?: Record<string, unknown> };
        if (over) return;
        setOffline(false);
        // Confirmed: through the ordinary door. Nothing asked for here: that door says who may come in.
        if (body.state === 'in' || body.state === 'none') {
          over = true;
          signIn();
          return;
        }
        const record = recordFromWire(body.device);
        if (record && (body.state === 'waiting' || body.state === 'refused' || body.state === 'expired')) {
          setStand({
            state: body.state, known: body.known === true, until: typeof body.until === 'number' ? new Date(body.until * 1000).toISOString() : undefined,
            device: { name: String(body.device?.name || unnamed), kind: deviceKindFromWire(body.device?.kind), account: '', record },
          });
          if (body.state !== 'waiting') return;
        }
      } catch {
        if (over) return;
        setOffline(true);
      }
      asked += 1;
      timer = window.setTimeout(() => void ask(), asked < SOON ? ASK_MS : ASK_LATER_MS);
    };
    const again = () => { if (document.visibilityState === 'visible' && !over) void ask(); };
    void ask();
    document.addEventListener('visibilitychange', again);
    return () => {
      over = true;
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', again);
    };
  }, [left, signIn, unnamed]);

  const leave = async () => {
    try {
      await apiFetch('/auth/new-device/leave', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    } catch {
      // It ends by itself within the day.
    }
    setLeft(true);
  };

  if (!stand) return <main aria-busy="true" className="min-h-screen bg-background" />;
  return (
    <WaitingPage
      device={stand.device}
      state={left ? 'left' : stand.state}
      until={stand.until}
      known={stand.known}
      offline={offline}
      onSignOut={() => void leave()}
      onAgain={signIn}
    />
  );
}
