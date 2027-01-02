/** @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { AndroidNotificationControl } from './AndroidNotificationControl';

const { native, page, toast, push, api } = vi.hoisted(() => ({
  api: {},
  push: { enableWebPush: vi.fn(), disableWebPush: vi.fn() },
  page: { reactivate: new Set<() => void>(), changed: new Set<() => void>() },
  toast: { showToast: vi.fn() },
  native: {
    areAndroidNotificationSettingsPending: vi.fn(),
    disableNativeLocalNotifications: vi.fn(),
    enableNativeLocalNotifications: vi.fn(),
    hasNativeCapability: vi.fn(),
    hasAndroidNotificationSettings: vi.fn(),
    nativeLocalNotificationStatus: vi.fn(),
    onNativeLocalNotificationsChanged: vi.fn(),
    testNativeLocalNotifications: vi.fn(),
    watchNativeCompatibilityReady: vi.fn(),
  },
}));

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('@/context/ApiContext', () => ({ useApi: () => api }));
vi.mock('@/lib/webPush', () => push);
vi.mock('@/lib/native', () => native);
vi.mock('@/context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('@/lib/pageActivity', () => ({
  onPageReactivated: (listener: () => void) => {
    page.reactivate.add(listener);
    return () => page.reactivate.delete(listener);
  },
}));

beforeEach(() => {
  vi.resetAllMocks();
  native.hasNativeCapability.mockReturnValue(true);
  native.hasAndroidNotificationSettings.mockReturnValue(true);
  native.areAndroidNotificationSettingsPending.mockReturnValue(false);
  native.nativeLocalNotificationStatus.mockResolvedValue({ state: 'off', permission: 'notDetermined' });
  native.enableNativeLocalNotifications.mockImplementation(async () => {
    const status = { state: 'on', permission: 'granted' };
    native.nativeLocalNotificationStatus.mockResolvedValue(status);
    return status;
  });
  native.onNativeLocalNotificationsChanged.mockImplementation((listener: () => void) => {
    page.changed.add(listener);
    return () => page.changed.delete(listener);
  });
  native.testNativeLocalNotifications.mockResolvedValue({ state: 'on', permission: 'granted', posted: true });
  native.disableNativeLocalNotifications.mockResolvedValue({ state: 'off', permission: 'granted' });
  native.watchNativeCompatibilityReady.mockReturnValue(() => undefined);
});

afterEach(() => {
  cleanup();
});

describe('Android notification controls', () => {
  it('enables after Android grants permission, tests locally, and turns this device off', async () => {
    render(<AndroidNotificationControl />);

    fireEvent.click(await screen.findByText('workbench.inbox.notifications.enable'));
    await screen.findByText('workbench.inbox.notifications.enabled');
    expect(native.enableNativeLocalNotifications).toHaveBeenCalledOnce();
    await waitFor(() => expect(push.enableWebPush).toHaveBeenCalledWith(api));

    fireEvent.click(screen.getByText('workbench.inbox.notifications.test'));
    await waitFor(() => expect(native.testNativeLocalNotifications).toHaveBeenCalledWith());
    expect(toast.showToast).toHaveBeenCalledWith(
      'workbench.inbox.notifications.testSent',
      'success',
    );

    fireEvent.click(screen.getByText('workbench.inbox.notifications.disable'));
    await screen.findByText('workbench.inbox.notifications.enable');
    expect(native.disableNativeLocalNotifications).toHaveBeenCalledOnce();
    expect(push.disableWebPush).not.toHaveBeenCalled();
  });

  it('offers explicit consent on an upgrade with already granted local permission', async () => {
    native.nativeLocalNotificationStatus.mockResolvedValue({ state: 'on', permission: 'granted', pushOptInRequired: true });
    render(<AndroidNotificationControl />);
    const enable = await screen.findByText('workbench.inbox.notifications.enable');
    expect(push.enableWebPush).not.toHaveBeenCalled();
    fireEvent.click(enable);
    await waitFor(() => expect(push.enableWebPush).toHaveBeenCalledWith(api));
  });

  it('explains the local-only limit on a phone without Google services', async () => {
    native.hasNativeCapability.mockReturnValue(false);
    native.nativeLocalNotificationStatus.mockResolvedValue({ state: 'off', permission: 'granted', googleServices: false, googleServicesMissing: true });
    render(<AndroidNotificationControl />);
    await screen.findByText('workbench.inbox.notifications.noGoogle');
    fireEvent.click(screen.getByText('workbench.inbox.notifications.enable'));
    await screen.findByText('workbench.inbox.notifications.enabled');
    expect(push.enableWebPush).not.toHaveBeenCalled();
  });

  it('stays off when Android denies the permission request', async () => {
    native.enableNativeLocalNotifications.mockResolvedValue({ state: 'off', permission: 'denied' });
    render(<AndroidNotificationControl />);

    fireEvent.click(await screen.findByText('workbench.inbox.notifications.enable'));

    await waitFor(() => expect(native.enableNativeLocalNotifications).toHaveBeenCalledOnce());
    expect(screen.getByText('workbench.inbox.notifications.enable')).toBeTruthy();
    expect(screen.queryByText('workbench.inbox.notifications.enabled')).toBeNull();
    expect(push.enableWebPush).not.toHaveBeenCalled();
  });

  it('waits for the compatibility bridge and never renders the browser fallback', async () => {
    let ready: (() => void) | undefined;
    native.hasAndroidNotificationSettings.mockReturnValue(false);
    native.areAndroidNotificationSettingsPending.mockReturnValue(true);
    native.watchNativeCompatibilityReady.mockImplementation((listener: () => void) => {
      ready = listener;
      return () => undefined;
    });
    render(<AndroidNotificationControl />);

    await screen.findByText('workbench.inbox.notifications.checking');
    expect(screen.queryByText('workbench.inbox.notifications.unsupported')).toBeNull();

    native.hasAndroidNotificationSettings.mockReturnValue(true);
    native.areAndroidNotificationSettingsPending.mockReturnValue(false);
    act(() => ready?.());
    await screen.findByText('workbench.inbox.notifications.enable');
  });

  it('reads Android state again when the app returns from system permission UI', async () => {
    render(<AndroidNotificationControl />);
    await screen.findByText('workbench.inbox.notifications.enable');
    native.nativeLocalNotificationStatus.mockResolvedValue({ state: 'on', permission: 'granted' });

    act(() => {
      for (const listener of page.reactivate) listener();
    });

    await screen.findByText('workbench.inbox.notifications.enabled');
  });

  it('recovers from an initial status read failure with an actionable control', async () => {
    native.nativeLocalNotificationStatus.mockRejectedValue(new Error('inactive'));
    render(<AndroidNotificationControl />);

    await screen.findByText('workbench.inbox.notifications.enable');
    expect(screen.queryByText('workbench.inbox.notifications.checking')).toBeNull();
    expect(screen.queryByText('workbench.inbox.notifications.androidUpdateRequired')).toBeNull();
  });

  it('keeps the current controls and reports a transient native failure', async () => {
    native.nativeLocalNotificationStatus.mockResolvedValue({ state: 'on', permission: 'granted' });
    native.testNativeLocalNotifications.mockRejectedValue(new Error('inactive'));
    render(<AndroidNotificationControl />);
    await screen.findByText('workbench.inbox.notifications.enabled');

    fireEvent.click(screen.getByText('workbench.inbox.notifications.test'));

    await waitFor(() => expect(toast.showToast).toHaveBeenCalledWith(
      'workbench.inbox.notifications.testFailed',
      'error',
    ));
    expect(screen.getByText('workbench.inbox.notifications.enabled')).toBeTruthy();
    expect(screen.queryByText('workbench.inbox.notifications.androidUpdateRequired')).toBeNull();
  });
  it.each([
    ['google_unreachable', 'googleUnreachable'],
    ['unavailable', 'backgroundUnavailable'],
  ])('shows %s beside on, then removes the limit when native recovers without registering again', async (pushFailure, key) => {
    native.nativeLocalNotificationStatus.mockResolvedValue({ state: 'on', permission: 'granted', pushFailure });
    render(<AndroidNotificationControl />);
    await screen.findByText('workbench.inbox.notifications.enabled');
    await screen.findByText(`workbench.inbox.notifications.${key}`);
    expect(screen.queryByText('workbench.inbox.notifications.noGoogle')).toBeNull();
    native.nativeLocalNotificationStatus.mockResolvedValue({ state: 'on', permission: 'granted', pushFailure: null });
    act(() => { for (const listener of page.changed) listener(); });
    await waitFor(() => expect(screen.queryByRole('status')).toBeNull());
    expect(push.enableWebPush).not.toHaveBeenCalled();
  });

  it('keeps local alerts on and explains a failed instance registration', async () => {
    push.enableWebPush.mockRejectedValue(new Error('503'));
    render(<AndroidNotificationControl />);
    fireEvent.click(await screen.findByText('workbench.inbox.notifications.enable'));
    await screen.findByText('workbench.inbox.notifications.backgroundUnavailable');
    expect(screen.getByText('workbench.inbox.notifications.enabled')).toBeTruthy();
    native.nativeLocalNotificationStatus.mockResolvedValue({ state: 'on', permission: 'granted', pushFailure: null });
    act(() => { for (const listener of page.changed) listener(); });
    await waitFor(() => expect(screen.queryByRole('status')).toBeNull());
    expect(push.enableWebPush).toHaveBeenCalledOnce();
  });

  it('does not claim Google services are missing when only availability is known', async () => {
    native.nativeLocalNotificationStatus.mockResolvedValue({ state: 'on', permission: 'granted', googleServices: false });
    render(<AndroidNotificationControl />);
    await screen.findByText('workbench.inbox.notifications.backgroundUnavailable');
    expect(screen.queryByText('workbench.inbox.notifications.noGoogle')).toBeNull();
  });

});
