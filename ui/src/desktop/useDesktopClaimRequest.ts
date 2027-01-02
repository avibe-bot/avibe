import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { desktopLocale, hasDesktopClient, presentDesktopClaim } from './bridge';
import { DESKTOP_CLAIM_REFUSED_EVENT, type DesktopClaimPage } from './claimContract';

/** How long a request the shell did not act on keeps the button from asking again. */
const REQUEST_HOLD_MS = 3000;

/**
 * 「开启远程访问」 in the Desktop's Workbench (Settings › Devices, Setup's optional step): asks the
 * shell to show its claim dialog (avibe://desktop/claim), which signs in if needed, binds, and
 * returns to this same page. After a press the button is off until the page is shown again or a
 * moment passes, so requests never stack (native reviewer, 2026-11-23). The page learns the
 * result as it learns any binding: by reading the status again when it is shown.
 * `_page`: where the caller stands. The shell looks for itself; naming it here only makes sure that
 * it is a page the shell knows. `refused`: the shell said that it does not open the dialog for this
 * press; the next press clears it.
 */
export function useDesktopClaimRequest(_page: DesktopClaimPage) {
  const { i18n } = useTranslation();
  const [requested, setRequested] = useState(false);
  const [refused, setRefused] = useState(false);
  // Whether this page has asked and had no answer. The shell may take longer than the button is held.
  const asked = useRef(false);
  useEffect(() => {
    const turnedDown = () => {
      if (!asked.current) return; // The answer to a page left meanwhile is not this page's.
      asked.current = false;
      setRequested(false);
      setRefused(true);
    };
    window.addEventListener(DESKTOP_CLAIM_REFUSED_EVENT, turnedDown);
    return () => window.removeEventListener(DESKTOP_CLAIM_REFUSED_EVENT, turnedDown);
  }, []);
  useEffect(() => {
    if (!requested) return;
    const timer = window.setTimeout(() => setRequested(false), REQUEST_HOLD_MS);
    const shown = () => { if (document.visibilityState === 'visible') setRequested(false); };
    document.addEventListener('visibilitychange', shown);
    return () => { window.clearTimeout(timer); document.removeEventListener('visibilitychange', shown); };
  }, [requested]);
  const request = useCallback(() => {
    if (requested || !hasDesktopClient()) return;
    setRefused(false);
    asked.current = presentDesktopClaim(desktopLocale(i18n.resolvedLanguage ?? i18n.language));
    if (asked.current) setRequested(true);
  }, [requested, i18n]);
  return { requested, refused, request };
}
