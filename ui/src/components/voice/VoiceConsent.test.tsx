/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { ToastContext } from '../../context/ToastContext';
import { OWNER_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
import { appVoiceEnabled, mainBotStartsAtRecognition } from '../../lib/appVoice';
import {
  answerVoiceConsent,
  askVoiceConsent,
  beginVoiceConsentRead,
  closeVoiceConsent,
  gateVoicePress,
  knownVoiceConsent,
  noteVoiceStatus,
  voiceConsentAsking,
} from '../../lib/voiceConsent';
import { VoiceConsentHost, VoiceInputSetting } from './VoiceConsent';

// The question voice input asks before speech goes to a third-party AI service
// (ui/design: composer/voice-consent/*): only Allow records a yes, and what was answered is
// what the instance is told.

const api = vi.hoisted(() => ({
  fetch: vi.fn(),
}));
vi.mock('../../lib/apiFetch', () => ({ apiFetch: api.fetch }));
vi.mock('../../lib/avibeFetch', () => ({ primeCloudToken: vi.fn() }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

const showToast = vi.fn();
const mount = () => render(
  <ToastContext.Provider value={{ showToast }}>
    <VoiceConsentHost />
  </ToastContext.Provider>,
);

const saved = (choice: string) => api.fetch.mock.calls.filter(([path, init]) => (
  path === '/api/asr/consent' && init?.method === 'PUT' && JSON.parse(init.body as string).choice === choice
));

beforeEach(() => {
  api.fetch.mockReset().mockImplementation(async (path: string) => ({
    ok: true,
    json: async () => (path === '/api/asr/status' ? { available: true, consent: null } : { ok: true }),
  }));
  showToast.mockReset();
  noteVoiceStatus({ available: true, consent: null });
  closeVoiceConsent();
});

afterEach(cleanup);

describe('voice consent', () => {
  it('a press before any answer asks and does not go on', () => {
    expect(gateVoicePress()).toBe('ask');
    expect(voiceConsentAsking()).toBe(true);
  });

  it('reads a status without the field as an instance that asks nothing', () => {
    noteVoiceStatus({ available: true });
    expect(gateVoicePress()).toBe('granted');
    expect(voiceConsentAsking()).toBe(false);
  });

  it('Allow saves a yes and lets the next press record', async () => {
    mount();
    act(() => askVoiceConsent());
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'voice.consent.allow' }));
    });
    expect(saved('granted')).toHaveLength(1);
    expect(knownVoiceConsent()).toBe('granted');
    expect(voiceConsentAsking()).toBe(false);
    expect(gateVoicePress()).toBe('granted');
  });

  it("Don't allow saves a no; closing saves nothing and asks again next time", async () => {
    mount();
    act(() => askVoiceConsent());
    fireEvent.click(screen.getByRole('button', { name: 'voice.dismiss' }));
    expect(voiceConsentAsking()).toBe(false);
    expect(api.fetch.mock.calls.some(([path]) => path === '/api/asr/consent')).toBe(false);
    expect(gateVoicePress()).toBe('ask');

    await act(async () => {
      fireEvent.click(await screen.findByRole('button', { name: 'voice.consent.deny' }));
    });
    expect(saved('declined')).toHaveLength(1);
    expect(voiceConsentAsking()).toBe(false);
    // A no is recoverable: the next press records nothing and asks again.
    expect(gateVoicePress()).toBe('declined');
    expect(voiceConsentAsking()).toBe(true);
  });

  it('Settings › General turns voice off at once, and turning it on asks', async () => {
    api.fetch.mockImplementation(async (path: string) => ({
      ok: true,
      json: async () => (path === '/api/asr/status' ? { available: true, consent: 'granted' } : { ok: true }),
    }));
    noteVoiceStatus({ available: true, consent: 'granted' });
    render(
      <ToastContext.Provider value={{ showToast }}>
        <VoiceInputSetting />
      </ToastContext.Provider>,
    );
    const toggle = await screen.findByRole('switch', { name: 'voice.consent.settingTitle' });
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    await act(async () => { fireEvent.click(toggle); });
    expect(saved('declined')).toHaveLength(1);
    expect(toggle.getAttribute('aria-checked')).toBe('false');
    expect(voiceConsentAsking()).toBe(false);
    fireEvent.click(toggle);
    expect(voiceConsentAsking()).toBe(true);
    expect(saved('granted')).toHaveLength(0);
  });

  it.each([[true, 'voice.consent.both.'], [false, 'voice.consent.'], [undefined, 'voice.consent.']])('says both ways where messages can be read aloud (%s), with the same answer', async (offered, words) => {
    const status = { available: true, consent: null, ...(offered === undefined ? {} : { read_aloud: offered }) };
    api.fetch.mockImplementation(async (path: string) => ({ ok: true, json: async () => (path === '/api/asr/status' ? { ...status, consent: 'granted' } : { ok: true }) }));
    noteVoiceStatus(status);
    mount();
    act(() => askVoiceConsent());
    expect([screen.queryByText(`${words}title`), screen.queryByText(`${words}body`)]).not.toContain(null);
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'voice.consent.allow' })); });
    expect(JSON.parse(saved('granted')[0][1].body)).toEqual({ choice: 'granted' });
    cleanup();
    render(<ToastContext.Provider value={{ showToast }}><VoiceInputSetting /></ToastContext.Provider>);
    expect((await screen.findByRole('switch', { name: `${words}settingTitle` })).getAttribute('aria-checked')).toBe('true');
    expect(screen.getByText(`${words}settingDescription`)).toBeTruthy();
  });

  it.each([['organization', 'voice.consent.detailsOrganization'], ['personal', 'voice.consent.details'], [null, 'voice.consent.details']] as const)('names the provider only where it is ours (%s)', (instanceKind, words) => {
    render(
      <InstanceAuthorizationContext.Provider value={{ remote: true, instanceKind, instanceRole: 'member', capabilities: OWNER_INSTANCE_CAPABILITIES }}>
        <ToastContext.Provider value={{ showToast }}><VoiceConsentHost /></ToastContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );
    act(() => askVoiceConsent());
    fireEvent.click(screen.getByRole('button', { name: 'voice.consent.learnMore' }));
    expect(screen.getByText(words, { exact: false }).textContent).toContain(`${words}voice.consent.privacyPolicy`);
  });

  it('keeps the question up and says so when the answer could not be saved', async () => {
    api.fetch.mockImplementation(async (path: string) => ({ ok: path !== '/api/asr/consent', json: async () => ({}) }));
    mount();
    act(() => askVoiceConsent());
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'voice.consent.allow' }));
    });
    expect(showToast).toHaveBeenCalledWith('voice.consent.saveFailed', 'error');
    expect(voiceConsentAsking()).toBe(true);
    expect(gateVoicePress()).toBe('ask');
  });

  it('a read that started before a saved answer cannot bring the old answer back', async () => {
    noteVoiceStatus({ available: true, consent: 'granted' });
    const slowRead = beginVoiceConsentRead();
    expect(await answerVoiceConsent('declined')).toBe(true);
    noteVoiceStatus({ available: true, consent: 'granted' }, slowRead);
    expect(knownVoiceConsent()).toBe('declined');
    // Nor can an older read overtake a newer one.
    const older = beginVoiceConsentRead();
    const newer = beginVoiceConsentRead();
    noteVoiceStatus({ available: true, consent: 'declined' }, newer);
    noteVoiceStatus({ available: true, consent: 'granted' }, older);
    expect(knownVoiceConsent()).toBe('declined');
  });

  // The same body says what the instance set for the iOS App's voice (lib/appVoice): an older
  // read that answers late cannot undo what a newer one said, the off switch least of all.
  it('an older status read cannot undo what a newer one said of the App\'s voice', async () => {
    const older = beginVoiceConsentRead();
    const newer = beginVoiceConsentRead();
    noteVoiceStatus({ available: true, consent: 'granted', app_hold: false, app_hold_main_at_touch: false }, newer);
    noteVoiceStatus({ available: true, consent: 'granted', app_hold: true, app_hold_main_at_touch: true }, older);
    expect(appVoiceEnabled()).toBe(false);
    expect(mainBotStartsAtRecognition()).toBe(true);

    // A saved answer says nothing of them: a read that started before it still tells them,
    // though its answer to the question is the older one.
    const slowRead = beginVoiceConsentRead();
    expect(await answerVoiceConsent('declined')).toBe(true);
    noteVoiceStatus({ available: true, consent: 'granted', app_hold: true, app_hold_main_at_touch: true }, slowRead);
    expect(knownVoiceConsent()).toBe('declined');
    expect(appVoiceEnabled()).toBe(true);
    expect(mainBotStartsAtRecognition()).toBe(false);
  });

  it('shows the small print, with where speech goes, only on Learn more', () => {
    mount();
    act(() => askVoiceConsent());
    expect(screen.queryByText('voice.consent.details', { exact: false })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'voice.consent.learnMore' }));
    expect(screen.getByText('voice.consent.details', { exact: false })).toBeTruthy();
  });
});
