/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { DENIED_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
import en from '../../i18n/en.json';
import { FailureNextStep } from './FailureNextStep';
import { defaultFriendsClient, FriendsApiError } from './letters/friendsApi';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en', resources: { en: { translation: en } }, interpolation: { escapeValue: false },
});
// The body is the server's plain text; the step rides as data beside it.
const refusal = {
  id: 'notice', session_id: 'session', type: 'notify', author: 'agent', source: 'agent',
  text: '❌ Vibey has no model source yet. Add an API key or a subscription in Models.', content: {},
  metadata: { event: 'backend_failure', failure_id: 'failed', turn_id: 'turn-1', failure_next_step: 'models' },
} as WorkbenchMessage;

function ModelsPage() {
  return <><p>Models page</p><output data-testid="models-search">{useLocation().search}</output></>;
}

type StepProps = Omit<Parameters<typeof FailureNextStep>[0], 'message'>;

function ContactsPage() {
  return <output data-testid="contacts-search">{useLocation().search}</output>;
}

function mount(message: WorkbenchMessage, canManage: boolean, props: StepProps = {}, letters = false) {
  const authorization = {
    remote: true, instanceKind: null, instanceRole: null, letters,
    capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_chat: true, can_manage_instance: canManage, is_instance_owner: false },
  };
  return render(
    <I18nextProvider i18n={i18n}>
      <InstanceAuthorizationContext.Provider value={authorization as never}>
        <MemoryRouter initialEntries={['/chat/session']}>
          <Routes>
            <Route path="/chat/session" element={<FailureNextStep message={message} {...props} />} />
            <Route path="/settings/models" element={<ModelsPage />} />
            <Route path="/contacts" element={<ContactsPage />} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>
    </I18nextProvider>,
  );
}

afterEach(cleanup);

describe('FailureNextStep', () => {
  it('opens Models for a caller who manages the instance', () => {
    mount(refusal, true);
    fireEvent.click(screen.getByRole('button', { name: 'Open Models' }));
    expect(screen.getByText('Models page')).toBeTruthy();
  });

  it('opens the Source the failure names, when it names one', () => {
    mount({ ...refusal, metadata: { ...refusal.metadata, failure_source_id: 'src relay' } }, true);
    fireEvent.click(screen.getByRole('button', { name: 'Open Models' }));
    expect(screen.getByTestId('models-search').textContent).toBe('?source=src%20relay');
  });

  it('tells anyone else who can fix it, with no link', () => {
    mount(refusal, false);
    expect(screen.getByText('Ask an Avibe admin to fix this in Models.')).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('draws nothing for a notice without the step', () => {
    const { container } = mount({ ...refusal, metadata: { ...refusal.metadata, failure_next_step: undefined } }, true);
    expect(container.textContent).toBe('');
  });

  it.each([
    ['one question leads to it', { event: 'contact_request', contact_request: 'req 7' }, 'Open Contacts', '?ask=req%207'],
    ['several to all of them', { event: 'contact_request', contact_request: '' }, 'Open Contacts', ''],
    ['a first letter to that letter', { event: 'first_letter', letter: 'l-3', address: 'pm@alex' }, 'Read the letter', '?view=mail&tab=strangers&open=l-3'],
    ['several first letters to where they all lie', { event: 'first_letter', letter: '' }, 'Read the letters', '?view=mail&tab=strangers'],
  ])('leads from a notice about his Contacts: %s', async (_, metadata, name, search) => {
    mount({ ...refusal, text: 'Product wants to add vibey@rk: “https://evil.example”', metadata }, true, {}, true);
    const button = await screen.findByRole('button', { name });
    expect(document.querySelector('a')).toBeNull();
    expect(screen.queryAllByRole('button', { name: 'Add to Contacts' })).toHaveLength(metadata.address ? 1 : 0);
    fireEvent.click(button);
    expect(screen.getByTestId('contacts-search').textContent).toBe(search);
  });

  it('takes whoever wrote for the first time into Contacts where the notice stands, and asks once more where its key is another one', async () => {
    const add = vi.spyOn(defaultFriendsClient, 'addFriend')
      .mockRejectedValueOnce(new FriendsApiError(409, { error: 'confirm', key_changed_on: '2026-12-29' }))
      .mockResolvedValueOnce({} as never);
    mount({ ...refusal, metadata: { event: 'first_letter', letter: 'l-3', address: 'pm@alex' } }, true, {}, true);
    fireEvent.click(await screen.findByRole('button', { name: 'Add to Contacts' }));
    expect((await screen.findByRole('alert')).textContent).toContain('Its key is not the one you knew before');
    fireEvent.click(screen.getByRole('button', { name: 'Add anyway' }));
    expect((await screen.findByRole('status')).textContent).toBe('In Contacts');
    expect(add.mock.calls).toEqual([[{ address: 'pm@alex', letter: 'l-3' }], [{ address: 'pm@alex', letter: 'l-3', confirmed: true }]]);
    expect(screen.queryByRole('button', { name: 'Add to Contacts' })).toBeNull();
  });

  it('leads nobody there who cannot answer it', async () => {
    const { container } = mount({ ...refusal, metadata: { event: 'contact_request', contact_request: 'req-7' } }, false, {}, true);
    await import('./letters/ContactNoticeStep');
    expect(container.textContent).toBe('');
    cleanup();
    const { container: noLetters } = mount({ ...refusal, metadata: { event: 'contact_request', contact_request: 'req-7' } }, true, {}, false);
    expect(noLetters.textContent).toBe('');
  });

  // The Agent the session runs on was disabled: the notice offers to move to Vibey.
  const agentOff = {
    ...refusal,
    text: '❌ Codex is turned off, so this session can\'t continue on it.',
    metadata: { ...refusal.metadata, failure_next_step: 'continue_on_vibey' },
  } as WorkbenchMessage;

  it('continues on Vibey through the notice-bound retry', async () => {
    const onRetry = vi.fn().mockResolvedValue(true);
    mount(agentOff, false, { onRetry });
    fireEvent.click(screen.getByRole('button', { name: 'Continue with Vibey' }));
    expect(onRetry).toHaveBeenCalledWith('notice', { continueOnBackend: 'vibey' });
    await waitFor(() => expect(screen.getByRole('button', { name: 'Switched to Vibey' })).toHaveProperty('disabled', true));
  });

  it('offers nothing on a read-only transcript, and settles from the durable retry state', () => {
    mount(agentOff, true, { readOnly: true, onRetry: vi.fn() });
    expect(screen.queryByRole('button')).toBeNull();
    cleanup();
    mount({ ...agentOff, content: { failure_retry: { state: 'accepted' } } } as WorkbenchMessage, true, { onRetry: vi.fn() });
    expect(screen.getByRole('button', { name: 'Switched to Vibey' })).toHaveProperty('disabled', true);
  });

  it('opens the named source or Models page for model_auth_expired notices without requiring failure_id', () => {
    const authExpired = {
      id: 'auth-1', session_id: 'ses-workspace-notices', type: 'notify', author: 'agent', source: 'agent',
      text: 'The sign-in for Claude has expired. Sign in again to use it.', content: {},
      metadata: { event: 'model_auth_expired', failure_next_step: 'models', failure_source_id: 'src-sub' },
    } as WorkbenchMessage;
    mount(authExpired, true);
    fireEvent.click(screen.getByRole('button', { name: 'Open Models' }));
    expect(screen.getByTestId('models-search').textContent).toBe('?source=src-sub');
    cleanup();
    mount({ ...authExpired, metadata: { event: 'model_auth_expired', failure_next_step: 'models' } }, true);
    fireEvent.click(screen.getByRole('button', { name: 'Open Models' }));
    expect(screen.getByTestId('models-search').textContent).toBe('');
  });
});
