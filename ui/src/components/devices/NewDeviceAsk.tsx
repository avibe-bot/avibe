// The question about a new device, on top of whatever page a confirmed device has open (`KnockCard`). It is loaded only
// once the event stream has said that somebody waits.
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';

import { DEVICES_WAITING_EVENT } from '@/lib/devicesWaiting';
import { devicesApi, DevicesApiError } from './api';
import { deviceName } from './format';
import { KnockCard, KnockPlace, type KnockAnswer } from './NewDevice';
import { knockTitle } from './rules';
import type { Device } from './types';

/** How long 「已确认。」 stands before the card leaves by itself. What was refused stays until it is read. */
const LET_IN_STANDS_MS = 2_600;
/** The card comes by itself, maybe under a finger that is on its way to something else: no answer is taken so soon. */
export const NO_ANSWER_MS = 700;
/** Who waits could not be read: asked again until it can, for nobody else says it a second time. A refusal is an answer. */
const READ_AGAIN_MS = 3_000;
const READ_AGAIN_LATER_MS = 60_000;
const mayPass = (error: unknown) => !(error instanceof DevicesApiError) || error.status === 429 || error.status >= 500;

export function NewDeviceAsk() {
  const { t } = useTranslation();
  const [waiting, setWaiting] = useState<Device[]>([]);
  // The answered one stays on the card while its answer is read, though it no longer waits.
  const [answered, setAnswered] = useState<{ device: Device; answer: KnockAnswer } | null>(null);
  const [busy, setBusy] = useState(false);
  // Put away here; it still waits in 设置 › 设备.
  const [putAway, setPutAway] = useState<readonly string[]>([]);
  const read = useRef(0);
  // The pause after an answer that did not come. It grows until one comes, or there is a new reason to ask.
  const [unread, setUnread] = useState<{ pause: number } | null>(null);

  const load = useCallback((pause = READ_AGAIN_MS) => {
    const mine = ++read.current;
    devicesApi.waiting().then(
      (next) => { if (mine === read.current) { setWaiting(next); setUnread(null); } },
      (error) => { if (mine === read.current) setUnread(mayPass(error) ? { pause } : null); },
    );
  }, []);
  useEffect(() => {
    if (!unread) return undefined;
    // Out of sight it rests: the look at the page asks again.
    const timer = window.setTimeout(() => { if (document.visibilityState === 'visible') load(Math.min(unread.pause * 2, READ_AGAIN_LATER_MS)); }, unread.pause);
    return () => window.clearTimeout(timer);
  }, [load, unread]);

  useEffect(() => {
    const said = () => { setUnread(null); load(); };
    const again = () => { if (document.visibilityState === 'visible') said(); };
    load();
    window.addEventListener(DEVICES_WAITING_EVENT, said);
    document.addEventListener('visibilitychange', again);
    return () => {
      window.removeEventListener(DEVICES_WAITING_EVENT, said);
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
  const asked = device?.id;
  const ready = useRef(false);
  // Before the next one is painted: no press may find it ready because the one before was. Time out of sight does not count:
  // he may have left one device here and come back to another.
  useLayoutEffect(() => {
    let timer: number | undefined;
    const wait = () => {
      ready.current = false;
      window.clearTimeout(timer);
      if (document.visibilityState === 'visible') timer = window.setTimeout(() => { ready.current = true; }, NO_ANSWER_MS);
    };
    wait();
    document.addEventListener('visibilitychange', wait);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', wait);
    };
  }, [asked]);
  const more = answered ? 0 : standing.length - 1;
  const other = device?.group === 'others';

  const answer = async (yes: boolean) => {
    if (!device || !ready.current) return;
    setBusy(true);
    try {
      const state = await devicesApi.answerWaiting(device.id, yes);
      // Gone: answered elsewhere meanwhile, and the list says so.
      setAnswered(state === 'gone' ? null : { device, answer: state });
    } catch {
      setAnswered({ device, answer: 'failed' });
      return;
    } finally {
      setBusy(false);
    }
    // The next one is not kept waiting by this read.
    load();
  };

  // The card takes no focus, so this line, there before it, is what a screen reader hears of it and of its answer.
  const word = answered && ({
    yes: other ? 'devices.guard.card.letInOther' : 'devices.guard.card.letIn', no: 'devices.guard.card.keptOut',
    expired: 'devices.guard.card.expired', failed: 'devices.guard.card.failed',
  } as const)[answered.answer];
  const said = device && [word ? t(word) : knockTitle(t, device.account ?? '', other), deviceName(t, device)].join(t('devices.partSeparator'));
  // Beside the app, not in it: an open dialog hides everything in there from the hand and the ear.
  return createPortal(
    <>
      <p role="status" aria-live="polite" className="sr-only">{said}</p>
      {device?.record && (
        <KnockPlace>
          <KnockCard
            key={device.id}
            device={{ name: deviceName(t, device), kind: device.kind, account: device.account ?? '', record: device.record }}
            other={other}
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
      )}
    </>,
    document.body,
  );
}
