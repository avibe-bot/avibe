// The question about a new device, on top of whatever page a confirmed device has open (`KnockCard`). It is loaded only
// once the event stream has said that somebody waits.
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { DEVICES_WAITING_EVENT } from '@/lib/devicesWaiting';
import { devicesApi } from './api';
import { deviceName } from './format';
import { KnockCard, KnockPlace, type KnockAnswer } from './NewDevice';
import type { Device } from './types';

/** How long 「已确认。」 stands before the card leaves by itself. What was refused stays until it is read. */
const LET_IN_STANDS_MS = 2_600;

export function NewDeviceAsk() {
  const { t } = useTranslation();
  const [waiting, setWaiting] = useState<Device[]>([]);
  // The answered one stays on the card while its answer is read, though it no longer waits.
  const [answered, setAnswered] = useState<{ device: Device; answer: KnockAnswer } | null>(null);
  const [busy, setBusy] = useState(false);
  // Put away here; it still waits in 设置 › 设备.
  const [putAway, setPutAway] = useState<readonly string[]>([]);
  const read = useRef(0);

  const load = useCallback(async () => {
    const mine = ++read.current;
    try {
      const next = await devicesApi.waiting();
      if (mine === read.current) setWaiting(next);
    } catch {
      // The next word of the stream, or the next look at the page, asks again.
    }
  }, []);

  useEffect(() => {
    const again = () => { if (document.visibilityState === 'visible') void load(); };
    void load();
    window.addEventListener(DEVICES_WAITING_EVENT, load);
    document.addEventListener('visibilitychange', again);
    return () => {
      window.removeEventListener(DEVICES_WAITING_EVENT, load);
      document.removeEventListener('visibilitychange', again);
    };
  }, [load]);

  useEffect(() => {
    if (answered?.answer !== 'yes') return undefined;
    const timer = window.setTimeout(() => setAnswered(null), LET_IN_STANDS_MS);
    return () => window.clearTimeout(timer);
  }, [answered]);

  const standing = waiting.filter((each) => !putAway.includes(each.id) && each.id !== answered?.device.id);
  const device = answered?.device ?? standing[0];
  if (!device?.record) return null;
  const more = answered ? 0 : standing.length - 1;

  const answer = async (yes: boolean) => {
    setBusy(true);
    try {
      const state = await devicesApi.answerWaiting(device.id, yes);
      // Gone: answered elsewhere meanwhile, and the list says so.
      setAnswered(state === 'gone' ? null : { device, answer: state });
      await load();
    } catch {
      setAnswered({ device, answer: 'failed' });
    } finally {
      setBusy(false);
    }
  };

  return (
    <KnockPlace>
      <KnockCard
        key={device.id}
        device={{ name: deviceName(t, device), kind: device.kind, account: device.account ?? '', record: device.record }}
        other={device.group === 'others'}
        answer={answered?.answer}
        more={more}
        busy={busy}
        onAnswer={(yes) => void answer(yes)}
        onClose={() => {
          setPutAway((before) => [...before, device.id]);
          setAnswered(null);
        }}
      />
    </KnockPlace>
  );
}
