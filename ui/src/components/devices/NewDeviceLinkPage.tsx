// The page the link in the mail about a new device opens (`StrikePage`). No sign-in: the secret behind the `#` is the
// right to end that one device, and to nothing else. It leaves the address bar before anything is sent, so that no
// history, log or report keeps it; a reload finds it in the tab's own history entry.
import { useCallback, useEffect, useLayoutEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { apiFetch } from '@/lib/apiFetch';
import { Button } from '../ui/button';
import { StrikePage, type NewDevice, type StrikeState } from './NewDevice';
import { deviceKindFromWire, recordFromWire } from './wire';

type Answer = { state: StrikeState; waiting: boolean; device: NewDevice | null };
const STATES: readonly StrikeState[] = ['ask', 'done', 'used', 'expired', 'gone'];

async function ask(path: string, token: string, unnamed: string): Promise<Answer> {
  const response = await apiFetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token }) });
  if (!response.ok) throw new Error(`new device link: ${response.status}`);
  const body = await response.json() as { state?: StrikeState; waiting?: boolean; device?: Record<string, unknown> | null };
  if (!body.state || !STATES.includes(body.state)) throw new Error('new device link: unknown answer');
  const record = recordFromWire(body.device);
  return {
    state: body.state,
    waiting: body.waiting === true,
    device: body.device && record
      ? { name: String(body.device.name || unnamed), kind: deviceKindFromWire(body.device.kind), account: String(body.device.account ?? ''), record }
      : null,
  };
}

export function NewDeviceLinkPage() {
  const { t } = useTranslation();
  const [token] = useState<string>(() => window.location.hash.slice(1) || (window.history.state as { newDevice?: string } | null)?.newDevice || '');
  const [answer, setAnswer] = useState<Answer | null>(null);
  const [unread, setUnread] = useState(false);
  const [pressed, setPressed] = useState<'busy' | 'failed' | null>(null);
  const unnamed = t('devices.kindName.other');

  const look = useCallback(async () => {
    setUnread(false);
    try {
      setAnswer(token ? await ask('/auth/new-device', token, unnamed) : { state: 'gone', waiting: false, device: null });
    } catch {
      setUnread(true);
    }
  }, [token, unnamed]);

  // Before the effect that asks.
  useLayoutEffect(() => {
    if (window.location.hash) window.history.replaceState({ ...window.history.state, newDevice: token }, '', window.location.pathname);
  }, [token]);
  useEffect(() => { void look(); }, [look]);

  const strike = async () => {
    setPressed('busy');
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
          <p role="alert" className="text-[15px] leading-relaxed">{t('devices.guard.strike.failed')}</p>
          <Button variant="secondary" className="mt-6" onClick={() => void look()}>{t('common.retry')}</Button>
        </div>
      </main>
    );
  }
  if (!answer) return <main aria-busy="true" className="min-h-screen bg-background" />;
  return <StrikePage device={answer.device} host={window.location.host} waiting={answer.waiting} state={pressed ?? answer.state} onStrike={() => void strike()} />;
}
