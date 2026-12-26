/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '../../i18n/en.json';
import { EditorDialog } from './editor-dialog';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

afterEach(() => {
  cleanup();
});

describe('EditorDialog async save guard', () => {
  it('blocks concurrent Cmd+Enter saves while pending and preserves the typed draft after rejection', async () => {
    let rejectSave: (err: Error) => void = () => undefined;
    const onSave = vi.fn(() => new Promise<void>((_, reject) => { rejectSave = reject; }));
    const onClose = vi.fn();

    render(
      <I18nextProvider i18n={i18n}>
        <EditorDialog open onClose={onClose} title="AGENTS.md" value="initial" onSave={onSave} dismissable={false} />
      </I18nextProvider>,
    );

    const textarea = screen.getByRole('textbox') as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: 'edited instructions' } });

    fireEvent.keyDown(textarea, { key: 'Enter', metaKey: true });
    fireEvent.keyDown(textarea, { key: 'Enter', metaKey: true });
    expect(onSave).toHaveBeenCalledTimes(1);
    expect(onSave).toHaveBeenCalledWith('edited instructions');

    rejectSave(new Error('folder_silent_unchanged'));
    await waitFor(() => expect((screen.getByRole('button', { name: en.common.save }) as HTMLButtonElement).disabled).toBe(false));

    expect(onClose).not.toHaveBeenCalled();
    expect(textarea.value).toBe('edited instructions');
  });
});
