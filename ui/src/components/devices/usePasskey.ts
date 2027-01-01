// The passkey of the owner's avibe.bot account as a way to let in a new device, as 设置 › 设备 shows it: how it stands, and the
// one touch from which on it counts. For that the page leaves: confirm.avibe.bot asks the system for the touch and comes back
// to DEVICES_PASSKEY_PATH. This Avibe judges what it brings.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate } from 'react-router-dom';

import { useToast } from '@/context/ToastContext';
import { isDesktopShell } from '@/lib/desktopShell';
import { openLinkInNewContext } from '@/lib/pwaNavigation';
import { devicesApi as api } from './api';
import { goConfirm, LEAVES_WITHIN_MS, opensConfirmPage, readAnswer } from './passkeyWay';
import { DEVICES_PASSKEY_PATH, DEVICES_PATH } from './paths';
import type { PasskeyWay } from './types';
import type { PasskeySnapshot } from './wire';

/** Navigation state read once: what confirm.avibe.bot brought back. */
const BROUGHT = 'passkeyBrought';
/** In this tab only: the lines after the switch asked for the touch, and stand there again when he is back. */
const JUST_ON = 'avibe-guard-just-on';

/** `may`: this viewer turns the switch for new devices; `on`: how it stands. `known`: turned on a moment ago here, with so many
 *  devices known from now; `touch`: and that press asks for the touch. `onBack`: those lines stand again. */
export function usePasskey({ may, on, known, touch, onBack }: {
  may: boolean; on: boolean | undefined; known: number | undefined; touch: boolean; onBack: (known: number) => void;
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
  }, [load, wanted]);

  const miss = useCallback((read: PasskeySnapshot | null) => {
    setFailed(true);
    // Without the row it is said where he is.
    if (read?.state !== 'there' && read?.state !== 'counts') showToast(t('devices.guard.failed'), 'error');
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
      const counts = await once().catch(once).catch(() => false);
      const read = await load();
      setBusy(false);
      setFresh(counts);
      if (!counts) miss(read);
    });
    return undefined;
  }, [back, load, location, miss, navigate, onBack]);

  // In the Desktop app the touch is given in the browser beside it, at the computer itself: whoever comes back sees what became
  // of it. In its window to another computer's Avibe there is no such browser that is in.
  const desktop = isDesktopShell();
  const able = desktop ? snapshot?.here === true : opensConfirmPage();
  const [left, setLeft] = useState(false);
  useEffect(() => {
    if (!left) return undefined;
    if (desktop) {
      const again = () => void load();
      window.addEventListener('focus', again);
      return () => window.removeEventListener('focus', again);
    }
    // Still here then, that page did not open: a browser would have left, and the iPhone App keeps this page.
    const timer = window.setTimeout(() => { setLeft(false); setFailed(true); }, LEAVES_WITHIN_MS);
    return () => window.clearTimeout(timer);
  }, [desktop, left, load]);

  const enable = useCallback(() => void (async () => {
    setBusy(true);
    setFailed(false);
    setFresh(false);
    try {
      const url = await api.askPasskey();
      if (touch && known && !desktop) keepJustOn(known);
      goConfirm(url, desktop ? (to) => { openLinkInNewContext(to, 'noopener,noreferrer'); } : undefined);
      setLeft(true);
    } catch {
      miss(await load());
    }
    setBusy(false);
  })(), [desktop, known, load, miss, touch]);

  const passkey = useMemo<PasskeyWay | undefined>(() => {
    if (!wanted || !snapshot) return undefined;
    const now = { ...(busy ? { busy } : {}), ...(failed ? { failed } : {}) };
    switch (snapshot.state) {
      case 'none':
        return { state: 'none' };
      case 'there':
        return { state: 'there', ...now, ...(touch && able ? { ask: true } : {}),
          ...(snapshot.stopped !== undefined ? { stopped: { device: snapshot.stopped || t('devices.kindName.other') } } : {}) };
      case 'counts':
        return { state: 'counts', names: snapshot.names.map((each) => each || t('devices.guard.wait.passkey')), ...now,
          ...(snapshot.more && able ? { more: true } : {}), ...(fresh ? { fresh } : {}) };
      default:
        return undefined;
    }
  }, [able, busy, failed, fresh, snapshot, t, touch, wanted]);
  return { passkey, onEnablePasskey: able ? enable : undefined };
}

function keepJustOn(known: number): void {
  try {
    window.sessionStorage.setItem(JUST_ON, String(known));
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
