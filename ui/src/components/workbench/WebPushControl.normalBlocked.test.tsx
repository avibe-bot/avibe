/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { WebPushControl } from './WebPushControl';
import { normalBlockedKey } from './webPushNormalBlocked';

const { api, lang, push, toast } = vi.hoisted(() => ({
  lang: { current: 'en' as 'en' | 'zh' },
  api: {
    getWebPushVapidPublicKey: vi.fn(),
    sendWebPushTest: vi.fn(),
  },
  push: {
    disableWebPush: vi.fn(),
    enableWebPush: vi.fn(),
    getExistingWebPushSubscription: vi.fn(),
    reconcileWebPush: vi.fn(),
  },
  toast: { showToast: vi.fn() },
}));

const catalogs = { en, zh } as Record<string, unknown>;

function lookup(key: string): string {
  let node: unknown = catalogs[lang.current];
  for (const part of key.split('.')) {
    node = (node as Record<string, unknown> | undefined)?.[part];
  }
  if (typeof node !== 'string') throw new Error(`missing copy: ${key}`);
  return node;
}

vi.mock('@/context/ApiContext', () => ({ useApi: () => api }));
vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities: { can_read_instance: true } }),
}));
vi.mock('@/context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: lookup }) }));
vi.mock('@/lib/webPush', () => push);
vi.mock('@/lib/native', () => ({
  hasNativeCapability: () => false,
  isAndroidNativeShell: () => false,
  nativePushStatus: vi.fn(),
}));

const support = { supported: true as const, standalone: false, requiresStandalone: false };

const TOKENS = [
  'authorization_refresh_required',
  'revision_unavailable',
  'revoked',
  'config_unavailable',
  'organization',
  'personal',
  'unknown',
  'disposition',
  'policy',
  '策略',
  '授权',
  'authorization',
];

// Every (policy, disposition) the server can report with authorized false, and
// the clause each one gets.
const CASES: Array<[string | undefined, string | null | undefined, string]> = [
  ['unknown', 'authorization_refresh_required', 'signIn'],
  ['personal', 'authorization_refresh_required', 'signIn'],
  ['organization', 'authorization_refresh_required', 'signIn'],
  ['organization', 'revision_unavailable', 'later'],
  ['personal', 'revoked', 'signIn'],
  ['organization', 'revoked', 'signIn'],
  ['personal', 'config_unavailable', 'later'],
  ['organization', 'config_unavailable', 'later'],
  // Never reported today, but never shown as a token either.
  ['unknown', 'revoked', 'signIn'],
  ['personal', 'something_new', 'other'],
  ['organization', null, 'other'],
  [undefined, undefined, 'other'],
];

async function runTest(normalDelivery?: Record<string, unknown>) {
  api.sendWebPushTest.mockResolvedValue({ ok: true, normal_delivery: normalDelivery });
  render(<WebPushControl />);
  fireEvent.click(await screen.findByText(lookup('workbench.inbox.notifications.test')));
  await waitFor(() => expect(toast.showToast).toHaveBeenCalledOnce());
  return toast.showToast.mock.calls[0] as [string, string];
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.stubGlobal('Notification', { permission: 'granted' });
  push.reconcileWebPush.mockResolvedValue({ support, status: 'enabled' });
  push.getExistingWebPushSubscription.mockResolvedValue({ endpoint: 'https://push.example/e' });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  lang.current = 'en';
});

describe('WebPushControl test toast when normal notifications would be skipped', () => {
  for (const language of ['en', 'zh'] as const) {
    for (const [policy, disposition, key] of CASES) {
      it(`${language}: ${policy}/${String(disposition)} says ${key} and no raw token`, async () => {
        lang.current = language;
        const [message, kind] = await runTest({ authorized: false, policy, disposition });
        const clause = lookup(`workbench.inbox.notifications.normalBlocked.${key}`);

        expect(kind).toBe('warning');
        expect(toast.showToast.mock.calls[0][2]).toBeUndefined();
        expect(toast.showToast.mock.calls[0][3]).toEqual({ durationMs: 6000 });
        expect(message).toBe(`${lookup('workbench.inbox.notifications.testSent')} — ${clause}`);
        for (const token of TOKENS) expect(message).not.toContain(token);
        expect(message).not.toContain('{{');
      });
    }
  }

  it('maps each disposition to its own clause key, and every catalog key is reachable', () => {
    const base = 'workbench.inbox.notifications.normalBlocked.';
    const reached = new Set(CASES.map(([, disposition]) => normalBlockedKey(disposition)));
    expect([...reached].sort()).toEqual(
      ['later', 'other', 'signIn'].map((key) => `${base}${key}`),
    );
    const blocked = (en as { workbench: { inbox: { notifications: { normalBlocked: object } } } })
      .workbench.inbox.notifications.normalBlocked;
    expect(Object.keys(blocked).sort()).toEqual(['later', 'other', 'signIn']);
  });

  it('keeps the success toast unchanged when normal notifications are authorized', async () => {
    const [message, kind] = await runTest({ authorized: true, policy: 'personal', disposition: null });
    expect(message).toBe(lookup('workbench.inbox.notifications.testSent'));
    expect(kind).toBe('success');
    expect(toast.showToast.mock.calls[0]).toHaveLength(2);
  });

  it('keeps the success toast unchanged when the server sent no evaluation', async () => {
    const [message, kind] = await runTest(undefined);
    expect(message).toBe(lookup('workbench.inbox.notifications.testSent'));
    expect(kind).toBe('success');
    expect(toast.showToast.mock.calls[0]).toHaveLength(2);
  });

  it('catalogs have the same keys and no leftover template', () => {
    const blocked = (c: unknown) =>
      (c as { workbench: { inbox: { notifications: { normalBlocked: Record<string, string> } } } })
        .workbench.inbox.notifications.normalBlocked;
    expect(Object.keys(blocked(zh)).sort()).toEqual(Object.keys(blocked(en)).sort());
    for (const catalog of [en, zh]) {
      for (const text of Object.values(blocked(catalog))) expect(text).not.toContain('{{');
    }
  });
});
