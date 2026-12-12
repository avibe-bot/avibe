// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import {
  VaultStandardRevealDialog,
  VaultStandardRevealSetupDialog,
} from './vault-standard-reveal-dialog';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      if (opts && typeof opts.seconds === 'number') return `${key}:${opts.seconds}`;
      if (opts && typeof opts.field === 'string') return `${key}:${opts.field}`;
      return key;
    },
  }),
}));

describe('VaultStandardRevealDialog', () => {
  let writeText: ReturnType<typeof vi.fn>;
  let execCommand: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    vi.useFakeTimers();
    writeText = vi.fn().mockResolvedValue(undefined);
    execCommand = vi.fn().mockReturnValue(true);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: execCommand,
    });
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      value: 'visible',
    });
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('starts masked, toggles Show/Hide, and copies through the stubbed clipboard without exposing plaintext', async () => {
    const onClose = vi.fn();
    render(
      <VaultStandardRevealDialog
        open
        onClose={onClose}
        secretName="PHONE_PROXY_PASSWORD"
        defaultField="value"
        items={[{ field: 'value', name: 'PHONE_PROXY_PASSWORD', value: 'synth-val-1234' }]}
      />,
    );

    expect(screen.getByText('PHONE_PROXY_PASSWORD')).not.toBeNull();
    expect(screen.getByText('vaults.standardReveal.verifiedBanner')).not.toBeNull();
    expect(screen.getByText('vaults.standardReveal.clearsIn:60')).not.toBeNull();
    expect(screen.queryByText('synth-val-1234')).toBeNull();

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'vaults.standardReveal.copy' }));
    });
    expect(writeText).toHaveBeenCalledWith('synth-val-1234');
    expect(execCommand).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'vaults.standardReveal.copied' })).not.toBeNull();
    expect(screen.queryByText('synth-val-1234')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'vaults.standardReveal.show' }));
    expect(screen.getByText('synth-val-1234')).not.toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'vaults.standardReveal.hide' }));
    expect(screen.queryByText('synth-val-1234')).toBeNull();
  });

  it('auto-clears after 60 seconds, on visibilitychange, on pagehide, and immediately when opened hidden', () => {
    const onClose = vi.fn();
    const { rerender } = render(
      <VaultStandardRevealDialog
        open
        onClose={onClose}
        secretName="PHONE_PROXY_PASSWORD"
        defaultField="value"
        items={[{ field: 'value', name: 'PHONE_PROXY_PASSWORD', value: 'synth-val-1234' }]}
      />,
    );

    act(() => {
      vi.advanceTimersByTime(60_000);
    });
    expect(onClose).toHaveBeenCalledTimes(1);

    onClose.mockClear();
    rerender(
      <VaultStandardRevealDialog
        open={false}
        onClose={onClose}
        secretName="PHONE_PROXY_PASSWORD"
        defaultField="value"
        items={[{ field: 'value', name: 'PHONE_PROXY_PASSWORD', value: 'synth-val-1234' }]}
      />,
    );
    rerender(
      <VaultStandardRevealDialog
        open
        onClose={onClose}
        secretName="PHONE_PROXY_PASSWORD"
        defaultField="value"
        items={[{ field: 'value', name: 'PHONE_PROXY_PASSWORD', value: 'synth-val-1234' }]}
      />,
    );

    act(() => {
      window.dispatchEvent(new Event('pagehide'));
    });
    expect(onClose).toHaveBeenCalledTimes(1);

    onClose.mockClear();
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      value: 'hidden',
    });
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(onClose).toHaveBeenCalledTimes(1);

    // Opening while already hidden closes immediately without waiting for another transition.
    onClose.mockClear();
    rerender(
      <VaultStandardRevealDialog
        open={false}
        onClose={onClose}
        secretName="PHONE_PROXY_PASSWORD"
        defaultField="value"
        items={[{ field: 'value', name: 'PHONE_PROXY_PASSWORD', value: 'synth-val-1234' }]}
      />,
    );
    rerender(
      <VaultStandardRevealDialog
        open
        onClose={onClose}
        secretName="PHONE_PROXY_PASSWORD"
        defaultField="value"
        items={[{ field: 'value', name: 'PHONE_PROXY_PASSWORD', value: 'synth-val-1234' }]}
      />,
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('renders multiple fields independently and copies the selected field', async () => {
    render(
      <VaultStandardRevealDialog
        open
        onClose={vi.fn()}
        secretName="PROXY_ACCOUNT"
        defaultField="password"
        items={[
          { field: 'username', name: 'PROXY_ACCOUNT.username', value: 'demo-user' },
          { field: 'password', name: 'PROXY_ACCOUNT', value: 'demo-pass' },
        ]}
      />,
    );

    expect(screen.getByText('username')).not.toBeNull();
    expect(screen.getByText('vaults.standardReveal.fieldWithDefault:password')).not.toBeNull();
    const copyButtons = screen.getAllByRole('button', { name: 'vaults.standardReveal.copy' });
    expect(copyButtons).toHaveLength(2);
    await act(async () => {
      fireEvent.click(copyButtons[0]);
    });
    expect(writeText).toHaveBeenCalledWith('demo-user');
  });

  it('keeps prototype-named fields masked initially and preserves multiline whitespace on Show', () => {
    const multiline = '  line1\n  line2  ';
    render(
      <VaultStandardRevealDialog
        open
        onClose={vi.fn()}
        secretName="EDGE_SECRET"
        defaultField="constructor"
        items={[{ field: 'constructor', name: 'EDGE_SECRET', value: multiline }]}
      />,
    );

    const box = screen.getByTestId('standard-reveal-value-constructor');
    expect(box.textContent).toBe('');

    fireEvent.click(screen.getByRole('button', { name: 'vaults.standardReveal.show' }));
    expect(box.textContent).toBe(multiline);
    expect(box.className).toContain('whitespace-pre-wrap');
  });
});

describe('VaultStandardRevealSetupDialog', () => {
  afterEach(() => {
    cleanup();
  });

  it('calls onStartSetup and renders the entry name', () => {
    const onClose = vi.fn();
    const onStartSetup = vi.fn();
    render(
      <VaultStandardRevealSetupDialog
        open
        secretName="PHONE_PROXY_PASSWORD"
        onClose={onClose}
        onStartSetup={onStartSetup}
      />,
    );

    expect(screen.getByText('vaults.standardReveal.setupTitle')).not.toBeNull();
    expect(screen.getByText('PHONE_PROXY_PASSWORD')).not.toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'vaults.standardReveal.setupAction' }));
    expect(onStartSetup).toHaveBeenCalledTimes(1);
  });
});
