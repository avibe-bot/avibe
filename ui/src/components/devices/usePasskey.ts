// The owner's passkey for letting in a new device, as 设置 › 设备 shows it: how it stands, making it, touching it again after a
// device was signed out, and taking it away. This Avibe keeps and judges it.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { useToast } from '@/context/ToastContext';
import { DEVICES_WAITING_EVENT } from '@/lib/devicesWaiting';
import { onPageReactivated } from '@/lib/pageActivity';
import { openLinkInNewContext } from '@/lib/pwaNavigation';
import { devicesApi as api } from './api';
import { madeFromHere, touch, useQuestion } from './passkeyWay';
import type { PasskeyWay } from './types';

/** `may`: this viewer turns the switch for new devices; `on`: how it stands; `devices`: which there are, for one that is signed out stops the key.
 *  `asks`: the press that turned it on a moment ago asks for the key. `remote`: this page is not at the computer itself. */
export function usePasskey({ may, on, devices, asks, remote }: { may: boolean; on: boolean | undefined; devices: string; asks: boolean; remote: boolean }) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const [stands, setStands] = useState<PasskeyWay | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const [fresh, setFresh] = useState(false);
  const wanted = Boolean(may && on);

  // Of two reads the later one counts, whichever comes back last.
  const reads = useRef(0);
  const load = useCallback(async () => {
    const mine = ++reads.current;
    try {
      const read = await api.passkey();
      if (mine === reads.current) setStands(read);
      return read;
    } catch {
      return null;  // What was read last stays; without anything read there is no row.
    }
  }, []);
  useEffect(() => {
    if (!wanted) return undefined;
    const again = () => void load();
    queueMicrotask(again);
    // Made in the browser beside this page, or done on another device of his.
    window.addEventListener(DEVICES_WAITING_EVENT, again);
    const off = onPageReactivated(again);
    return () => {
      window.removeEventListener(DEVICES_WAITING_EVENT, again);
      off();
    };
  }, [devices, load, wanted]);

  const able = madeFromHere(remote);
  const what = wanted && able && !busy && stands && stands.state !== 'counts' ? (stands.state === 'stopped' ? 'touch' : 'make') : null;
  const take = useQuestion(useMemo(() => (what ? () => api.askPasskey(what) : null), [what]));
  const name = t('devices.guard.passkey.keptAs', { host: window.location.hostname });
  const make = useCallback(() => void (async () => {
    setBusy(true);
    setFailed(false);
    setFresh(false);
    let done = false;
    try {
      const asked = await take();
      if (asked?.go) {
        openLinkInNewContext(asked.go, 'noopener,noreferrer');
        return setBusy(false);  // This page stays, and he may press again.
      }
      if (asked?.question) done = await api.answerPasskey(await touch(asked.question, name));
    } catch { /* He broke it off, or the word of it was lost: then how it stands says it. */ }
    const counts = (await load())?.state === 'counts' || done;
    setBusy(false);
    setFresh(counts);
    setFailed(!counts);
    return undefined;
  })(), [load, name, take]);

  const remove = useCallback(() => void (async () => {
    setBusy(true);
    try {
      await api.removePasskey();
    } catch {
      showToast(t('devices.guard.failed'), 'error');
    }
    await load();
    setBusy(false);
  })(), [load, showToast, t]);

  const passkey = useMemo<PasskeyWay | undefined>(() => (wanted && stands ? {
    ...stands, ...(busy ? { busy } : {}), ...(failed && stands.state !== 'counts' ? { failed } : {}), ...(fresh && stands.state === 'counts' ? { fresh } : {}),
    ...(asks && able && stands.state === 'none' ? { ask: true } : {}),
  } : undefined), [able, asks, busy, failed, fresh, stands, wanted]);
  return { passkey, onMakePasskey: able ? make : undefined, onRemovePasskey: remove };
}
