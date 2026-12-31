// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { afterEach, expect, it, vi } from 'vitest';

import { desktopEn as en, desktopZh as zh } from '../i18n/desktop';
import { pageErrorKey, passkeySignInErrorKey, providerErrorKey } from '../sign-in/errors';
import type { DesktopClientState } from './bridge';
import { DesktopSignIn } from './DesktopSignIn';

const signedOut: DesktopClientState = {
  version: 1,
  revision: 1,
  generation: 1,
  account: { status: 'signed_out', identity: null, email: null, gate: null, methods: [] },
  connection: { status: 'local', committed: { kind: 'local', name: 'Studio', instance_id: null }, pending: null },
  enrollment: { status: 'unpaired', instance_id: null, error_code: null },
  catalog: { status: 'idle', instances: [] },
  local: { name: 'Studio', remote_access: 'off' },
  desktop: { version: '3.2.7', update: { phase: 'idle', latest: null, channel: 'stable', skippedVersion: null, interactive: false } },
  consent: null,
  remote_auxiliary: 'local',
  instance_update: null,
};

afterEach(() => cleanup());

// ui/design: desktop/sign-in/start. Max, 2026-11-20 10:13/10:14.
it.each([['en', en], ['zh', zh]] as const)(
  'AUTH-SETUP-182 the first page is the iPhone Welcome with the Desktop subtitle and no registration note (%s)',
  async (lng, copy) => {
    const i18n = createInstance();
    await i18n.init({ lng, resources: { [lng]: { translation: copy } } });
    const view = render(
      <I18nextProvider i18n={i18n}>
        <DesktopSignIn
          state={signedOut}
          send={vi.fn(async () => null)}
          onLocal={() => undefined}
          onDifferentAccount={() => undefined}
          onOpenSecurity={() => undefined}
          renderEnroll={() => null}
        />
      </I18nextProvider>,
    );
    const page = view.container.querySelector('[data-account-login]')!;
    const welcome = copy.mobileApp.welcome;
    // The App's hero and title stay; Desktop omits the iOS footer.
    expect(screen.getByAltText(welcome.mascotAlt)).toBeTruthy();
    expect(screen.getByText(welcome.greeting)).toBeTruthy();
    expect(screen.getByRole('heading').textContent).toBe(`${welcome.titleLine1}${welcome.titleLine2}`);
    expect(page.textContent).not.toContain(welcome.footerLine1);
    expect(page.textContent).not.toContain(welcome.footerLine2);
    // The Desktop's own subtitle, not the App's.
    expect(page.textContent).toContain(copy.desktopAccount.welcomeSubtitle);
    expect(page.textContent).not.toContain(welcome.bodyLine1);
    // No brand row; "continue on this computer" stays.
    expect(page.textContent).not.toContain(copy.mobileApp.brand.agentOs);
    expect(screen.getByRole('button', { name: copy.desktopAccount.continueLocal })).toBeTruthy();
    expect(screen.getByRole('button', { name: copy.mobileApp.welcome.continueWithEmail })).toBeTruthy();
  },
);

// Max, 2026-11-20 10:53: a later step's own way back reads "Previous step", apart from the header's
// "Back to Workbench"; the iPhone keeps its "Back".
it.each([['en', en], ['zh', zh]] as const)('AUTH-SETUP-182 a later step goes back with "Previous step" (%s)', async (lng, copy) => {
  const i18n = createInstance();
  await i18n.init({ lng, resources: { [lng]: { translation: copy } } });
  render(
    <I18nextProvider i18n={i18n}>
      <DesktopSignIn
        state={signedOut}
        send={vi.fn(async () => null)}
        onLocal={() => undefined}
        onDifferentAccount={() => undefined}
        onOpenSecurity={() => undefined}
        renderEnroll={() => null}
      />
    </I18nextProvider>,
  );
  fireEvent.click(screen.getByRole('button', { name: copy.mobileApp.welcome.continueWithEmail }));
  expect(screen.getByLabelText(copy.mobileApp.email.label)).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: copy.desktopAccount.previousStep }));
  expect(screen.getByRole('button', { name: copy.mobileApp.welcome.continueWithEmail })).toBeTruthy();
  expect(screen.queryByRole('button', { name: copy.common.back })).toBeNull();
});

// The browser's last page after a provider sign-in speaks this page's language (Codex, #4034).
it.each([['en', en], ['zh', zh]] as const)('AUTH-SETUP-183 a provider sign-in names this page\'s language (%s)', async (lng, copy) => {
  const i18n = createInstance();
  await i18n.init({ lng, resources: { [lng]: { translation: copy } } });
  const send = vi.fn(async () => null);
  render(
    <I18nextProvider i18n={i18n}>
      <DesktopSignIn
        state={signedOut}
        send={send}
        methods={{ providers: ['google', 'github', 'apple'], passkey: false }}
        onLocal={() => undefined}
        onDifferentAccount={() => undefined}
        onOpenSecurity={() => undefined}
        renderEnroll={() => null}
      />
    </I18nextProvider>,
  );
  fireEvent.click(screen.getByRole('button', { name: copy.mobileApp.welcome.continueWithGitHub }));
  expect(send).toHaveBeenCalledWith({ type: 'sign_in_with_provider', provider: 'github', locale: lng });
});

for (const [code, key] of [
  ['provider_account_conflict', 'accountConflict'],
  ['provider_server_error', 'serverError'],
  ['provider_denied', 'denied'],
  ['provider_timeout', 'timedOut'],
  ['provider_failed', 'failed'],
] as const) {
  it.each([['en', en], ['zh', zh]] as const)(`AUTH-SETUP-183 ${code} explains the failure and leaves retry and email available (%s)`, async (lng, copy) => {
    const i18n = createInstance();
    await i18n.init({ lng, resources: { [lng]: { translation: copy } } });
    const send = vi.fn(async () => ({ version: 1 as const, request_id: 'fixture', ok: false, state: signedOut, error: { code } }));
    render(
      <I18nextProvider i18n={i18n}>
        <DesktopSignIn state={signedOut} send={send}
          methods={{ providers: ['google', 'github', 'apple'], passkey: false }}
          onLocal={() => undefined} onDifferentAccount={() => undefined}
          onOpenSecurity={() => undefined} renderEnroll={() => null} />
      </I18nextProvider>,
    );
    fireEvent.click(screen.getByRole('button', { name: copy.mobileApp.welcome.continueWithGitHub }));
    expect((await screen.findByRole('alert')).textContent).toBe(copy.desktopBootstrap.providerError[key]);
    expect((screen.getByRole('button', { name: copy.mobileApp.welcome.continueWithGitHub }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole('button', { name: copy.mobileApp.welcome.continueWithEmail }) as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByText(copy.signIn.provider.continueInBrowser)).toBeNull();
  });
}

it.each([['en', en], ['zh', zh]] as const)(
  'credentials_unavailable during sign-in says this computer cannot read or save sign-in data, not a network error (%s)',
  async (lng, copy) => {
    const i18n = createInstance();
    await i18n.init({ lng, resources: { [lng]: { translation: copy } } });
    const send = vi.fn(async (action: { type: string }) => action.type === 'refresh_sign_in_methods'
      ? null
      : ({ version: 1 as const, request_id: 'fixture', ok: false as const, state: signedOut, error: { code: 'credentials_unavailable' } }));
    render(
      <I18nextProvider i18n={i18n}>
        <DesktopSignIn
          state={signedOut}
          send={send}
          methods={{ providers: ['google', 'github', 'apple'], passkey: true }}
          onLocal={() => undefined}
          onDifferentAccount={() => undefined}
          onOpenSecurity={() => undefined}
          renderEnroll={() => null}
        />
      </I18nextProvider>,
    );
    // Provider sign-in refused with credentials_unavailable
    fireEvent.click(screen.getByRole('button', { name: copy.mobileApp.welcome.continueWithGitHub }));
    expect((await screen.findByRole('alert')).textContent).toBe(copy.desktopAccount.errors.credentialsSignInBlocked);
    expect(screen.queryByText(copy.mobileApp.errors.network)).toBeNull();

    // Email code request refused with credentials_unavailable
    fireEvent.click(screen.getByRole('button', { name: copy.mobileApp.welcome.continueWithEmail }));
    fireEvent.change(screen.getByLabelText(copy.mobileApp.email.label), { target: { value: 'max@example.test' } });
    fireEvent.click(screen.getByRole('button', { name: copy.mobileApp.email.send }));
    expect((await screen.findByRole('alert')).textContent).toBe(copy.desktopAccount.errors.credentialsSignInBlocked);
    expect(screen.queryByText(copy.mobileApp.errors.network)).toBeNull();
  },
);

it('shared sign-in error mapping never returns a desktopAccount key for mobile or unspecified platforms', () => {
  const err = { code: 'credentials_unavailable', message: 'unavailable' } as const;
  for (const platform of ['ios', 'android', undefined] as const) {
    expect(pageErrorKey(err, 'request', platform)).not.toMatch(/^desktopAccount\./);
    expect(providerErrorKey(err, 'github', platform)).not.toMatch(/^desktopAccount\./);
    expect(passkeySignInErrorKey(err, platform)).not.toMatch(/^desktopAccount\./);
  }
  expect(pageErrorKey(err, 'request', 'desktop')).toBe('desktopAccount.errors.credentialsSignInBlocked');
  expect(providerErrorKey(err, 'github', 'desktop')).toBe('desktopAccount.errors.credentialsSignInBlocked');
  expect(passkeySignInErrorKey(err, 'desktop')).toBe('desktopAccount.errors.credentialsSignInBlocked');
});
