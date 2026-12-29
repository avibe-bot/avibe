import { useEffect, useState } from 'react';

import { useApi } from '../../context/ApiContext';
import { isBackend } from '../../lib/backendAccent';
import { useRouteSurfaceActive } from '../../lib/routeSurfaceActivity';

/**
 * Whether the main Bot has no model to run on, as its backend reports it: the read answered for
 * that backend, and no credential supplies it (`auth: "none"`) or the backend is off. Anything not
 * observed (not asked yet, a failed or refused read, an answer about another backend) is not "no
 * model". Read while the home is on screen, again when it is uncovered (the way back from
 * Settings · Models), and when the window regains focus.
 */
export function useNoModel(backend: string | null, asked: boolean): boolean {
  const api = useApi();
  const surfaceActive = useRouteSurfaceActive();
  const name = asked && surfaceActive && backend && isBackend(backend) ? backend : null;
  const [observed, setObserved] = useState<{ backend: string; none: boolean } | null>(null);
  useEffect(() => {
    if (!name) return;
    let current = true;
    const read = () => {
      void api.getBackendConnection(name)
        .then((state) => {
          if (!current || state?.ok !== true || state.backend !== name) return;
          setObserved({ backend: name, none: state.auth === 'none' || state.enabled === false });
        })
        .catch(() => {});
    };
    read();
    window.addEventListener('focus', read);
    return () => {
      current = false;
      window.removeEventListener('focus', read);
    };
  }, [api, name]);
  return observed !== null && observed.backend === backend && observed.none;
}
