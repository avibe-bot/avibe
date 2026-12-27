import { useEffect, useState } from 'react';

import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { devicesApi } from './api';

/**
 * Whether this instance has binding again at all, asked once when the browser
 * is local (`GET /api/remote-access/rebind` is direct-loopback-only on the
 * server and refuses remote browsers with 403). Until a local read says so
 * (and on a build before it, or on a remote browser), the page says nothing
 * that points there: a sentence must not send anyone to an entry or a command
 * that does not exist or cannot run from here.
 */
export function useRebindOffered(): boolean {
  const { remote, provisional } = useInstanceAuthorization();
  const ask = !remote && !provisional;
  const [offered, setOffered] = useState(false);
  useEffect(() => {
    if (!ask) return;
    let current = true;
    void devicesApi.rebindOffered().then((answer) => { if (current) setOffered(answer); });
    return () => { current = false; };
  }, [ask]);
  return ask && offered;
}
