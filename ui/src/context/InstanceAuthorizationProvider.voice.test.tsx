// @vitest-environment jsdom
// Who may ask the instance for the answer about voice: only who may write here.
import { cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('../lib/apiFetch', () => ({ apiFetch }));

import { normalizeSessionInfo } from '../lib/sessionInfo';
import { capabilitiesFor } from '../lib/testing/instanceRoleCapabilities';
import { refreshVoiceConsent } from '../lib/voiceConsent';
import { InstanceAuthorizationProvider } from './InstanceAuthorizationProvider';

const session = (role: 'viewer' | 'member') => normalizeSessionInfo({
  remote: true, authenticated: true, authorization_state: 'current', author_id: 'acct_guest', email: 'guest@example.com',
  instance_kind: 'personal', instance_role: role, capabilities: capabilitiesFor(role),
});
const page = (role: 'viewer' | 'member') => <InstanceAuthorizationProvider session={session(role)}>page</InstanceAuthorizationProvider>;
const asked = () => apiFetch.mock.calls.filter(([url]) => url === '/api/asr/status').length;

beforeEach(() => {
  apiFetch.mockReset();
  apiFetch.mockImplementation(async () => new Response(JSON.stringify({ available: true, consent: 'granted' })));
});
afterEach(cleanup);

it('a viewer never does, also not when the event stream opens again', async () => {
  render(page('viewer'));
  await refreshVoiceConsent();
  expect(asked()).toBe(0);
});

it('a member does, once as the page opens', () => {
  render(page('member'));
  expect(asked()).toBe(1);
});

it('a viewer who is given the right does at once', () => {
  const { rerender } = render(page('viewer'));
  expect(asked()).toBe(0);
  rerender(page('member'));
  expect(asked()).toBe(1);
  rerender(page('viewer'));
  expect(asked()).toBe(1);
});
