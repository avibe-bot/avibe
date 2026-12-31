// The owner's passkeys for letting in a new device, as 设置 › 设备 shows them: read, one taken away, and one made at this
// computer. Making leaves the page: confirm.avibe.bot asks the system for the key and comes back to DEVICES_PASSKEY_PATH.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate } from 'react-router-dom';

import { useToast } from '@/context/ToastContext';
import { useLatestRef } from '@/lib/useLatestRef';
import { isDesktopShell } from '@/lib/desktopShell';
import { openLinkInNewContext } from '@/lib/pwaNavigation';
import { devicesApi as api } from './api';
import { goConfirm, passkeyName, readAnswer } from './passkeyWay';
import { DEVICES_PASSKEY_PATH, DEVICES_PATH } from './paths';
import type { PasskeysState } from './types';
import type { PasskeysSnapshot } from './wire';

/** Navigation state read once: what confirm.avibe.bot brought back. */
const BROUGHT = 'passkeyBrought';

/** `may`: this viewer turns the switch for new devices; `on`: how it stands, for what is offered follows from it. */
export function usePasskeys(may: boolean, on: boolean | undefined) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  const { showToast } = useToast();
  const [snapshot, setSnapshot] = useState<PasskeysSnapshot | null>(null);
  const [open, setOpen] = useState(false);
  const [asking, setAsking] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const [fresh, setFresh] = useState<string | null>(null);
  const openRef = useLatestRef(open);

  // Of two reads the later one counts, whichever comes back last.
  const reads = useRef(0);
  const load = useCallback(async () => {
    const mine = ++reads.current;
    try {
      const read = await api.passkeys();
      if (mine === reads.current) setSnapshot(read);
      return read;
    } catch {
      return null;  // What was read last stays; without anything read there is no row.
    }
  }, []);
  useEffect(() => {
    if (may) queueMicrotask(() => void load());
  }, [load, may, on]);
  // In the Desktop app the key is made in the browser beside it: whoever comes back sees it.
  useEffect(() => {
    if (!open || !may) return undefined;
    const again = () => void load();
    window.addEventListener('focus', again);
    return () => window.removeEventListener('focus', again);
  }, [load, may, open]);

  /** `after`: where the answer was lost, what the list read afterwards says of it. */
  const act = useCallback(async (what: () => Promise<boolean | void>, after?: (read: PasskeysSnapshot) => boolean) => {
    setBusy(true);
    setFailed(false);
    let done: boolean | undefined;
    try {
      done = await what() !== false;
    } catch { /* Said below. */ }
    const read = await load();
    done ??= Boolean(read && after?.(read));
    setBusy(false);
    setFailed(!done);
    // He has closed the sheet meanwhile: said where he is.
    if (!done && !openRef.current) showToast(t('devices.guard.failed'), 'error');
    return done;
  }, [load, openRef, showToast, t]);

  // Back from that page. The answer leaves the address first, and goes on with the navigation: at the page's own address
  // it is another mount. There it is taken out, handed over once, and the sheet he pressed in stands open again.
  const back = location.pathname.replace(/\/+$/, '') === DEVICES_PASSKEY_PATH;
  const taken = useRef(false);
  useEffect(() => {
    if (back) return void navigate(DEVICES_PATH, { replace: true, state: { ...location.state, [BROUGHT]: readAnswer(location.hash) } });
    const { [BROUGHT]: answer, ...rest } = (location.state ?? {}) as Record<string, unknown>;
    if (!answer || taken.current) return undefined;
    taken.current = true;
    navigate({ pathname: location.pathname, search: location.search, hash: location.hash }, { replace: true, state: Object.keys(rest).length > 0 ? rest : null });
    queueMicrotask(() => {
      setOpen(true);
      void act(async () => {
        const once = () => api.keepPasskey(answer as Record<string, unknown>);
        // Lost on its way: the same answer once more tells whether it was kept.
        const made = await once().catch(once);
        setFresh(made);
        return made !== null;
      });
    });
    return undefined;
  }, [act, back, location, navigate]);

  const actions = useMemo(() => ({
    onOpenPasskeys: (next: boolean) => {
      setOpen(next);
      setAsking(null);
      setFailed(false);
      if (!next) setFresh(null);
    },
    onCreatePasskey: () => void act(async () => {
      goConfirm(await api.askPasskey(), isDesktopShell() ? (url) => { openLinkInNewContext(url, 'noopener,noreferrer'); } : undefined);
    }),
    onAskRemovePasskey: setAsking,
    onRemovePasskey: (id: string) => void act(() => api.removePasskey(id), (read) => read.keys.every((each) => each.id !== id)).then((done) => {
      if (done) setAsking(null);
    }),
  }), [act]);

  const passkeys = useMemo<PasskeysState | undefined>(() => {
    if (!may || !(snapshot?.offered || open)) return undefined;
    return {
      keys: (snapshot?.keys ?? []).map((each) => ({ id: each.id, at: each.at, name: passkeyName(t, each.keeper, each.madeOn), fresh: each.id === fresh })),
      // Elsewhere it is said where one is made; at the computer itself nothing is, while the switch is off, nor before it is known where he is.
      canCreate: !snapshot || snapshot.here ? snapshot?.makes || undefined : false, open, asking, busy, failed,
    };
  }, [asking, busy, failed, fresh, may, open, snapshot, t]);
  return { passkeys, actions };
}
