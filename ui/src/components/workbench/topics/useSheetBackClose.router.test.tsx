// @vitest-environment jsdom
import { useContext, useEffect, useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createBrowserRouter, RouterProvider } from 'react-router-dom';

import { UnsavedChangesProvider } from '@/context/UnsavedChangesProvider';
import { UnsavedChangesContext } from '@/context/unsavedChangesContext';
import { useSheetBackClose } from './useSheetBackClose';

function SheetWithUnsavedEditor() {
  const unsaved = useContext(UnsavedChangesContext);
  const [open, setOpen] = useState(false);

  useEffect(() => {
    unsaved?.setRegistration('editor-window', 'Discard unsaved changes?');
    return () => unsaved?.setRegistration('editor-window', null);
  }, [unsaved]);

  useSheetBackClose(open, () => {
    setOpen(false);
    return true;
  });

  return (
    <div>
      <button type="button" onClick={() => setOpen(true)}>
        Open sheet
      </button>
      {open ? (
        <div role="dialog">
          <button type="button" onClick={() => setOpen(false)}>
            Dismiss sheet
          </button>
        </div>
      ) : null}
    </div>
  );
}

describe('useSheetBackClose with real BrowserRouter and UnsavedChangesProvider', () => {
  beforeEach(() => {
    window.history.replaceState({ usr: null, key: 'root', idx: 0 }, '', '/chat/ses_demo');
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('closes cleanly on both programmatic dismiss and user Back with unsaved editor changes without prompting or calling history.go', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false);
    const goSpy = vi.spyOn(window.history, 'go');

    const router = createBrowserRouter([
      {
        path: '*',
        element: (
          <UnsavedChangesProvider>
            <SheetWithUnsavedEditor />
          </UnsavedChangesProvider>
        ),
      },
    ]);

    render(<RouterProvider router={router} />);

    // 1. Open and dismiss normally -> programmatic history.back() rewind is absorbed
    //    in capture phase so UnsavedChangesProvider never prompts or calls history.go(0).
    fireEvent.click(screen.getByRole('button', { name: 'Open sheet' }));
    expect(screen.getByRole('dialog')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Dismiss sheet' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    await new Promise((resolve) => setTimeout(resolve, 40));

    expect(confirmSpy).not.toHaveBeenCalled();
    expect(goSpy).not.toHaveBeenCalled();
    expect(window.location.pathname).toBe('/chat/ses_demo');

    // 2. Open and press browser Back -> capture-phase listener closes the sheet,
    //    asks nothing, calls no history.go(0), and stays on /chat/ses_demo.
    fireEvent.click(screen.getByRole('button', { name: 'Open sheet' }));
    expect(screen.getByRole('dialog')).toBeTruthy();

    act(() => {
      window.history.back();
    });

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await new Promise((resolve) => setTimeout(resolve, 40));

    expect(confirmSpy).not.toHaveBeenCalled();
    expect(goSpy).not.toHaveBeenCalled();
    expect(window.location.pathname).toBe('/chat/ses_demo');
  });

  it('skips an orphaned sheet entry when another route was pushed on top of an open sheet', async () => {
    window.history.replaceState({ usr: null, key: 'p0', idx: 0 }, '', '/projects');
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true);

    const router = createBrowserRouter([
      {
        path: '/projects',
        element: (
          <UnsavedChangesProvider>
            <SheetWithUnsavedEditor />
          </UnsavedChangesProvider>
        ),
      },
      {
        path: '/other',
        element: <div data-testid="other-page">Other</div>,
      },
    ]);

    render(<RouterProvider router={router} />);

    fireEvent.click(screen.getByRole('button', { name: 'Open sheet' }));
    expect(screen.getByRole('dialog')).toBeTruthy();

    // App navigates to /other while the sheet is open -> sheet unmounts, leaving an orphaned entry.
    await act(async () => {
      await router.navigate('/other');
    });
    expect(screen.getByTestId('other-page')).toBeTruthy();

    // Pressing Back once from /other skips past the orphaned sheet entry straight back to /projects.
    const backSpy = vi.spyOn(window.history, 'back');
    act(() => {
      window.history.back();
    });

    await waitFor(() => expect(window.location.pathname).toBe('/projects'));
    // Orphan skipper triggered one extra back to jump past the buried sheet token.
    expect(backSpy.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(confirmSpy).toHaveBeenCalledTimes(1);
  });
});
