// The owner's passkey for letting in a new device, as 设置 › 设备 shows it: how it stands, making it, touching it again after a
// device was signed out, and taking it away. This Avibe keeps and judges it.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { useToast } from '@/context/ToastContext';
import { isDesktopShell } from '@/lib/desktopShell';
import { DEVICES_WAITING_EVENT } from '@/lib/devicesWaiting';
import { onPageReactivated } from '@/lib/pageActivity';
import { openLinkInNewContext } from '@/lib/pwaNavigation';
import { devicesApi as api } from './api';
import { madeFromHere, touch, useQuestion } from './passkeyWay';
import type { PasskeyWay } from './types';

/** Nothing could be read yet: asked again until it can. */
const READ_AGAIN_MS = 5_000;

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
  // With the switch off and on again the last try is an old matter.
  const [was, setWas] = useState(wanted);
  if (was !== wanted) {
    setWas(wanted);
    setFailed(false);
    setFresh(false);
  }

  // Of two reads the later one counts, whichever comes back last.
  const reads = useRef(0);
  const load = useCallback(async () => {
    const mine = ++reads.current;
    try {
      const read = await api.passkey();
      if (mine === reads.current) setStands(read);
      return { read: true, state: read?.state };
    } catch {
      return { read: false };  // What was read last stays; without anything read there is no row.
    }
  }, []);
  useEffect(() => {
    if (!wanted) return undefined;
    let over = false;
    let timer: number | undefined;
    const again = async () => {
      window.clearTimeout(timer);
      if (!(await load()).read && !over) timer = window.setTimeout(() => void again(), READ_AGAIN_MS);
    };
    queueMicrotask(() => void again());
    // Made in the browser beside this page, or done on another device of his.
    const said = () => void again();
    window.addEventListener(DEVICES_WAITING_EVENT, said);
    const off = onPageReactivated(said);
    return () => {
      over = true;
      window.clearTimeout(timer);
      window.removeEventListener(DEVICES_WAITING_EVENT, said);
      off();
    };
  }, [devices, load, wanted]);

  const able = madeFromHere(remote);
  const what = wanted && able && !busy && stands && stands.state !== 'counts' ? (stands.state === 'stopped' ? 'touch' : 'make') : null;
  // A device that is signed out ends what was asked before: then there is a new question.
  const take = useQuestion(useMemo(() => (what ? () => api.askPasskey(what) : null), [devices, what]));
  const name = t('devices.guard.passkey.keptAs', { host: window.location.hostname });
  const make = useCallback(() => void (async () => {
    setBusy(true);
    setFailed(false);
    setFresh(false);
    let done = false;
    try {
      const asked = await take();
      if (asked?.go) {
        const page = openLinkInNewContext(asked.go, isDesktopShell() ? 'noopener,noreferrer' : undefined);
        if (page) page.opener = null;
        setBusy(false);  // This page stays, and he may press again.
        return setFailed(!page && !isDesktopShell());  // The browser kept it from opening.
      }
      if (asked?.question) done = await api.answerPasskey(await touch(asked.question, name));
    } catch { /* He broke it off, or the word of it was lost: then how it stands says it. */ }
    const counts = (await load()).state === 'counts' || done;
    setBusy(false);
    setFresh(counts);
    setFailed(!counts);
    return undefined;
  })(), [load, name, take]);

  const remove = useCallback(() => void (async () => {
    setBusy(true);
    const gone = await api.removePasskey().then(() => true, () => false);
    // The word of it was lost, or it was refused: how it stands says which.
    if ((await load()).state !== 'none' && !gone) showToast(t('devices.guard.failed'), 'error');
    setBusy(false);
  })(), [load, showToast, t]);

  const passkey = useMemo<PasskeyWay | undefined>(() => (wanted && stands ? {
    ...stands, ...(busy ? { busy } : {}), ...(failed && stands.state !== 'counts' ? { failed } : {}), ...(fresh && stands.state === 'counts' ? { fresh } : {}),
    ...(asks && able && stands.state === 'none' ? { ask: true } : {}),
  } : undefined), [able, asks, busy, failed, fresh, stands, wanted]);
  return { passkey, onMakePasskey: able ? make : undefined, onRemovePasskey: remove };
}
