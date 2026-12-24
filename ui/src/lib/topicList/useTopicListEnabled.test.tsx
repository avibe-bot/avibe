import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';

import { InstanceAuthorizationProvider } from '@/context/InstanceAuthorizationProvider';
import { normalizeSessionInfo, OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

import { useTopicListEnabled } from './useTopicListEnabled';

const Probe = () => <>{useTopicListEnabled() ? 'on' : 'off'}</>;
const answerFor = (payload: unknown) => renderToStaticMarkup(
  <InstanceAuthorizationProvider session={normalizeSessionInfo(payload)}><Probe /></InstanceAuthorizationProvider>,
);

const cloudReader = {
  remote: true,
  authenticated: true,
  email: 'reader@example.com',
  instance_role: 'owner',
  capabilities: OWNER_INSTANCE_CAPABILITIES,
};

describe('the topic list switch', () => {
  it.each([
    ['a local page', { remote: false }],
    ['a signed-in remote page', { ...cloudReader, authorization_state: 'current' }],
  ])('is on for %s only when the server says so', (_where, session) => {
    expect(answerFor(session)).toBe('off');
    expect(answerFor({ ...session, topic_list: false })).toBe('off');
    expect(answerFor({ ...session, topic_list: true })).toBe('on');
  });

  it('is off for a reader whose authorization ended, whatever the answer carries', () => {
    expect(answerFor({ ...cloudReader, authorization_state: 'revoked', topic_list: true })).toBe('off');
  });
});
