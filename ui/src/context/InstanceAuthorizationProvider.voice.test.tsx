// @vitest-environment jsdom
// Who may ask the instance for the answer about voice: only who may write here.
import { cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('../lib/apiFetch', () => ({ apiFetch }));

import { normalizeSessionInfo } from '../lib/sessionInfo';
import { capabilitiesFor } from '../lib/testing/instanceRoleCapabilities';
import { askVoiceConsent, rereadVoiceConsent, voiceConsentAsking } from '../lib/voiceConsent';
import { InstanceAuthorizationProvider } from './InstanceAuthorizationProvider';

const session = (role: 'viewer' | 'member', account: string) => normalizeSessionInfo({
  remote: true, authenticated: true, authorization_state: 'current', author_id: account, email: 'guest@example.com',
  instance_kind: 'personal', instance_role: role, capabilities: capabilitiesFor(role),
});
const page = (role: 'viewer' | 'member', account = 'acct_guest') => <InstanceAuthorizationProvider session={session(role, account)}>page</InstanceAuthorizationProvider>;
const asked = () => apiFetch.mock.calls.filter(([url]) => url === '/api/asr/status').length;

beforeEach(() => {
  apiFetch.mockReset();
  apiFetch.mockImplementation(async () => new Response(JSON.stringify({ available: true, consent: 'granted' })));
});
afterEach(cleanup);

it('a viewer never does, also not when the event stream opens again', () => {
  render(page('viewer'));
  rereadVoiceConsent();
  expect(asked()).toBe(0);
});

it('nobody does before the page knows who reads, nor after they have gone', () => {
  rereadVoiceConsent(); // The event stream opens before the session has been read.
  expect(asked()).toBe(0);
  const { unmount } = render(page('member'));
  expect(asked()).toBe(1);
  rereadVoiceConsent();
  expect(asked()).toBe(2);
  unmount();
  rereadVoiceConsent();
  expect(asked()).toBe(2);
});

it('a viewer who is given the right does at once, and one who loses it no longer', () => {
  const { rerender } = render(page('viewer'));
  expect(asked()).toBe(0);
  rerender(page('member'));
  expect(asked()).toBe(1);
  rerender(page('viewer'));
  rereadVoiceConsent();
  expect(asked()).toBe(1);
});

it('another account in the same tab has its own read', () => {
  const { rerender } = render(page('member'));
  rerender(page('member', 'acct_other'));
  expect(asked()).toBe(2);
});

it('the question is not put to a viewer, and goes with the right', () => {
  const { rerender } = render(page('member'));
  askVoiceConsent();
  expect(voiceConsentAsking()).toBe(true);
  rerender(page('viewer'));
  expect(voiceConsentAsking()).toBe(false);
  askVoiceConsent();
  expect(voiceConsentAsking()).toBe(false);
});
