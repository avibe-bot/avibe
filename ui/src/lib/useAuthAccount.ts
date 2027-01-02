import { useCallback, useEffect, useState } from 'react';

import { useApi } from '../context/ApiContext';
import { ApiError } from './apiClient/transport';
import { isDesktopShell } from './desktopShell';
import { isNativeShell } from './native';
import { shouldDeferRemoteAuthRedirect } from './remoteAuth';
import { leadsItself, leadThisTab, markSignedOut, SIGNED_OUT_PATH } from './signedOutHere';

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
    if (signingOut || leadsItself()) return;  // Also from a second menu: its answer would overtake the first one.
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
    // While this tab leads itself, nothing else takes it away from what he read.
    const notLonger = (to: string) => window.setTimeout(() => {
      leadThisTab(false);
      window.location.assign(to);
    }, ANSWER_MS);
    // The sign-out can have gone through and its answer be lost: "/" shows how it stands.
    const lost = goesOn ? notLonger('/') : undefined;
    try {
      const { go } = await signOut(account, goesOn);
      if (account) next = go ?? SIGNED_OUT_PATH;
    } catch (error) {
      // Only the Avibe's own no says that he is still in. A line that broke behind the sign-out says nothing, and the mark stays:
      // one that is still in takes it off again (`noteSignedIn`).
      if (account && error instanceof ApiError && error.code === 'remote_logout_unavailable') markSignedOut(false);
      leadThisTab(false);
    } finally {
      window.clearTimeout(lost);
    }
    window.location.assign(next);
    // avibe.bot may not answer this browser, and until it does, this page stands here as he left it.
    if (next !== '/' && next !== SIGNED_OUT_PATH) notLonger(SIGNED_OUT_PATH);
  }, [signingOut, signOut]);

  return { email, signingOut, signOut: handleSignOut };
}
