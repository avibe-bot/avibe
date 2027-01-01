// What a new device shows after its sign-in while nobody has confirmed it (`WaitingPage`). It holds no session: all it can
// ask is how its own request stands, by the private cookie of this browser. Confirmed, it signs in once more by itself.
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { SignedOutPage } from './SignedOutPage';
import { apiFetch, withApiDeadline } from '@/lib/apiFetch';
import { WaitingPage, type NewDevice, type WaitPasskey, type WaitState } from './NewDevice';
import { goConfirm, keepNext, LEAVES_WITHIN_MS, opensConfirmPage, wantedNext } from './passkeyWay';
import { LoadingPage } from './parts';
import { deviceKindFromWire, recordFromWire } from './wire';

type Stand = { state: WaitState; device: NewDevice; until?: string; known: boolean; invited: boolean; passkey?: 'offered' | 'ended' };
/** Then nobody answered, and it is asked again. */
const DEADLINE_MS = 12_000;
const ASK_MS = 3_000;
/** Nobody answers a page left open all day every three seconds. */
const ASK_LATER_MS = 15_000;
const SOON = 100;

/** From the press on: home is asked where to go, then this page is leaving. Still here after a while, that one did not open. */
type Tried = 'busy' | 'leaving' | 'failed' | 'missed' | 'unopened';
const passkeyStands = (confirming: boolean, tried: Tried | null): WaitPasskey => (confirming || tried === 'leaving' ? 'busy' : tried ?? 'offered');

/** `confirming`: an answer by passkey is with this Avibe; until it has judged it, nothing here goes on by itself.
 *  `became`: it was not taken; `ended` stands also where the passkey is gone by now. */
export function NewDeviceWaitPage({ confirming = false, became }: { confirming?: boolean; became?: 'failed' | 'missed' | 'ended' }) {
  const { t } = useTranslation();
  const [stand, setStand] = useState<Stand | null>(null);
  const [offline, setOffline] = useState(false);
  // `?left`: he signed out in the page (`SignedOutPage`), and this device waits for nothing.
  const [left, setLeft] = useState(() => new URLSearchParams(window.location.search).has('left'));
  const [failed, setFailed] = useState(false);
  const [passkey, setPasskey] = useState<Tried | null>(null);
  // He pressed 「退出登录」: from then on nothing here signs in by itself, whatever the next answer is.
  const leaving = useRef(false);
  // Too many wait already: nothing was written down about this one, so there is nothing to ask after.
  const [full] = useState(() => new URLSearchParams(window.location.search).has('full'));
  const unnamed = t('devices.kindName.other');

  const signIn = useCallback(() => {
    window.location.replace(`/auth/login?${new URLSearchParams({ next: wantedNext() }).toString()}`);
  }, []);

  useEffect(() => {
    if (left || full) return undefined;
    let over = false;
    let timer: number | undefined;
    let asked = 0;
    const ask = async () => {
      window.clearTimeout(timer);
      try {
        const body = await withApiDeadline(DEADLINE_MS, undefined, async (signal) => {
          const response = await apiFetch('/auth/new-device/wait', { cache: 'no-store', signal });
          if (!response.ok) throw new Error(String(response.status));
          return await response.json() as Record<string, unknown> & { device?: Record<string, unknown> };
        });
        if (over) return;
        setOffline(false);
        // His passkey's answer is still being judged here: what became of that is said first.
        if (confirming && (body.state === 'in' || body.state === 'none')) return;
        const record = recordFromWire(body.device);
        if (record && (body.state === 'waiting' || body.state === 'in' || body.state === 'refused' || body.state === 'expired')) {
          setStand({
            state: body.state, known: body.known === true, invited: body.invited === true, until: typeof body.until === 'number' ? new Date(body.until * 1000).toISOString() : undefined,
            passkey: opensConfirmPage() ? ({ ask: 'offered', spent: 'ended' } as const)[String(body.passkey)] : undefined,
            device: { name: String(body.device?.name || unnamed), kind: deviceKindFromWire(body.device?.kind), account: '', record },
          });
          if (body.state === 'refused' || body.state === 'expired') return;
        }
        // Confirmed: through the ordinary door. Nothing asked for here: that door says who may come in.
        // It takes seconds, and this page stands until the next one is there.
        if (body.state === 'in' || body.state === 'none') {
          over = true;
          if (leaving.current) setLeft(true);
          else signIn();
          return;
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
  }, [confirming, full, left, signIn, unnamed]);

  // Come back to by the browser's own way, the page is as he left it.
  useEffect(() => {
    const back = (event: PageTransitionEvent) => { if (event.persisted) setPasskey(null); };
    window.addEventListener('pageshow', back);
    return () => window.removeEventListener('pageshow', back);
  }, []);
  useEffect(() => {
    if (passkey !== 'leaving') return undefined;
    const timer = window.setTimeout(() => setPasskey('unopened'), LEAVES_WITHIN_MS);
    return () => window.clearTimeout(timer);
  }, [passkey]);
  const confirm = async () => {
    setPasskey('busy');
    try {
      const said = await withApiDeadline(DEADLINE_MS, undefined, async (signal) => {
        const response = await apiFetch('/auth/new-device/passkey/ask', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}', signal });
        if (!response.ok) throw new Error(String(response.status));
        return await response.json() as { state?: string; go?: string };
      });
      // Answered meanwhile, or no key any more: the next question says how it stands.
      if (said.state !== 'ask') return setPasskey(null);
      keepNext(wantedNext());
      goConfirm(said.go);
      setPasskey('leaving');
    } catch {
      setPasskey('unopened');
    }
    return undefined;
  };

  const leave = async () => {
    setFailed(false);
    leaving.current = true;
    try {
      await withApiDeadline(DEADLINE_MS, undefined, async (signal) => {
        const response = await apiFetch('/auth/new-device/leave', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}', signal });
        if (!response.ok) throw new Error(String(response.status));
      });
      setLeft(true);
    } catch {
      setFailed(true);  // It still waits, and somebody could still let it in.
    }
  };

  if (full) return <WaitingPage device={null} state="full" onAgain={signIn} />;
  if (left && !stand) return <SignedOutPage onAgain={signIn} />;
  if (!stand) {
    return (
      <LoadingPage>
        {offline && <p role="alert" className="max-w-md rounded-lg border border-gold/40 bg-gold/10 px-3.5 py-2 text-[12px] leading-relaxed text-foreground">{t('devices.guard.wait.offline')}</p>}
      </LoadingPage>
    );
  }
  return (
    <WaitingPage
      device={stand.device}
      state={left ? 'left' : stand.state}
      until={stand.until}
      known={stand.known}
      invited={stand.invited}
      failed={failed && !left}
      offline={offline}
      passkey={stand.passkey === 'offered' ? passkeyStands(confirming, passkey ?? (became === 'ended' ? null : became ?? null)) : stand.passkey ?? (became === 'ended' ? became : undefined)}
      onPasskey={() => void confirm()}
      onSignOut={() => void leave()}
      onAgain={signIn}
    />
  );
}
