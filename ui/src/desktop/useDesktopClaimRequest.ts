import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { desktopLocale, hasDesktopClient, presentDesktopClaim } from './bridge';
import contract from './claimContract.json';

/** How long a request the shell did not act on keeps the button from asking again. */
const REQUEST_HOLD_MS = 3000;

// claimContract.json: what the Workbench and the App's shell agree on, read by the tests of both
// sides. `pages`: where 「开启远程访问」 stands; for any other page the shell opens nothing.
// `refusedEvent`: the shell turned a page's request down; an older shell says nothing.
type DesktopClaimPage = keyof typeof contract.pages;

/**
 * 「开启远程访问」 in the Desktop's Workbench (Settings › Devices, Setup's optional step): asks the
 * shell to show its claim dialog (avibe://desktop/claim), which signs in if needed, binds, and
 * returns to this same page. After a press the button is off until the page is shown again or a
 * moment passes, so requests never stack (native reviewer, 2026-11-23). The page learns the
 * result as it learns any binding: by reading the status again when it is shown.
 * `_page`: where the caller stands. The shell looks for itself; named here, a page that the contract
 * lacks does not compile. `refused`: the shell said that it does not open the dialog for this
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
    window.addEventListener(contract.refusedEvent, turnedDown);
    return () => window.removeEventListener(contract.refusedEvent, turnedDown);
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
