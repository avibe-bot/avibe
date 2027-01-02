// What a new device shows after its sign-in while nobody has confirmed it (`WaitingPage`). It holds no session: all it can
// ask is how its own request stands, by the private cookie of this browser. Confirmed, it signs in once more by itself.
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { SignedOutPage } from './SignedOutPage';
import { apiFetch, withApiDeadline } from '@/lib/apiFetch';
import { WaitingPage, type NewDevice, type WaitPasskey, type WaitState } from './NewDevice';
import { NeverAsked, touch, touchesHere, useQuestion, type Question } from './passkeyWay';
import { deviceKindFromWire, recordFromWire } from './wire';

type Stand = { state: WaitState; device: NewDevice; until?: string; known: boolean; invited: boolean; passkey?: 'offered' | 'ended' };
/** Then nobody answered, and it is asked again. */
const DEADLINE_MS = 12_000;
const ASK_MS = 3_000;
/** Nobody answers a page left open all day every three seconds. */
const ASK_LATER_MS = 15_000;
const SOON = 100;
const ON_ITS_WAY_MS = 10_000;

const send = (path: string, body: object) => withApiDeadline(DEADLINE_MS, undefined, async (signal) => {
  const response = await apiFetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal });
  if (!response.ok) throw new Error(String(response.status));
  return await response.json() as { state?: string; question?: Question };
});
const askForPasskey = async () => (await send('/auth/new-device/passkey/ask', {})).question ?? null;

export function NewDeviceWaitPage() {
  const { t } = useTranslation();
  const [stand, setStand] = useState<Stand | null>(null);
  const [offline, setOffline] = useState(false);
  // `?left`: he signed out in the page (`SignedOutPage`), and this device waits for nothing.
  const [left, setLeft] = useState(() => new URLSearchParams(window.location.search).has('left'));
  const [failed, setFailed] = useState(false);
  /** From the press on his passkey: until it is judged, and then why it did not let him in. */
  const [tried, setTried] = useState<WaitPasskey | null>(null);
  const offered = stand?.state === 'waiting' && stand.passkey === 'offered' && !left;
  const take = useQuestion(offered && tried !== 'busy' ? askForPasskey : null);
  // He pressed 「退出登录」: from then on nothing here signs in by itself, whatever the next answer is.
  const leaving = useRef(false);
  // Too many wait already: nothing was written down about this one, so there is nothing to ask after.
  const [full] = useState(() => new URLSearchParams(window.location.search).has('full'));
  const unnamed = t('devices.kindName.other');

  /** When he was last sent through the sign-in. This page still stands for seconds then and hears once more that he is in. */
  const went = useRef(0);
  const signIn = useCallback(() => {
    if (Date.now() - went.current < ON_ITS_WAY_MS) return;
    went.current = Date.now();
    const next = new URLSearchParams(window.location.search).get('next') ?? '/';
    window.location.replace(`/auth/login?${new URLSearchParams({ next }).toString()}`);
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
          const response = await apiFetch('/auth/new-device/wait', { cache: 'no-store', signal, unanswered: 'fail' });
          if (!response.ok) throw new Error(String(response.status));
          return await response.json() as Record<string, unknown> & { device?: Record<string, unknown> };
        });
        if (over) return;
        setOffline(false);
        const record = recordFromWire(body.device);
        if (record && (body.state === 'waiting' || body.state === 'in' || body.state === 'refused' || body.state === 'expired')) {
          setStand({
            state: body.state, known: body.known === true, invited: body.invited === true, until: typeof body.until === 'number' ? new Date(body.until * 1000).toISOString() : undefined,
            passkey: touchesHere() ? ({ ask: 'offered', spent: 'ended' } as const)[String(body.passkey)] : undefined,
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
  }, [full, left, signIn, unnamed]);

  const confirm = async () => {
    setTried('busy');
    leaving.current = false;  // He wants in after all.
    setFailed(false);
    let said: string | undefined;
    let why: WaitPasskey = 'missed';
    try {
      const question = await take();
      if (!question) return setTried(null);  // Answered meanwhile, or no key any more: the next asking says how it stands.
      said = (await send('/auth/new-device/passkey', { answer: await touch(question, '') })).state;
    } catch (error) {  // He broke it off, or the word of it was lost: then the next asking says how it stands.
      if (error instanceof NeverAsked) why = 'neverAsked';
    }
    if ((said === 'yes' || said === 'in') && !leaving.current) return signIn();
    return setTried(said === 'again' ? 'failed' : said === 'spent' ? 'ended' : why);
  };

  const leave = async () => {
    setFailed(false);
    leaving.current = true;
    try {
      await send('/auth/new-device/leave', {});
      setLeft(true);
    } catch {
      setFailed(true);  // It still waits, and somebody could still let it in.
    }
  };

  if (full) return <WaitingPage device={null} state="full" onAgain={signIn} />;
  if (left && !stand) return <SignedOutPage onAgain={signIn} />;
  if (!stand) {
    return (
      <main aria-busy="true" className="flex min-h-screen items-center justify-center bg-background px-6">
        {offline && <p role="alert" className="max-w-md rounded-lg border border-gold/40 bg-gold/10 px-3.5 py-2 text-[12px] leading-relaxed text-foreground">{t('devices.guard.wait.offline')}</p>}
      </main>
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
      passkey={stand.passkey === 'offered' ? tried ?? 'offered' : stand.passkey}
      onPasskey={() => void confirm()}
      onSignOut={() => void leave()}
      onAgain={signIn}
    />
  );
}
