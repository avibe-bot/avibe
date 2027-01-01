/** @vitest-environment jsdom */
import { beforeEach, expect, it, vi } from 'vitest';

const load = async () => { vi.resetModules(); return import('./signedOutHere'); };
beforeEach(() => window.localStorage.clear());

it('is known in every tab, and ends where he came in by another way than the button', async () => {
  const open = await load();
  open.markSignedOut(true);
  // A tab that was open before may still have heard that he is in, while the sign-out was on its way.
  open.noteSignedIn();
  expect(open.signedOutHere()).toBe(true);
  const later = await load();
  expect(later.signedOutHere()).toBe(true);
  later.noteSignedIn();
  expect(later.signedOutHere()).toBe(false);
  expect(window.localStorage.length).toBe(0);
  // The next sign-out is no matter of that page's any more.
  open.markSignedOut(true);
  later.noteSignedIn();
  expect(open.signedOutHere()).toBe(true);
});
