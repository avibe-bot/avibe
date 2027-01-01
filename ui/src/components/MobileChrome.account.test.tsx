/** @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { MobileBrandHeader } from './MobileChrome';
import { useNativeAccountActionRegistration } from '../lib/useNativeAccountActionRegistration';
import { useNativePresentationCapability } from '../lib/useNativePresentationCapability';

const auth = vi.hoisted(() => ({
  email: 'max@example.com' as string | null,
  signingOut: false,
  signOut: vi.fn(async () => undefined),
}));

vi.mock('../lib/useAuthAccount', () => ({
  useAuthAccount: () => auth,
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
  }),
}));
vi.mock('./InstallHint', () => ({ InstallHint: () => null }));

const installBridge = (
  call: ReturnType<typeof vi.fn>,
  capabilities: Record<string, number> = { accountPresentation: 2 },
) => {
  Object.defineProperty(window, 'avibeNative', {
    configurable: true,
    value: {
      contract: 1,
      platform: 'ios',
      shellVersion: '1.0 (1)',
      capabilities,
      call,
      on: vi.fn(() => () => undefined),
    },
  });
};

afterEach(() => {
  cleanup();
  auth.email = 'max@example.com';
  auth.signingOut = false;
  auth.signOut.mockClear();
  Reflect.deleteProperty(window, 'avibeNative');
  Reflect.deleteProperty(window, 'avibeAndroidVoice');
  vi.restoreAllMocks();
});

describe('MobileBrandHeader native account action', () => {
  it('draws the Account initial at 28 points in a 44-point target and opens the native account', async () => {
    const call = vi.fn(async () => null);
    installBridge(call);
    render(
      <MemoryRouter>
        <MobileBrandHeader nativeAccountAction />
      </MemoryRouter>,
    );

    const button = screen.getByRole('button', { name: 'appShell.accountMenuLabel' });
    expect(button.className).toContain('size-11');
    expect(button.textContent).toBe('M');
    expect(button.querySelector('span')?.className).toContain('size-7');
    fireEvent.click(button);

    await waitFor(() => {
      expect(call).toHaveBeenCalledWith('app.showAccount', {});
    });
    expect(auth.signOut).not.toHaveBeenCalled();
  });

  it('does not sign out when a second tap is refused because the account already covers the page', async () => {
    const call = vi.fn<() => Promise<null>>().mockResolvedValueOnce(null)
      .mockRejectedValueOnce({ code: 'forbidden', message: 'The selected instance is not visible.' });
    installBridge(call);
    render(
      <MemoryRouter>
        <MobileBrandHeader nativeAccountAction />
      </MemoryRouter>,
    );

    const button = screen.getByRole('button', { name: 'appShell.accountMenuLabel' });
    await act(async () => {
      fireEvent.click(button);
      fireEvent.click(button);
    });
    expect(call).toHaveBeenCalledTimes(2);
    expect(auth.signOut).not.toHaveBeenCalled();
  });

  it('does not sign out if a second compatibility tap arrives after the account sheet opens', async () => {
    vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue('AvibeAndroidCompat/1');
    const call = vi.fn().mockResolvedValueOnce(null).mockRejectedValueOnce(new Error('not foreground'));
    Object.defineProperty(window, 'avibeAndroidVoice', {
      configurable: true,
      value: { contract: 1, platform: 'android', capabilities: { accountPresentation: 2 }, call, on: vi.fn() },
    });
    render(<MemoryRouter><MobileBrandHeader nativeAccountAction /></MemoryRouter>);

    const button = screen.getByRole('button', { name: 'appShell.accountMenuLabel' });
    await act(async () => {
      fireEvent.click(button);
      fireEvent.click(button);
    });
    expect(call.mock.calls).toEqual([['app.showAccount', {}], ['app.showAccount', {}]]);
    expect(auth.signOut).not.toHaveBeenCalled();
  });

  it('keeps ordinary browser headers unchanged', () => {
    render(
      <MemoryRouter>
        <MobileBrandHeader />
      </MemoryRouter>,
    );

    expect(screen.queryByRole('button', { name: 'appShell.accountMenuLabel' })).toBeNull();
  });
});

describe('MobileBrandHeader instance name (ui/design: mobile-app/switcher/b-home)', () => {
  const B = { accountPresentation: 2, app: 1, instancePresentation: 1 };
  const shell = (name: unknown) => vi.fn(async (method: string) => {
    if (method === 'app.info') {
      return { contract: 1, platform: 'ios', shellVersion: '1', capabilities: B, instance: { name } };
    }
    return null;
  });
  // The name is read once per document: each test loads the header as a new document would.
  let Header: typeof MobileBrandHeader;
  beforeEach(async () => {
    vi.resetModules();
    ({ MobileBrandHeader: Header } = await import('./MobileChrome'));
  });
  const header = (nativeAccountAction = true) => render(
    <MemoryRouter>
      <Header nativeAccountAction={nativeAccountAction} />
    </MemoryRouter>,
  );

  it('names the instance; the name opens the instances sheet and the avatar the sheet on its Account page', async () => {
    const call = shell('Studio');
    installBridge(call, B);
    header();
    const name = await screen.findByRole('button', { name: 'appShell.switchInstanceLabel' });
    expect(name.textContent).toBe('Studio');
    expect(screen.queryByText('appShell.title')).toBeNull();
    fireEvent.click(name);
    await waitFor(() => expect(call).toHaveBeenCalledWith('app.showInstances', {}));
    fireEvent.click(screen.getByRole('button', { name: 'appShell.accountMenuLabel' }));
    await waitFor(() => expect(call).toHaveBeenCalledWith('app.showAccount', { start: 'account' }));
    expect(call).not.toHaveBeenCalledWith('app.showAccount', {});
    // The name is read once per document, however often the header mounts.
    cleanup();
    header();
    expect(await screen.findByRole('button', { name: 'appShell.switchInstanceLabel' })).toBeTruthy();
    expect(call.mock.calls.filter(([method]) => method === 'app.info')).toHaveLength(1);
  });

  it('does not sign out when the shell refuses to open its Account page', async () => {
    const refusing = vi.fn(async (method: string) => {
      if (method === 'app.showAccount') throw { code: 'invalid_params', message: 'start' };
      return shell('Studio')(method);
    });
    installBridge(refusing, B);
    header();
    fireEvent.click(screen.getByRole('button', { name: 'appShell.accountMenuLabel' }));
    await waitFor(() => expect(refusing).toHaveBeenCalledWith('app.showAccount', { start: 'account' }));
    await act(async () => undefined);
    expect(auth.signOut).not.toHaveBeenCalled();
  });

  it('takes over the header only when the Android compatibility bridge arrives', async () => {
    vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue('AvibeAndroidCompat/1');
    const HeaderWithRegistration = () => {
      const available = useNativePresentationCapability('accountPresentation', 2);
      useNativeAccountActionRegistration(available);
      return <Header nativeAccountAction={available} />;
    };
    render(<MemoryRouter><HeaderWithRegistration /></MemoryRouter>);
    expect(screen.getByText('appShell.title')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'appShell.accountMenuLabel' })).toBeNull();

    const call = shell('Studio');
    act(() => {
      Object.defineProperty(window, 'avibeAndroidVoice', {
        configurable: true,
        value: { contract: 1, platform: 'android', capabilities: { accountPresentation: 2, instancePresentation: 1 }, call, on: vi.fn() },
      });
      window.dispatchEvent(new Event('avibe:android-compat-bridge-ready'));
    });
    const name = await screen.findByRole('button', { name: 'appShell.switchInstanceLabel' });
    expect(name.textContent).toBe('Studio');
    expect(screen.queryByText('appShell.title')).toBeNull();
    expect(call.mock.calls.filter(([method]) => method === 'app.setAccountActionAvailable')).toEqual([
      ['app.setAccountActionAvailable', { available: true }],
    ]);
    fireEvent.click(name);
    await waitFor(() => expect(call).toHaveBeenCalledWith('app.showInstances', {}));
  });

  it('keeps "Avibe" without the capability', async () => {
    const older = shell('Studio');
    installBridge(older, { accountPresentation: 2, app: 1 });
    header();
    expect(screen.getByText('appShell.title')).toBeTruthy();
    expect(older).not.toHaveBeenCalledWith('app.info', {});
  });

  it('keeps "Avibe" when the shell gives no name', async () => {
    const blank = shell('  ');
    installBridge(blank, B);
    header();
    await waitFor(() => expect(blank).toHaveBeenCalledWith('app.info', {}));
    await Promise.resolve();
    expect(screen.getByText('appShell.title')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'appShell.switchInstanceLabel' })).toBeNull();
  });

  it('keeps "Avibe" where the header has no native account action', async () => {
    const call = shell('Studio');
    installBridge(call, B);
    header(false);
    await waitFor(() => expect(call).toHaveBeenCalledWith('app.info', {}));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.getByText('appShell.title')).toBeTruthy();
  });
});
