/** @vitest-environment jsdom */
import { cleanup, render, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const apiFetch = vi.hoisted(() => vi.fn(async (_input: string, _init?: RequestInit) => new Response('{"ok":true}')));
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));

import {
  InstanceAuthorizationContext,
  type InstanceAuthorizationValue,
} from '@/context/InstanceAuthorizationContext';
import { NativeDeviceReporter } from './NativeDeviceReporter';
import { DESKTOP_DEVICE_EVENT } from '@/lib/native';
import { DENIED_INSTANCE_CAPABILITIES, OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

const computer = {
  kind: 'desktop_app',
  display_name: 'Studio Mac',
  installation_id: '3f'.repeat(32),
  aliases: [],
  app_version: '0.4.2',
  system_version: 'macOS 26.1',
};

const iphone = {
  kind: 'iphone_app',
  display_name: 'iPhone 16 Pro',
  installation_id: '5eeb24aca55730b9f93cc16472af8b16',
  aliases: [],
  app_version: '3.2.11 (100)',
  system_version: 'iOS 26.1',
};

const signedInAuth: InstanceAuthorizationValue = {
  remote: true,
  instanceKind: 'personal',
  instanceRole: 'owner',
  capabilities: OWNER_INSTANCE_CAPABILITIES,
  readerPrincipal: 'remote:sub_1',
  provisional: false,
};

const provisionalAuth: InstanceAuthorizationValue = {
  ...signedInAuth,
  provisional: true,
};

const signedOutAuth: InstanceAuthorizationValue = {
  remote: true,
  instanceKind: null,
  instanceRole: null,
  capabilities: DENIED_INSTANCE_CAPABILITIES,
  readerPrincipal: null,
  provisional: false,
};

function installIosShell(
  call: ReturnType<typeof vi.fn>,
  capabilities: Record<string, number>,
) {
  Object.defineProperty(window, 'avibeNative', {
    value: {
      contract: 1,
      platform: 'ios',
      shellVersion: '3.2.11 (100)',
      capabilities,
      call,
      on: vi.fn(() => () => undefined),
    },
    configurable: true,
    writable: true,
  });
}

describe('NativeDeviceReporter', () => {
  afterEach(() => {
    cleanup();
    apiFetch.mockReset();
    apiFetch.mockImplementation(async () => new Response('{"ok":true}'));
    delete (window as unknown as Record<string, unknown>).__AVIBE_DESKTOP_DEVICE__;
    delete (window as unknown as Record<string, unknown>).avibeNative;
    delete (window as unknown as Record<string, unknown>).avibeDevice;
    vi.restoreAllMocks();
  });

  describe('in the Desktop app (off build)', () => {
    it('reports nothing until the app describes the computer, then reports it once', async () => {
      render(<NativeDeviceReporter />);
      // A page of a view that is not yet the committed one, or not the app's at all.
      window.dispatchEvent(new Event(DESKTOP_DEVICE_EVENT));
      await Promise.resolve();
      expect(apiFetch).not.toHaveBeenCalled();

      // The view is published: the app gives this document the description, then announces it.
      Object.defineProperty(window, '__AVIBE_DESKTOP_DEVICE__', { value: Object.freeze(computer), configurable: true });
      window.dispatchEvent(new Event(DESKTOP_DEVICE_EVENT));
      window.dispatchEvent(new Event(DESKTOP_DEVICE_EVENT));

      await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(1));
      expect(apiFetch).toHaveBeenCalledWith('/api/devices/self', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(computer),
      });
    });

    it('does not re-run its effect or call /api/version when auth context changes on Desktop', async () => {
      const fetchSpy = vi.spyOn(globalThis, 'fetch');
      const addEventSpy = vi.spyOn(window, 'addEventListener');
      // Unsent desktop description (no installation_id yet): would re-trigger if auth changes re-ran the effect.
      const { installation_id: _omitted, ...incompleteDesktop } = computer;
      Object.defineProperty(window, '__AVIBE_DESKTOP_DEVICE__', {
        value: Object.freeze(incompleteDesktop),
        configurable: true,
      });

      const { rerender } = render(
        <InstanceAuthorizationContext.Provider value={provisionalAuth}>
          <NativeDeviceReporter />
        </InstanceAuthorizationContext.Provider>,
      );
      await Promise.resolve();

      const listenerTypesAfterMount = addEventSpy.mock.calls.map(([type]) => type);
      expect(listenerTypesAfterMount).toContain(DESKTOP_DEVICE_EVENT);
      expect(listenerTypesAfterMount).not.toContain('beforeunload');
      expect(listenerTypesAfterMount).not.toContain('avibe.remote-auth-required');
      expect(listenerTypesAfterMount).not.toContain('avibe.remote-auth-state');
      expect(listenerTypesAfterMount).not.toContain('instance.address-retired');
      expect(listenerTypesAfterMount).not.toContain('storage');

      // Flipping auth context does not re-attach listeners or make any calls.
      addEventSpy.mockClear();
      rerender(
        <InstanceAuthorizationContext.Provider value={signedInAuth}>
          <NativeDeviceReporter />
        </InstanceAuthorizationContext.Provider>,
      );
      await Promise.resolve();

      expect(addEventSpy).not.toHaveBeenCalled();
      expect(apiFetch).not.toHaveBeenCalled();
      expect(fetchSpy).not.toHaveBeenCalled();
      expect(window.avibeDevice).toBeUndefined();
    });
  });

  describe('off-build inertness on browser and off-iOS shells', () => {
    it('adds no v1 listeners, makes no /api/version call, and exposes no window.avibeDevice in a browser', async () => {
      const fetchSpy = vi.spyOn(globalThis, 'fetch');
      const addEventSpy = vi.spyOn(window, 'addEventListener');

      const { rerender } = render(
        <InstanceAuthorizationContext.Provider value={signedInAuth}>
          <NativeDeviceReporter />
        </InstanceAuthorizationContext.Provider>,
      );
      await Promise.resolve();

      const addedTypes = addEventSpy.mock.calls.map(([type]) => type);
      expect(addedTypes).toContain(DESKTOP_DEVICE_EVENT);
      expect(addedTypes).not.toContain('beforeunload');
      expect(addedTypes).not.toContain('avibe.remote-auth-required');
      expect(addedTypes).not.toContain('avibe.remote-auth-state');
      expect(addedTypes).not.toContain('storage');

      addEventSpy.mockClear();
      rerender(
        <InstanceAuthorizationContext.Provider value={signedOutAuth}>
          <NativeDeviceReporter />
        </InstanceAuthorizationContext.Provider>,
      );
      await Promise.resolve();

      expect(addEventSpy).not.toHaveBeenCalled();
      expect(apiFetch).not.toHaveBeenCalled();
      expect(fetchSpy).not.toHaveBeenCalled();
      expect(window.avibeDevice).toBeUndefined();
    });

    it('runs the exact released flow on an off-iOS shell (no deviceLink capability) only on positive legacy probe', async () => {
      const fetchSpy = vi.spyOn(globalThis, 'fetch');
      const addEventSpy = vi.spyOn(window, 'addEventListener');
      const call = vi.fn(async (method: string) => {
        if (method === 'device.describe') return { ...iphone, health_binding_ticket: 't'.repeat(43) };
        throw new Error(`unexpected ${method}`);
      });
      apiFetch.mockImplementation(async (url: string) => {
        if (url === '/api/version') return new Response(JSON.stringify({ current: '3.2.10' }));
        if (url === '/api/devices/self') return new Response('{"ok":true}');
        throw new Error(`unexpected ${url}`);
      });
      installIosShell(call, { device: 1, health: 2, systemSchedule: 1 });

      const { rerender } = render(
        <InstanceAuthorizationContext.Provider value={provisionalAuth}>
          <NativeDeviceReporter />
        </InstanceAuthorizationContext.Provider>,
      );

      await waitFor(() => expect(apiFetch.mock.calls.filter(([u]) => u === '/api/devices/self')).toHaveLength(1));
      expect(apiFetch.mock.calls.filter(([u]) => u === '/api/version')).toHaveLength(1);
      expect(call).toHaveBeenCalledTimes(1);
      expect(call).toHaveBeenCalledWith('device.describe', { health_binding: true });
      expect(apiFetch).toHaveBeenCalledWith('/api/devices/self', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...iphone, health_binding_ticket: 't'.repeat(43) }),
      });
      expect(fetchSpy).not.toHaveBeenCalled();
      expect(window.avibeDevice).toBeUndefined();
      expect(addEventSpy.mock.calls.map(([type]) => type)).not.toContain('beforeunload');

      // Auth context updates do not re-run the released effect or re-probe /api/version.
      addEventSpy.mockClear();
      rerender(
        <InstanceAuthorizationContext.Provider value={signedInAuth}>
          <NativeDeviceReporter />
        </InstanceAuthorizationContext.Provider>,
      );
      await Promise.resolve();
      expect(addEventSpy).not.toHaveBeenCalled();
      expect(apiFetch.mock.calls.filter(([u]) => u === '/api/devices/self')).toHaveLength(1);
      expect(apiFetch.mock.calls.filter(([u]) => u === '/api/version')).toHaveLength(1);
      expect(call).toHaveBeenCalledTimes(1);
    });

    it('sends only the ordinary ticketless description on an off-iOS shell against a switched (v1) instance', async () => {
      const call = vi.fn(async (method: string) => {
        if (method === 'device.describe') return { ...iphone, health_binding_ticket: 't'.repeat(43) };
        throw new Error(`unexpected ${method}`);
      });
      apiFetch.mockImplementation(async (url: string) => {
        if (url === '/api/version') return new Response(JSON.stringify({ current: '3.2.11', device_channel: 1 }));
        if (url === '/api/devices/self') return new Response('{"ok":true}');
        throw new Error(`unexpected ${url}`);
      });
      installIosShell(call, { device: 1, health: 2, systemSchedule: 1 });

      render(
        <InstanceAuthorizationContext.Provider value={signedInAuth}>
          <NativeDeviceReporter />
        </InstanceAuthorizationContext.Provider>,
      );

      await waitFor(() => expect(apiFetch.mock.calls.filter(([u]) => u === '/api/devices/self')).toHaveLength(1));
      expect(call).toHaveBeenCalledTimes(1);
      expect(call).toHaveBeenCalledWith('device.describe', {});
      expect(call).not.toHaveBeenCalledWith('device.describe', { health_binding: true });
      expect(apiFetch).toHaveBeenCalledWith('/api/devices/self', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(iphone),
      });
      expect(window.avibeDevice).toBeUndefined();
    });

    it.each([
      ['device_channel: 0', () => new Response(JSON.stringify({ current: '3.2.11', device_channel: 0 }))],
      ['503 indeterminate', () => new Response('{"error":"down"}', { status: 503 })],
    ])('stays inert (no health_binding ticket, no self report) on an off-iOS shell when /api/version is %s', async (_label, makeVersion) => {
      const call = vi.fn(async (method: string) => {
        if (method === 'device.describe') return { ...iphone, health_binding_ticket: 't'.repeat(43) };
        throw new Error(`unexpected ${method}`);
      });
      let versionReady = false;
      apiFetch.mockImplementation(async (url: string) => {
        if (url === '/api/version') {
          return versionReady
            ? new Response(JSON.stringify({ current: '3.2.11', device_channel: 1 }))
            : makeVersion();
        }
        if (url === '/api/devices/self') return new Response('{"ok":true}');
        throw new Error(`unexpected ${url}`);
      });
      installIosShell(call, { device: 1, health: 2, systemSchedule: 1 });

      render(
        <InstanceAuthorizationContext.Provider value={signedInAuth}>
          <NativeDeviceReporter />
        </InstanceAuthorizationContext.Provider>,
      );

      await waitFor(() => expect(apiFetch.mock.calls.filter(([u]) => u === '/api/version')).toHaveLength(1));
      await Promise.resolve();
      expect(call).not.toHaveBeenCalled();
      expect(apiFetch.mock.calls.filter(([u]) => u === '/api/devices/self')).toHaveLength(0);

      // Once the instance becomes ready (v1) and the page reactivates, it sends only the ticketless description.
      vi.spyOn(document, 'hasFocus').mockReturnValue(true);
      versionReady = true;
      Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true });
      document.dispatchEvent(new Event('visibilitychange'));
      Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
      document.dispatchEvent(new Event('visibilitychange'));

      await waitFor(() => expect(apiFetch.mock.calls.filter(([u]) => u === '/api/devices/self')).toHaveLength(1));
      expect(call).toHaveBeenCalledWith('device.describe', {});
      expect(call).not.toHaveBeenCalledWith('device.describe', { health_binding: true });
      expect(JSON.parse(String(apiFetch.mock.calls.find(([u]) => u === '/api/devices/self')?.[1]?.body))).toEqual(iphone);
    });
  });

  describe('v1-capable iOS shell', () => {
    it('waits until settled remote session, pins v1 across remounts without re-probing, and cleans up window.avibeDevice', async () => {
      const call = vi.fn(async (method: string) => {
        if (method === 'device.describe') return iphone;
        if (method === 'device.linkChallenge') return { state: 'linked', device_id: 'dev_1' };
        throw new Error(`unexpected ${method}`);
      });
      installIosShell(call, { device: 1, deviceLink: 1, deviceHealthApproval: 1 });
      apiFetch.mockImplementation(async (url: string) => {
        if (url === '/api/version') return new Response(JSON.stringify({ current: '3.2.11', device_channel: 1 }));
        if (url === '/api/devices/self') return new Response('{"ok":true}');
        throw new Error(`unexpected ${url}`);
      });

      // Provisional cold-start replay: makes no v1 calls yet.
      const { rerender, unmount } = render(
        <InstanceAuthorizationContext.Provider value={provisionalAuth}>
          <NativeDeviceReporter />
        </InstanceAuthorizationContext.Provider>,
      );
      await Promise.resolve();
      expect(apiFetch).not.toHaveBeenCalled();
      expect(call).not.toHaveBeenCalled();
      expect(window.avibeDevice).toBeUndefined();

      // Settled signed-in remote session: probes /api/version, reports without health_binding, links, exposes avibeDevice.
      rerender(
        <InstanceAuthorizationContext.Provider value={signedInAuth}>
          <NativeDeviceReporter />
        </InstanceAuthorizationContext.Provider>,
      );
      await waitFor(() => expect(call).toHaveBeenCalledWith('device.linkChallenge', {}));
      expect(call).toHaveBeenCalledWith('device.describe', {});
      expect(window.avibeDevice).toBeDefined();
      expect(apiFetch.mock.calls.filter(([u]) => u === '/api/version')).toHaveLength(1);

      // Simulate AppShell branch remount (setupShell -> Workbench): removes then restores avibeDevice without re-probing.
      unmount();
      expect(window.avibeDevice).toBeUndefined();

      const second = render(
        <InstanceAuthorizationContext.Provider value={signedInAuth}>
          <NativeDeviceReporter />
        </InstanceAuthorizationContext.Provider>,
      );
      await Promise.resolve();
      expect(window.avibeDevice).toBeDefined();
      expect(apiFetch.mock.calls.filter(([u]) => u === '/api/version')).toHaveLength(1);

      // Changing readerPrincipal resets the previous account's attempt state and starts fresh for the new account.
      second.rerender(
        <InstanceAuthorizationContext.Provider value={{ ...signedInAuth, readerPrincipal: 'remote:sub_2' }}>
          <NativeDeviceReporter />
        </InstanceAuthorizationContext.Provider>,
      );
      await waitFor(() => expect(call.mock.calls.filter(([m]) => m === 'device.linkChallenge')).toHaveLength(2));
      expect(apiFetch.mock.calls.filter(([u]) => u === '/api/version')).toHaveLength(1);
      expect(window.avibeDevice).toBeDefined();

      // Signing out removes window.avibeDevice immediately.
      second.rerender(
        <InstanceAuthorizationContext.Provider value={signedOutAuth}>
          <NativeDeviceReporter />
        </InstanceAuthorizationContext.Provider>,
      );
      expect(window.avibeDevice).toBeUndefined();
    });
  });
});
