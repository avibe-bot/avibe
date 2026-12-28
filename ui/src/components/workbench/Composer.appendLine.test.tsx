/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { createRef, type RefObject } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  Range.prototype.getBoundingClientRect = () => new DOMRect();
  Range.prototype.getClientRects = () => [] as unknown as DOMRectList;
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  });
});
const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('../../lib/apiFetch', () => ({ apiFetch }));

import { ToastProvider } from '../../context/ToastProvider';
import en from '../../i18n/en.json';
import { Composer, type ComposerHandle } from './Composer';
import { DeferredMentionEditor } from './deferredMentionEditor';

// Ask Vibey (desktop shell) appends each share on its own line: typed text is
// kept, nothing is sent, and the change is saved as an ordinary draft edit.
// ui/design: composer/ask-vibey/appended-zh

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

type View = { initialDraft: string | null; mentions: boolean; handle?: RefObject<ComposerHandle | null> };

const composer = ({ initialDraft, mentions, handle }: View, onDraftChange: (text: string) => void) => (
  <I18nextProvider i18n={i18n}>
    <ToastProvider>
      <Composer
        ref={handle}
        sessionId="ses_a"
        onSend={() => undefined}
        initialDraft={initialDraft}
        onDraftChange={onDraftChange}
        onSearchAgents={mentions ? async () => [] : undefined}
        onSearchSessions={mentions ? async () => [] : undefined}
      />
    </ToastProvider>
  </I18nextProvider>
);

const textOf = (box: HTMLElement) => (box instanceof HTMLTextAreaElement ? box.value : box.textContent ?? '');


beforeAll(async () => {
  await DeferredMentionEditor.preload();
});

beforeEach(() => {
  apiFetch.mockReset().mockResolvedValue({
    ok: true,
    json: async () => ({ available: false, max_file_bytes: null }),
  });
});

afterEach(() => { cleanup(); sessionStorage.clear(); });

describe('Composer insertText', () => {
  it('puts the words at the cursor, keeps what he has selected, and stays there for the next ones', async () => {
    const handle = createRef<ComposerHandle>();
    const onDraftChange = vi.fn();
    render(composer({ initialDraft: 'And what of now?', mentions: true, handle }, onDraftChange));
    const box = await screen.findByRole('textbox');
    await waitFor(() => expect(box.textContent).toBe('And what of now?'));
    const words = document.createTreeWalker(box, NodeFilter.SHOW_TEXT).nextNode()!;
    await act(async () => {
      box.focus();
      window.getSelection()!.setBaseAndExtent(words, 4, words, 8);
      document.dispatchEvent(new Event('selectionchange'));
    });
    let around: ReturnType<ComposerHandle['insertText']> = null;
    await act(async () => { around = handle.current!.insertText('“one”'); });
    expect(around).toEqual({ before: 'And what', after: ' of now?' });
    await waitFor(() => expect(onDraftChange).toHaveBeenLastCalledWith('And what “one” of now?'));
    await act(async () => { around = handle.current!.insertText('「二」'); });
    expect(around).toEqual({ before: 'And what “one”', after: ' of now?' });
    await waitFor(() => expect(onDraftChange).toHaveBeenLastCalledWith('And what “one”「二」 of now?'));
  });
});

describe.each([
  { path: 'mention editor', mentions: true },
  { path: 'textarea', mentions: false },
])('Composer appendLine ($path)', ({ mentions }) => {
  it('appends on a new line after typed text and never replaces it', async () => {
    const onDraftChange = vi.fn();
    const handle = createRef<ComposerHandle>();
    const onSend = vi.fn();
    render(
      <I18nextProvider i18n={i18n}>
        <ToastProvider>
          <Composer
            ref={handle}
            sessionId="ses_main"
            onSend={onSend}
            initialDraft="Is this clause too strict?"
            onDraftChange={onDraftChange}
            onSearchAgents={mentions ? async () => [] : undefined}
            onSearchSessions={mentions ? async () => [] : undefined}
          />
        </ToastProvider>
      </I18nextProvider>,
    );
    const box = await screen.findByRole('textbox');
    await waitFor(() => expect(textOf(box)).toBe('Is this clause too strict?'));
    let accepted = false;
    act(() => { accepted = handle.current!.appendLine('"The Supplier shall deliver a report."'); });
    expect(accepted).toBe(true);
    act(() => { handle.current!.appendLine('https://example.com/terms'); });
    await waitFor(() => expect(onDraftChange).toHaveBeenLastCalledWith(
      'Is this clause too strict?\n"The Supplier shall deliver a report."\nhttps://example.com/terms',
    ));
    expect(onSend).not.toHaveBeenCalled();
  });

  it('puts a quote behind typed words, also where nothing can be mentioned', async () => {
    const onDraftChange = vi.fn();
    const handle = createRef<ComposerHandle>();
    render(composer({ initialDraft: 'About this:', mentions, handle }, onDraftChange));
    const box = await screen.findByRole('textbox');
    await waitFor(() => expect(textOf(box)).toBe('About this:'));
    act(() => { handle.current!.appendText('"due on Friday" '); });
    await waitFor(() => expect(onDraftChange).toHaveBeenLastCalledWith('About this: "due on Friday" '));
    await waitFor(() => expect(textOf(screen.getByRole('textbox'))).toBe('About this: "due on Friday" '));
  });

  it('starts the draft without a leading line when the composer is empty', async () => {
    const onDraftChange = vi.fn();
    const handle = createRef<ComposerHandle>();
    render(composer({ initialDraft: null, mentions, handle }, onDraftChange));
    await screen.findByRole('textbox');
    act(() => { handle.current!.appendLine('「引用」'); });
    await waitFor(() => expect(onDraftChange).toHaveBeenLastCalledWith('「引用」'));
  });

  it('keeps Ask Vibey on its draft through remount and refusal, then consumes it exactly once', async () => {
    const handle = createRef<ComposerHandle>();
    const onSend = vi.fn().mockResolvedValueOnce(false).mockResolvedValue(true);
    const view = (draft: string | null) => (
      <I18nextProvider i18n={i18n}><ToastProvider>
        <Composer ref={handle} sessionId="ses_source" onSend={onSend} initialDraft={draft}
          onSearchAgents={mentions ? async () => [] : undefined}
          onSearchSessions={mentions ? async () => [] : undefined} />
      </ToastProvider></I18nextProvider>
    );
    const first = render(view(null));
    await screen.findByRole('textbox');
    act(() => { handle.current!.appendLine('quoted selection', 'ask_vibey'); });
    await waitFor(() => expect(textOf(screen.getByRole('textbox'))).toBe('quoted selection'));
    first.unmount();
    render(view('quoted selection'));
    await waitFor(() => expect(textOf(screen.getByRole('textbox'))).toBe('quoted selection'));
    fireEvent.click(screen.getByRole('button', { name: en.chat.compose.send }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(textOf(screen.getByRole('textbox'))).toBe('quoted selection'));
    fireEvent.click(screen.getByRole('button', { name: en.chat.compose.send }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(2));
    expect(onSend.mock.calls[0][3]).toEqual({ input_surface: 'ask_vibey' });
    expect(onSend.mock.calls[1][3]).toEqual({ input_surface: 'ask_vibey' });
    act(() => { handle.current!.setDraft('ordinary next message'); });
    await waitFor(() => expect(textOf(screen.getByRole('textbox'))).toBe('ordinary next message'));
    fireEvent.click(screen.getByRole('button', { name: en.chat.compose.send }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(3));
    expect(onSend.mock.calls[2][3]).toBeUndefined();
  });

  // The Show Page entry offers its build request here instead of sending it.
  const PROMPT = 'Please visualize this session as a Show Page.';
  const focused = (box: HTMLElement) => box === document.activeElement || box.contains(document.activeElement);

  it('stages a sentence into an empty draft, focused, and never sends it', async () => {
    const onDraftChange = vi.fn();
    const onSend = vi.fn();
    const handle = createRef<ComposerHandle>();
    render(
      <I18nextProvider i18n={i18n}><ToastProvider>
        <Composer ref={handle} sessionId="ses_a" onSend={onSend} onDraftChange={onDraftChange}
          onSearchAgents={mentions ? async () => [] : undefined}
          onSearchSessions={mentions ? async () => [] : undefined} />
      </ToastProvider></I18nextProvider>,
    );
    const box = await screen.findByRole('textbox');
    let accepted = false;
    act(() => { accepted = handle.current!.stageLine(PROMPT); });
    expect(accepted).toBe(true);
    await waitFor(() => expect(onDraftChange).toHaveBeenLastCalledWith(PROMPT));
    await waitFor(() => expect(focused(box)).toBe(true));
    expect(onSend).not.toHaveBeenCalled();
  });

  it('keeps a draft, adds the sentence on its own line once, and only refocuses after that', async () => {
    const onDraftChange = vi.fn();
    const handle = createRef<ComposerHandle>();
    render(composer({ initialDraft: 'my notes', mentions, handle }, onDraftChange));
    const box = await screen.findByRole('textbox');
    await waitFor(() => expect(textOf(box)).toBe('my notes'));
    act(() => { handle.current!.stageLine(PROMPT); });
    await waitFor(() => expect(onDraftChange).toHaveBeenLastCalledWith(`my notes\n${PROMPT}`));
    act(() => { (document.activeElement as HTMLElement | null)?.blur(); });
    const calls = onDraftChange.mock.calls.length;
    let accepted = false;
    act(() => { accepted = handle.current!.stageLine(PROMPT); });
    expect(accepted).toBe(true);
    await waitFor(() => expect(focused(box)).toBe(true));
    expect(onDraftChange.mock.calls.slice(calls).every(([text]) => text === `my notes\n${PROMPT}`)).toBe(true);
    if (!mentions) expect((box as HTMLTextAreaElement).selectionStart).toBe(`my notes\n${PROMPT}`.length);
  });

  it('does not add the sentence again when any line of the draft already is it', async () => {
    const onDraftChange = vi.fn();
    const handle = createRef<ComposerHandle>();
    const draft = `${PROMPT}\nand list the risks`;
    render(composer({ initialDraft: draft, mentions, handle }, onDraftChange));
    const box = await screen.findByRole('textbox');
    await waitFor(() => expect(textOf(box)).toContain('and list the risks'));
    let accepted = false;
    act(() => { accepted = handle.current!.stageLine(PROMPT); });
    expect(accepted).toBe(true);
    await waitFor(() => expect(focused(box)).toBe(true));
    expect(onDraftChange.mock.calls.every(([text]) => text === draft)).toBe(true);
    if (!mentions) expect((box as HTMLTextAreaElement).selectionStart).toBe(draft.length);
  });

  it('guards the Chinese sentence the same way', async () => {
    const onDraftChange = vi.fn();
    const handle = createRef<ComposerHandle>();
    const zh = '把这个会话做成 Show Page。';
    render(composer({ initialDraft: null, mentions, handle }, onDraftChange));
    await screen.findByRole('textbox');
    act(() => { handle.current!.stageLine(zh); });
    await waitFor(() => expect(onDraftChange).toHaveBeenLastCalledWith(zh));
    act(() => { handle.current!.stageLine(zh); });
    await act(async () => {});
    expect(onDraftChange.mock.calls.every(([text]) => text === zh)).toBe(true);
  });

  it('refuses to stage while a send is in flight', async () => {
    const handle = createRef<ComposerHandle>();
    const onSend = vi.fn(() => new Promise<boolean>(() => {}));
    render(
      <I18nextProvider i18n={i18n}><ToastProvider>
        <Composer ref={handle} sessionId="ses_a" onSend={onSend} initialDraft="hello"
          onSearchAgents={mentions ? async () => [] : undefined}
          onSearchSessions={mentions ? async () => [] : undefined} />
      </ToastProvider></I18nextProvider>,
    );
    const box = await screen.findByRole('textbox');
    await waitFor(() => expect(textOf(box)).toBe('hello'));
    fireEvent.click(screen.getByRole('button', { name: en.chat.compose.send }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    expect(handle.current!.stageLine(PROMPT)).toBe(false);
  });

  it('refuses to stage while the box is disabled', async () => {
    const onDraftChange = vi.fn();
    const handle = createRef<ComposerHandle>();
    render(
      <I18nextProvider i18n={i18n}><ToastProvider>
        <Composer ref={handle} sessionId="ses_a" onSend={() => undefined} disabled onDraftChange={onDraftChange}
          onSearchAgents={mentions ? async () => [] : undefined}
          onSearchSessions={mentions ? async () => [] : undefined} />
      </ToastProvider></I18nextProvider>,
    );
    await screen.findByRole('textbox');
    expect(handle.current!.stageLine(PROMPT)).toBe(false);
    expect(onDraftChange).not.toHaveBeenCalled();
  });

  it('stages files only when the composer can take them, and says so', async () => {
    const handle = createRef<ComposerHandle>();
    const view = (disabled: boolean) => (
      <I18nextProvider i18n={i18n}>
        <ToastProvider>
          <Composer
            ref={handle}
            sessionId="ses_main"
            onSend={() => undefined}
            disabled={disabled}
            onSearchAgents={mentions ? async () => [] : undefined}
            onSearchSessions={mentions ? async () => [] : undefined}
          />
        </ToastProvider>
      </I18nextProvider>
    );
    const rendered = render(view(true));
    await screen.findByRole('textbox');
    const file = new File(['synthetic'], 'contract.pdf', { type: 'application/pdf' });
    expect(handle.current!.stageFiles([file])).toBe(false);
    rendered.rerender(view(false));
    let accepted = false;
    act(() => { accepted = handle.current!.stageFiles([file]); });
    expect(accepted).toBe(true);
  });
});
