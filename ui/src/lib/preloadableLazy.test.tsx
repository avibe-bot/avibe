/* @vitest-environment jsdom */

import { Suspense, useState } from 'react';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ErrorBoundary } from '../components/ui/error-boundary';
import { preloadableLazy } from './preloadableLazy';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('preloadableLazy', () => {
  it('recovers after a transient chunk load failure once reset() is called and keeps identity stable after resolution', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    let attempts = 0;
    let mounts = 0;

    const Target = ({ label }: { label: string }) => {
      useState(() => {
        mounts += 1;
      });
      return <div data-testid="lazy-target">{label}</div>;
    };

    const LazyTarget = preloadableLazy(async () => {
      attempts += 1;
      if (attempts === 1) {
        throw new TypeError('Failed to fetch dynamically imported module: target.js');
      }
      return Target;
    });

    const Host = () => {
      const [label, setLabel] = useState('initial');
      return (
        <div>
          <button type="button" onClick={() => setLabel('updated')}>update</button>
          <ErrorBoundary
            variant="inline"
            onError={LazyTarget.reset}
            fallback={({ reset }) => (
              <button
                type="button"
                onClick={() => {
                  LazyTarget.reset();
                  reset();
                }}
              >
                retry
              </button>
            )}
          >
            <Suspense fallback={<div data-testid="loading" />}>
              <LazyTarget label={label} />
            </Suspense>
          </ErrorBoundary>
        </div>
      );
    };

    try {
      render(<Host />);

      const retryButton = await screen.findByRole('button', { name: 'retry' });
      expect(attempts).toBe(1);

      fireEvent.click(retryButton);
      expect((await screen.findByTestId('lazy-target')).textContent).toBe('initial');
      expect(attempts).toBe(2);
      expect(mounts).toBe(1);

      // Subsequent re-renders must not remount the resolved component, and
      // reset() after resolution is a no-op.
      LazyTarget.reset();
      fireEvent.click(screen.getByRole('button', { name: 'update' }));
      await waitFor(() => expect(screen.getByTestId('lazy-target').textContent).toBe('updated'));
      expect(mounts).toBe(1);
    } finally {
      consoleError.mockRestore();
    }
  });
});
