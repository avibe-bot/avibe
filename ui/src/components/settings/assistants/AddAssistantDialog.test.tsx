/* @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import {
  AssistantApiError,
  type CustomAssistant,
  type TrialProgressEvent,
  type TrialResult,
} from '@/lib/customAssistants';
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
        onRefresh={props.onRefresh}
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
  it('renders preset radiogroup without chevrons or duplicate command input, starts unselected, disables Test when filtered out, and moves focus inside dialog', () => {
    const outerTrigger = document.createElement('button');
    outerTrigger.textContent = 'Trigger';
    document.body.appendChild(outerTrigger);
    outerTrigger.focus();

    renderDialog();
    const dialog = screen.getByRole('dialog');

    // Focus moves inside the dialog instead of staying behind it.
    expect(dialog.contains(document.activeElement)).toBe(true);

    // No Start command input on the preset list tab.
    expect(within(dialog).queryByLabelText('Start command')).toBeNull();

    // Presets render as a radiogroup with no chevrons and no pre-selected command.
    const radios = [...dialog.querySelectorAll('[data-preset-id]')];
    expect(radios.length).toBeGreaterThan(10);
    expect(radios[0].getAttribute('aria-checked')).toBe('false');
    expect(radios[0].querySelector('svg')).toBeNull();

    // No preset pre-selected: Test connection stays disabled until user picks one.
    const testBtn = within(dialog).getByRole('button', { name: 'Test connection' }) as HTMLButtonElement;
    expect(testBtn.disabled).toBe(true);

    // Pick Gemini CLI -> Test connection becomes enabled.
    const geminiRow = dialog.querySelector('[data-preset-id="gemini"]') as HTMLButtonElement;
    fireEvent.click(geminiRow);
    expect(testBtn.disabled).toBe(false);

    // Filter to Cursor -> Gemini CLI is hidden, so Test connection disables again.
    const search = within(dialog).getByRole('textbox');
    fireEvent.change(search, { target: { value: 'cursor' } });
    expect(dialog.querySelector('[data-preset-id="gemini"]')).toBeNull();
    expect(dialog.querySelector('[data-preset-id="cursor"]')).toBeTruthy();
    expect(testBtn.disabled).toBe(true);

    // Selecting the visible Cursor row re-enables Test connection.
    fireEvent.click(dialog.querySelector('[data-preset-id="cursor"]') as HTMLButtonElement);
    expect(testBtn.disabled).toBe(false);

    // Unmatched query shows empty state.
    fireEvent.change(search, { target: { value: 'definitely-nonexistent-agent' } });
    expect(
      within(dialog).getByText('No matching assistants. Switch to "Enter command" to add it directly.'),
    ).toBeTruthy();
    expect(testBtn.disabled).toBe(true);

    outerTrigger.remove();
  });

  it('does not offer the withdrawn Agoragentic preset while keeping existing presets', () => {
    renderDialog();
    const dialog = screen.getByRole('dialog');

    expect(dialog.querySelector('[data-preset-id="agoragentic-acp"]')).toBeNull();
    expect(screen.queryByText(/Agoragentic/i)).toBeNull();

    // Existing presets remain available.
    expect(dialog.querySelector('[data-preset-id="gemini"]')).toBeTruthy();
    expect(dialog.querySelector('[data-preset-id="cursor"]')).toBeTruthy();

    // Searching for the withdrawn preset yields the empty state.
    const search = within(dialog).getByRole('textbox');
    fireEvent.change(search, { target: { value: 'Agoragentic' } });
    expect(dialog.querySelectorAll('[data-preset-id]')).toHaveLength(0);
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

    fireEvent.click(dialog.querySelector('[data-preset-id="gemini"]') as HTMLButtonElement);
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

    // IME composition Enter must not send the trial message.
    const trialInput = within(dialog).getByLabelText('Send a trial message');
    fireEvent.keyDown(trialInput, { key: 'Enter', keyCode: 229, isComposing: true });
    expect(mocks.api.trialCustomAssistant).toHaveBeenCalledTimes(1);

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
    fireEvent.click(dialog.querySelector('[data-preset-id="gemini"]') as HTMLButtonElement);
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
    fireEvent.click(dialog.querySelector('[data-preset-id="gemini"]') as HTMLButtonElement);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Test connection' }));

    await within(dialog).findByText('Command gemini was not found on this computer');
    expect(within(dialog).getByRole('button', { name: 'Try again' })).toBeTruthy();
    expect(within(dialog).getByRole('button', { name: 'Cancel' })).toBeTruthy();
  });

  it('maps trial-message-only errors during initial probe to connection_failed instead of send-again text', async () => {
    mocks.api.trialCustomAssistant.mockResolvedValueOnce({
      can_converse: false,
      can_resume: null,
      offers_models: null,
      sign_in: 'unknown',
      error: 'empty_response',
      command_name: null,
      reply: null,
      duration_ms: 120,
      trial_id: null,
    });

    renderDialog();
    const dialog = screen.getByRole('dialog');
    fireEvent.click(dialog.querySelector('[data-preset-id="gemini"]') as HTMLButtonElement);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Test connection' }));

    await within(dialog).findByText(
      "Couldn't connect to this assistant. Make sure it runs in your terminal, then try again.",
    );
    expect(within(dialog).queryByText(/Send it again/)).toBeNull();
  });

  it('does not drop onSaved when Escape is pressed while Save is in flight', async () => {
    let resolveCreate!: (value: { ok: true; assistant: CustomAssistant }) => void;
    mocks.api.trialCustomAssistant.mockResolvedValueOnce({
      can_converse: true,
      can_resume: true,
      offers_models: true,
      sign_in: 'usable',
      error: null,
      command_name: null,
      reply: 'Hi',
      duration_ms: 200,
      trial_id: 'trl_inflight',
    });
    mocks.api.createCustomAssistant.mockImplementationOnce(
      () =>
        new Promise<{ ok: true; assistant: CustomAssistant }>((resolve) => {
          resolveCreate = resolve;
        }),
    );

    const onClose = vi.fn();
    const onSaved = vi.fn();
    const created: CustomAssistant = {
      id: 'acp_gemini_cli',
      name: 'Gemini CLI',
      command: 'gemini --acp',
      enabled: true,
      capabilities: { can_resume: true, offers_models: true },
    };

    renderDialog({ onClose, onSaved });
    const dialog = screen.getByRole('dialog');
    fireEvent.click(dialog.querySelector('[data-preset-id="gemini"]') as HTMLButtonElement);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Test connection' }));
    const saveBtn = await within(dialog).findByRole('button', { name: 'Save' });
    fireEvent.click(saveBtn);

    // Pressing Escape while saving must not dismiss the dialog.
    fireEvent.keyDown(dialog, { key: 'Escape' });
    expect(onClose).not.toHaveBeenCalled();

    resolveCreate({ ok: true, assistant: created });
    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledWith(created);
      expect(onClose).toHaveBeenCalledTimes(1);
    });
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
    fireEvent.click(dialog.querySelector('[data-preset-id="gemini"]') as HTMLButtonElement);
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
    // Configure mode does not repeat the add-time permission note.
    expect(
      within(dialog).queryByText(
        'Like other assistants, it runs commands directly on your computer without asking each time.',
      ),
    ).toBeNull();

    fireEvent.change(within(dialog).getByLabelText('Assistant name'), { target: { value: 'My Gemini' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));

    await waitFor(() => {
      expect(mocks.api.updateCustomAssistant).toHaveBeenCalledWith('acp_gemini_cli', { name: 'My Gemini' });
      expect(onSaved).toHaveBeenCalled();
    });
    expect(mocks.api.trialCustomAssistant).not.toHaveBeenCalled();

    // Open inline remove confirmation: Configure footer hides while confirm is open and returns on cancel.
    cleanup();
    renderDialog({ assistant: existing, onSaved, onRemoved });
    const editDialog = screen.getByRole('dialog');
    expect(within(editDialog).getByRole('button', { name: 'Save' })).toBeTruthy();
    fireEvent.click(within(editDialog).getByRole('button', { name: 'Remove assistant' }));
    expect(
      within(editDialog).getByText(
        "After removing it, you can't start or continue conversations with it. Existing history stays.",
      ),
    ).toBeTruthy();
    expect(within(editDialog).queryByRole('button', { name: 'Save' })).toBeNull();
    expect(within(editDialog).getAllByRole('button', { name: 'Cancel' })).toHaveLength(1);

    // Closing the confirmation brings the Configure footer back.
    fireEvent.click(within(editDialog).getByRole('button', { name: 'Cancel' }));
    expect(within(editDialog).getByRole('button', { name: 'Save' })).toBeTruthy();

    // Re-open confirmation and confirm removal.
    fireEvent.click(within(editDialog).getByRole('button', { name: 'Remove assistant' }));
    const removeButtons = within(editDialog).getAllByRole('button', { name: 'Remove assistant' });
    fireEvent.click(removeButtons[removeButtons.length - 1]);

    await waitFor(() => {
      expect(mocks.api.removeCustomAssistant).toHaveBeenCalledWith('acp_gemini_cli');
      expect(onRemoved).toHaveBeenCalledWith('acp_gemini_cli');
    });
  });

  it('shows Product copy for invalid_command (400) and trial_busy (429) on probe with no raw toast', async () => {
    mocks.api.trialCustomAssistant.mockRejectedValueOnce(new AssistantApiError(400, 'invalid_command'));

    renderDialog();
    const dialog = screen.getByRole('dialog');
    fireEvent.click(within(dialog).getByRole('radio', { name: 'Enter command' }));
    fireEvent.change(within(dialog).getByLabelText('Assistant name'), { target: { value: 'Kimi' } });
    fireEvent.change(within(dialog).getByLabelText('Start command'), { target: { value: 'kimi "unclosed' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Test connection' }));

    await within(dialog).findByText('This command has an unmatched quote. Check it and try again.');
    expect(mocks.showToast).not.toHaveBeenCalled();

    // Retry hits 429 trial_busy -> shows Product trial_busy copy, still no raw toast.
    mocks.api.trialCustomAssistant.mockRejectedValueOnce(new AssistantApiError(429, 'trial_busy'));
    fireEvent.click(within(dialog).getByRole('button', { name: 'Try again' }));
    await within(dialog).findByText(
      'Too many assistants are being tested right now. Try again in a moment.',
    );
    expect(mocks.showToast).not.toHaveBeenCalled();
  });

  it('falls back to connection_failed for unknown or missing non-2xx probe errors without raw toast', async () => {
    mocks.api.trialCustomAssistant
      .mockRejectedValueOnce(new AssistantApiError(403, null))
      .mockRejectedValueOnce(new Error('settings_write_required'));

    renderDialog();
    const dialog = screen.getByRole('dialog');
    fireEvent.click(dialog.querySelector('[data-preset-id="gemini"]') as HTMLButtonElement);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Test connection' }));

    await within(dialog).findByText(
      "Couldn't connect to this assistant. Make sure it runs in your terminal, then try again.",
    );
    expect(mocks.showToast).not.toHaveBeenCalled();

    fireEvent.click(within(dialog).getByRole('button', { name: 'Try again' }));
    await within(dialog).findByText(
      "Couldn't connect to this assistant. Make sure it runs in your terminal, then try again.",
    );
    expect(mocks.showToast).not.toHaveBeenCalled();
  });

  it('routes trial_expired on Save to the retryable error state and uses saveFailed for unknown/no-key Save errors', async () => {
    mocks.api.trialCustomAssistant.mockResolvedValue({
      can_converse: true,
      can_resume: true,
      offers_models: true,
      sign_in: 'usable',
      error: null,
      command_name: null,
      reply: 'Hi',
      duration_ms: 250,
      trial_id: 'trl_expired_1',
    });
    mocks.api.createCustomAssistant.mockRejectedValueOnce(new AssistantApiError(409, 'trial_expired'));

    renderDialog();
    const dialog = screen.getByRole('dialog');
    fireEvent.click(dialog.querySelector('[data-preset-id="gemini"]') as HTMLButtonElement);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Test connection' }));
    const saveBtn = await within(dialog).findByRole('button', { name: 'Save' });
    fireEvent.click(saveBtn);

    await within(dialog).findByText('The last test was a while ago. Test the connection again, then save.');
    expect(within(dialog).getByRole('button', { name: 'Try again' })).toBeTruthy();
    expect(mocks.showToast).not.toHaveBeenCalled();

    // Retry succeeds, then Save hits an unknown 503 error -> shows localized saveFailed toast, never snake_case.
    mocks.api.createCustomAssistant.mockRejectedValueOnce(new AssistantApiError(503, null));
    fireEvent.click(within(dialog).getByRole('button', { name: 'Try again' }));
    const saveAgain = await within(dialog).findByRole('button', { name: 'Save' });
    fireEvent.click(saveAgain);

    await waitFor(() => {
      expect(mocks.showToast).toHaveBeenCalledWith('Save failed', 'error');
    });
  });

  it('handles invalid_command, trial_required, and network failures on Save cleanly without raw toasts', async () => {
    mocks.api.trialCustomAssistant.mockResolvedValue({
      can_converse: true,
      can_resume: true,
      offers_models: true,
      sign_in: 'usable',
      error: null,
      command_name: null,
      reply: 'Hi',
      duration_ms: 200,
      trial_id: 'trl_save_cases',
    });

    renderDialog();
    const dialog = screen.getByRole('dialog');
    fireEvent.click(dialog.querySelector('[data-preset-id="gemini"]') as HTMLButtonElement);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Test connection' }));

    // 400 invalid_command on Save -> clears trialId and shows Product invalid_command copy, no toast.
    mocks.api.createCustomAssistant.mockRejectedValueOnce(new AssistantApiError(400, 'invalid_command'));
    fireEvent.click(await within(dialog).findByRole('button', { name: 'Save' }));
    await within(dialog).findByText('This command has an unmatched quote. Check it and try again.');
    expect(within(dialog).getByRole('button', { name: 'Try again' })).toBeTruthy();
    expect(mocks.showToast).not.toHaveBeenCalled();

    // 409 trial_required payload on Save -> mapped via parseAssistantErrorKey to trial_expired copy, no toast.
    mocks.api.createCustomAssistant.mockRejectedValueOnce({ payload: { ok: false, error: 'trial_required' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Try again' }));
    fireEvent.click(await within(dialog).findByRole('button', { name: 'Save' }));
    await within(dialog).findByText('The last test was a while ago. Test the connection again, then save.');
    expect(mocks.showToast).not.toHaveBeenCalled();

    // Network rejection on Save -> shows localized saveFailed toast, never raw TypeError message.
    mocks.api.createCustomAssistant.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    fireEvent.click(within(dialog).getByRole('button', { name: 'Try again' }));
    fireEvent.click(await within(dialog).findByRole('button', { name: 'Save' }));
    await waitFor(() => {
      expect(mocks.showToast).toHaveBeenCalledWith('Save failed', 'error');
    });
  });

  it('closes create, refreshes listing, and warns without claiming runtime apply when persisted:true', async () => {
    mocks.api.trialCustomAssistant.mockResolvedValue({
      can_converse: true,
      can_resume: true,
      offers_models: true,
      sign_in: 'usable',
      error: null,
      command_name: null,
      reply: 'Hi',
      duration_ms: 200,
      trial_id: 'trl_persisted_create',
    });
    mocks.api.createCustomAssistant.mockRejectedValueOnce(
      new AssistantApiError(502, null, { persisted: true, assistantId: 'acp_gemini_cli' }),
    );
    const onRefresh = vi.fn();
    const onClose = vi.fn();
    const onSaved = vi.fn();
    renderDialog({ onRefresh, onClose, onSaved });
    const dialog = screen.getByRole('dialog');

    fireEvent.click(dialog.querySelector('[data-preset-id="gemini"]') as HTMLButtonElement);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Test connection' }));
    fireEvent.click(await within(dialog).findByRole('button', { name: 'Save' }));

    await waitFor(() => {
      expect(onRefresh).toHaveBeenCalledTimes(1);
      expect(onClose).toHaveBeenCalledTimes(1);
    });
    expect(onSaved).not.toHaveBeenCalled();
    expect(mocks.api.createCustomAssistant).toHaveBeenCalledTimes(1);
    expect(mocks.showToast).toHaveBeenCalledWith(
      "Saved, but Avibe couldn't apply the change to the running service yet.",
      'error',
    );
  });

  it('closes edit and remove, refreshes listing, and warns without claiming runtime apply when persisted:true', async () => {
    const existing: CustomAssistant = {
      id: 'acp_gemini_cli',
      name: 'Gemini CLI',
      command: 'gemini --acp',
      enabled: true,
      capabilities: { can_resume: true, offers_models: true },
    };

    // Edit rename with persisted:true 503.
    mocks.api.updateCustomAssistant.mockRejectedValueOnce(
      new AssistantApiError(503, null, { persisted: true, assistantId: 'acp_gemini_cli' }),
    );
    const onRefresh = vi.fn();
    const onCloseEdit = vi.fn();
    renderDialog({ assistant: existing, onRefresh, onClose: onCloseEdit });
    const editDialog = screen.getByRole('dialog');
    fireEvent.change(within(editDialog).getByLabelText('Assistant name'), { target: { value: 'My Gemini' } });
    fireEvent.click(within(editDialog).getByRole('button', { name: 'Save' }));

    await waitFor(() => {
      expect(onRefresh).toHaveBeenCalledTimes(1);
      expect(onCloseEdit).toHaveBeenCalledTimes(1);
    });
    expect(mocks.showToast).toHaveBeenCalledWith(
      "Saved, but Avibe couldn't apply the change to the running service yet.",
      'error',
    );

    cleanup();
    mocks.showToast.mockClear();

    // Remove with persisted:true 503 refreshes listing and closes dialog.
    mocks.api.removeCustomAssistant.mockRejectedValueOnce(
      new AssistantApiError(503, null, { persisted: true, assistantId: 'acp_gemini_cli' }),
    );
    const onRefreshRemove = vi.fn();
    const onCloseRemove = vi.fn();
    renderDialog({ assistant: existing, onRefresh: onRefreshRemove, onClose: onCloseRemove });
    const removeDialog = screen.getByRole('dialog');
    fireEvent.click(within(removeDialog).getByRole('button', { name: 'Remove assistant' }));
    const confirmButtons = within(removeDialog).getAllByRole('button', { name: 'Remove assistant' });
    fireEvent.click(confirmButtons[confirmButtons.length - 1]);

    await waitFor(() => {
      expect(onRefreshRemove).toHaveBeenCalledTimes(1);
      expect(onCloseRemove).toHaveBeenCalledTimes(1);
    });
    expect(mocks.showToast).toHaveBeenCalledWith(
      "Saved, but Avibe couldn't apply the change to the running service yet.",
      'error',
    );
  });
});
