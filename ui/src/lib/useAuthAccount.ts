import { useCallback, useEffect, useState } from 'react';

import { useApi } from '../context/ApiContext';
import { isNativeShell } from './native';
import { markSignedOut, SIGNED_OUT_PATH } from './signedOutHere';

// Shared remote-auth account state: the signed-in email + a sign-out action.
// Consumed by the desktop AccountMenu dropdown and the mobile More page so the
// auth fetch + sign-out flow lives in one place. email is null when this isn't a
// remote/authenticated session (e.g. local setups) — callers hide the account UI.
export function useAuthAccount() {
  const { getAuthSession, signOut } = useApi();
  const [email, setEmail] = useState<string | null>(null);
  const [signingOut, setSigningOut] = useState(false);

  useEffect(() => {
    let cancelled = false;
    getAuthSession()
      .then((session) => {
        if (cancelled) return;
        setEmail(session.remote && session.authenticated ? session.email : null);
      })
      .catch(() => {
        if (!cancelled) setEmail(null);
      });
    return () => {
      cancelled = true;
    };
  }, [getAuthSession]);

  const handleSignOut = useCallback(async () => {
    if (signingOut) return;
    setSigningOut(true);
    // Signed out, he stands on a page that says so, and nothing goes on by itself:
    // "/" would lead on to the sign-in, and through it perhaps straight back in.
    // On an error "/" shows how it stands: the cookie may already be expired
    // (the request would 401), so leaving the user stuck would be worse.
    // The phone App holds the account itself and signs out on a screen of its own; this is only its way out of a page.
    const account = !isNativeShell();
    let next = '/';
    if (account) markSignedOut(true);
    try {
      await signOut(account);
      if (account) next = SIGNED_OUT_PATH;
    } catch {
      if (account) markSignedOut(false);
    }
    window.location.assign(next);
  }, [signingOut, signOut]);

  return { email, signingOut, signOut: handleSignOut };
}
