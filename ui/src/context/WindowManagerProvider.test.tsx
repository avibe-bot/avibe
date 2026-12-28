// @vitest-environment jsdom

import { act, render } from '@testing-library/react';
import { useEffect } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { isAppAllowedForCapabilities } from '../apps/useVisibleBuiltinApps';
import { RouteSurfaceActiveContext } from '../lib/routeSurfaceActivity';
import { saveWorkbenchWindows, WORKBENCH_WINDOWS_STORAGE_KEY } from '../lib/workbenchPersistence';
import { capabilitiesFor } from '../lib/testing/instanceRoleCapabilities';
import { useHasOpenWindows, useWindowManager, useWindowManagerActions, type WindowManagerValue } from './WindowManagerContext';
import { WindowManagerProvider } from './WindowManagerProvider';

describe('WindowManagerProvider focus ownership', () => {
  // Reuse is selected before React commits. A close or metadata update queued
  // immediately before another launch must not revive a closed body or lose state.
  it('preserves queued body metadata and never reuses a just-closed window', () => {
    let manager: WindowManagerValue | null = null;
    function Probe() {
      const value = useWindowManager();
      useEffect(() => { manager = value; }, [value]);
      return null;
    }
    const view = render(<WindowManagerProvider standalone><Probe /></WindowManagerProvider>);
    let first = '';
    act(() => { first = manager!.openApp('editor'); });
    act(() => {
      manager!.setParams(first, { bodyState: 'retained' });
      manager!.openApp('editor', { reuse: true, params: { path: '/two.txt' } });
    });
    expect(manager!.windows[0]?.params).toEqual({ bodyState: 'retained', path: '/two.txt' });
    let second = '';
    act(() => {
      manager!.close(first);
      second = manager!.openApp('editor', { reuse: true });
    });
    expect(second).not.toBe(first);
    expect(manager!.windows.map(window => window.id)).toEqual([second]);
    view.unmount();
  });

  it('opens every window whole on a small screen, however many are open', () => {
    let manager: WindowManagerValue | null = null;
    function Probe() {
      const value = useWindowManager();
      useEffect(() => { manager = value; }, [value]);
      return null;
    }
    vi.stubGlobal('innerWidth', 1280);
    vi.stubGlobal('innerHeight', 800);
    try {
      const view = render(<WindowManagerProvider standalone><Probe /></WindowManagerProvider>);
      for (let i = 0; i < 6; i += 1) act(() => { manager!.openApp('showpage', { params: { sessionId: `ses${i}` } }); });
      expect(manager!.windows).toHaveLength(6);
      for (const { bounds } of manager!.windows) {
        expect(bounds.x + bounds.width).toBeLessThanOrEqual(1280);
        expect(bounds.y + bounds.height).toBeLessThanOrEqual(800);
      }
      view.unmount();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('returns focus to the canvas without hiding the active window', () => {
    let manager: WindowManagerValue | null = null;
    const Probe = () => {
      const value = useWindowManager();
      useEffect(() => {
        manager = value;
      }, [value]);
      return null;
    };

    render(
      <WindowManagerProvider>
        <Probe />
      </WindowManagerProvider>,
    );

    let windowId = '';
    act(() => {
      windowId = manager!.openApp('files');
    });
    expect(manager!.focusedId).toBe(windowId);
    expect(manager!.windows.find((window) => window.id === windowId)?.minimized).toBe(false);

    act(() => manager!.focusCanvas());
    expect(manager!.focusedId).toBeNull();
    expect(manager!.windows.find((window) => window.id === windowId)?.minimized).toBe(false);
  });

  it('transfers focus to the highest visible window when the owner closes or minimizes', () => {
    let manager: WindowManagerValue | null = null;
    const Probe = () => {
      const value = useWindowManager();
      useEffect(() => {
        manager = value;
      }, [value]);
      return null;
    };

    render(
      <WindowManagerProvider>
        <Probe />
      </WindowManagerProvider>,
    );

    let firstId = '';
    let secondId = '';
    act(() => {
      firstId = manager!.openApp('files');
      secondId = manager!.openApp('files');
    });
    expect(manager!.focusedId).toBe(secondId);

    act(() => manager!.close(secondId));
    expect(manager!.focusedId).toBe(firstId);

    let thirdId = '';
    act(() => {
      thirdId = manager!.openApp('files');
    });
    expect(manager!.focusedId).toBe(thirdId);

    act(() => manager!.minimize(thirdId));
    expect(manager!.focusedId).toBe(firstId);
  });
});

// The shell can have the whole window layer hidden — Settings does — so a window
// brought forward would arrive invisible. Rather than teach every caller to ask
// what is covering the layer, the manager announces that a window is coming
// forward and the shell clears the way. Announcing it late would be the same bug
// with extra steps, so it goes first, before the state that raises the window.
describe('WindowManagerProvider foreground announcements', () => {
  const renderManager = (onWindowForeground: () => void) => {
    let manager: WindowManagerValue | null = null;
    const Probe = () => {
      const value = useWindowManager();
      useEffect(() => {
        manager = value;
      }, [value]);
      return null;
    };

    render(
      <WindowManagerProvider onWindowForeground={onWindowForeground}>
        <Probe />
      </WindowManagerProvider>,
    );
    return () => manager!;
  };

  it('announces every way a window reaches the top', () => {
    const onForeground = vi.fn();
    const manager = renderManager(onForeground);

    let first = '';
    let second = '';
    act(() => {
      first = manager().openApp('files');
      second = manager().openApp('files');
    });
    expect(onForeground).toHaveBeenCalledTimes(2);

    act(() => manager().focus(first));
    expect(onForeground).toHaveBeenCalledTimes(3);

    // Restoring and maximizing are ways to the top like any other — both raise
    // the window — and must not be left out.
    act(() => manager().minimize(second));
    act(() => manager().restore(second));
    expect(onForeground).toHaveBeenCalledTimes(4);

    act(() => manager().toggleMaximize(first));
    expect(onForeground).toHaveBeenCalledTimes(5);
  });

  it('leaves the ways down alone', () => {
    const onForeground = vi.fn();
    const manager = renderManager(onForeground);

    let id = '';
    act(() => {
      id = manager().openApp('files');
    });
    onForeground.mockClear();

    // Minimize and close do re-focus whatever was underneath, but nothing new
    // comes forward from behind the shell's own surfaces, so there is nothing
    // to clear out of the way.
    act(() => manager().focusCanvas());
    act(() => manager().minimize(id));
    act(() => manager().close(id));
    expect(onForeground).not.toHaveBeenCalled();
  });

  it('works without a listener at all', () => {
    let manager: WindowManagerValue | null = null;
    const Probe = () => {
      const value = useWindowManager();
      useEffect(() => {
        manager = value;
      }, [value]);
      return null;
    };
    render(
      <WindowManagerProvider>
        <Probe />
      </WindowManagerProvider>,
    );

    let id = '';
    act(() => {
      id = manager!.openApp('files');
    });
    expect(manager!.focusedId).toBe(id);
  });
});

// Clearing the way is the one thing a window manager does on someone else's
// behalf, so it is the one thing that depends on who is asking. A route retained
// behind the Settings overlay is still mounted and still running; if it reaches
// the manager anyway it must get its window without taking the overlay down with
// it. The gate lives in `useWindowManager` so no caller has to know it exists.
describe('useWindowManager foreground ownership', () => {
  const renderManager = (onWindowForeground: () => void) => {
    let manager: WindowManagerValue | null = null;
    const Probe = () => {
      const value = useWindowManager();
      useEffect(() => {
        manager = value;
      }, [value]);
      return null;
    };
    const view = render(
      <RouteSurfaceActiveContext.Provider value>
        <WindowManagerProvider onWindowForeground={onWindowForeground}>
          <Probe />
        </WindowManagerProvider>
      </RouteSurfaceActiveContext.Provider>,
    );
    return {
      manager: () => manager!,
      setSurfaceActive: (active: boolean) => view.rerender(
        <RouteSurfaceActiveContext.Provider value={active}>
          <WindowManagerProvider onWindowForeground={onWindowForeground}>
            <Probe />
          </WindowManagerProvider>
        </RouteSurfaceActiveContext.Provider>,
      ),
    };
  };

  it('stops announcing once the caller is no longer the live surface', () => {
    const onForeground = vi.fn();
    const { manager, setSurfaceActive } = renderManager(onForeground);

    act(() => void manager().openApp('files'));
    expect(onForeground).toHaveBeenCalledTimes(1);

    act(() => setSurfaceActive(false));
    onForeground.mockClear();

    let id = '';
    act(() => {
      id = manager().openApp('files');
    });
    act(() => manager().focus(id));
    act(() => manager().minimize(id));
    act(() => manager().restore(id));

    // Only the announcement is withheld. The window still opened and still came
    // to the top — it is simply waiting behind whatever the user is looking at,
    // which is exactly where an obsolete caller's window belongs.
    expect(onForeground).not.toHaveBeenCalled();
    expect(manager().windows).toHaveLength(2);
    expect(manager().focusedId).toBe(id);
  });

  it('judges the call, not the closure it was made in', () => {
    const onForeground = vi.fn();
    const { manager, setSurfaceActive } = renderManager(onForeground);

    // What an awaited launch holds: `ShowPageLaunchControl` reads `openApp` off
    // the manager, awaits `prepare()`, and calls it afterwards. The user opening
    // Settings mid-await retires the surface without touching this reference.
    const suspendedLaunch = manager().openApp;

    act(() => setSurfaceActive(false));
    act(() => void suspendedLaunch('files'));
    expect(onForeground).not.toHaveBeenCalled();

    // The same reference, once its surface is the live one again — so the test
    // above is about ownership at the moment of the call, not a stale closure
    // that stopped working.
    act(() => setSurfaceActive(true));
    act(() => void suspendedLaunch('files'));
    expect(onForeground).toHaveBeenCalledTimes(1);
  });
});

describe('WindowManagerProvider capability filtering', () => {
  const originalMatchMedia = window.matchMedia;

  afterEach(() => {
    window.localStorage.removeItem(WORKBENCH_WINDOWS_STORAGE_KEY);
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: originalMatchMedia,
    });
  });

  const mockDesktopViewport = () => {
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: true,
        media: query,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    });
  };

  it('drops restored files/editor/terminal/preview/models windows when capabilities only allow Show Pages', () => {
    mockDesktopViewport();
    const bounds = { x: 100, y: 100, width: 760, height: 520 };
    saveWorkbenchWindows([
      { id: 'win-1', appId: 'files', bounds, z: 1, minimized: false, maximized: false },
      { id: 'win-2', appId: 'terminal', bounds, z: 2, minimized: false, maximized: false },
      { id: 'win-3', appId: 'editor', bounds, z: 3, minimized: false, maximized: false },
      { id: 'win-4', appId: 'preview', bounds, z: 4, minimized: false, maximized: false },
      { id: 'win-5', appId: 'models', bounds, z: 5, minimized: false, maximized: false },
      { id: 'win-6', appId: 'library', bounds, z: 6, minimized: false, maximized: false },
      { id: 'win-7', appId: 'showpage', params: { sessionId: 'ses1' }, bounds, z: 7, minimized: false, maximized: false },
    ]);

    const viewerCapabilities = capabilitiesFor('viewer');
    let manager: WindowManagerValue | null = null;
    const Probe = () => {
      const value = useWindowManager();
      useEffect(() => {
        manager = value;
      }, [value]);
      return null;
    };

    const view = render(
      <WindowManagerProvider isAppAllowed={(appId) => isAppAllowedForCapabilities(appId, viewerCapabilities)}>
        <Probe />
      </WindowManagerProvider>,
    );

    expect(manager!.windows.map((w) => w.appId)).toEqual(['library', 'showpage']);
    expect(manager!.focusedId).toBe('win-7');

    // Disallowed openApp calls are ignored; allowed ones still open.
    let deniedId = 'unset';
    act(() => {
      deniedId = manager!.openApp('files');
    });
    expect(deniedId).toBe('');
    expect(manager!.windows.map((w) => w.appId)).toEqual(['library', 'showpage']);
    view.unmount();
  });

  it('prunes newly disallowed live windows when capabilities narrow', () => {
    const memberCapabilities = capabilitiesFor('member');
    const viewerCapabilities = capabilitiesFor('viewer');
    let manager: WindowManagerValue | null = null;
    const Probe = () => {
      const value = useWindowManager();
      useEffect(() => {
        manager = value;
      }, [value]);
      return null;
    };

    const view = render(
      <WindowManagerProvider
        standalone
        isAppAllowed={(appId) => isAppAllowedForCapabilities(appId, memberCapabilities)}
      >
        <Probe />
      </WindowManagerProvider>,
    );

    let showPageId = '';
    act(() => {
      showPageId = manager!.openApp('showpage', { params: { sessionId: 'ses1' } });
      manager!.openApp('files');
      manager!.openApp('terminal');
    });
    expect(manager!.windows.map((w) => w.appId)).toEqual(['showpage', 'files', 'terminal']);

    view.rerender(
      <WindowManagerProvider
        standalone
        isAppAllowed={(appId) => isAppAllowedForCapabilities(appId, viewerCapabilities)}
      >
        <Probe />
      </WindowManagerProvider>,
    );

    expect(manager!.windows.map((w) => w.appId)).toEqual(['showpage']);
    expect(manager!.focusedId).toBe(showPageId);
    view.unmount();
  });
});

describe('WindowManagerProvider selective geometry subscriptions', () => {
  it('does not re-render action-only or focus-only consumers during high-frequency setBounds updates', () => {
    let actionsRenders = 0;
    let launcherRenders = 0;
    let focusOnlyRenders = 0;
    let geometryRenders = 0;
    let latestFocusedId: string | null = null;
    let latestX = 0;
    let driver: ReturnType<typeof useWindowManagerActions> | null = null;

    const ActionsConsumer = () => {
      actionsRenders += 1;
      const actions = useWindowManagerActions();
      useEffect(() => {
        driver = actions;
      }, [actions]);
      return null;
    };

    const LauncherLikeConsumer = () => {
      launcherRenders += 1;
      // Reads only action method (like useAppLaunch), never windows/focusedId/gestureActive.
      const wm = useWindowManager();
      void wm.openApp;
      return null;
    };

    const FocusOnlyConsumer = () => {
      focusOnlyRenders += 1;
      // Mirrors ChatPage: reads focusedId + focusCanvas, never windows.
      const { focusedId, focusCanvas } = useWindowManager();
      latestFocusedId = focusedId;
      void focusCanvas;
      return null;
    };

    const GeometryConsumer = () => {
      geometryRenders += 1;
      const { windows } = useWindowManager();
      latestX = windows[0]?.bounds.x ?? 0;
      return null;
    };

    const view = render(
      <WindowManagerProvider standalone>
        <ActionsConsumer />
        <LauncherLikeConsumer />
        <FocusOnlyConsumer />
        <GeometryConsumer />
      </WindowManagerProvider>,
    );

    let winId = '';
    act(() => {
      winId = driver!.openApp('files');
    });
    expect(latestFocusedId).toBe(winId);

    actionsRenders = 0;
    launcherRenders = 0;
    focusOnlyRenders = 0;
    geometryRenders = 0;

    // Simulate 20 drag frames at 60-120 Hz.
    for (let step = 1; step <= 20; step += 1) {
      act(() => {
        driver!.setBounds(winId, { x: 264 + step * 4, y: 32 + step * 2 });
      });
    }

    expect(actionsRenders).toBe(0);
    expect(launcherRenders).toBe(0);
    expect(focusOnlyRenders).toBe(0);
    expect(geometryRenders).toBe(20);
    expect(latestX).toBe(264 + 80);

    // Changing focus still notifies focus-only consumers, without re-rendering action-only ones.
    act(() => {
      driver!.focusCanvas();
    });
    expect(focusOnlyRenders).toBe(1);
    expect(latestFocusedId).toBeNull();
    expect(actionsRenders).toBe(0);
    expect(launcherRenders).toBe(0);

    view.unmount();
  });

  it('filters newly-forbidden windows synchronously on the very first commit of a role downgrade', () => {
    const renderedAppIds = vi.fn();
    const renderedHasWindows = vi.fn();
    let driver: ReturnType<typeof useWindowManagerActions> | null = null;

    const Driver = () => {
      const actions = useWindowManagerActions();
      useEffect(() => {
        driver = actions;
      }, [actions]);
      return null;
    };

    const WindowObserver = () => {
      const { windows } = useWindowManager();
      const hasWindows = useHasOpenWindows();
      // Record during render (before useLayoutEffect / useEffect) to prove no forbidden
      // appId ever leaks even for a single commit on capability downgrade.
      renderedAppIds(windows.map((w) => w.appId));
      renderedHasWindows(hasWindows);
      return null;
    };

    const allowAll = () => true;
    const viewerOnly = (appId: string) => appId === 'showpage';

    const view = render(
      <WindowManagerProvider standalone isAppAllowed={allowAll}>
        <Driver />
        <WindowObserver />
      </WindowManagerProvider>,
    );

    act(() => {
      driver!.openApp('terminal');
      driver!.openApp('files');
    });
    expect(renderedAppIds).toHaveBeenLastCalledWith(['terminal', 'files']);
    expect(renderedHasWindows).toHaveBeenLastCalledWith(true);

    renderedAppIds.mockClear();
    renderedHasWindows.mockClear();

    view.rerender(
      <WindowManagerProvider standalone isAppAllowed={viewerOnly}>
        <Driver />
        <WindowObserver />
      </WindowManagerProvider>,
    );

    expect(renderedAppIds).toHaveBeenCalled();
    for (const [appIds] of renderedAppIds.mock.calls) {
      expect(appIds).not.toContain('terminal');
      expect(appIds).not.toContain('files');
    }
    expect(renderedHasWindows).toHaveBeenCalledWith(false);
    expect(renderedHasWindows).not.toHaveBeenCalledWith(true);

    view.unmount();
  });

  it('prunes window subscriptions when a conditional branch stops reading windows and keeps post-commit reads unsubscribed', () => {
    const branchRender = vi.fn();
    const handlerRender = vi.fn();
    let driver: ReturnType<typeof useWindowManagerActions> | null = null;
    let readInHandler: (() => number) | null = null;
    let readFocusedInHandler: (() => string | null) | null = null;

    const Driver = () => {
      const actions = useWindowManagerActions();
      useEffect(() => {
        driver = actions;
      }, [actions]);
      return null;
    };

    const ConditionalReader = ({ showCount }: { showCount: boolean }) => {
      branchRender();
      const wm = useWindowManager();
      return <span data-testid="count">{showCount ? wm.windows.length : 'hidden'}</span>;
    };

    const PostCommitReader = () => {
      handlerRender();
      const wm = useWindowManager();
      useEffect(() => {
        readInHandler = () => wm.windows.length;
        readFocusedInHandler = () => wm.focusedId;
      }, [wm]);
      return null;
    };

    const view = render(
      <WindowManagerProvider standalone>
        <Driver />
        <ConditionalReader showCount />
        <PostCommitReader />
      </WindowManagerProvider>,
    );

    let winId = '';
    act(() => {
      winId = driver!.openApp('files');
    });

    // Post-commit read returns live state without subscribing PostCommitReader to setBounds.
    expect(readInHandler!()).toBe(1);
    expect(readFocusedInHandler!()).toBe(winId);
    handlerRender.mockClear();

    // Stop reading wm.windows in ConditionalReader.
    view.rerender(
      <WindowManagerProvider standalone>
        <Driver />
        <ConditionalReader showCount={false} />
        <PostCommitReader />
      </WindowManagerProvider>,
    );
    branchRender.mockClear();
    handlerRender.mockClear();

    for (let step = 1; step <= 10; step += 1) {
      act(() => {
        driver!.setBounds(winId, { x: 200 + step * 5, y: 40 + step * 3 });
      });
    }

    expect(branchRender).not.toHaveBeenCalled();
    expect(handlerRender).not.toHaveBeenCalled();
    expect(readInHandler!()).toBe(1);

    // Returning focus to the canvas sets live focusedId to null; post-commit readers must
    // preserve that null rather than falling back to the previously rendered window id.
    act(() => {
      driver!.focusCanvas();
    });
    expect(handlerRender).not.toHaveBeenCalled();
    expect(readFocusedInHandler!()).toBeNull();

    view.unmount();
  });
});
