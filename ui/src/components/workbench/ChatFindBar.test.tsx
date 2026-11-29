// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import '@/i18n';
import i18n from '@/i18n';
import { Markdown } from '@/components/ui/markdown';

import { ChatFindBar } from './ChatFindBar';

afterEach(() => {
  cleanup();
});

describe('ChatFindBar', () => {
  it('steps next on Enter, previous on Shift+Enter, closes on Escape, and ignores IME composition', () => {
    void i18n.changeLanguage('en');
    const onStep = vi.fn();
    const onClose = vi.fn();
    const onQueryChange = vi.fn();

    render(
      <ChatFindBar
        variant="desktop"
        query="release"
        onQueryChange={onQueryChange}
        currentMatch={3}
        totalMatches={12}
        focusNonce={1}
        onStep={onStep}
        onClose={onClose}
      />,
    );

    const input = screen.getByLabelText('Find in chat');
    expect(screen.getByTestId('chat-find-count').textContent).toBe('3 / 12');

    fireEvent.keyDown(input, { key: 'Enter' });
    expect(onStep).toHaveBeenLastCalledWith(1);

    fireEvent.keyDown(input, { key: 'Enter', shiftKey: true });
    expect(onStep).toHaveBeenLastCalledWith(-1);

    // Mid-IME composition: Enter and Escape belong to the IME, not Find.
    fireEvent.keyDown(input, { key: 'Enter', isComposing: true });
    fireEvent.keyDown(input, { key: 'Escape', isComposing: true });
    expect(onStep).toHaveBeenCalledTimes(2);
    expect(onClose).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('buffers IME composition text locally and notifies onQueryChange only on compositionEnd', () => {
    void i18n.changeLanguage('en');
    const onQueryChange = vi.fn();

    render(
      <ChatFindBar
        variant="desktop"
        query=""
        onQueryChange={onQueryChange}
        currentMatch={0}
        totalMatches={0}
        focusNonce={1}
        onStep={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    const input = screen.getByLabelText('Find in chat') as HTMLInputElement;
    fireEvent.compositionStart(input);
    fireEvent.change(input, { target: { value: 'fa' } });
    fireEvent.change(input, { target: { value: 'fabu' } });
    expect(onQueryChange).not.toHaveBeenCalled();
    expect(input.value).toBe('fabu');

    fireEvent.compositionEnd(input, { currentTarget: { value: '发布' }, target: { value: '发布' } });
    expect(onQueryChange).toHaveBeenCalledTimes(1);
    expect(onQueryChange).toHaveBeenCalledWith('发布');
  });

  it('shows calm No matches and disables step buttons when totalMatches is 0', () => {
    void i18n.changeLanguage('en');
    const onStep = vi.fn();

    render(
      <ChatFindBar
        variant="phone"
        query="retention"
        onQueryChange={vi.fn()}
        currentMatch={0}
        totalMatches={0}
        searching={false}
        focusNonce={1}
        onStep={onStep}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByTestId('chat-find-count').textContent).toBe('No matches');
    const prev = screen.getByRole('button', { name: 'Previous match' }) as HTMLButtonElement;
    const next = screen.getByRole('button', { name: 'Next match' }) as HTMLButtonElement;
    expect(prev.disabled).toBe(true);
    expect(next.disabled).toBe(true);

    const input = screen.getByLabelText('Find in chat');
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(onStep).not.toHaveBeenCalled();
  });

  it('preserves active and passive Find highlights inside media FileCard titles', () => {
    void i18n.changeLanguage('en');
    const { container } = render(
      <Markdown
        content="Download [report-final.pdf](/api/media/tok_123) now"
        findQuery="report"
        findActiveOccurrence={0}
      />,
    );
    const mark = container.querySelector('mark[data-chat-find-mark="active"]');
    expect(mark).not.toBeNull();
    expect(mark?.textContent).toBe('report');
  });
});
