// The page the link in the mail about a new device opens (`StrikePage`). No sign-in: the secret behind the `#` is the
// right to end that one device, and to nothing else. It leaves the address bar before anything is sent, so that no
// history, log or report keeps it; a reload finds it in the tab's own history entry.
import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate } from 'react-router-dom';

import { apiFetch } from '@/lib/apiFetch';
import { Button } from '../ui/button';
import { StrikePage, type NewDevice, type StrikeState } from './NewDevice';
import { deviceKindFromWire, recordFromWire } from './wire';

type Answer = { state: StrikeState; device: NewDevice | null };
const STATES: readonly StrikeState[] = ['ask', 'done', 'used', 'expired', 'gone'];

async function ask(path: string, token: string, unnamed: string): Promise<Answer> {
  const response = await apiFetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token }) });
  if (!response.ok) throw new Error(`new device link: ${response.status}`);
  const body = await response.json() as { state?: StrikeState; device?: Record<string, unknown> | null };
  if (!body.state || !STATES.includes(body.state)) throw new Error('new device link: unknown answer');
  const record = recordFromWire(body.device);
  return {
    state: body.state,
    device: body.device && record
      ? { name: String(body.device.name || unnamed), kind: deviceKindFromWire(body.device.kind), account: String(body.device.account ?? ''), record }
      : null,
  };
}

export function NewDeviceLinkPage() {
  const { t } = useTranslation();
  const { hash, state: kept } = useLocation();
  const navigate = useNavigate();
  const [token] = useState<string>(() => hash.slice(1) || (kept as { newDevice?: string } | null)?.newDevice || '');
  const [answer, setAnswer] = useState<Answer | null>(null);
  const [unread, setUnread] = useState(false);
  const [pressed, setPressed] = useState<'busy' | 'failed' | null>(null);
  const unnamed = t('devices.kindName.other');

  const look = useCallback(async () => {
    setUnread(false);
    try {
      setAnswer(token ? await ask('/auth/new-device', token, unnamed) : { state: 'gone', device: null });
    } catch {
      setUnread(true);
    }
  }, [token, unnamed]);

  useEffect(() => {
    if (hash) void navigate('/new-device', { replace: true, state: { newDevice: token } });
    else void look();
  }, [hash, look, navigate, token]);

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
  return <StrikePage device={answer.device} host={window.location.host} state={pressed ?? answer.state} onStrike={() => void strike()} />;
}
