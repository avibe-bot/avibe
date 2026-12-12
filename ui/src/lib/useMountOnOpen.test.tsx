// @vitest-environment jsdom

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { LazyDialogSlot } from '../components/ui/lazy-dialog-slot';
import { useMountOnOpen } from './useMountOnOpen';

afterEach(cleanup);

function HookProbe({ open }: { open: boolean }) {
  const mounted = useMountOnOpen(open);
  return <div data-testid="mounted">{mounted ? 'yes' : 'no'}</div>;
}

describe('useMountOnOpen', () => {
  it('stays false until first open, then stays true after closing', () => {
    const { rerender } = render(<HookProbe open={false} />);
    expect(screen.getByTestId('mounted').textContent).toBe('no');

    rerender(<HookProbe open={true} />);
    expect(screen.getByTestId('mounted').textContent).toBe('yes');

    rerender(<HookProbe open={false} />);
    expect(screen.getByTestId('mounted').textContent).toBe('yes');
  });

  it('mounts immediately when initially open', () => {
    render(<HookProbe open={true} />);
    expect(screen.getByTestId('mounted').textContent).toBe('yes');
  });
});

describe('LazyDialogSlot', () => {
  it('skips render while closed, mounts once on open, and keeps content mounted on close', () => {
    const renderDialog = vi.fn((label: string) => <div data-testid="slot-body">{label}</div>);

    const { rerender } = render(<LazyDialogSlot open={false} render={() => renderDialog('closed-1')} />);
    expect(screen.queryByTestId('slot-body')).toBeNull();
    expect(renderDialog).not.toHaveBeenCalled();

    // Parent re-renders with a new closure while still closed must not invoke render().
    rerender(<LazyDialogSlot open={false} render={() => renderDialog('closed-2')} />);
    expect(renderDialog).not.toHaveBeenCalled();

    // First open mounts the dialog content once.
    rerender(<LazyDialogSlot open={true} render={() => renderDialog('opened')} />);
    expect(screen.getByTestId('slot-body').textContent).toBe('opened');
    expect(renderDialog).toHaveBeenCalledTimes(1);

    // Transitioning open -> false re-renders once so the dialog receives open=false for exit animation.
    rerender(<LazyDialogSlot open={false} render={() => renderDialog('closing')} />);
    expect(screen.getByTestId('slot-body').textContent).toBe('closing');
    expect(renderDialog).toHaveBeenCalledTimes(2);

    // Subsequent closed -> closed parent re-renders are skipped by React.memo.
    rerender(<LazyDialogSlot open={false} render={() => renderDialog('still-closed')} />);
    expect(screen.getByTestId('slot-body').textContent).toBe('closing');
    expect(renderDialog).toHaveBeenCalledTimes(2);
  });
});
