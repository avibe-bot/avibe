import { useCallback, useEffect, useState } from 'react';

import { useApi } from '../context/ApiContext';
import { ApiError } from './apiClient/transport';
import { isDesktopShell } from './desktopShell';
import { isNativeShell } from './native';
import { shouldDeferRemoteAuthRedirect } from './remoteAuth';
import { leadThisTab, markSignedOut, SIGNED_OUT_PATH } from './signedOutHere';

/** The Avibe itself asks avibe.bot for three seconds at most. */
const ANSWER_MS = 8_000;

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
    // Whether this page can go by avibe.bot on its way and come back. Not in the Desktop app, whose sign-in is its own, nor from
    // an iPhone's home screen, where another address opens on top of it.
    const goesOn = account && !isDesktopShell() && !shouldDeferRemoteAuthRedirect();
    let next = '/';
    if (account) markSignedOut(true);
    leadThisTab(goesOn);
    // The sign-out can have gone through and its answer be lost. Then this tab does not stay at what he read: "/" shows how it stands.
    const lost = goesOn ? window.setTimeout(() => {
      leadThisTab(false);
      window.location.assign('/');
    }, ANSWER_MS) : undefined;
    try {
      const { go } = await signOut(account, goesOn);
      if (account) next = go ?? SIGNED_OUT_PATH;
    } catch (error) {
      // Where no answer came nobody knows, and the mark stays: one that is still in takes it off again (`noteSignedIn`).
      if (account && error instanceof ApiError) markSignedOut(false);
      leadThisTab(false);
    } finally {
      window.clearTimeout(lost);
    }
    window.location.assign(next);
  }, [signingOut, signOut]);

  return { email, signingOut, signOut: handleSignOut };
}
