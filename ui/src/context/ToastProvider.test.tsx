/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';

import '../i18n';
import { ToastProvider } from './ToastProvider';
import { useToast } from './ToastContext';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const Trigger = () => {
  const { showToast } = useToast();
  return <button type="button" onClick={() => showToast('Saved')}>Save</button>;
};

const ActionTrigger = () => {
  const { showToast } = useToast();
  return (
    <button
      type="button"
      onClick={() => showToast('Saved', 'success', { label: 'Undo', onClick: () => {} })}
    >
      Save
    </button>
  );
};

describe('ToastProvider', () => {
  it('announces toast messages through a polite status region', async () => {
    render(
      <ToastProvider>
        <Trigger />
      </ToastProvider>,
    );

    await userEvent.click(screen.getByRole('button', { name: 'Save' }));

    const toast = screen.getByRole('status');
    expect(toast.textContent).toContain('Saved');
    expect(toast.getAttribute('aria-live')).toBe('polite');
    expect(toast.getAttribute('aria-atomic')).toBe('true');
  });

  it('refreshes the dismissal lifetime when a visible toast is coalesced', () => {
    vi.useFakeTimers();
    render(
      <ToastProvider>
        <Trigger />
      </ToastProvider>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    act(() => vi.advanceTimersByTime(2500));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    act(() => vi.advanceTimersByTime(2999));
    expect(screen.getByRole('status')).toBeTruthy();
    act(() => vi.advanceTimersByTime(1));
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('clears actionable auto-dismiss timers when the provider unmounts', () => {
    vi.useFakeTimers();
    const rendered = render(
      <ToastProvider>
        <ActionTrigger />
      </ToastProvider>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(vi.getTimerCount()).toBe(1);

    rendered.unmount();

    expect(vi.getTimerCount()).toBe(0);
    act(() => vi.advanceTimersByTime(6000));
  });

  it('clears dedupe timers when the provider unmounts', () => {
    vi.useFakeTimers();
    const rendered = render(
      <ToastProvider>
        <Trigger />
      </ToastProvider>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    act(() => vi.advanceTimersByTime(2500));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(vi.getTimerCount()).toBe(1);

    rendered.unmount();

    expect(vi.getTimerCount()).toBe(0);
    act(() => vi.advanceTimersByTime(3000));
  });

  it('replaces active toast in place without a repeat counter when replaceKey matches', () => {
    vi.useFakeTimers();
    const ReplaceTrigger = () => {
      const { showToast } = useToast();
      return (
        <div>
          <button
            type="button"
            onClick={() => showToast('Retry tap', 'warning', undefined, { replaceKey: 'row:1' })}
          >
            Retry
          </button>
          <button
            type="button"
            onClick={() => showToast('Expired', 'warning', undefined, { replaceKey: 'row:1' })}
          >
            Expire
          </button>
        </div>
      );
    };

    render(
      <ToastProvider>
        <ReplaceTrigger />
      </ToastProvider>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    act(() => vi.advanceTimersByTime(1000));
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));

    const statusesAfterRepeats = screen.getAllByRole('status');
    expect(statusesAfterRepeats).toHaveLength(1);
    expect(statusesAfterRepeats[0].textContent).toContain('Retry tap');
    expect(statusesAfterRepeats[0].textContent).not.toContain('×');

    act(() => vi.advanceTimersByTime(1000));
    fireEvent.click(screen.getByRole('button', { name: 'Expire' }));

    const statusesAfterReplace = screen.getAllByRole('status');
    expect(statusesAfterReplace).toHaveLength(1);
    expect(statusesAfterReplace[0].textContent).toContain('Expired');
    expect(statusesAfterReplace[0].textContent).not.toContain('Retry tap');
    expect(statusesAfterReplace[0].textContent).not.toContain('×');

    act(() => vi.advanceTimersByTime(2999));
    expect(screen.getByRole('status')).toBeTruthy();
    act(() => vi.advanceTimersByTime(1));
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('keeps a toast for the duration it asks for, and every other toast for 3 s', () => {
    vi.useFakeTimers();
    const Durations = () => {
      const { showToast } = useToast();
      return (
        <div>
          <button type="button" onClick={() => showToast('Default')}>Default</button>
          <button
            type="button"
            onClick={() => showToast('Longer', 'warning', undefined, { durationMs: 6000 })}
          >
            Longer
          </button>
        </div>
      );
    };
    render(<ToastProvider><Durations /></ToastProvider>);

    fireEvent.click(screen.getByRole('button', { name: 'Default' }));
    act(() => vi.advanceTimersByTime(2999));
    expect(screen.getByRole('status')).toBeTruthy();
    act(() => vi.advanceTimersByTime(1));
    expect(screen.queryByRole('status')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Longer' }));
    act(() => vi.advanceTimersByTime(5999));
    expect(screen.getByRole('status')).toBeTruthy();
    act(() => vi.advanceTimersByTime(1));
    expect(screen.queryByRole('status')).toBeNull();
  });
});


it('shows the name actually saved by macOS and a retry message on failure', () => {
  render(<ToastProvider><div /></ToastProvider>);
  act(() => { window.dispatchEvent(new CustomEvent('avibe:attachment-saved', { detail: 'Confirm (1).txt' })); });
  expect(screen.getByText('Saved “Confirm (1).txt” to Downloads.')).toBeTruthy();
  act(() => { window.dispatchEvent(new CustomEvent('avibe:attachment-saved', { detail: null })); });
  expect(screen.getByText('Couldn’t save the attachment. Try downloading it again.')).toBeTruthy();
});
