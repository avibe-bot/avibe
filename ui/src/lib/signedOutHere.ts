// Somebody pressed 「退出登录」 in this browser. From before the request until he signs in again every tab knows it: a page that finds
// its session ended, this one by its own event stream first of all, then shows that he is signed out instead of signing in by itself.
const KEY = 'avibe-signed-out-here';

/** The page of a device that is outside (`NewDeviceWaitPage`): that it is signed out, and the button to sign in again. */
export const SIGNED_OUT_PATH = '/new-device/wait?left';

let marked = false;  // Where nothing can be stored, this tab knows it all the same.

export function signedOutHere(): boolean {
  try {
    return marked || window.localStorage.getItem(KEY) !== null;
  } catch {
    return marked;
  }
}

/** `false`: it did not go through, or he signs in again. */
export function markSignedOut(on: boolean): void {
  marked = on;
  try {
    if (on) window.localStorage.setItem(KEY, '1');
    else window.localStorage.removeItem(KEY);
  } catch { /* Then only this tab knows. */ }
}

// This tab is the one he signs out in: where it goes, the answer says. Its own event stream ends before that one is there, and would
// lead it to the page that says so at once, past avibe.bot.
let leads = false;
export const leadsItself = (): boolean => leads;
export function leadThisTab(on: boolean): void {
  leads = on;
}

// A page that was loaded with the mark and is in: he came back by another way than that button. One that was open before says
// nothing: it may have asked while the sign-out was on its way.
let before = typeof window !== 'undefined' && signedOutHere();
export function noteSignedIn(): void {
  if (before) markSignedOut(false);
  before = false;  // Once: from now on this page is one that was open before.
}

// By the browser's Back a page can come from memory as he left it: with what he read there, and still on its way out. Nothing of it is
// for whoever sits here now.
if (typeof window !== 'undefined') {
  window.addEventListener('pageshow', (event) => {
    if (!event.persisted || !signedOutHere() || /^\/new-device(\/|$)/.test(window.location.pathname)) return;
    leads = false;
    window.location.replace(SIGNED_OUT_PATH);
  });
}
