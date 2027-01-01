// The passkey of the owner's avibe.bot account as a way to let in a new device, as 设置 › 设备 shows it: how it stands, and the
// one touch from which on it counts. For that the page leaves: confirm.avibe.bot asks the system for the touch and comes back
// to DEVICES_PASSKEY_PATH. This Avibe judges what it brings.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate } from 'react-router-dom';

import { useToast } from '@/context/ToastContext';
import { isDesktopShell } from '@/lib/desktopShell';
import { onPageReactivated } from '@/lib/pageActivity';
import { openLinkInNewContext } from '@/lib/pwaNavigation';
import { devicesApi as api } from './api';
import { goConfirm, LEAVES_WITHIN_MS, readAnswer } from './passkeyWay';
import { DEVICES_PASSKEY_PATH, DEVICES_PATH } from './paths';
import type { PasskeyWay } from './types';
import type { PasskeySnapshot } from './wire';

/** Navigation state read once: what confirm.avibe.bot brought back. */
const BROUGHT = 'passkeyBrought';
/** In this tab only: the lines after the switch asked for the touch, and stand there again when he is back. */
const JUST_ON = 'avibe-guard-just-on';

/** `may`: this viewer turns the switch for new devices; `on`: how it stands; `devices`: which there are, for one that is signed out
 *  takes the passkeys along. `known`: turned on a moment ago here, with so many
 *  devices known from now; `touch`: and that press asks for the touch. `able`: it can be asked for
 *  from this page (`asksForTouch`). `onBack`: those lines stand again. */
export function usePasskey({ may, on, devices, known, touch, able, onBack }: {
  may: boolean; on: boolean | undefined; devices: string; known: number | undefined; touch: boolean; able: boolean; onBack: (known: number) => void;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  const { showToast } = useToast();
  const [snapshot, setSnapshot] = useState<PasskeySnapshot | null>(null);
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
      if (mine === reads.current) setSnapshot(read);
      return read;
    } catch {
      return null;  // What was read last stays; without anything read there is no row.
    }
  }, []);
  useEffect(() => {
    if (wanted) queueMicrotask(() => void load());
  }, [devices, load, wanted]);
  // He comes back: from his account page, where he made one or took one away, from the browser beside the Desktop app, or by the
  // browser's own way to the page as he left it.
  const [left, setLeft] = useState(false);
  useEffect(() => (wanted ? onPageReactivated(() => {
    setLeft(false);
    void load();
  }) : undefined), [load, wanted]);

  const miss = useCallback((read: PasskeySnapshot | null) => {
    setFailed(true);
    // Without the row it is said where he is.
    if (read?.state !== 'there') showToast(t('devices.guard.failed'), 'error');
  }, [showToast, t]);

  // Back from that page. The answer leaves the address first, and goes on with the navigation: at the page's own address it
  // is another mount. There it is taken out and handed over once.
  const back = location.pathname.replace(/\/+$/, '') === DEVICES_PASSKEY_PATH;
  const taken = useRef(false);
  useEffect(() => {
    if (back) return void navigate(DEVICES_PATH, { replace: true, state: { ...location.state, [BROUGHT]: readAnswer(location.hash) } });
    const { [BROUGHT]: answer, ...rest } = (location.state ?? {}) as Record<string, unknown>;
    if (!answer || taken.current) return undefined;
    taken.current = true;
    navigate({ pathname: location.pathname, search: location.search, hash: location.hash }, { replace: true, state: Object.keys(rest).length > 0 ? rest : null });
    queueMicrotask(async () => {
      const before = Number(takeJustOn());
      if (before > 0) onBack(before);
      setBusy(true);
      const once = () => api.touchPasskey(answer as Record<string, unknown>);
      // Lost on its way: the same answer once more tells whether it was taken.
      const taken = await once().catch(once).catch(() => false);
      const read = await load();
      // Both words of it lost: then how it stands says it.
      const counts = taken || read?.state === 'counts';
      setBusy(false);
      setFresh(counts);
      if (!counts) miss(read);
    });
    return undefined;
  }, [back, load, location, miss, navigate, onBack]);

  // Still here then, that page did not open: a browser would have left, and the iPhone App keeps this page.
  useEffect(() => {
    if (!left) return undefined;
    const timer = window.setTimeout(() => { setLeft(false); setFailed(true); }, LEAVES_WITHIN_MS);
    return () => window.clearTimeout(timer);
  }, [left]);

  const enable = useCallback(() => void (async () => {
    const desktop = isDesktopShell();
    setBusy(true);
    setFailed(false);
    setFresh(false);
    try {
      const url = await api.askPasskey();
      keepJustOn(touch && !desktop ? known : undefined);
      goConfirm(url, desktop ? (to) => { openLinkInNewContext(to, 'noopener,noreferrer'); } : undefined);
      setLeft(!desktop);  // The Desktop app keeps its page, and he may press again there.
    } catch {
      const read = await load();
      if (read?.state !== 'counts') miss(read);
    }
    setBusy(false);
  })(), [known, load, miss, touch]);

  const passkey = useMemo<PasskeyWay | undefined>(() => {
    if (!wanted || !snapshot) return undefined;
    const now = busy || left ? { busy: true } : {};
    switch (snapshot.state) {
      case 'none':
        return { state: 'none' };
      case 'there':
        // Once a device was signed out, only the row asks: it says what to do if that one is lost.
        return { state: 'there', ...now, ...(failed ? { failed } : {}), ...(touch && able && snapshot.stopped === undefined ? { ask: true } : {}),
          ...(snapshot.stopped !== undefined ? { stopped: { device: snapshot.stopped || t('devices.kindName.other'), counted: snapshot.counted === true } } : {}) };
      case 'counts':
        return { state: 'counts', names: snapshot.names.map((each) => each || t('devices.guard.wait.passkey')), ...now, ...(fresh ? { fresh } : {}) };
      default:
        return undefined;
    }
  }, [able, busy, failed, fresh, left, snapshot, t, touch, wanted]);
  return { passkey, onEnablePasskey: able ? enable : undefined };
}

/** Without a number those lines stand no more: what an earlier press left behind goes. */
function keepJustOn(known: number | undefined): void {
  try {
    if (known) window.sessionStorage.setItem(JUST_ON, String(known));
    else window.sessionStorage.removeItem(JUST_ON);
  } catch { /* Then he comes back to the row alone. */ }
}

function takeJustOn(): string | null {
  try {
    const kept = window.sessionStorage.getItem(JUST_ON);
    window.sessionStorage.removeItem(JUST_ON);
    return kept;
  } catch {
    return null;
  }
}
