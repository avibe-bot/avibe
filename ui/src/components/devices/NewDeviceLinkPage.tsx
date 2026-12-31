// The page the link in the mail about a new device opens (`StrikePage`). No sign-in: the secret behind the `#` is the
// right to end that one device, and to nothing else. It leaves the address bar before anything is sent, so that no
// history, log or report keeps it; a reload finds it in the tab's own history entry.
import { useEffect, useLayoutEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { LoaderCircle } from 'lucide-react';

import { apiFetch, withApiDeadline } from '@/lib/apiFetch';
import { Button } from '../ui/button';
import { StrikePage, type NewDevice, type StrikeState } from './NewDevice';
import { deviceKindFromWire, recordFromWire } from './wire';

type Answer = { state: StrikeState; waiting: boolean; device: NewDevice | null; other?: boolean };
type Kept = { newDevice?: string; pressed?: boolean; waiting?: boolean };
/** Then the page says that nobody answered, and can be asked again. */
const DEADLINE_MS = 20_000;
const STATES: readonly StrikeState[] = ['ask', 'done', 'used', 'expired', 'gone'];

async function ask(path: string, token: string, unnamed: string): Promise<Answer> {
  const body = await withApiDeadline(DEADLINE_MS, undefined, async (signal) => {
    const response = await apiFetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token }), signal });
    if (!response.ok) throw new Error(`new device link: ${response.status}`);
    return await response.json() as { state?: StrikeState; waiting?: boolean; device?: Record<string, unknown> | null };
  });
  if (!body.state || !STATES.includes(body.state)) throw new Error('new device link: unknown answer');
  const record = recordFromWire(body.device);
  return {
    state: body.state,
    waiting: body.waiting === true,
    device: body.device && record
      ? { name: String(body.device.name || unnamed), kind: deviceKindFromWire(body.device.kind), account: String(body.device.account ?? ''), record }
      : null,
    other: body.device?.other === true,
  };
}

/** Empty at first; that something is still coming is shown only when it takes a while. */
function Loading() {
  const { t } = useTranslation();
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    const timer = window.setTimeout(() => setSlow(true), 1_000);
    return () => window.clearTimeout(timer);
  }, []);
  return (
    <main aria-busy="true" className="flex min-h-screen items-center justify-center bg-background">
      {slow && <span role="status" aria-label={t('common.loading')}><LoaderCircle className="size-5 text-muted motion-safe:animate-spin" /></span>}
    </main>
  );
}

const kept = () => (window.history.state ?? {}) as Kept;
const keep = (what: Kept) => window.history.replaceState({ ...window.history.state, ...what }, '', window.location.pathname);

/** Another mail's link opened in the same tab changes only what stands behind the `#`: it is another page. */
export function NewDeviceLinkPage() {
  const [opened, setOpened] = useState(0);
  useEffect(() => {
    const again = () => { if (window.location.hash) setOpened((before) => before + 1); };
    window.addEventListener('hashchange', again);
    return () => window.removeEventListener('hashchange', again);
  }, []);
  return <LinkPage key={opened} />;
}

function LinkPage() {
  const { t } = useTranslation();
  const [token] = useState<string>(() => window.location.hash.slice(1) || kept().newDevice || '');
  // Without a secret there is nothing to ask: the link is over.
  const [answer, setAnswer] = useState<Answer | null>(() => (token ? null : { state: 'gone', waiting: false, device: null }));
  const [unread, setUnread] = useState(false);
  const [asked, setAsked] = useState(0);
  const [pressed, setPressed] = useState<'busy' | 'failed' | null>(null);
  const unnamed = t('devices.kindName.other');

  // Before the effect that asks.
  useLayoutEffect(() => {
    if (window.location.hash) keep({ newDevice: token, pressed: false });
  }, [token]);
  useEffect(() => {
    if (!token) return undefined;
    let over = false;
    ask('/auth/new-device', token, unnamed).then((said) => { if (!over) setAnswer(said); }, () => { if (!over) setUnread(true); });
    return () => { over = true; };
  }, [asked, token, unnamed]);

  const strike = async () => {
    setPressed('busy');
    keep({ pressed: true, waiting: answer?.waiting });
    try {
      setAnswer(await ask('/auth/new-device/end', token, unnamed));
      setPressed(null);
    } catch {
      setPressed('failed');
    }
  };

  if (unread) {
    return (
      <main className="flex min-h-screen items-center justify-center bg-background px-5 py-8 text-foreground">
        <div className="w-full max-w-md">
          <p role="alert" className="text-[15px] leading-relaxed">{t('devices.guard.strike.unread')}</p>
          <Button variant="secondary" className="mt-6" onClick={() => { setUnread(false); setAsked((before) => before + 1); }}>{t('common.retry')}</Button>
        </div>
      </main>
    );
  }
  if (!answer) return <Loading />;
  // Pressed here before, and the answer was lost on its way: it is out, and he reads that.
  const lost = answer.state === 'used' && kept().pressed === true;
  const state = lost ? 'done' : answer.state;
  return <StrikePage device={answer.device} other={answer.other} host={window.location.host} waiting={lost ? kept().waiting : answer.waiting} state={pressed ?? state} onStrike={() => void strike()} />;
}
