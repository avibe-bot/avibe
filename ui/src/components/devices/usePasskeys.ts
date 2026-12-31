// The owner's passkeys for letting in a new device, as 设置 › 设备 shows them: read, one taken away, and one made at this
// computer. Making leaves the page: confirm.avibe.bot asks the system for the key and comes back to DEVICES_PASSKEY_PATH.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate } from 'react-router-dom';

import { isDesktopShell } from '@/lib/desktopShell';
import { openLinkInNewContext } from '@/lib/pwaNavigation';
import { devicesApi as api } from './api';
import { goConfirm, passkeyName, readAnswer } from './passkeyWay';
import { DEVICES_PASSKEY_PATH, DEVICES_PATH } from './paths';
import type { PasskeysState } from './types';
import type { PasskeysSnapshot } from './wire';

/** `may`: this viewer turns the switch for new devices; `on`: how it stands, for what is offered follows from it. */
export function usePasskeys(may: boolean, on: boolean | undefined) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  const [snapshot, setSnapshot] = useState<PasskeysSnapshot | null>(null);
  // Back from that page with an answer: the sheet he pressed in stands open again.
  const back = location.pathname.replace(/\/+$/, '') === DEVICES_PASSKEY_PATH;
  const [answer] = useState(() => (back ? readAnswer(location.hash) : null));
  const [open, setOpen] = useState(answer !== null);
  const [asking, setAsking] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const [fresh, setFresh] = useState(false);

  const load = useCallback(async () => {
    try {
      setSnapshot(await api.passkeys());
    } catch { /* What was read last stays; without anything read there is no row. */ }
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

  const act = useCallback(async (what: () => Promise<boolean | void>) => {
    setBusy(true);
    setFailed(false);
    let done = false;
    try {
      done = await what() !== false;
    } catch { /* Said below; how it stands is read. */ }
    await load();
    setFailed(!done);
    setBusy(false);
    return done;
  }, [load]);

  // The answer leaves the address at once, and is handed over once.
  const taken = useRef(false);
  useEffect(() => {
    if (!back || taken.current) return;
    taken.current = true;
    navigate(DEVICES_PATH, { replace: true, state: location.state });
    if (answer) queueMicrotask(() => void act(() => api.keepPasskey(answer)).then(setFresh));
  }, [act, answer, back, location.state, navigate]);

  const actions = useMemo(() => ({
    onOpenPasskeys: (next: boolean) => {
      setOpen(next);
      setAsking(null);
      setFailed(false);
      if (!next) setFresh(false);
    },
    onCreatePasskey: () => void act(async () => {
      goConfirm(await api.askPasskey(), isDesktopShell() ? (url) => { openLinkInNewContext(url, 'noopener,noreferrer'); } : undefined);
    }),
    onAskRemovePasskey: setAsking,
    onRemovePasskey: (id: string) => void act(async () => {
      await api.removePasskey(id);
      setAsking(null);
      setFresh(false);
    }),
  }), [act]);

  const passkeys = useMemo<PasskeysState | undefined>(() => {
    if (!may || !(snapshot?.offered || open)) return undefined;
    return {
      keys: (snapshot?.keys ?? []).map((each, index) => ({ id: each.id, at: each.at, name: passkeyName(t, each.keeper, each.madeOn), fresh: fresh && index === 0 })),
      canCreate: snapshot?.here === true, open, asking, busy, failed,
    };
  }, [asking, busy, failed, fresh, may, open, snapshot, t]);
  return { passkeys, actions };
}
