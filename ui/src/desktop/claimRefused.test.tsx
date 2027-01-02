// @vitest-environment jsdom
// The App's shell may turn the request for its claim dialog down. It says so, and the page that asked says so too.
import { act, cleanup, render, screen, fireEvent } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeAll, beforeEach, expect, it, vi } from 'vitest';

import { DESKTOP_CLAIM_PAGES, DESKTOP_CLAIM_REFUSED_EVENT } from './claimContract';
import { useDesktopClaimRequest } from './useDesktopClaimRequest';
import { DevicesPageView } from '../components/devices/DevicesPageView';
import { SetupRemoteAccessView } from '../components/onboarding/SetupRemoteAccessView';
import en from '../i18n/en.json';
import { APPLICATION_ROUTE_PATHS } from '../lib/applicationRoutes';

const asked = vi.hoisted(() => vi.fn(() => true));
vi.mock('./bridge', async (original) => ({ ...(await original<typeof import('./bridge')>()), presentDesktopClaim: asked }));
vi.mock('../components/Wizard', () => ({ SetupHeader: () => null }));

const SENTENCE = en.devices.reach.dialogNotOpened;
const i18n = createInstance();
function Setup() {
  const claim = useDesktopClaimRequest('/setup/remote-access');
  return <SetupRemoteAccessView surface="desktop" busy={claim.requested} refused={claim.refused} onTurnOn={claim.request} />;
}
function Devices() {
  const claim = useDesktopClaimRequest('/settings/remote-access');
  return <DevicesPageView reach={{ state: 'off', surface: 'desktop', busy: claim.requested, refused: claim.refused }} devices={[]} onTurnOn={claim.request} />;
}
const open = (page: React.ReactNode) => render(<I18nextProvider i18n={i18n}><MemoryRouter>{page}</MemoryRouter></I18nextProvider>);
const turnOn = () => screen.getByRole('button', { name: en.devices.reach.turnOn }) as HTMLButtonElement;
const refuse = () => act(() => { window.dispatchEvent(new Event(DESKTOP_CLAIM_REFUSED_EVENT)); });

beforeAll(async () => { await i18n.use(initReactI18next).init({ lng: 'en', resources: { en: { translation: en } }, interpolation: { escapeValue: false } }); });
beforeEach(() => { vi.useFakeTimers(); vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1); });
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); asked.mockClear(); });

it.each([['the last step of setup', <Setup />], ['Settings · Devices', <Devices />]])('%s says at once that the dialog did not open, and the next press starts clean', (_page, page) => {
  open(page);
  fireEvent.click(turnOn());
  expect(turnOn().disabled).toBe(true);
  refuse();
  expect(screen.getByRole('alert').textContent).toBe(SENTENCE);
  expect(turnOn().disabled).toBe(false);
  fireEvent.click(turnOn());
  expect(asked).toHaveBeenCalledTimes(2);
  expect(screen.queryByRole('alert')).toBeNull();
});

it('claims nothing when the shell says nothing: an older one, or the dialog is open', () => {
  open(<Setup />);
  fireEvent.click(turnOn());
  act(() => { vi.advanceTimersByTime(10_000); });
  expect(turnOn().disabled).toBe(false);
  expect(screen.queryByRole('alert')).toBeNull();
});

it('does not take an answer to a press on another page for its own', () => {
  open(<Devices />);
  refuse();
  expect(screen.queryByRole('alert')).toBeNull();
});

it('says it also when the answer comes after the button was free again', () => {
  open(<Setup />);
  fireEvent.click(turnOn());
  act(() => { vi.advanceTimersByTime(10_000); });
  refuse();
  expect(screen.getByRole('alert').textContent).toBe(SENTENCE);
});

it('the pages that may ask are addresses of the Workbench', () => {
  // Its own test holds this list to the routes.
  for (const page of DESKTOP_CLAIM_PAGES) expect(APPLICATION_ROUTE_PATHS).toContain(page);
});
