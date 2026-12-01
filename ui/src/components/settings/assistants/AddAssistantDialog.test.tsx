/* @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import type { CustomAssistant, TrialProgressEvent, TrialResult } from '@/lib/customAssistants';
import { AddAssistantDialog } from './AddAssistantDialog';

const mocks = vi.hoisted(() => ({
  api: {
    trialCustomAssistant: vi.fn(),
    createCustomAssistant: vi.fn(),
    updateCustomAssistant: vi.fn(),
    removeCustomAssistant: vi.fn(),
  },
  showToast: vi.fn(),
}));

vi.mock('@/context/ApiContext', () => ({ useApi: () => mocks.api }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: mocks.showToast }) }));

const renderDialog = (props: Partial<React.ComponentProps<typeof AddAssistantDialog>> = {}) =>
  render(
    <I18nextProvider i18n={i18n}>
      <AddAssistantDialog
        open
        onClose={props.onClose ?? vi.fn()}
        onSaved={props.onSaved ?? vi.fn()}
        onRemoved={props.onRemoved}
        assistant={props.assistant ?? null}
      />
    </I18nextProvider>,
  );

beforeEach(async () => {
  vi.clearAllMocks();
  await i18n.changeLanguage('en');
});

afterEach(() => {
  cleanup();
});

describe('AddAssistantDialog', () => {
  it('renders preset list without chevrons or duplicate command input, and filters with no-match guidance', () => {
    renderDialog();

    const dialog = screen.getByRole('dialog');
    // No Start command input on the preset list tab.
    expect(within(dialog).queryByLabelText('Start command')).toBeNull();
    // Selected option carries aria-selected="true"; unselected options render no chevron svg.
    const options = within(dialog).getAllByRole('option');
    expect(options.length).toBeGreaterThan(10);
    expect(options[0].getAttribute('aria-selected')).toBe('true');
    expect(options[1].querySelector('svg')).toBeNull();

    // No-match search points explicitly to the "Enter command" tab.
    fireEvent.change(within(dialog).getByRole('searchbox'), { target: { value: 'zzzz-unknown-agent' } });
    expect(
      within(dialog).getByText('No matching assistants. Switch to "Enter command" to add it directly.'),
    ).toBeTruthy();
  });

  it('reveals capability rows incrementally on NDJSON progress, supports optional trial reply, and saves with trial_id', async () => {
    let resolveProbe!: (value: TrialResult) => void;
    let progressCb: ((e: TrialProgressEvent) => void) | undefined;
    mocks.api.trialCustomAssistant.mockImplementationOnce(
      (_payload: unknown, opts?: { onProgress?: (e: TrialProgressEvent) => void }) => {
        progressCb = opts?.onProgress;
        return new Promise<TrialResult>((resolve) => {
          resolveProbe = resolve;
        });
      },
    );

    const onSaved = vi.fn();
    const created: CustomAssistant = {
      id: 'acp_gemini_cli',
      name: 'Gemini CLI',
      command: 'gemini --acp',
      enabled: true,
      capabilities: { can_resume: true, offers_models: true },
    };
    mocks.api.createCustomAssistant.mockResolvedValue({ ok: true, assistant: created });

    renderDialog({ onSaved });
    const dialog = screen.getByRole('dialog');

    fireEvent.click(within(dialog).getByRole('button', { name: 'Test connection' }));
    expect(within(dialog).getByText('Testing connection to Gemini CLI…')).toBeTruthy();

    // Simulate handshake progress event arriving before the real prompt completes.
    progressCb?.({ type: 'progress', can_resume: true, offers_models: false, sign_in: 'unknown' });
    await waitFor(() => {
      const resumeRow = dialog.querySelector('[data-cap-row="resume"]');
      expect(resumeRow?.getAttribute('data-cap-state')).toBe('ok');
      const modelRow = dialog.querySelector('[data-cap-row="model"]');
      expect(modelRow?.getAttribute('data-cap-state')).toBe('neutral');
      expect(dialog.querySelector('[data-cap-row="chat"]')?.getAttribute('data-cap-state')).toBe('pending');
    });

    resolveProbe({
      can_converse: true,
      can_resume: true,
      offers_models: true,
      sign_in: 'usable',
      error: null,
      command_name: null,
      reply: 'Hi',
      duration_ms: 420,
      trial_id: 'trl_123',
    });

    await within(dialog).findByRole('button', { name: 'Save' });
    // Secondary button is always Cancel, and Edit sits beside the name.
    expect(within(dialog).getByRole('button', { name: 'Cancel' })).toBeTruthy();
    expect(within(dialog).getByRole('button', { name: 'Edit' })).toBeTruthy();

    // Trial message error must not block Save.
    mocks.api.trialCustomAssistant.mockResolvedValueOnce({
      can_converse: true,
      can_resume: true,
      offers_models: true,
      sign_in: 'usable',
      error: 'reply_too_large',
      command_name: null,
      reply: null,
      duration_ms: 800,
      trial_id: null,
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Send' }));
    await within(dialog).findByText('The reply is too long to show here. Try a shorter message.');
    const saveBtn = within(dialog).getByRole('button', { name: 'Save' }) as HTMLButtonElement;
    expect(saveBtn.disabled).toBe(false);

    fireEvent.click(saveBtn);
    await waitFor(() => {
      expect(mocks.api.createCustomAssistant).toHaveBeenCalledWith({
        name: 'Gemini CLI',
        command: 'gemini --acp',
        trial_id: 'trl_123',
        enabled: true,
      });
      expect(onSaved).toHaveBeenCalledWith(created);
    });
  });

  it('puts sign-in first and omits the chat row when not signed in, and omits sign-in row when unknown', async () => {
    mocks.api.trialCustomAssistant.mockResolvedValueOnce({
      can_converse: false,
      can_resume: false,
      offers_models: false,
      sign_in: 'needs_sign_in',
      error: 'needs_sign_in',
      command_name: null,
      reply: null,
      duration_ms: 300,
      trial_id: null,
    });

    renderDialog();
    const dialog = screen.getByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Test connection' }));

    await within(dialog).findByRole('button', { name: 'Try again' });
    const rows = [...dialog.querySelectorAll('[data-cap-row]')];
    expect(rows.map((el) => el.getAttribute('data-cap-row'))).toEqual(['auth', 'resume', 'model']);
    expect(rows[0].textContent).toContain('Run it in your terminal to sign in first');
    expect(dialog.querySelector('[data-cap-row="chat"]')).toBeNull();
    // Secondary button stays Cancel.
    expect(within(dialog).getByRole('button', { name: 'Cancel' })).toBeTruthy();

    // Retry returns sign_in: 'unknown' ("could not tell") -> sign-in row omitted altogether.
    mocks.api.trialCustomAssistant.mockResolvedValueOnce({
      can_converse: true,
      can_resume: false,
      offers_models: false,
      sign_in: 'unknown',
      error: null,
      command_name: null,
      reply: 'Hello',
      duration_ms: 500,
      trial_id: 'trl_unknown_auth',
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Try again' }));
    await within(dialog).findByRole('button', { name: 'Save' });
    const nextRows = [...dialog.querySelectorAll('[data-cap-row]')];
    expect(nextRows.map((el) => el.getAttribute('data-cap-row'))).toEqual(['chat', 'resume', 'model']);
    expect(dialog.querySelector('[data-cap-row="auth"]')).toBeNull();
  });

  it('shows calm command_not_found guidance using backend command_name', async () => {
    mocks.api.trialCustomAssistant.mockResolvedValueOnce({
      can_converse: false,
      can_resume: null,
      offers_models: null,
      sign_in: 'unknown',
      error: 'command_not_found',
      command_name: 'gemini',
      reply: null,
      duration_ms: 20,
      trial_id: null,
    });

    renderDialog();
    const dialog = screen.getByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Test connection' }));

    await within(dialog).findByText('Command gemini was not found on this computer');
    expect(within(dialog).getByRole('button', { name: 'Try again' })).toBeTruthy();
    expect(within(dialog).getByRole('button', { name: 'Cancel' })).toBeTruthy();
  });

  it('uses edited name and command when retrying a failed preset', async () => {
    const onSaved = vi.fn();
    mocks.api.trialCustomAssistant
      .mockResolvedValueOnce({
        can_converse: false,
        can_resume: null,
        offers_models: null,
        sign_in: 'unknown',
        error: 'command_not_found',
        command_name: 'gemini',
        reply: null,
        duration_ms: 20,
        trial_id: null,
      })
      .mockResolvedValueOnce({
        can_converse: true,
        can_resume: true,
        offers_models: true,
        sign_in: 'usable',
        error: null,
        command_name: null,
        reply: 'Hello',
        duration_ms: 420,
        trial_id: 'trl_retry_fixed',
      });
    mocks.api.createCustomAssistant.mockResolvedValueOnce({
      ok: true,
      assistant: {
        id: 'acp_gemini_abs',
        name: 'My Gemini',
        command: '/opt/homebrew/bin/gemini --acp',
        enabled: true,
        capabilities: { can_resume: true, offers_models: true },
      },
    });

    renderDialog({ onSaved });
    const dialog = screen.getByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Test connection' }));

    await within(dialog).findByText('Command gemini was not found on this computer');

    // Edit name and command in place on the error screen, then retry.
    fireEvent.change(within(dialog).getByLabelText('Assistant name'), {
      target: { value: 'My Gemini' },
    });
    fireEvent.change(within(dialog).getByLabelText('Start command'), {
      target: { value: '/opt/homebrew/bin/gemini --acp' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Try again' }));

    await within(dialog).findByRole('button', { name: 'Save' });
    expect(mocks.api.trialCustomAssistant).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({ command: '/opt/homebrew/bin/gemini --acp' }),
      expect.any(Object),
    );

    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => {
      expect(mocks.api.createCustomAssistant).toHaveBeenCalledWith({
        name: 'My Gemini',
        command: '/opt/homebrew/bin/gemini --acp',
        trial_id: 'trl_retry_fixed',
        enabled: true,
      });
      expect(onSaved).toHaveBeenCalled();
    });
  });

  it('supports editing name without re-trial and inline removal inside Configure', async () => {
    const existing: CustomAssistant = {
      id: 'acp_gemini_cli',
      name: 'Gemini CLI',
      command: 'gemini --acp',
      enabled: true,
      capabilities: { can_resume: true, offers_models: true },
    };
    const onSaved = vi.fn();
    const onRemoved = vi.fn();
    mocks.api.updateCustomAssistant.mockResolvedValue({
      ok: true,
      assistant: { ...existing, name: 'My Gemini' },
    });
    mocks.api.removeCustomAssistant.mockResolvedValue({ ok: true });

    renderDialog({ assistant: existing, onSaved, onRemoved });
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByRole('heading', { name: 'Configure Gemini CLI' })).toBeTruthy();

    fireEvent.change(within(dialog).getByLabelText('Assistant name'), { target: { value: 'My Gemini' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));

    await waitFor(() => {
      expect(mocks.api.updateCustomAssistant).toHaveBeenCalledWith('acp_gemini_cli', { name: 'My Gemini' });
      expect(onSaved).toHaveBeenCalled();
    });
    expect(mocks.api.trialCustomAssistant).not.toHaveBeenCalled();

    // Open inline remove confirmation and remove.
    cleanup();
    renderDialog({ assistant: existing, onSaved, onRemoved });
    const editDialog = screen.getByRole('dialog');
    fireEvent.click(within(editDialog).getByRole('button', { name: 'Remove assistant' }));
    expect(
      within(editDialog).getByText(
        "After removing it, you can't start or continue sessions with it. Existing history stays.",
      ),
    ).toBeTruthy();
    const removeButtons = within(editDialog).getAllByRole('button', { name: 'Remove assistant' });
    fireEvent.click(removeButtons[removeButtons.length - 1]);

    await waitFor(() => {
      expect(mocks.api.removeCustomAssistant).toHaveBeenCalledWith('acp_gemini_cli');
      expect(onRemoved).toHaveBeenCalledWith('acp_gemini_cli');
    });
  });
});
