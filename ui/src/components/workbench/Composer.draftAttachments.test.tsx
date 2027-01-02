/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { createRef, type ReactElement } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({ matches: false }),
  });
});

import { ToastProvider } from '../../context/ToastProvider';
import en from '../../i18n/en.json';
import {
  sessionDraftAttachmentsCache,
  type SessionDraftAttachment,
} from '../../lib/sessionDraftAttachmentsCache';

const uploadWorkbenchAttachment = vi.hoisted(() => vi.fn());

vi.mock('../../lib/workbenchUpload', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../lib/workbenchUpload')>(),
  uploadWorkbenchAttachment,
}));

import { Composer, type ComposerAttachment, type ComposerHandle } from './Composer';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const providers = (ui: ReactElement) => (
  <I18nextProvider i18n={i18n}>
    <ToastProvider>{ui}</ToastProvider>
  </I18nextProvider>
);

const readyAttachment: SessionDraftAttachment = {
  token: 'media-token',
  name: 'image.png',
  mime: 'image/png',
  size: 42,
  kind: 'image',
  url: '/api/media/media-token',
};

beforeEach(() => {
  uploadWorkbenchAttachment.mockReset();
  sessionDraftAttachmentsCache.clear('session-a');
  sessionDraftAttachmentsCache.clear('session-b');
});

afterEach(() => cleanup());

describe('Composer draft attachments', () => {
  it('restores ready chips with the text and sends the durable token without re-uploading', async () => {
    sessionDraftAttachmentsCache.write('session-a', [readyAttachment]);
    const onSend = vi.fn(async () => undefined);
    const view = render(providers(
      <Composer
        sessionId="session-a"
        initialDraft="keep this text"
        onSend={onSend}
      />,
    ));

    await waitFor(() => {
      expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe('keep this text');
      expect(screen.getByText('image.png')).toBeTruthy();
    });
    expect((screen.getByLabelText(en.chat.compose.send) as HTMLButtonElement).disabled).toBe(false);

    fireEvent.click(screen.getByLabelText(en.chat.compose.send));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    const [, sent] = onSend.mock.calls[0] as [string, ComposerAttachment[]];
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({ token: 'media-token', status: 'ready' });
    expect(sent[0].file).toBeUndefined();
    expect(uploadWorkbenchAttachment).not.toHaveBeenCalled();

    view.unmount();
    render(providers(
      <Composer sessionId="session-a" onSend={vi.fn()} />,
    ));
    await waitFor(() => expect(screen.queryByText('image.png')).toBeNull());
  });

  it('does not restore submitted attachments while the send is still in flight', async () => {
    let resolveSend!: (value: boolean | undefined) => void;
    sessionDraftAttachmentsCache.write('session-a', [readyAttachment]);
    const onSend = vi.fn(() => new Promise<boolean | undefined>((resolve) => {
      resolveSend = resolve;
    }));
    const view = render(providers(
      <Composer
        sessionId="session-a"
        initialDraft="send this"
        onSend={onSend}
      />,
    ));

    await waitFor(() => expect(screen.getByText('image.png')).toBeTruthy());
    fireEvent.click(screen.getByLabelText(en.chat.compose.send));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    expect(sessionDraftAttachmentsCache.read('session-a')).toEqual([]);

    view.unmount();
    render(providers(
      <Composer sessionId="session-a" onSend={vi.fn()} />,
    ));
    await waitFor(() => expect(screen.queryByText('image.png')).toBeNull());

    await act(async () => resolveSend(undefined));
    expect(sessionDraftAttachmentsCache.read('session-a')).toEqual([]);
  });

  it('does not recover rejected attachments over a newer draft after remount', async () => {
    let resolveSend!: (value: boolean | undefined) => void;
    sessionDraftAttachmentsCache.write('session-a', [readyAttachment]);
    const onSend = vi.fn(() => new Promise<boolean | undefined>((resolve) => {
      resolveSend = resolve;
    }));
    const view = render(providers(
      <Composer sessionId="session-a" initialDraft="send this" onSend={onSend} />,
    ));

    await waitFor(() => expect(screen.getByText('image.png')).toBeTruthy());
    fireEvent.click(screen.getByLabelText(en.chat.compose.send));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    view.unmount();

    uploadWorkbenchAttachment.mockResolvedValue({
      token: 'new-token',
      name: 'new.txt',
      mime: 'text/plain',
      size: 3,
      kind: 'file',
      url: '/api/media/new-token',
    });
    const ref = createRef<ComposerHandle>();
    render(providers(<Composer ref={ref} sessionId="session-a" onSend={vi.fn()} />));
    act(() => ref.current?.addFiles([new File(['new'], 'new.txt', { type: 'text/plain' })]));
    await waitFor(() => expect(screen.getByText('new.txt')).toBeTruthy());

    await act(async () => resolveSend(false));
    expect(sessionDraftAttachmentsCache.read('session-a').map(({ token }) => token)).toEqual(['new-token']);
    expect(screen.getByText('new.txt')).toBeTruthy();
    expect(screen.queryByText('image.png')).toBeNull();
  });

  it('leaves what was begun since alone when the page keeps the message that did not go', async () => {
    let resolveSend!: (value: 'kept') => void;
    sessionDraftAttachmentsCache.write('session-a', [readyAttachment]);
    render(providers(
      <Composer
        sessionId="session-a"
        initialDraft="send this"
        onSend={() => new Promise<'kept'>((resolve) => { resolveSend = resolve; })}
      />,
    ));
    await waitFor(() => expect(screen.getByText('image.png')).toBeTruthy());
    fireEvent.click(screen.getByLabelText(en.chat.compose.send));
    await waitFor(() => expect(screen.queryByText('image.png')).toBeNull());
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'begun since' } });

    await act(async () => resolveSend('kept'));
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe('begun since');
    expect(screen.queryByText('image.png')).toBeNull();
  });

  it('keeps attachments scoped to the session and supports attachment-only drafts', async () => {
    sessionDraftAttachmentsCache.write('session-a', [readyAttachment]);
    const onSend = vi.fn(async () => undefined);
    const view = render(providers(
      <Composer sessionId="session-a" onSend={onSend} />,
    ));

    await waitFor(() => expect(screen.getByText('image.png')).toBeTruthy());
    expect((screen.getByLabelText(en.chat.compose.send) as HTMLButtonElement).disabled).toBe(false);

    view.rerender(providers(
      <Composer sessionId="session-b" onSend={onSend} />,
    ));
    await waitFor(() => expect(screen.queryByText('image.png')).toBeNull());
    expect(document.querySelector('[data-composer-root] .flex.flex-wrap.gap-2')).toBeNull();
    expect((screen.getByLabelText(en.chat.compose.send) as HTMLButtonElement).disabled).toBe(true);

    view.rerender(providers(
      <Composer sessionId="session-a" onSend={onSend} />,
    ));
    await waitFor(() => expect(screen.getByText('image.png')).toBeTruthy());
    fireEvent.click(screen.getByLabelText(en.chat.compose.send));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    const [text, sent] = onSend.mock.calls[0] as [string, ComposerAttachment[]];
    expect(text).toBe('');
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({ token: 'media-token', status: 'ready' });
  });

  it('persists removing a ready chip before the composer unmounts', async () => {
    sessionDraftAttachmentsCache.write('session-a', [readyAttachment]);
    const view = render(providers(
      <Composer sessionId="session-a" onSend={vi.fn()} />,
    ));

    await waitFor(() => expect(screen.getByText('image.png')).toBeTruthy());
    fireEvent.click(screen.getByLabelText(en.chat.compose.removeAttachment));
    await waitFor(() => expect(screen.queryByText('image.png')).toBeNull());

    view.unmount();
    render(providers(
      <Composer sessionId="session-a" onSend={vi.fn()} />,
    ));
    await waitFor(() => expect(screen.queryByText('image.png')).toBeNull());
  });

  it('does not restore an upload that was still in flight when the composer unmounted', async () => {
    uploadWorkbenchAttachment.mockImplementation(() => new Promise(() => {}));
    const ref = createRef<ComposerHandle>();
    const view = render(providers(
      <Composer ref={ref} sessionId="session-a" onSend={vi.fn()} />,
    ));

    const file = new File(['image'], 'pending.png', { type: 'image/png' });
    ref.current?.addFiles([file]);
    await waitFor(() => expect(screen.getByText('pending.png')).toBeTruthy());

    view.unmount();
    render(providers(
      <Composer sessionId="session-a" onSend={vi.fn()} />,
    ));
    await waitFor(() => expect(screen.queryByText('pending.png')).toBeNull());
  });
});
