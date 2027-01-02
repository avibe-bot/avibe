/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { cloneElement, type ReactElement } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type {
  MobileBridgeError,
  MobileHealthStatus,
  MobileInstance,
  MobilePasswordSignInResult,
  MobileSessionState,
} from './bridge';

const mobile = vi.hoisted(() => ({
  platform: vi.fn<() => 'android' | 'ios'>(),
  canResume: vi.fn<() => boolean>(),
  resume: vi.fn<(id: string, email: string | null) => Promise<MobilePasswordSignInResult>>(),
  bootstrap: vi.fn<() => Promise<MobileSessionState>>(),
  dismiss: vi.fn<() => Promise<null>>(),
  logout: vi.fn<() => Promise<MobileSessionState>>(),
  openExternal: vi.fn(),
  openHealth: vi.fn<() => Promise<MobileHealthStatus>>(),
  openPage: vi.fn<(page: string) => Promise<{ completed: boolean }>>(),
  readHealthStatus: vi.fn<() => Promise<MobileHealthStatus>>(),
  refresh: vi.fn<() => Promise<MobileSessionState>>(),
  requestOtp: vi.fn(),
  returnToInstance: vi.fn<() => Promise<null>>(),
  selectInstance: vi.fn(),
  signInWithProvider: vi.fn<(provider: string) => Promise<MobileSessionState>>(),
  readProviders: vi.fn<() => Promise<{ providers?: ('google' | 'github' | 'apple')[]; passkey?: boolean }>>(),
  signInWithPassword: vi.fn<
    (email: string, password: string) => Promise<MobilePasswordSignInResult>
  >(),
  verifyOtp: vi.fn<(email: string, code: string, attemptId?: string) => Promise<MobileSessionState>>(),
  verifyPasskey: vi.fn<() => Promise<MobileSessionState>>(),
  verifySecondFactor: vi.fn<(method: string, code: string) => Promise<MobileSessionState>>(),
}));

vi.mock('./bridge', async (importOriginal) => ({
  // The real presentation markers (`#sheet`, `#sheet-instances`); the calls are mocked.
  ...(await importOriginal<typeof import('./bridge')>()),
  ACCOUNT_SECURITY_URL: 'https://avibe.bot/app/account/security',
  bootstrapMobileSession: mobile.bootstrap,
  mobilePlatform: mobile.platform,
  canResumeMobileSignIn: mobile.canResume,
  resumeMobileSignIn: mobile.resume,
  dismissMobileSheet: mobile.dismiss,
  logoutMobileSession: mobile.logout,
  openMobileExternal: mobile.openExternal,
  openMobileHealth: mobile.openHealth,
  openMobilePage: mobile.openPage,
  readMobileHealthStatus: mobile.readHealthStatus,
  refreshMobileSession: mobile.refresh,
  requestMobileOtp: mobile.requestOtp,
  returnToMobileInstance: mobile.returnToInstance,
  selectMobileInstance: mobile.selectInstance,
  signInMobileWithPassword: mobile.signInWithPassword,
  signInMobileWithProvider: mobile.signInWithProvider,
  readMobileProviders: mobile.readProviders,
  verifyMobileOtp: mobile.verifyOtp,
  verifyMobilePasskey: mobile.verifyPasskey,
  verifyMobileSecondFactor: mobile.verifySecondFactor,
  normalizeMobileBridgeError: (error: unknown): MobileBridgeError => {
    if (
      typeof error === 'object'
      && error !== null
      && typeof Reflect.get(error, 'code') === 'string'
      && typeof Reflect.get(error, 'message') === 'string'
    ) {
      const retryAfter = Reflect.get(error, 'retry_after_seconds');
      return {
        code: Reflect.get(error, 'code') as string,
        message: Reflect.get(error, 'message') as string,
        ...(typeof retryAfter === 'number' ? { retry_after_seconds: retryAfter } : {}),
      };
    }
    return { code: 'failed', message: 'failed' };
  },
}));

const appLicenses = vi.hoisted(() => ({ load: vi.fn() }));

vi.mock('./appLicenses', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./appLicenses')>()),
  loadAppLicenses: appLicenses.load,
}));

vi.mock('react-i18next', () => ({
  Trans: ({ i18nKey, components }: { i18nKey: string; components?: Record<string, ReactElement> }) => (
    <>
      <span>{i18nKey}</span>
      {components
        ? Object.entries(components).map(([name, element]) => cloneElement(element, { key: name }, `${i18nKey}.${name}`))
        : null}
    </>
  ),
  useTranslation: () => ({
    i18n: { language: 'en' },
    t: (key: string, options?: Record<string, unknown>) => {
      if (typeof options?.count === 'number') return `${key}:${options.count}`;
      if (typeof options?.name === 'string') return `${key}:${options.name}`;
      if (typeof options?.owner === 'string') return `${key}:${options.owner}`;
      return key;
    },
  }),
}));

import { MobileOnboarding } from './MobileOnboarding';

const signedIn = (): Extract<MobileSessionState, { status: 'signedIn' }> => ({
  status: 'signedIn',
  account: {
    id: 'account-1',
    email: 'alexander.with.a.very.long.address@example.com',
  },
  selected_instance_id: null,
  instances: [
    {
      id: 'owned',
      name: 'Personal Avibe',
      host: 'alex-app.avibe.bot',
      url: 'https://alex-app.avibe.bot',
      relationship: 'owner',
      owner_email: null,
      available: true,
    },
    {
      id: 'shared',
      name: 'Shared Research Avibe',
      host: 'research.example.com',
      url: 'https://research.example.com',
      relationship: 'shared',
      owner_email: 'owner@example.com',
      available: false,
    },
  ],
});

type SecondFactorState = Extract<MobileSessionState, { status: 'twoFactorRequired' }>;

const owed = (overrides: Partial<SecondFactorState> = {}): SecondFactorState => ({
  status: 'twoFactorRequired',
  email: 'alex@example.com',
  gate: 'challenge',
  methods: ['passkey', 'totp'],
  ...overrides,
});

const resetMobileMocks = () => {
  appLicenses.load.mockReset();
  appLicenses.load.mockResolvedValue(null);
  mobile.bootstrap.mockReset();
  mobile.platform.mockReset().mockReturnValue('ios');
  mobile.canResume.mockReset().mockReturnValue(false);
  mobile.resume.mockReset();
  mobile.dismiss.mockReset();
  mobile.dismiss.mockResolvedValue(null);
  mobile.logout.mockReset();
  mobile.openExternal.mockReset();
  mobile.openHealth.mockReset();
  mobile.openHealth.mockResolvedValue({
    available: false,
    connected: false,
    synced_instance_id: null,
    synced_instance_name: null,
    can_connect: false,
  });
  mobile.openPage.mockReset();
  mobile.openPage.mockResolvedValue({ completed: false });
  mobile.readHealthStatus.mockReset();
  mobile.readHealthStatus.mockResolvedValue({
    available: false,
    connected: false,
    synced_instance_id: null,
    synced_instance_name: null,
    can_connect: false,
  });
  mobile.refresh.mockReset();
  mobile.requestOtp.mockReset();
  mobile.returnToInstance.mockReset();
  mobile.selectInstance.mockReset();
  mobile.signInWithPassword.mockReset();
  mobile.signInWithProvider.mockReset();
  mobile.readProviders.mockReset();
  // Native answered without a list (none ever read): the row stays as the session left it.
  mobile.readProviders.mockResolvedValue({});
  mobile.signInWithProvider.mockRejectedValue({ code: 'provider_cancelled', message: 'cancelled' });
  mobile.verifyOtp.mockReset();
  mobile.verifyPasskey.mockReset();
  mobile.verifySecondFactor.mockReset();
  mobile.bootstrap.mockResolvedValue({ status: 'signedOut' });
  mobile.logout.mockResolvedValue({ status: 'signedOut' });
  mobile.refresh.mockResolvedValue(signedIn());
  mobile.requestOtp.mockResolvedValue({ cooldown_seconds: 0 });
  mobile.returnToInstance.mockResolvedValue(null);
  mobile.selectInstance.mockResolvedValue({ instance: signedIn().instances[0] });
  mobile.signInWithPassword.mockResolvedValue(signedIn());
  mobile.verifyOtp.mockResolvedValue(signedIn());
  mobile.verifyPasskey.mockResolvedValue(signedIn());
  mobile.verifySecondFactor.mockResolvedValue(signedIn());
};

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, reject, resolve };
};

const enabledInteractiveControls = (): HTMLElement[] => [
  ...document.querySelectorAll<HTMLElement>(
    'button:not(:disabled), input:not(:disabled):not([readonly]), select:not(:disabled), textarea:not(:disabled), a[href]',
  ),
];

const expectScreenLocked = () => {
  expect(enabledInteractiveControls().map((element) => (
    element.getAttribute('aria-label') ?? element.textContent?.trim() ?? element.tagName
  ))).toEqual([]);
};

type FailureOperation =
  | 'bootstrap'
  | 'accountEntry'
  | 'request'
  | 'resend'
  | 'verify'
  | 'password'
  | 'passwordCode'
  | 'passkey'
  | 'totp'
  | 'recovery'
  | 'setupDone'
  | 'refresh'
  | 'select'
  | 'logout';

const bridgeErrorCodes = [
  'network',
  'rate_limited',
  'invalid_email',
  'email_address_invalid',
  'invalid_or_expired',
  'invalid_credentials',
  'email_not_confirmed',
  'invalid',
  'passkey_cancelled',
  'passkey_unavailable',
  'busy',
  'stale_session',
  'inactive',
  'unavailable',
  'forbidden',
  'invalid_request',
  'signed_out',
  'unauthorized_instance',
  'instance_offline',
  'invalid_instance',
  'invalid_argument',
  'failed',
  'unexpected_provider_code',
] as const;

const expectedErrorKey = (
  operation: FailureOperation,
  code: typeof bridgeErrorCodes[number],
): string => {
  if (operation === 'select') {
    // An instance that did not open says so on its own row, by name.
    if (code === 'instance_offline') return 'mobileApp.sheet.openFailedOffline:Personal Avibe';
    if (code === 'unauthorized_instance') return 'mobileApp.sheet.openFailedGone:Personal Avibe';
    return 'mobileApp.sheet.openFailed:Personal Avibe';
  }
  if (operation === 'password') {
    if (code === 'invalid_credentials') return 'mobileApp.password.invalid';
    if (code === 'email_not_confirmed') return 'mobileApp.password.unconfirmed';
    if (code === 'rate_limited') return 'mobileApp.password.rateLimited';
    return 'mobileApp.errors.network';
  }
  if (
    (operation === 'request' || operation === 'resend' || operation === 'passwordCode')
    && (code === 'invalid_email' || code === 'email_address_invalid')
  ) {
    return 'mobileApp.email.invalid';
  }
  if (operation === 'verify' && code === 'invalid_or_expired') {
    return 'mobileApp.code.invalid';
  }
  if (operation === 'passkey' || operation === 'totp' || operation === 'recovery') {
    if (code === 'rate_limited') return 'mobileApp.twoFactor.rateLimited:1';
    if (
      operation === 'passkey'
      && (code === 'passkey_cancelled' || code === 'passkey_unavailable' || code === 'invalid')
    ) {
      return 'mobileApp.twoFactor.passkeyFailed';
    }
    if (code === 'invalid') {
      return operation === 'totp'
        ? 'mobileApp.twoFactor.codeInvalid'
        : 'mobileApp.twoFactor.recoveryInvalid';
    }
  }
  if (code === 'rate_limited') {
    return 'mobileApp.code.rateLimited';
  }
  return 'mobileApp.errors.network';
};

/** Sends the email code and returns its input. */
const reachCode = async (): Promise<HTMLInputElement> => {
  render(<MobileOnboarding />);
  fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
  fireEvent.change(screen.getByLabelText('mobileApp.email.label'), {
    target: { value: 'alex@example.com' },
  });
  fireEvent.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
  return await screen.findByLabelText('mobileApp.code.label') as HTMLInputElement;
};

/** Opens the password step for a valid email and returns its password field. */
const reachPassword = async (email = 'alex@example.com'): Promise<HTMLInputElement> => {
  render(<MobileOnboarding />);
  fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
  fireEvent.change(screen.getByLabelText('mobileApp.email.label'), {
    target: { value: email },
  });
  fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.entry' }));
  return await screen.findByLabelText('mobileApp.password.label') as HTMLInputElement;
};

/** Lets pending promise callbacks and re-renders run. */
const settle = () => new Promise((resolve) => {
  window.setTimeout(resolve, 20);
});

/** Opens the bundled account page the way native starts it. */
const openAccount = async (hash: '#account' | '#runtime-account') => {
  window.history.replaceState({}, '', `/${hash}`);
  mobile.bootstrap.mockResolvedValueOnce({
    ...signedIn(),
    selected_instance_id: 'owned',
  });
  render(<MobileOnboarding />);
  await screen.findByRole('heading', { name: 'mobileApp.account.title' });
};

/** Signs in with the email code into an account that owes the second factor. */
const reachSecondFactor = async (state: SecondFactorState = owed()) => {
  mobile.verifyOtp.mockResolvedValueOnce(state);
  render(<MobileOnboarding />);
  fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
  fireEvent.change(screen.getByLabelText('mobileApp.email.label'), {
    target: { value: 'alex@example.com' },
  });
  fireEvent.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
  fireEvent.change(await screen.findByLabelText('mobileApp.code.label'), {
    target: { value: '123456' },
  });
  await screen.findByRole('heading', {
    name: state.gate === 'enroll' ? 'mobileApp.twoFactor.setupTitle' : 'mobileApp.twoFactor.title',
  });
};

// Welcome's read of the sign-in list, and its foreground listener, start in an effect that runs
// after the row is drawn. A test that finds the row can resume before that effect under load, so
// its first read is not yet counted and a foreground event it sends is never heard. Wait for it.
const welcomeAsked = () => waitFor(() => expect(mobile.readProviders).toHaveBeenCalled());

beforeEach(() => {
  window.history.replaceState({}, '', '/');
  resetMobileMocks();
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('mobile onboarding', () => {
  it('AUTH-SETUP-148 completes email OTP discovery and authorized instance selection', async () => {
    render(<MobileOnboarding />);

    fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    fireEvent.change(screen.getByLabelText('mobileApp.email.label'), {
      target: { value: 'alex@example.com' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));

    const code = await screen.findByLabelText('mobileApp.code.label');
    fireEvent.change(code, { target: { value: '123456' } });

    const instance = await screen.findByRole('button', { name: /Personal Avibe/ });
    fireEvent.click(instance);
    await waitFor(() => expect(mobile.selectInstance).toHaveBeenCalledWith('owned'));

    expect(mobile.requestOtp).toHaveBeenCalledWith('alex@example.com');
    expect(mobile.verifyOtp).toHaveBeenCalledWith('alex@example.com', '123456');
  });

  it('AUTH-SETUP-149 keeps every bridge failure on its owning screen without reauthentication', async () => {
    const operations: FailureOperation[] = [
      'bootstrap',
      'accountEntry',
      'request',
      'resend',
      'verify',
      'password',
      'passwordCode',
      'passkey',
      'totp',
      'recovery',
      'setupDone',
      'refresh',
      'select',
      'logout',
    ];

    for (const operation of operations) {
      for (const code of bridgeErrorCodes) {
        cleanup();
        resetMobileMocks();
        window.history.replaceState({}, '', operation === 'accountEntry' ? '/#account' : '/');
        const error = {
          code,
          message: code,
          ...(code === 'rate_limited' ? { retry_after_seconds: 9 } : {}),
        };

        switch (operation) {
        case 'bootstrap':
        case 'accountEntry':
          mobile.bootstrap.mockRejectedValueOnce(error);
          render(<MobileOnboarding />);
          break;
        case 'request':
          mobile.requestOtp.mockRejectedValueOnce(error);
          render(<MobileOnboarding />);
          fireEvent.click(await screen.findByRole('button', {
            name: 'mobileApp.welcome.continueWithEmail',
          }));
          fireEvent.change(screen.getByLabelText('mobileApp.email.label'), {
            target: { value: 'alex@example.com' },
          });
          fireEvent.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
          break;
        case 'resend':
          mobile.requestOtp
            .mockResolvedValueOnce({ cooldown_seconds: 0 })
            .mockRejectedValueOnce(error);
          render(<MobileOnboarding />);
          fireEvent.click(await screen.findByRole('button', {
            name: 'mobileApp.welcome.continueWithEmail',
          }));
          fireEvent.change(screen.getByLabelText('mobileApp.email.label'), {
            target: { value: 'alex@example.com' },
          });
          fireEvent.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
          fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.code.resend' }));
          break;
        case 'verify':
          mobile.verifyOtp.mockRejectedValueOnce(error);
          render(<MobileOnboarding />);
          fireEvent.click(await screen.findByRole('button', {
            name: 'mobileApp.welcome.continueWithEmail',
          }));
          fireEvent.change(screen.getByLabelText('mobileApp.email.label'), {
            target: { value: 'alex@example.com' },
          });
          fireEvent.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
          fireEvent.change(await screen.findByLabelText('mobileApp.code.label'), {
            target: { value: '123456' },
          });
          break;
        case 'password':
          mobile.signInWithPassword.mockRejectedValueOnce(error);
          fireEvent.change(await reachPassword(), { target: { value: 'correct-horse' } });
          fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.signIn' }));
          break;
        case 'passwordCode':
          // "Use an email code instead" appears for the errors a code fixes.
          mobile.signInWithPassword.mockRejectedValueOnce({
            code: 'invalid_credentials',
            message: 'wrong',
          });
          mobile.requestOtp.mockRejectedValueOnce(error);
          fireEvent.change(await reachPassword(), { target: { value: 'correct-horse' } });
          fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.signIn' }));
          fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.password.useCode' }));
          break;
        case 'passkey':
          mobile.bootstrap.mockResolvedValueOnce(owed());
          mobile.verifyPasskey.mockRejectedValueOnce(error);
          render(<MobileOnboarding />);
          fireEvent.click(await screen.findByRole('button', {
            name: 'mobileApp.twoFactor.usePasskey',
          }));
          break;
        case 'totp':
        case 'recovery':
          mobile.bootstrap.mockResolvedValueOnce(owed({ methods: ['totp'] }));
          mobile.verifySecondFactor.mockRejectedValueOnce(error);
          render(<MobileOnboarding />);
          if (operation === 'recovery') {
            fireEvent.click(await screen.findByRole('button', {
              name: 'mobileApp.twoFactor.useRecovery',
            }));
            fireEvent.change(screen.getByLabelText('mobileApp.twoFactor.recoveryLabel'), {
              target: { value: 'k7m2p-9xq4r' },
            });
            fireEvent.click(screen.getByRole('button', { name: 'mobileApp.twoFactor.verify' }));
          } else {
            fireEvent.change(await screen.findByLabelText('mobileApp.twoFactor.totpLabel'), {
              target: { value: '287082' },
            });
          }
          break;
        case 'setupDone':
          mobile.bootstrap.mockResolvedValueOnce(owed({ gate: 'enroll', methods: [] }));
          mobile.refresh.mockRejectedValueOnce(error);
          render(<MobileOnboarding />);
          fireEvent.click(await screen.findByRole('button', {
            name: 'mobileApp.twoFactor.setupDone',
          }));
          break;
        case 'refresh':
          mobile.bootstrap.mockResolvedValueOnce(signedIn());
          mobile.refresh.mockRejectedValueOnce(error);
          render(<MobileOnboarding />);
          fireEvent.click(await screen.findByRole('button', {
            name: 'mobileApp.instances.refresh',
          }));
          break;
        case 'select':
          mobile.bootstrap.mockResolvedValueOnce(signedIn());
          mobile.selectInstance.mockRejectedValueOnce(error);
          render(<MobileOnboarding />);
          fireEvent.click(await screen.findByRole('button', { name: /Personal Avibe/ }));
          break;
        case 'logout':
          window.history.replaceState({}, '', '/#account');
          mobile.bootstrap.mockResolvedValueOnce({
            ...signedIn(),
            selected_instance_id: 'owned',
          });
          mobile.logout.mockRejectedValueOnce(error);
          render(<MobileOnboarding />);
          fireEvent.click(await screen.findByRole('button', {
            name: 'mobileApp.account.signOut',
          }));
          break;
        }

        if (operation === 'refresh') {
          // A failed refresh over a list keeps the list, under the sheet's banner that retries.
          expect(await screen.findByText('mobileApp.sheet.stale'), `${operation} ${code}`).toBeTruthy();
          expect(screen.getByRole('button', { name: /Shared Research Avibe/ })).toBeTruthy();
        } else {
          const alert = await screen.findByRole('alert');
          expect(alert.textContent, `${operation} ${code}`).toContain(
            expectedErrorKey(operation, code),
          );
        }
        expect(
          screen.queryByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }),
          `${operation} ${code}`,
        ).toBeNull();

        switch (operation) {
        case 'bootstrap':
        case 'accountEntry':
          expect(screen.getByRole('button', { name: 'common.retry' })).toBeTruthy();
          break;
        case 'request':
          expect(screen.getByLabelText('mobileApp.email.label')).toBeTruthy();
          break;
        case 'resend':
        case 'verify':
          expect(screen.getByLabelText('mobileApp.code.label')).toBeTruthy();
          break;
        case 'password':
        case 'passwordCode':
          expect(
            (screen.getByLabelText('mobileApp.password.label') as HTMLInputElement).value,
          ).toBe('correct-horse');
          expect(
            (screen.getByLabelText('mobileApp.email.label') as HTMLInputElement).value,
          ).toBe('alex@example.com');
          break;
        case 'passkey':
          expect(screen.getByRole('button', { name: 'mobileApp.twoFactor.usePasskey' })).toBeTruthy();
          break;
        case 'totp':
          expect(
            (screen.getByLabelText('mobileApp.twoFactor.totpLabel') as HTMLInputElement).value,
          ).toBe('287082');
          break;
        case 'recovery':
          expect(
            (screen.getByLabelText('mobileApp.twoFactor.recoveryLabel') as HTMLInputElement).value,
          ).toBe('k7m2p-9xq4r');
          break;
        case 'setupDone':
          expect(screen.getByRole('heading', {
            name: 'mobileApp.twoFactor.setupTitle',
          })).toBeTruthy();
          break;
        case 'refresh':
        case 'select':
          expect(screen.getByRole('heading', {
            name: 'mobileApp.instances.title',
          })).toBeTruthy();
          break;
        case 'logout':
          expect(screen.getByRole('heading', {
            name: 'mobileApp.account.title',
          })).toBeTruthy();
          break;
        }

        const expectedRequestCalls = operation === 'request' || operation === 'passwordCode'
          ? 1
          : operation === 'resend'
            ? 2
            : operation === 'verify'
              ? 1
              : 0;
        expect(mobile.requestOtp, `${operation} ${code}`).toHaveBeenCalledTimes(
          expectedRequestCalls,
        );
        expect(mobile.logout, `${operation} ${code}`).toHaveBeenCalledTimes(
          operation === 'logout' ? 1 : 0,
        );
        await Promise.resolve();
        expect(mobile.requestOtp, `${operation} ${code} late`).toHaveBeenCalledTimes(
          expectedRequestCalls,
        );
        expect(mobile.logout, `${operation} ${code} late`).toHaveBeenCalledTimes(
          operation === 'logout' ? 1 : 0,
        );
      }
    }
  }, 30_000);

  it('applies provider cooldowns to every provider-calling action', async () => {
    const actions = ['request', 'resend', 'verify'] as const;

    for (const action of actions) {
      for (const retryAfter of [9, undefined]) {
        cleanup();
        resetMobileMocks();
        const error = {
          code: 'rate_limited',
          message: 'slow down',
          ...(retryAfter === undefined ? {} : { retry_after_seconds: retryAfter }),
        };
        const expectedCooldown = retryAfter ?? 15;

        if (action === 'request') {
          mobile.requestOtp.mockRejectedValueOnce(error);
        } else if (action === 'resend') {
          mobile.requestOtp
            .mockResolvedValueOnce({ cooldown_seconds: 0 })
            .mockRejectedValueOnce(error);
        } else {
          mobile.requestOtp.mockResolvedValueOnce({ cooldown_seconds: 60 });
          mobile.verifyOtp.mockRejectedValueOnce(error);
        }

        render(<MobileOnboarding />);
        fireEvent.click(await screen.findByRole('button', {
          name: 'mobileApp.welcome.continueWithEmail',
        }));
        fireEvent.change(screen.getByLabelText('mobileApp.email.label'), {
          target: { value: 'alex@example.com' },
        });
        fireEvent.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));

        if (action === 'request') {
          const send = await screen.findByRole('button', {
            name: `mobileApp.email.sendIn:${expectedCooldown}`,
          });
          expect((send as HTMLButtonElement).disabled).toBe(true);
          fireEvent.click(send);
          expect(mobile.requestOtp).toHaveBeenCalledTimes(1);
          expect(mobile.verifyOtp).not.toHaveBeenCalled();
          continue;
        }

        const code = await screen.findByLabelText('mobileApp.code.label');
        if (action === 'resend') {
          fireEvent.click(screen.getByRole('button', { name: 'mobileApp.code.resend' }));
        } else {
          // The sixth digit starts the verification.
          fireEvent.change(code, { target: { value: '123456' } });
        }

        const verify = await screen.findByRole('button', {
          name: `mobileApp.email.sendIn:${expectedCooldown}`,
        });
        const resend = screen.getByRole('button', {
          name: `mobileApp.code.resendIn:${expectedCooldown}`,
        });
        expect((verify as HTMLButtonElement).disabled).toBe(true);
        expect((resend as HTMLButtonElement).disabled).toBe(true);

        fireEvent.click(verify);
        fireEvent.click(resend);
        // A code completed during the cooldown waits for the button.
        fireEvent.change(code, { target: { value: '65432' } });
        fireEvent.change(code, { target: { value: '654321' } });
        expect((code as HTMLInputElement).value).toBe('654321');
        expect(mobile.requestOtp).toHaveBeenCalledTimes(action === 'resend' ? 2 : 1);
        expect(mobile.verifyOtp).toHaveBeenCalledTimes(action === 'verify' ? 1 : 0);
      }
    }
  });

  it('keeps successful send cooldowns scoped to another send', async () => {
    mobile.requestOtp.mockResolvedValueOnce({ cooldown_seconds: 9 });
    mobile.verifyOtp.mockReturnValueOnce(deferred<MobileSessionState>().promise);

    render(<MobileOnboarding />);
    fireEvent.click(await screen.findByRole('button', {
      name: 'mobileApp.welcome.continueWithEmail',
    }));
    fireEvent.change(screen.getByLabelText('mobileApp.email.label'), {
      target: { value: 'alex@example.com' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));

    const code = await screen.findByLabelText('mobileApp.code.label');
    expect(
      (screen.getByRole('button', { name: 'mobileApp.code.verify' }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
    const resend = screen.getByRole('button', {
      name: 'mobileApp.code.resendIn:9',
    });
    expect((resend as HTMLButtonElement).disabled).toBe(true);

    // The send cooldown does not hold back a completed code.
    fireEvent.change(code, { target: { value: '123456' } });
    expect(screen.getByRole('button', { name: 'mobileApp.code.verifying' })).toBeTruthy();
    fireEvent.click(resend);
    expect(mobile.verifyOtp).toHaveBeenCalledWith('alex@example.com', '123456');
    expect(mobile.verifyOtp).toHaveBeenCalledTimes(1);
    expect(mobile.requestOtp).toHaveBeenCalledTimes(1);
  });

  it('retries bootstrap in place and never starts OTP after a discovery failure', async () => {
    mobile.bootstrap
      .mockRejectedValueOnce({ code: 'network', message: 'offline' })
      .mockResolvedValueOnce(signedIn());

    render(<MobileOnboarding />);
    fireEvent.click(await screen.findByRole('button', { name: 'common.retry' }));

    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
    expect(mobile.bootstrap).toHaveBeenCalledTimes(2);
    expect(mobile.requestOtp).not.toHaveBeenCalled();
    expect(mobile.logout).not.toHaveBeenCalled();
  });

  it.each(['local_state_unavailable', 'local_state_write_failed'])(
    'keeps %s on the existing recovery surface and retries discovery, not logout',
    async (code) => {
      mobile.bootstrap
        .mockRejectedValueOnce({ code, message: 'local records unavailable' })
        .mockRejectedValueOnce({ code, message: 'local records unavailable' })
        .mockResolvedValueOnce(signedIn());
      render(<MobileOnboarding />);
      expect(await screen.findByText('mobileApp.errors.localRecords')).toBeTruthy();
      expect(screen.queryByText('mobileApp.errors.network')).toBeNull();
      fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
      await waitFor(() => expect(mobile.bootstrap).toHaveBeenCalledTimes(2));
      expect(await screen.findByText('mobileApp.errors.localRecords')).toBeTruthy();
      fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
      expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
      expect(screen.queryByText('mobileApp.errors.localRecords')).toBeNull();
      expect(mobile.logout).not.toHaveBeenCalled();
      expect(mobile.requestOtp).not.toHaveBeenCalled();
    },
  );

  it('enters Welcome only from an explicit signed-out result', async () => {
    render(<MobileOnboarding />);
    expect(await screen.findByRole('button', {
      name: 'mobileApp.welcome.continueWithEmail',
    })).toBeTruthy();
    cleanup();

    resetMobileMocks();
    mobile.bootstrap.mockResolvedValueOnce(signedIn());
    mobile.refresh.mockResolvedValueOnce({ status: 'signedOut' });
    render(<MobileOnboarding />);
    fireEvent.click(await screen.findByRole('button', {
      name: 'mobileApp.instances.refresh',
    }));
    expect(await screen.findByRole('button', {
      name: 'mobileApp.welcome.continueWithEmail',
    })).toBeTruthy();
    cleanup();

    resetMobileMocks();
    window.history.replaceState({}, '', '/#account');
    mobile.bootstrap.mockResolvedValueOnce(signedIn());
    render(<MobileOnboarding />);
    fireEvent.click(await screen.findByRole('button', {
      name: 'mobileApp.account.signOut',
    }));
    expect(await screen.findByRole('button', {
      name: 'mobileApp.welcome.continueWithEmail',
    })).toBeTruthy();
    cleanup();

    resetMobileMocks();
    window.history.replaceState({}, '', '/');
    mobile.verifyOtp.mockResolvedValueOnce({ status: 'signedOut' });
    render(<MobileOnboarding />);
    fireEvent.click(await screen.findByRole('button', {
      name: 'mobileApp.welcome.continueWithEmail',
    }));
    fireEvent.change(screen.getByLabelText('mobileApp.email.label'), {
      target: { value: 'alex@example.com' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
    fireEvent.change(await screen.findByLabelText('mobileApp.code.label'), {
      target: { value: '123456' },
    });

    expect((await screen.findByRole('alert')).textContent).toContain(
      'mobileApp.errors.network',
    );
    expect(screen.getByLabelText('mobileApp.code.label')).toBeTruthy();
    expect(screen.queryByRole('button', {
      name: 'mobileApp.welcome.continueWithEmail',
    })).toBeNull();
  });

  it('owns one fixed viewport that scrolls every bundled screen inside the document lock', async () => {
    render(<MobileOnboarding />);

    const viewport = await screen.findByRole('main');
    expect(viewport.className).toContain('h-dvh');
    expect(viewport.className).toContain('overflow-y-auto');
    expect(viewport.className).not.toContain('min-h-[100dvh]');

    const content = viewport.firstElementChild as HTMLElement | null;
    expect(content).not.toBeNull();
    expect(content?.className).toContain('min-h-full');
    expect(content?.className).toContain('shrink-0');
    expect(content?.className).toContain('env(safe-area-inset-top)');
    expect(content?.className).toContain('env(safe-area-inset-bottom)');
  });

  it('uses one OTP input, normalizes paste, and prevents duplicate sends', async () => {
    const user = userEvent.setup();
    mobile.verifyOtp.mockReturnValueOnce(deferred<MobileSessionState>().promise);
    let finishSend: ((value: { cooldown_seconds: number }) => void) | undefined;
    mobile.requestOtp.mockReturnValueOnce(
      new Promise((resolve) => {
        finishSend = resolve;
      }),
    );

    render(<MobileOnboarding />);
    await user.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    await user.type(screen.getByLabelText('mobileApp.email.label'), 'alex@example.com');

    const send = screen.getByRole('button', { name: 'mobileApp.email.send' });
    await user.click(send);
    fireEvent.click(send);
    expect(mobile.requestOtp).toHaveBeenCalledTimes(1);
    expect((send as HTMLButtonElement).disabled).toBe(true);

    finishSend?.({ cooldown_seconds: 0 });
    const code = await screen.findByLabelText('mobileApp.code.label');
    fireEvent.focus(code);
    expect(code.parentElement?.className).not.toContain('focus-within:ring');
    fireEvent.change(code, { target: { value: '12 3a456' } });

    expect((code as HTMLInputElement).value).toBe('123456');
    expect(screen.getAllByText(/^[1-6]$/)).toHaveLength(6);
    expect(
      code.parentElement?.querySelectorAll('.ring-2.ring-mint\\/30'),
    ).toHaveLength(0);
    expect(mobile.verifyOtp).toHaveBeenCalledWith('alex@example.com', '123456');
  });

  it('keeps the code and applies provider retry timing after an error', async () => {
    const user = userEvent.setup();
    mobile.verifyOtp.mockRejectedValueOnce({
      code: 'invalid_or_expired',
      message: 'expired',
    });

    render(<MobileOnboarding />);
    await user.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    await user.type(screen.getByLabelText('mobileApp.email.label'), 'alex@example.com');
    await user.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));

    const code = await screen.findByLabelText('mobileApp.code.label');
    await user.type(code, '123456');

    expect((await screen.findByRole('alert')).textContent).toContain('mobileApp.code.invalid');
    expect((code as HTMLInputElement).value).toBe('123456');

    mobile.requestOtp.mockRejectedValueOnce({
      code: 'rate_limited',
      message: 'slow down',
      retry_after_seconds: 9,
    });
    await user.click(screen.getByRole('button', { name: 'mobileApp.code.resend' }));

    expect((await screen.findByRole('alert')).textContent).toContain('mobileApp.code.rateLimited');
    expect(
      (screen.getByRole('button', {
        name: 'mobileApp.code.resendIn:9',
      }) as HTMLButtonElement).disabled,
    ).toBe(true);
  });

  it('applies the client resend timer only after a successful resend', async () => {
    const user = userEvent.setup();

    render(<MobileOnboarding />);
    await user.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    await user.type(screen.getByLabelText('mobileApp.email.label'), 'alex@example.com');
    await user.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));

    await user.click(await screen.findByRole('button', { name: 'mobileApp.code.resend' }));
    expect(
      (screen.getByRole('button', {
        name: 'mobileApp.code.resendIn:60',
      }) as HTMLButtonElement).disabled,
    ).toBe(true);

    await user.click(screen.getByRole('button', { name: 'mobileApp.code.changeEmail' }));
    expect(
      (screen.getByRole('button', { name: 'mobileApp.email.send' }) as HTMLButtonElement)
        .disabled,
    ).toBe(false);
  });

  it('applies provider retry timing to the first email request', async () => {
    const user = userEvent.setup();
    mobile.requestOtp.mockRejectedValueOnce({
      code: 'rate_limited',
      message: 'slow down',
      retry_after_seconds: 11,
    });

    render(<MobileOnboarding />);
    await user.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    await user.type(screen.getByLabelText('mobileApp.email.label'), 'alex@example.com');
    await user.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));

    expect((await screen.findByRole('alert')).textContent).toContain(
      'mobileApp.code.rateLimited',
    );
    expect(
      (screen.getByRole('button', {
        name: 'mobileApp.email.sendIn:11',
      }) as HTMLButtonElement).disabled,
    ).toBe(true);
  });

  it('shows the complete account and preserves owned, shared, and offline semantics', async () => {
    const user = userEvent.setup();
    mobile.bootstrap.mockResolvedValueOnce(signedIn());

    render(<MobileOnboarding />);

    expect(await screen.findByText('mobileApp.sheet.offlineLine')).toBeTruthy();

    const offlineRow = screen.getByRole('button', { name: /Shared Research Avibe/ });
    expect(offlineRow.getAttribute('aria-expanded')).toBe('false');
    await user.click(offlineRow);
    expect(mobile.selectInstance).not.toHaveBeenCalled();
    // Explained in place, on its own row.
    expect(offlineRow.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByText('mobileApp.sheet.offlineBody:Shared Research Avibe')).toBeTruthy();

    await user.click(screen.getByRole('button', { name: /Personal Avibe/ }));
    await waitFor(() => expect(mobile.selectInstance).toHaveBeenCalledWith('owned'));

    await user.click(screen.getByRole('button', { name: 'mobileApp.account.title' }));
    expect(screen.getByText('alexander.with.a.very.long.address@example.com')).toBeTruthy();
  });

  it('opens the bundled account surface when native starts with the account target', async () => {
    window.history.replaceState({}, '', '/#account');
    mobile.bootstrap.mockResolvedValueOnce({
      ...signedIn(),
      selected_instance_id: 'owned',
    });

    render(<MobileOnboarding />);

    expect(await screen.findByRole('heading', { name: 'mobileApp.account.title' })).toBeTruthy();
    expect(screen.getByText('alexander.with.a.very.long.address@example.com')).toBeTruthy();
  });

  // ui/design: mobile-app/passkey/passkey-link; the body is shared with the Desktop's first page.
  it('keeps the App\'s brand row and its own subtitle on Welcome', async () => {
    mobile.bootstrap.mockResolvedValueOnce({ status: 'signedOut' });
    render(<MobileOnboarding />);
    await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' });
    expect(screen.getByText('mobileApp.brand.agentOs')).toBeTruthy();
    expect(screen.getByRole('heading').textContent).toBe('mobileApp.welcome.titleLine1mobileApp.welcome.titleLine2');
    expect(document.body.textContent).toContain('mobileApp.welcome.bodyLine1mobileApp.welcome.bodyLine2');
    expect(document.body.textContent).not.toContain('desktopAccount.welcomeLine1');
  });

  describe('AUTH-SETUP-185 the ways in on Welcome follow the signed-out answer', () => {
    const marks = {
      google: 'mobileApp.welcome.continueWithGoogle',
      github: 'mobileApp.welcome.continueWithGitHub',
      apple: 'mobileApp.welcome.continueWithApple',
    } as const;
    const offered = () => ({
      providers: (Object.keys(marks) as (keyof typeof marks)[])
        .filter((provider) => screen.queryByRole('button', { name: marks[provider] })),
      passkey: Boolean(screen.queryByRole('button', { name: 'signIn.passkey.use' })),
    });

    // A signed-out answer names native's read of avibe.bot's configuration, in time or the last
    // one: `providers` is the mobile broker's list, `passkey` passkey sign-in's switch. Only exact
    // names and `true` count; before any read, email alone.
    it.each([
      ['only Google', { providers: ['google'], passkey: false }, { providers: ['google'], passkey: false }],
      ['Apple off', { providers: ['google', 'github'], passkey: false }, { providers: ['google', 'github'], passkey: false }],
      ['all off', { providers: [], passkey: false }, { providers: [], passkey: false }],
      ['not read', {}, { providers: [], passkey: false }],
      ['passkey on', { providers: [], passkey: true }, { providers: [], passkey: true }],
      ['malformed', { providers: ['google', 'facebook', 1], passkey: 'true' }, { providers: ['google'], passkey: false }],
    ])('AUTH-SETUP-185 %s', async (_name, answer, expected) => {
      mobile.bootstrap.mockResolvedValueOnce({ status: 'signedOut', ...answer } as MobileSessionState);
      render(<MobileOnboarding />);
      await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' });
      expect(offered()).toEqual(expected);
    });

    it('AUTH-SETUP-185 coming back to Welcome keeps passkey with the list when the new answer names none', async () => {
      mobile.bootstrap.mockResolvedValueOnce({ status: 'signedOut', providers: ['google', 'github'], passkey: true });
      render(<MobileOnboarding />);
      await screen.findByRole('button', { name: marks.github });
      mobile.signInWithProvider.mockResolvedValueOnce(signedIn());
      fireEvent.click(screen.getByRole('button', { name: marks.github }));
      // The account is gone by the next refresh, and native had never read the switches it names.
      mobile.refresh.mockResolvedValueOnce({ status: 'signedOut' });
      fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.instances.refresh' }));
      await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' });
      expect(offered()).toEqual({ providers: ['google', 'github'], passkey: true });
    });

    it('AUTH-SETUP-185 a read on Welcome turns passkey sign-in on and off with the list', async () => {
      mobile.bootstrap.mockResolvedValueOnce({ status: 'signedOut', providers: ['google'] });
      render(<MobileOnboarding />);
      await screen.findByRole('button', { name: marks.google });
      await welcomeAsked();
      expect(offered()).toEqual({ providers: ['google'], passkey: false });
      mobile.readProviders.mockResolvedValueOnce({ providers: ['google'], passkey: true });
      document.dispatchEvent(new Event('visibilitychange'));
      await screen.findByRole('button', { name: 'signIn.passkey.use' });
      // An answer without the list leaves both as they are; the next list sets both.
      mobile.readProviders.mockResolvedValueOnce({});
      document.dispatchEvent(new Event('visibilitychange'));
      await waitFor(() => expect(mobile.readProviders).toHaveBeenCalledTimes(3));
      expect(offered()).toEqual({ providers: ['google'], passkey: true });
      mobile.readProviders.mockResolvedValueOnce({ providers: [], passkey: false });
      document.dispatchEvent(new Event('visibilitychange'));
      await waitFor(() => expect(screen.queryByRole('button', { name: 'signIn.passkey.use' })).toBeNull());
      expect(offered()).toEqual({ providers: [], passkey: false });
    });
  });

  describe('Google, GitHub and Apple on Welcome', () => {
    const openWelcome = async () => {
      mobile.bootstrap.mockResolvedValueOnce({ status: 'signedOut', providers: ['google', 'github', 'apple'] });
      render(<MobileOnboarding />);
      await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithApple' });
    };

    const marks = () => ['Google', 'GitHub', 'Apple']
      .filter((name) => screen.queryByRole('button', { name: `mobileApp.welcome.continueWith${name}` }));

    it('updates the row in place when Welcome learns a newer list, never passing through none', async () => {
      const newer = deferred<{ providers?: ('google' | 'github' | 'apple')[] }>();
      mobile.readProviders.mockReturnValueOnce(newer.promise);
      mobile.bootstrap.mockResolvedValueOnce({ status: 'signedOut', providers: ['google'] });
      render(<MobileOnboarding />);
      await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithGoogle' });
      await welcomeAsked();
      expect(mobile.readProviders).toHaveBeenCalledTimes(1);
      const seen: string[][] = [];
      const observer = new MutationObserver(() => seen.push(marks()));
      observer.observe(document.body, { subtree: true, childList: true });
      newer.resolve({ providers: ['google', 'github', 'apple'] });
      await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithApple' });
      observer.disconnect();
      expect(marks()).toEqual(['Google', 'GitHub', 'Apple']);
      expect(seen.every((list) => list.length > 0)).toBe(true);
    });

    it('asks again when the App returns to the foreground on Welcome', async () => {
      mobile.bootstrap.mockResolvedValueOnce({ status: 'signedOut' });
      render(<MobileOnboarding />);
      await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' });
      await welcomeAsked();
      expect(marks()).toEqual([]);
      mobile.readProviders.mockResolvedValueOnce({ providers: ['github'] });
      document.dispatchEvent(new Event('visibilitychange'));
      await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithGitHub' });
      expect(marks()).toEqual(['GitHub']);
    });

    it('offers only the sign-ins avibe.bot advertises, and keeps them when an answer names none', async () => {
      render(<MobileOnboarding />);
      await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' });
      expect(screen.queryByRole('button', { name: 'mobileApp.welcome.continueWithGoogle' })).toBeNull();
      expect(screen.queryByText('mobileApp.welcome.or')).toBeNull();
      cleanup();

      mobile.bootstrap.mockResolvedValueOnce({ status: 'signedOut', providers: ['github'] });
      render(<MobileOnboarding />);
      await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithGitHub' });
      expect(screen.queryByRole('button', { name: 'mobileApp.welcome.continueWithGoogle' })).toBeNull();
      expect(screen.queryByRole('button', { name: 'mobileApp.welcome.continueWithApple' })).toBeNull();

      // A signed-out answer without the list (its read did not answer in time) keeps it:
      // sign in with GitHub, then sign out with an answer that names no providers.
      mobile.signInWithProvider.mockResolvedValueOnce(signedIn());
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.welcome.continueWithGitHub' }));
      fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.account.title' }));
      mobile.logout.mockResolvedValueOnce({ status: 'signedOut' });
      fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.account.signOut' }));
      await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' });
      expect(screen.getByRole('button', { name: 'mobileApp.welcome.continueWithGitHub' })).toBeTruthy();
    });

    it('AUTH-SETUP-180 signs in with a provider natively under the lock and reaches the instances', async () => {
      await openWelcome();
      const pending = deferred<MobileSessionState>();
      mobile.signInWithProvider.mockReturnValueOnce(pending.promise);
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.welcome.continueWithGitHub' }));
      expect(mobile.signInWithProvider).toHaveBeenCalledWith('github');
      await waitFor(() => {
        for (const name of [
          'mobileApp.welcome.continueWithEmail',
          'mobileApp.welcome.continueWithGoogle',
          'mobileApp.welcome.continueWithGitHub',
          'mobileApp.welcome.continueWithApple',
        ]) {
          expect((screen.getByRole('button', { name }) as HTMLButtonElement).disabled).toBe(true);
        }
      });
      pending.resolve(signedIn());
      await screen.findByText('Personal Avibe');
      // Authorized selection, as after the email code (AUTH-SETUP-148).
      fireEvent.click(await screen.findByRole('button', { name: /Personal Avibe/ }));
      await waitFor(() => expect(mobile.selectInstance).toHaveBeenCalledWith('owned'));
    });

    it('says nothing when the person closes the window, and names the provider when its email is unverified', async () => {
      await openWelcome();
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.welcome.continueWithApple' }));
      await waitFor(() => expect(mobile.signInWithProvider).toHaveBeenCalledWith('apple'));
      await waitFor(() => {
        expect(
          (screen.getByRole('button', { name: 'mobileApp.welcome.continueWithApple' }) as HTMLButtonElement).disabled,
        ).toBe(false);
      });
      expect(screen.queryByRole('alert')).toBeNull();

      mobile.signInWithProvider.mockRejectedValueOnce({ code: 'provider_email_unverified', message: 'unverified' });
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.welcome.continueWithGoogle' }));
      expect((await screen.findByRole('alert')).textContent).toBe('mobileApp.provider.googleEmailUnverified');

      mobile.signInWithProvider.mockRejectedValueOnce({ code: 'network', message: 'network' });
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.welcome.continueWithApple' }));
      await waitFor(() => {
        expect(screen.getByRole('alert').textContent).toBe('mobileApp.provider.appleFailed');
      });
    });

    it('shows each failure its own line, and stays silent when an account change ended the attempt', async () => {
      await openWelcome();
      for (const [provider, name, code, line] of [
        ['github', 'mobileApp.welcome.continueWithGitHub', 'invalid_or_expired', 'mobileApp.provider.githubFailed'],
        ['google', 'mobileApp.welcome.continueWithGoogle', 'rate_limited', 'mobileApp.code.rateLimited'],
        ['google', 'mobileApp.welcome.continueWithGoogle', 'provider_unavailable', 'mobileApp.provider.unavailable'],
        ['apple', 'mobileApp.welcome.continueWithApple', 'local_state_write_failed', 'mobileApp.errors.localRecords'],
        ['github', 'mobileApp.welcome.continueWithGitHub', 'network', 'mobileApp.errors.network'],
      ] as const) {
        mobile.signInWithProvider.mockRejectedValueOnce({ code, message: code });
        fireEvent.click(screen.getByRole('button', { name }));
        await waitFor(() => expect(screen.getByRole('alert').textContent).toBe(line));
        expect(mobile.signInWithProvider).toHaveBeenLastCalledWith(provider);
      }
      const stale = deferred<MobileSessionState>();
      mobile.signInWithProvider.mockReturnValueOnce(stale.promise);
      const apple = screen.getByRole('button', { name: 'mobileApp.welcome.continueWithApple' }) as HTMLButtonElement;
      fireEvent.click(apple);
      await waitFor(() => expect(apple.disabled).toBe(true));
      stale.reject({ code: 'stale_session', message: 'stale' });
      // Only once the attempt has settled does the absence of a line say anything.
      await waitFor(() => expect(apple.disabled).toBe(false));
      expect(screen.queryByRole('alert')).toBeNull();
    });

    it('marks an account a provider sign-in just created, until it has an instance', async () => {
      await openWelcome();
      mobile.signInWithProvider.mockResolvedValueOnce({ ...signedIn(), instances: [], new_account: true });
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.welcome.continueWithGoogle' }));
      expect(await screen.findByText('mobileApp.empty.newAccount')).toBeTruthy();
      mobile.logout.mockResolvedValueOnce({ status: 'signedOut' });
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.empty.newAccountSignOut' }));
      await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' });
      expect(mobile.logout).toHaveBeenCalledTimes(1);
      cleanup();

      // Without the hint, the empty page is the usual one.
      resetMobileMocks();
      mobile.bootstrap.mockResolvedValueOnce({ ...signedIn(), instances: [] });
      render(<MobileOnboarding />);
      await screen.findByText('mobileApp.empty.title');
      expect(screen.queryByText('mobileApp.empty.newAccount')).toBeNull();
    });
  });

  describe('account and data: privacy policy and account deletion', () => {
    const deleteButton = () => screen.getByRole('button', { name: 'mobileApp.account.delete' });
    const privacyButton = () => screen.getByRole('button', { name: 'mobileApp.account.privacy' }) as HTMLButtonElement;
    const openAccountData = async (hash: '#account' | '#runtime-account' = '#account') => {
      await openAccount(hash);
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.accountData.title' }));
      await screen.findByRole('heading', { name: 'mobileApp.accountData.title' });
    };

    it('keeps deletion off Account: one level down, at the bottom, and Back returns to Account', async () => {
      await openAccount('#account');
      expect(screen.queryByRole('button', { name: 'mobileApp.account.delete' })).toBeNull();
      expect(screen.queryByRole('button', { name: 'mobileApp.account.privacy' })).toBeNull();

      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.accountData.title' }));
      await screen.findByRole('heading', { name: 'mobileApp.accountData.title' });
      const buttons = screen.getAllByRole('button');
      expect(buttons[buttons.length - 1]).toBe(deleteButton());

      fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
      await screen.findByRole('heading', { name: 'mobileApp.account.title' });
    });

    it('opens the privacy policy in the App without touching the session', async () => {
      await openAccountData();
      fireEvent.click(privacyButton());
      expect(mobile.openPage).toHaveBeenCalledWith('privacyPolicy');
      expect(mobile.refresh).not.toHaveBeenCalled();
    });

    it('locks the page while the deletion page is open, then goes to Welcome once the session reads signed out', async () => {
      await openAccountData('#runtime-account');
      const page = deferred<{ completed: boolean }>();
      mobile.openPage.mockReturnValueOnce(page.promise);
      mobile.refresh.mockResolvedValueOnce({ status: 'signedOut' });
      fireEvent.click(deleteButton());

      await waitFor(() => expect(mobile.openPage).toHaveBeenCalledWith('accountDeletion'));
      await waitFor(() => {
        expect(privacyButton().disabled).toBe(true);
        expect((screen.getByRole('button', { name: 'common.back' }) as HTMLButtonElement).disabled).toBe(true);
      });
      expect(mobile.refresh).not.toHaveBeenCalled();

      page.resolve({ completed: true });
      await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' });
      expect(mobile.refresh).toHaveBeenCalledTimes(1);
      expect(mobile.logout).not.toHaveBeenCalled();
    });

    it('reads the session after any close, and stays put while the account is still there', async () => {
      await openAccountData();
      mobile.openPage.mockResolvedValueOnce({ completed: false });
      mobile.refresh.mockResolvedValueOnce({ ...signedIn(), selected_instance_id: 'owned' });
      fireEvent.click(deleteButton());

      await waitFor(() => expect(mobile.refresh).toHaveBeenCalledTimes(1));
      await waitFor(() => expect(privacyButton().disabled).toBe(false));
      expect(screen.getByRole('heading', { name: 'mobileApp.accountData.title' })).toBeTruthy();
      expect(screen.queryByRole('button', { name: 'mobileApp.welcome.continueWithEmail' })).toBeNull();
    });

    it('signs this device out when the page reported the deletion but the read-back did not', async () => {
      for (const readBack of [
        () => mobile.refresh.mockRejectedValueOnce({ code: 'busy', message: 'busy' }),
        () => mobile.refresh.mockResolvedValueOnce({ ...signedIn(), selected_instance_id: 'owned' }),
      ]) {
        await openAccountData();
        mobile.openPage.mockResolvedValueOnce({ completed: true });
        readBack();
        mobile.logout.mockResolvedValueOnce({ status: 'signedOut' });
        fireEvent.click(deleteButton());

        await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' });
        expect(mobile.logout).toHaveBeenCalledTimes(1);
        cleanup();
        resetMobileMocks();
      }
    });

    it('stays as it was when the deletion page cannot open', async () => {
      await openAccountData();
      mobile.openPage.mockRejectedValueOnce({ code: 'busy', message: 'busy' });
      fireEvent.click(deleteButton());

      await waitFor(() => expect(privacyButton().disabled).toBe(false));
      expect(mobile.refresh).not.toHaveBeenCalled();
      expect(screen.queryByRole('alert')).toBeNull();
    });
  });

  it('disables account navigation while logout is pending', async () => {
    // Over an instance, Account names it and offers Switch as well as Back.
    window.history.replaceState({}, '', '/#runtime-account');
    mobile.bootstrap.mockResolvedValueOnce({
      ...signedIn(),
      selected_instance_id: 'owned',
    });
    let finishLogout: ((state: MobileSessionState) => void) | undefined;
    mobile.logout.mockReturnValueOnce(
      new Promise((resolve) => {
        finishLogout = resolve;
      }),
    );

    render(<MobileOnboarding />);
    await screen.findByRole('heading', { name: 'mobileApp.account.title' });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.account.signOut' }));

    await waitFor(() => {
      expect(
        (screen.getByRole('button', { name: 'common.back' }) as HTMLButtonElement).disabled,
      ).toBe(true);
      expect(
        (screen.getByRole('button', { name: /Personal Avibe/ }) as HTMLButtonElement).disabled,
      ).toBe(true);
      expect(
        (screen.getByRole('button', { name: 'mobileApp.account.switch' }) as HTMLButtonElement)
          .disabled,
      ).toBe(true);
    });

    finishLogout?.({ status: 'signedOut' });
    await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' });
  });

  it('locks every interactive control on each screen that owns an account operation', async () => {
    const user = userEvent.setup();

    const boot = deferred<MobileSessionState>();
    mobile.bootstrap.mockReturnValueOnce(boot.promise);
    render(<MobileOnboarding />);
    expectScreenLocked();
    cleanup();

    resetMobileMocks();
    const send = deferred<{ cooldown_seconds: number }>();
    mobile.requestOtp.mockReturnValueOnce(send.promise);
    render(<MobileOnboarding />);
    await user.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    await user.type(screen.getByLabelText('mobileApp.email.label'), 'alex@example.com');
    await user.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
    expectScreenLocked();
    cleanup();

    resetMobileMocks();
    render(<MobileOnboarding />);
    await user.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    await user.type(screen.getByLabelText('mobileApp.email.label'), 'alex@example.com');
    await user.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
    mobile.verifyOtp.mockReturnValueOnce(deferred<MobileSessionState>().promise);
    await user.type(await screen.findByLabelText('mobileApp.code.label'), '123456');
    expectScreenLocked();
    cleanup();

    resetMobileMocks();
    mobile.bootstrap.mockResolvedValueOnce(signedIn());
    mobile.refresh.mockReturnValueOnce(deferred<MobileSessionState>().promise);
    render(<MobileOnboarding />);
    await user.click(await screen.findByRole('button', { name: 'mobileApp.instances.refresh' }));
    expectScreenLocked();
    cleanup();

    resetMobileMocks();
    mobile.bootstrap.mockResolvedValueOnce({ ...signedIn(), instances: [] });
    mobile.refresh.mockReturnValueOnce(deferred<MobileSessionState>().promise);
    render(<MobileOnboarding />);
    await user.click(await screen.findByRole('button', { name: 'mobileApp.empty.refresh' }));
    expectScreenLocked();
    cleanup();

    resetMobileMocks();
    mobile.bootstrap.mockResolvedValueOnce({ ...signedIn(), instances: [] });
    mobile.refresh.mockReturnValueOnce(deferred<MobileSessionState>().promise);
    render(<MobileOnboarding />);
    await user.click(await screen.findByRole('button', { name: /mobileApp\.empty\.commandTitle/ }));
    await user.click(screen.getByRole('button', { name: 'mobileApp.empty.refresh' }));
    expectScreenLocked();
    cleanup();

    resetMobileMocks();
    window.history.replaceState({}, '', '/#account');
    mobile.bootstrap.mockResolvedValueOnce({
      ...signedIn(),
      selected_instance_id: 'owned',
    });
    mobile.logout.mockReturnValueOnce(deferred<MobileSessionState>().promise);
    render(<MobileOnboarding />);
    await user.click(await screen.findByRole('button', { name: 'mobileApp.account.signOut' }));
    expectScreenLocked();
  });

  it('keeps a slow verification as the sole owner through navigation and resend attempts', async () => {
    const user = userEvent.setup();
    const verification = deferred<MobileSessionState>();
    mobile.verifyOtp.mockReturnValueOnce(verification.promise);
    mobile.requestOtp.mockResolvedValueOnce({ cooldown_seconds: 0 }).mockRejectedValueOnce({
      code: 'busy',
      message: 'Another account operation is already running.',
    });

    render(<MobileOnboarding />);
    await user.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    await user.type(screen.getByLabelText('mobileApp.email.label'), 'alex@example.com');
    await user.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
    const code = await screen.findByLabelText('mobileApp.code.label');
    await user.type(code, '123456');

    const back = screen.getByRole('button', { name: 'common.back' });
    const changeEmail = screen.getByRole('button', { name: 'mobileApp.code.changeEmail' });
    const resend = screen.getByRole('button', { name: 'mobileApp.code.resend' });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.code.verifying' }));
    fireEvent.click(resend);
    fireEvent.click(back);
    fireEvent.click(changeEmail);
    fireEvent.change(code, { target: { value: '654321' } });

    expectScreenLocked();
    expect(mobile.verifyOtp).toHaveBeenCalledTimes(1);
    expect(mobile.requestOtp).toHaveBeenCalledTimes(1);
    expect((code as HTMLInputElement).value).toBe('123456');

    verification.resolve(signedIn());
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
  });

  it('applies a slow verification failure only to its owning code screen', async () => {
    const user = userEvent.setup();
    const verification = deferred<MobileSessionState>();
    mobile.verifyOtp.mockReturnValueOnce(verification.promise);

    render(<MobileOnboarding />);
    await user.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    await user.type(screen.getByLabelText('mobileApp.email.label'), 'alex@example.com');
    await user.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
    await user.type(await screen.findByLabelText('mobileApp.code.label'), '123456');

    fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.code.changeEmail' }));
    verification.reject({ code: 'invalid_or_expired', message: 'expired' });

    expect((await screen.findByRole('alert')).textContent).toContain('mobileApp.code.invalid');
    expect(screen.getByLabelText('mobileApp.code.label')).toBeTruthy();
    expect(enabledInteractiveControls().length).toBeGreaterThan(0);
  });

  it('unlocks after a timed-out verification and requires a fresh code', async () => {
    const user = userEvent.setup();
    const verification = deferred<MobileSessionState>();
    mobile.verifyOtp.mockReturnValueOnce(verification.promise);

    render(<MobileOnboarding />);
    await user.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    await user.type(screen.getByLabelText('mobileApp.email.label'), 'alex@example.com');
    await user.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
    const code = await screen.findByLabelText('mobileApp.code.label');
    await user.type(code, '123456');

    verification.reject({ code: 'network', message: 'Request timed out.' });

    expect((await screen.findByRole('alert')).textContent).toContain('mobileApp.errors.network');
    expect((code as HTMLInputElement).value).toBe('');
    expect(
      (screen.getByRole('button', { name: 'mobileApp.code.verify' }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
    expect(
      (screen.getByRole('button', { name: 'mobileApp.code.resend' }) as HTMLButtonElement)
        .disabled,
    ).toBe(false);
    expect(enabledInteractiveControls().length).toBeGreaterThan(0);
  });

  it('AUTH-SETUP-156 passes the second factor after the email code and reaches the instances', async () => {
    mobile.verifyPasskey.mockRejectedValueOnce({
      code: 'passkey_cancelled',
      message: 'cancelled',
    });
    await reachSecondFactor();

    expect(screen.getByText('mobileApp.twoFactor.onFor')).toBeTruthy();
    expect(screen.getByText('alex@example.com')).toBeTruthy();
    expect(screen.queryByLabelText('mobileApp.twoFactor.totpLabel')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.twoFactor.usePasskey' }));
    expect((await screen.findByRole('alert')).textContent).toContain(
      'mobileApp.twoFactor.passkeyFailed',
    );

    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.twoFactor.useTotp' }));
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('button', { name: 'mobileApp.twoFactor.usePasskeyInstead' })).toBeTruthy();
    const code = screen.getByLabelText('mobileApp.twoFactor.totpLabel');
    fireEvent.change(code, { target: { value: '28 70a82' } });
    expect((code as HTMLInputElement).value).toBe('287082');

    fireEvent.click(await screen.findByRole('button', { name: /Personal Avibe/ }));
    await waitFor(() => expect(mobile.selectInstance).toHaveBeenCalledWith('owned'));
    expect(mobile.verifyPasskey).toHaveBeenCalledTimes(1);
    expect(mobile.verifySecondFactor).toHaveBeenCalledWith('totp', '287082');
    expect(mobile.logout).not.toHaveBeenCalled();
  });

  it('AUTH-SETUP-947 offers Android the authenticator and recovery paths without a passkey action', async () => {
    mobile.platform.mockReturnValue('android');
    mobile.bootstrap.mockResolvedValueOnce(owed());
    render(<MobileOnboarding />);
    expect(await screen.findByLabelText('mobileApp.twoFactor.totpLabel')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'mobileApp.twoFactor.usePasskeyInstead' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.twoFactor.useRecovery' }));
    fireEvent.change(screen.getByLabelText('mobileApp.twoFactor.recoveryLabel'), { target: { value: 'fixture-recovery' } });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.twoFactor.verify' }));
    await waitFor(() => expect(mobile.verifySecondFactor).toHaveBeenCalledWith('recovery', 'fixture-recovery'));
  });

  it.each(['android', 'ios'] as const)('handles an uncertain email code on %s using its bridge capability', async (platform) => {
    mobile.platform.mockReturnValue(platform);
    mobile.canResume.mockReturnValue(platform === 'android');
    mobile.verifyOtp.mockRejectedValueOnce({
      code: platform === 'android' ? 'result_uncertain' : 'network',
      message: 'The response was lost.',
    });
    mobile.resume.mockResolvedValue(signedIn());
    mobile.bootstrap.mockResolvedValueOnce({ status: 'signedOut' });
    render(<MobileOnboarding />);
    fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    fireEvent.change(screen.getByLabelText('mobileApp.email.label'), { target: { value: 'alex@example.com' } });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
    const code = await screen.findByLabelText('mobileApp.code.label');
    fireEvent.change(code, { target: { value: '123456' } });
    await screen.findByRole('alert');
    expect((code as HTMLInputElement).value).toBe('');
    if (platform === 'android') {
      const [, , id] = mobile.verifyOtp.mock.calls[0];
      fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
      expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
      expect(mobile.resume).toHaveBeenCalledWith(id, 'alex@example.com');
      expect(mobile.verifyOtp).toHaveBeenCalledTimes(1);
    } else {
      expect(screen.queryByRole('button', { name: 'common.retry' })).toBeNull();
      fireEvent.change(code, { target: { value: '123456' } });
      expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
      expect(mobile.verifyOtp).toHaveBeenLastCalledWith('alex@example.com', '123456');
      expect(mobile.resume).not.toHaveBeenCalled();
    }
  });

  it('AUTH-SETUP-947 gives Android passkey-only and enrollment accounts a way to continue', async () => {
    mobile.platform.mockReturnValue('android');
    mobile.bootstrap.mockResolvedValueOnce(owed({ methods: ['passkey'] }));
    render(<MobileOnboarding />);
    expect(await screen.findByText('mobileApp.twoFactor.androidPasskeyOnly')).toBeTruthy();
    expect(screen.getByLabelText('mobileApp.twoFactor.recoveryLabel')).toBeTruthy();
    cleanup();

    mobile.bootstrap.mockResolvedValueOnce(owed({ gate: 'enroll', methods: [] }));
    render(<MobileOnboarding />);
    expect(await screen.findByText('mobileApp.twoFactor.androidSetupBody')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'mobileApp.twoFactor.openSecurity' })).toBeNull();
    expect(screen.getByRole('button', { name: 'mobileApp.twoFactor.setupDone' })).toBeTruthy();
  });

  it('offers each account only the second factors it has', async () => {
    mobile.bootstrap.mockResolvedValueOnce(owed({ methods: ['totp'], email: null }));
    render(<MobileOnboarding />);

    expect(await screen.findByLabelText('mobileApp.twoFactor.totpLabel')).toBeTruthy();
    expect(screen.getByText('mobileApp.twoFactor.onThisAccount')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'mobileApp.twoFactor.usePasskeyInstead' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.twoFactor.useRecovery' }));
    expect(screen.queryByRole('button', { name: 'mobileApp.twoFactor.useRecovery' })).toBeNull();
    expect(screen.getByRole('button', { name: 'mobileApp.twoFactor.useTotp' })).toBeTruthy();
    cleanup();

    resetMobileMocks();
    mobile.bootstrap.mockResolvedValueOnce(owed({ methods: ['passkey'] }));
    render(<MobileOnboarding />);
    expect(await screen.findByRole('button', { name: 'mobileApp.twoFactor.usePasskey' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'mobileApp.twoFactor.useTotp' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.twoFactor.useRecovery' }));
    expect(screen.getByRole('button', { name: 'mobileApp.twoFactor.usePasskeyInstead' })).toBeTruthy();
  });

  it('keeps a rejected or unsent code and shows avibe.bot retry timing', async () => {
    mobile.bootstrap.mockResolvedValueOnce(owed({ methods: ['totp'] }));
    mobile.verifySecondFactor
      .mockRejectedValueOnce({ code: 'invalid', message: 'invalid' })
      .mockRejectedValueOnce({ code: 'rate_limited', message: 'slow', retry_after_seconds: 900 })
      .mockRejectedValueOnce({ code: 'rate_limited', message: 'slow' })
      .mockRejectedValueOnce({ code: 'network', message: 'offline' });
    render(<MobileOnboarding />);
    const code = await screen.findByLabelText('mobileApp.twoFactor.totpLabel');
    fireEvent.change(code, { target: { value: '287083' } });

    for (const [attempt, expected] of [
      'mobileApp.twoFactor.codeInvalid',
      'mobileApp.twoFactor.rateLimited:15',
      'mobileApp.twoFactor.rateLimited:15',
      'mobileApp.errors.network',
    ].entries()) {
      // The sixth digit sent the first attempt; the button retries the same code.
      if (attempt > 0) {
        fireEvent.click(screen.getByRole('button', { name: 'mobileApp.twoFactor.verify' }));
      }
      expect((await screen.findByRole('alert')).textContent).toBe(expected);
      expect((code as HTMLInputElement).value).toBe('287083');
      expect(code.getAttribute('aria-invalid')).toBe(
        expected === 'mobileApp.twoFactor.codeInvalid' ? 'true' : null,
      );
    }
    expect(mobile.verifySecondFactor).toHaveBeenCalledTimes(4);
  });

  it('verifies a recovery code and reports one that is wrong or used', async () => {
    mobile.bootstrap.mockResolvedValueOnce(owed());
    mobile.verifySecondFactor.mockRejectedValueOnce({ code: 'invalid', message: 'used' });
    render(<MobileOnboarding />);
    fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.twoFactor.useRecovery' }));

    const verify = screen.getByRole('button', { name: 'mobileApp.twoFactor.verify' });
    expect((verify as HTMLButtonElement).disabled).toBe(true);
    const input = screen.getByLabelText('mobileApp.twoFactor.recoveryLabel');
    fireEvent.change(input, { target: { value: 'k7m2p-9xq4r' } });
    fireEvent.click(verify);
    expect((await screen.findByRole('alert')).textContent).toBe(
      'mobileApp.twoFactor.recoveryInvalid',
    );
    expect(input.getAttribute('aria-invalid')).toBe('true');

    fireEvent.submit(input);
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
    expect(mobile.verifySecondFactor).toHaveBeenNthCalledWith(1, 'recovery', 'k7m2p-9xq4r');
    expect(mobile.verifySecondFactor).toHaveBeenNthCalledWith(2, 'recovery', 'k7m2p-9xq4r');
  });

  it('sends an account that must turn it on to avibe.bot and continues with the new gate', async () => {
    await reachSecondFactor(owed({ gate: 'enroll', methods: [] }));

    expect(screen.getByText('mobileApp.twoFactor.requiredFor')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'mobileApp.twoFactor.useRecovery' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.twoFactor.openSecurity' }));
    expect(mobile.openExternal).toHaveBeenCalledWith('https://avibe.bot/app/account/security');

    mobile.refresh.mockResolvedValueOnce(owed({ methods: ['passkey'] }));
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.twoFactor.setupDone' }));
    expect(await screen.findByRole('button', { name: 'mobileApp.twoFactor.usePasskey' })).toBeTruthy();
    expect(screen.getByRole('heading', { name: 'mobileApp.twoFactor.title' })).toBeTruthy();
  });

  it('locks the second-factor screen while the passkey sheet or a code check runs', async () => {
    const passkey = deferred<MobileSessionState>();
    mobile.verifyPasskey.mockReturnValueOnce(passkey.promise);
    mobile.bootstrap.mockResolvedValueOnce(owed());
    render(<MobileOnboarding />);
    fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.twoFactor.usePasskey' }));

    expect(screen.getByRole('button', { name: 'mobileApp.twoFactor.waitingForPasskey' })).toBeTruthy();
    expectScreenLocked();
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.twoFactor.differentAccount' }));
    expect(mobile.logout).not.toHaveBeenCalled();
    passkey.reject({ code: 'passkey_unavailable', message: 'none' });
    expect((await screen.findByRole('alert')).textContent).toBe('mobileApp.twoFactor.passkeyFailed');

    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.twoFactor.useTotp' }));
    mobile.verifySecondFactor.mockReturnValueOnce(deferred<MobileSessionState>().promise);
    fireEvent.change(screen.getByLabelText('mobileApp.twoFactor.totpLabel'), {
      target: { value: '287082' },
    });
    expect(screen.getByRole('button', { name: 'mobileApp.twoFactor.verifying' })).toBeTruthy();
    expectScreenLocked();
  });

  it('returns to Welcome when the email sign-in ended or the person switches account', async () => {
    mobile.bootstrap.mockResolvedValueOnce(owed());
    mobile.verifyPasskey.mockResolvedValueOnce({ status: 'signedOut' });
    render(<MobileOnboarding />);
    fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.twoFactor.usePasskey' }));
    expect(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' })).toBeTruthy();
    expect(mobile.logout).not.toHaveBeenCalled();
    cleanup();

    resetMobileMocks();
    mobile.bootstrap.mockResolvedValueOnce(owed());
    render(<MobileOnboarding />);
    fireEvent.click(await screen.findByRole('button', {
      name: 'mobileApp.twoFactor.differentAccount',
    }));
    expect(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' })).toBeTruthy();
    expect(mobile.logout).toHaveBeenCalledTimes(1);
    expect(mobile.verifyPasskey).not.toHaveBeenCalled();
  });

  it('starts verification once when the last code digit is typed, pasted, or autofilled', async () => {
    const user = userEvent.setup();
    const verification = deferred<MobileSessionState>();
    mobile.verifyOtp.mockReturnValueOnce(verification.promise);
    const typed = await reachCode();

    await user.type(typed, '12345');
    expect(mobile.verifyOtp).not.toHaveBeenCalled();
    await user.type(typed, '6');
    expect(mobile.verifyOtp).toHaveBeenCalledTimes(1);
    expect(mobile.verifyOtp).toHaveBeenCalledWith('alex@example.com', '123456');
    verification.resolve(signedIn());
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
    cleanup();

    // Paste and one-time-code autofill deliver the whole code in one edit,
    // which can arrive as both an input and a change event.
    resetMobileMocks();
    const pasted = await reachCode();
    fireEvent.input(pasted, { target: { value: '654321' } });
    fireEvent.change(pasted, { target: { value: '654321' } });
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
    expect(mobile.verifyOtp).toHaveBeenCalledTimes(1);
    expect(mobile.verifyOtp).toHaveBeenCalledWith('alex@example.com', '654321');
  });

  it('sends a failed code again only when it is edited or the button is pressed', async () => {
    const user = userEvent.setup();
    const expired = { code: 'invalid_or_expired', message: 'expired' };
    mobile.verifyOtp.mockRejectedValueOnce(expired).mockRejectedValueOnce(expired);
    const code = await reachCode();

    await user.type(code, '123456');
    expect((await screen.findByRole('alert')).textContent).toContain('mobileApp.code.invalid');
    await settle();
    expect(mobile.verifyOtp).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole('button', { name: 'mobileApp.code.verify' }));
    await waitFor(() => expect(mobile.verifyOtp).toHaveBeenCalledTimes(2));
    expect((await screen.findByRole('alert')).textContent).toContain('mobileApp.code.invalid');
    await settle();
    expect(mobile.verifyOtp).toHaveBeenCalledTimes(2);

    await user.type(code, '{Backspace}');
    expect(mobile.verifyOtp).toHaveBeenCalledTimes(2);
    await user.type(code, '7');
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
    expect(mobile.verifyOtp).toHaveBeenCalledTimes(3);
    expect(mobile.verifyOtp).toHaveBeenLastCalledWith('alex@example.com', '123457');
  });

  it('starts the authenticator check on its sixth digit but leaves a recovery code to the button', async () => {
    const user = userEvent.setup();
    mobile.bootstrap.mockResolvedValueOnce(owed({ methods: ['totp'] }));
    mobile.verifySecondFactor.mockRejectedValueOnce({ code: 'invalid', message: 'invalid' });
    render(<MobileOnboarding />);
    const code = await screen.findByLabelText('mobileApp.twoFactor.totpLabel');

    await user.type(code, '28708');
    expect(mobile.verifySecondFactor).not.toHaveBeenCalled();
    await user.type(code, '2');
    expect((await screen.findByRole('alert')).textContent).toBe(
      'mobileApp.twoFactor.codeInvalid',
    );
    await settle();
    expect(mobile.verifySecondFactor).toHaveBeenCalledTimes(1);
    expect(mobile.verifySecondFactor).toHaveBeenCalledWith('totp', '287082');

    await user.type(code, '{Backspace}3');
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
    expect(mobile.verifySecondFactor).toHaveBeenCalledTimes(2);
    expect(mobile.verifySecondFactor).toHaveBeenLastCalledWith('totp', '287083');
    cleanup();

    resetMobileMocks();
    mobile.bootstrap.mockResolvedValueOnce(owed({ methods: ['totp'] }));
    render(<MobileOnboarding />);
    await user.click(await screen.findByRole('button', {
      name: 'mobileApp.twoFactor.useRecovery',
    }));
    await user.type(screen.getByLabelText('mobileApp.twoFactor.recoveryLabel'), '123456');
    await settle();
    expect(mobile.verifySecondFactor).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'mobileApp.twoFactor.verify' }));
    expect(mobile.verifySecondFactor).toHaveBeenCalledWith('recovery', '123456');
  });

  it('holds a completed authenticator code while avibe.bot rate-limits the second factor', async () => {
    const user = userEvent.setup();
    mobile.bootstrap.mockResolvedValueOnce(owed({ methods: ['totp'] }));
    mobile.verifySecondFactor.mockRejectedValueOnce({
      code: 'rate_limited',
      message: 'slow down',
      retry_after_seconds: 900,
    });
    render(<MobileOnboarding />);
    const code = await screen.findByLabelText('mobileApp.twoFactor.totpLabel');

    await user.type(code, '287082');
    expect((await screen.findByRole('alert')).textContent).toBe(
      'mobileApp.twoFactor.rateLimited:15',
    );
    await user.type(code, '{Backspace}3');
    await settle();
    expect((code as HTMLInputElement).value).toBe('287083');
    expect(mobile.verifySecondFactor).toHaveBeenCalledTimes(1);

    // The button still sends it.
    await user.click(screen.getByRole('button', { name: 'mobileApp.twoFactor.verify' }));
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
    expect(mobile.verifySecondFactor).toHaveBeenCalledTimes(2);
    expect(mobile.verifySecondFactor).toHaveBeenLastCalledWith('totp', '287083');
  });

  it('returns Account Back to the instance it covers, and to the list when none is behind it', async () => {
    await openAccount('#account');
    fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
    expect(await screen.findByRole('heading', {
      name: 'mobileApp.sheet.title',
    })).toBeTruthy();
    expect(mobile.returnToInstance).not.toHaveBeenCalled();
    cleanup();

    resetMobileMocks();
    await openAccount('#runtime-account');
    fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
    await waitFor(() => expect(mobile.returnToInstance).toHaveBeenCalledTimes(1));
    // Native removes this page; the list is not drawn underneath it.
    expect(screen.getByRole('heading', { name: 'mobileApp.account.title' })).toBeTruthy();

    // Looking at the list first still leaves the same instance behind Account.
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.account.switch' }));
    fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.account.title' }));
    fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
    await waitFor(() => expect(mobile.returnToInstance).toHaveBeenCalledTimes(2));
    expect(mobile.selectInstance).not.toHaveBeenCalled();
  });

  it('returns to the covered instance from Account after a failed first read and a Retry', async () => {
    window.history.replaceState({}, '', '/#runtime-account');
    mobile.bootstrap
      .mockRejectedValueOnce({ code: 'busy', message: 'Another account operation is running.' })
      .mockResolvedValueOnce({ ...signedIn(), selected_instance_id: 'owned' });
    render(<MobileOnboarding />);

    // The error page over an instance has its own way back to it.
    const errorBack = await screen.findByRole('button', { name: 'common.back' });
    expect(errorBack.hasAttribute('data-mobile-back')).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    await screen.findByRole('heading', { name: 'mobileApp.account.title' });

    fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
    await waitFor(() => expect(mobile.returnToInstance).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole('heading', { name: 'mobileApp.sheet.title' })).toBeNull();
  });

  it('returns from the instance list to the instance it covers, and offers no Back without one', async () => {
    await openAccount('#runtime-account');
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.account.switch' }));
    await screen.findByRole('heading', { name: 'mobileApp.sheet.title' });
    fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
    await waitFor(() => expect(mobile.returnToInstance).toHaveBeenCalledTimes(1));
    cleanup();

    resetMobileMocks();
    await openAccount('#account');
    // Back leads to the list, which already shows the current instance: no Switch here.
    expect(screen.queryByRole('button', { name: 'mobileApp.account.switch' })).toBeNull();
    expect(screen.queryByText('mobileApp.account.current')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
    await screen.findByRole('heading', { name: 'mobileApp.sheet.title' });
    // Nothing to swipe back to, either.
    expect(screen.queryByRole('button', { name: 'common.back' })).toBeNull();
    expect(document.querySelector('[data-mobile-back]')).toBeNull();
  });

  it('locks Account while returning and shows the list once the instance behind it closed', async () => {
    const returning = deferred<null>();
    mobile.returnToInstance.mockReturnValueOnce(returning.promise);
    await openAccount('#runtime-account');

    const back = screen.getByRole('button', { name: 'common.back' });
    fireEvent.click(back);
    expectScreenLocked();
    fireEvent.click(back);
    expect(mobile.returnToInstance).toHaveBeenCalledTimes(1);

    returning.reject({
      code: 'runtime_unavailable',
      message: 'No instance is open behind the account page.',
    });
    expect(await screen.findByRole('heading', {
      name: 'mobileApp.sheet.title',
    })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.account.title' }));
    fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
    expect(await screen.findByRole('heading', {
      name: 'mobileApp.sheet.title',
    })).toBeTruthy();
    expect(mobile.returnToInstance).toHaveBeenCalledTimes(1);
  });
});

describe('mobile password sign-in', () => {
  const emailField = () => screen.getByLabelText('mobileApp.email.label') as HTMLInputElement;
  const passwordField = () => screen.queryByLabelText('mobileApp.password.label') as HTMLInputElement | null;
  const codeWayControl = () => screen.queryByRole('button', { name: 'mobileApp.password.useCode' });

  /** Opens the email step and types `email` in code mode. */
  const reachEmail = async (email: string) => {
    render(<MobileOnboarding />);
    fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    if (email) fireEvent.change(emailField(), { target: { value: email } });
  };

  it('AUTH-SETUP-158 signs in with the avibe.bot password and reaches the instances', async () => {
    const user = userEvent.setup();
    await reachEmail(' alex@example.com ');
    // The email step keeps the code as its primary action and offers the password under it.
    expect(screen.getByRole('button', { name: 'mobileApp.email.send' })).toBeTruthy();
    const email = emailField();
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.entry' }));

    // One form: the same email field, now the saved login's username, above the password.
    const password = passwordField() as HTMLInputElement;
    expect(emailField()).toBe(email);
    // An email input drops the surrounding spaces from its value.
    expect(email.value).toBe('alex@example.com');
    expect(email.form).toBe(password.form);
    expect(screen.getByRole('heading', { name: 'mobileApp.email.title' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'mobileApp.email.send' })).toBeNull();
    expect(screen.getByRole('button', { name: 'mobileApp.password.codeEntry' })).toBeTruthy();
    expect(document.querySelectorAll('input[readonly], input[aria-hidden="true"]')).toHaveLength(0);
    expect(document.activeElement).toBe(password);
    expect(email.type).toBe('email');
    expect(email.getAttribute('autocomplete')).toBe('username');
    expect(email.getAttribute('name')).toBe('username');
    expect(email.getAttribute('enterkeyhint')).toBe('next');
    expect(password.type).toBe('password');
    expect(password.getAttribute('name')).toBe('password');
    expect(password.getAttribute('autocomplete')).toBe('current-password');
    expect(password.getAttribute('autocapitalize')).toBe('none');
    expect(password.getAttribute('spellcheck')).toBe('false');
    expect(password.getAttribute('enterkeyhint')).toBe('go');
    expect(password.getAttribute('aria-describedby')).toBe('mobile-login-password-feedback');

    // The only client check before Sign in is a non-empty password; nothing submits on its own.
    const signIn = screen.getByRole('button', { name: 'mobileApp.password.signIn' }) as HTMLButtonElement;
    expect(signIn.disabled).toBe(true);
    fireEvent.submit(password);
    await user.type(password, 'correct horse');
    expect(signIn.disabled).toBe(false);
    expect(mobile.signInWithPassword).not.toHaveBeenCalled();

    const toggle = screen.getByRole('button', { name: 'mobileApp.password.show' });
    expect(toggle.getAttribute('aria-pressed')).toBe('false');
    fireEvent.click(toggle);
    expect(password.type).toBe('text');
    expect(toggle.getAttribute('aria-pressed')).toBe('true');
    expect(screen.getByRole('button', { name: 'mobileApp.password.show' })).toBe(toggle);
    fireEvent.click(toggle);
    expect(password.type).toBe('password');

    // Return in the password field submits.
    await user.type(password, '{Enter}');
    fireEvent.click(await screen.findByRole('button', { name: /Personal Avibe/ }));
    await waitFor(() => expect(mobile.selectInstance).toHaveBeenCalledWith('owned'));
    expect(mobile.signInWithPassword).toHaveBeenCalledTimes(1);
    expect(mobile.signInWithPassword).toHaveBeenCalledWith('alex@example.com', 'correct horse');
    expect(mobile.requestOtp).not.toHaveBeenCalled();
    expect(mobile.verifyOtp).not.toHaveBeenCalled();
  });

  it('switches to password sign-in at once, whatever the email holds', async () => {
    for (const [typed, focus] of [['', 'email'], ['max@', 'password'], ['alex@example.com', 'password']] as const) {
      cleanup();
      resetMobileMocks();
      await reachEmail(typed);
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.entry' }));

      expect(passwordField(), typed).not.toBeNull();
      expect(emailField().value, typed).toBe(typed);
      expect(screen.queryByRole('alert'), typed).toBeNull();
      expect(emailField().getAttribute('aria-invalid'), typed).toBeNull();
      // An empty email is where the person starts; a typed one moves them on to the password.
      expect(document.activeElement, typed).toBe(focus === 'email' ? emailField() : passwordField());
    }
    expect(mobile.requestOtp).not.toHaveBeenCalled();
    expect(mobile.signInWithPassword).not.toHaveBeenCalled();
  });

  it('checks the email on Sign in and Forgot password, and sends nothing for an invalid one', async () => {
    for (const typed of ['', 'max@']) {
      cleanup();
      resetMobileMocks();
      await reachEmail(typed);
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.entry' }));
      fireEvent.change(passwordField() as HTMLInputElement, { target: { value: 'correct-horse' } });

      for (const action of ['mobileApp.password.signIn', 'mobileApp.password.forgot']) {
        fireEvent.click(screen.getByRole('button', { name: action }));
        const alert = await screen.findByRole('alert');
        expect(alert.textContent, `${typed} ${action}`).toBe('mobileApp.email.invalid');
        expect(alert.parentElement?.id).toBe('mobile-login-email-feedback');
        expect(emailField().getAttribute('aria-invalid'), typed).toBe('true');
        expect(passwordField()?.getAttribute('aria-invalid'), typed).toBeNull();
        expect(passwordField()?.value, typed).toBe('correct-horse');
        // Editing the email clears its error and keeps the password.
        fireEvent.change(emailField(), { target: { value: `${typed}x` } });
        expect(screen.queryByRole('alert'), typed).toBeNull();
        expect(passwordField()?.value, typed).toBe('correct-horse');
        fireEvent.change(emailField(), { target: { value: typed } });
      }
      expect(screen.queryByRole('heading', { name: 'mobileApp.password.forgotTitle' })).toBeNull();
    }
    // In code mode, Send verification code keeps the same check and copy.
    cleanup();
    resetMobileMocks();
    await reachEmail('max@');
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
    expect((await screen.findByRole('alert')).textContent).toBe('mobileApp.email.invalid');
    expect(mobile.requestOtp).not.toHaveBeenCalled();
    expect(mobile.signInWithPassword).not.toHaveBeenCalled();
  });

  it('carries the email both ways and clears the password on returning to code mode', async () => {
    await reachEmail('alex@example.com');
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.entry' }));
    fireEvent.change(passwordField() as HTMLInputElement, { target: { value: 'correct-horse' } });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.show' }));
    fireEvent.change(emailField(), { target: { value: 'sam@example.com' } });
    expect(passwordField()?.value).toBe('correct-horse');

    const returns = [
      () => fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.codeEntry' })),
      () => fireEvent.click(screen.getByRole('button', { name: 'common.back' })),
    ];
    for (const [index, back] of returns.entries()) {
      back();
      expect(passwordField(), `return ${index}`).toBeNull();
      expect(screen.getByRole('button', { name: 'mobileApp.email.send' })).toBeTruthy();
      expect(emailField().value, `return ${index}`).toBe('sam@example.com');
      expect(emailField().getAttribute('autocomplete')).toBe('email');
      expect(document.body.innerHTML).not.toContain('correct-horse');

      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.entry' }));
      const password = passwordField() as HTMLInputElement;
      expect(password.value, `return ${index}`).toBe('');
      expect(password.type, `return ${index}`).toBe('password');
      expect(emailField().value).toBe('sam@example.com');
      fireEvent.change(password, { target: { value: 'correct-horse' } });
    }
  });

  it('moves from the email to the password on Return, and signs in on Return there', async () => {
    const user = userEvent.setup();
    await reachEmail('');
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.entry' }));
    expect(document.activeElement).toBe(emailField());

    await user.type(emailField(), 'alex@example.com{Enter}');
    expect(document.activeElement).toBe(passwordField());
    expect(mobile.signInWithPassword).not.toHaveBeenCalled();
    expect(screen.queryByRole('alert')).toBeNull();

    await user.type(passwordField() as HTMLInputElement, 'correct-horse{Enter}');
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
    expect(mobile.signInWithPassword).toHaveBeenCalledTimes(1);
    expect(mobile.signInWithPassword).toHaveBeenCalledWith('alex@example.com', 'correct-horse');
  });

  it('keeps the email and password through each failure and shows its copy', async () => {
    const cases = [
      { error: { code: 'invalid_credentials' }, alert: 'mobileApp.password.invalid', marked: true, codeFixes: true, wait: 0 },
      { error: { code: 'email_not_confirmed' }, alert: 'mobileApp.password.unconfirmed', marked: false, codeFixes: true, wait: 0 },
      { error: { code: 'rate_limited', retry_after_seconds: 45 }, alert: 'mobileApp.password.rateLimited', marked: false, codeFixes: false, wait: 45 },
      { error: { code: 'rate_limited' }, alert: 'mobileApp.password.rateLimited', marked: false, codeFixes: false, wait: 60 },
      { error: { code: 'network' }, alert: 'mobileApp.errors.network', marked: false, codeFixes: false, wait: 0 },
      { error: { code: 'unexpected_provider_code' }, alert: 'mobileApp.errors.network', marked: false, codeFixes: false, wait: 0 },
      // A session that answered signed out right after the callback stays on this step.
      { result: { status: 'signedOut' } as const, alert: 'mobileApp.errors.network', marked: false, codeFixes: false, wait: 0 },
    ];

    for (const testCase of cases) {
      cleanup();
      resetMobileMocks();
      if (testCase.result) {
        mobile.signInWithPassword.mockResolvedValueOnce(testCase.result);
      } else {
        mobile.signInWithPassword.mockRejectedValueOnce({ message: 'rejected', ...testCase.error });
      }
      const password = await reachPassword();
      fireEvent.change(password, { target: { value: 'correct-horse' } });
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.signIn' }));

      const alert = await screen.findByRole('alert');
      expect(alert.textContent, testCase.alert).toBe(testCase.alert);
      expect(alert.parentElement?.id).toBe('mobile-login-password-feedback');
      expect(password.value, testCase.alert).toBe('correct-horse');
      expect(password.disabled, testCase.alert).toBe(false);
      expect(emailField().value).toBe('alex@example.com');
      expect(emailField().getAttribute('aria-invalid')).toBeNull();
      expect(password.getAttribute('aria-invalid'), testCase.alert).toBe(testCase.marked ? 'true' : null);
      // The errors an email code fixes add a way to send one.
      expect(Boolean(codeWayControl()), testCase.alert).toBe(testCase.codeFixes);
      const signIn = screen.getByRole('button', {
        name: testCase.wait > 0
          ? `mobileApp.password.retryIn:${testCase.wait}`
          : 'mobileApp.password.signIn',
      }) as HTMLButtonElement;
      expect(signIn.disabled, testCase.alert).toBe(testCase.wait > 0);
      expect(mobile.requestOtp).not.toHaveBeenCalled();
    }
  });

  it('waits out a password rate limit before Sign in is offered again', async () => {
    mobile.signInWithPassword
      .mockRejectedValueOnce({ code: 'rate_limited', message: 'slow down', retry_after_seconds: 1 })
      .mockResolvedValueOnce(signedIn());
    const password = await reachPassword();
    fireEvent.change(password, { target: { value: 'correct-horse' } });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.signIn' }));

    const waiting = await screen.findByRole('button', { name: 'mobileApp.password.retryIn:1' });
    fireEvent.submit(password);
    // Editing stays allowed while Sign in waits.
    fireEvent.change(password, { target: { value: 'correct-horse-2' } });
    expect(password.value).toBe('correct-horse-2');
    expect((waiting as HTMLButtonElement).disabled).toBe(true);
    expect(mobile.signInWithPassword).toHaveBeenCalledTimes(1);

    fireEvent.click(await screen.findByRole(
      'button',
      { name: 'mobileApp.password.signIn' },
      { timeout: 3_000 },
    ));
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
    expect(mobile.signInWithPassword).toHaveBeenLastCalledWith('alex@example.com', 'correct-horse-2');
  });

  it('locks every control while signing in', async () => {
    const signIn = deferred<MobilePasswordSignInResult>();
    mobile.signInWithPassword.mockReturnValueOnce(signIn.promise);
    const password = await reachPassword();
    fireEvent.change(password, { target: { value: 'correct-horse' } });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.signIn' }));

    const busy = screen.getByRole('button', { name: 'mobileApp.password.signingIn' });
    expect(busy.parentElement?.getAttribute('aria-busy')).toBe('true');
    expectScreenLocked();
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.codeEntry' }));
    fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
    fireEvent.change(emailField(), { target: { value: 'sam@example.com' } });
    fireEvent.submit(password);
    expect(passwordField()).toBe(password);
    expect(emailField().value).toBe('alex@example.com');
    expect(mobile.signInWithPassword).toHaveBeenCalledTimes(1);
    expect(mobile.requestOtp).not.toHaveBeenCalled();

    signIn.resolve(signedIn());
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
  });

  it('clears the password and its error on leaving the step', async () => {
    const leaves = [
      { name: 'code mode', leave: () => fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.codeEntry' })) },
      { name: 'forgot', leave: () => fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.forgot' })) },
    ];
    for (const { name, leave } of leaves) {
      cleanup();
      resetMobileMocks();
      mobile.signInWithPassword.mockRejectedValueOnce({ code: 'invalid_credentials', message: 'wrong' });
      const password = await reachPassword();
      fireEvent.change(password, { target: { value: 'correct-horse' } });
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.show' }));
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.signIn' }));
      await screen.findByRole('alert');

      leave();
      expect(screen.queryByRole('alert'), name).toBeNull();
      expect(document.body.innerHTML, name).not.toContain('correct-horse');
      if (name === 'forgot') {
        await screen.findByRole('heading', { name: 'mobileApp.password.forgotTitle' });
        // Back returns to password mode.
        fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
      } else {
        // Code mode, then Back leaves the step for Welcome.
        fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
        fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
        expect(emailField().value, name).toBe('alex@example.com');
        fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.entry' }));
      }

      const again = passwordField() as HTMLInputElement;
      expect(again.value, name).toBe('');
      expect(again.type, name).toBe('password');
      expect(emailField().value, name).toBe('alex@example.com');
      expect(screen.queryByRole('alert'), name).toBeNull();
    }
  });

  it('uses an email code instead through the existing request for the same email', async () => {
    const request = deferred<{ cooldown_seconds: number }>();
    mobile.requestOtp.mockReturnValueOnce(request.promise);
    mobile.signInWithPassword.mockRejectedValueOnce({ code: 'invalid_credentials', message: 'wrong' });
    const password = await reachPassword();
    fireEvent.change(password, { target: { value: 'correct-horse' } });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.signIn' }));
    await screen.findByRole('alert');

    fireEvent.click(codeWayControl() as HTMLElement);
    expect(mobile.requestOtp).toHaveBeenCalledWith('alex@example.com');
    expect(screen.getByRole('button', { name: 'mobileApp.email.sending' })).toBeTruthy();
    expectScreenLocked();

    request.resolve({ cooldown_seconds: 0 });
    const code = await screen.findByLabelText('mobileApp.code.label');
    expect(screen.getByText('alex@example.com')).toBeTruthy();
    expect(document.body.innerHTML).not.toContain('correct-horse');
    // The approved code step: the sixth digit sends it.
    fireEvent.change(code, { target: { value: '123456' } });
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
    expect(mobile.verifyOtp).toHaveBeenCalledWith('alex@example.com', '123456');
    expect(mobile.requestOtp).toHaveBeenCalledTimes(1);
    expect(mobile.signInWithPassword).toHaveBeenCalledTimes(1);
  });

  it('returns Change email on the code step to code mode with the email kept', async () => {
    mobile.signInWithPassword.mockRejectedValueOnce({ code: 'email_not_confirmed', message: 'confirm' });
    const password = await reachPassword();
    fireEvent.change(password, { target: { value: 'correct-horse' } });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.signIn' }));
    await screen.findByRole('alert');
    fireEvent.click(codeWayControl() as HTMLElement);
    fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.code.changeEmail' }));

    expect(screen.getByRole('button', { name: 'mobileApp.email.send' })).toBeTruthy();
    expect(passwordField()).toBeNull();
    expect(emailField().value).toBe('alex@example.com');
  });

  it('offers a code or Account security in Safari when the password is forgotten', async () => {
    await reachPassword();
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.forgot' }));
    expect(await screen.findByRole('heading', { name: 'mobileApp.password.forgotTitle' })).toBeTruthy();
    expect(screen.getByText('alex@example.com')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.openInSafari' }));
    expect(mobile.openExternal).toHaveBeenCalledWith('https://avibe.bot/app/account/security');

    mobile.requestOtp.mockRejectedValueOnce({ code: 'network', message: 'offline' });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
    expect((await screen.findByRole('alert')).textContent).toBe('mobileApp.errors.network');
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
    expect(await screen.findByLabelText('mobileApp.code.label')).toBeTruthy();
    expect(mobile.requestOtp).toHaveBeenCalledTimes(2);
    expect(mobile.requestOtp).toHaveBeenLastCalledWith('alex@example.com');
    expect(mobile.signInWithPassword).not.toHaveBeenCalled();
  });

  it('uses browser wording and returns from the weak-password notice to an empty password field on Android', async () => {
    mobile.platform.mockReturnValue('android');
    mobile.signInWithPassword.mockResolvedValueOnce({
      ...signedIn(),
      weak_password: { reasons: ['length'] },
    });
    await reachPassword();
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.forgot' }));
    expect(await screen.findByText('signIn.desktop.newPasswordBody')).toBeTruthy();
    expect(screen.queryByText('mobileApp.password.newPasswordBody')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
    fireEvent.change(await screen.findByLabelText('mobileApp.password.label'), { target: { value: 'example' } });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.signIn' }));
    expect(await screen.findByRole('button', { name: 'signIn.desktop.changeInBrowser' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
    expect((await screen.findByLabelText('mobileApp.password.label') as HTMLInputElement).value).toBe('');
    expect(mobile.logout).toHaveBeenCalledTimes(1);
  });

  it('returns from the installation guide to the full instance list on iOS', async () => {
    mobile.bootstrap.mockResolvedValueOnce(signedIn());
    render(<MobileOnboarding />);
    fireEvent.click(await screen.findByRole('button', { name: /mobileApp\.sheet\.add/ }));
    await screen.findByRole('heading', { name: 'mobileApp.empty.title' });
    fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
  });

  it('shows a weak-password notice once, after the second factor and before the instances', async () => {
    mobile.signInWithPassword.mockResolvedValueOnce({
      ...owed({ methods: ['totp'] }),
      weak_password: { reasons: ['pwned'] },
    });
    const password = await reachPassword();
    fireEvent.change(password, { target: { value: 'correct-horse' } });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.signIn' }));

    // The second factor comes first, unchanged.
    const code = await screen.findByLabelText('mobileApp.twoFactor.totpLabel');
    expect(screen.queryByRole('heading', { name: 'mobileApp.password.weakTitle' })).toBeNull();
    fireEvent.change(code, { target: { value: '287082' } });

    expect(await screen.findByRole('heading', { name: 'mobileApp.password.weakTitle' })).toBeTruthy();
    expect(mobile.verifySecondFactor).toHaveBeenCalledWith('totp', '287082');
    expect(screen.getByText('mobileApp.password.weakPwned')).toBeTruthy();
    expect(screen.getByText('alexander.with.a.very.long.address@example.com')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.changeInSafari' }));
    expect(mobile.openExternal).toHaveBeenCalledWith('https://avibe.bot/app/account/security');

    fireEvent.click(screen.getByRole('button', { name: 'common.continue' }));
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
    // Once: a later session read goes straight to the instances.
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.instances.refresh' }));
    await waitFor(() => expect(mobile.refresh).toHaveBeenCalledTimes(1));
    await settle();
    expect(screen.queryByRole('heading', { name: 'mobileApp.password.weakTitle' })).toBeNull();
    expect(screen.getByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
  });

  it('names the password rules for other weak reasons and skips the notice without one', async () => {
    mobile.signInWithPassword.mockResolvedValueOnce({
      ...signedIn(),
      weak_password: { reasons: ['length'] },
    });
    let password = await reachPassword();
    fireEvent.change(password, { target: { value: 'short' } });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.signIn' }));
    expect(await screen.findByText('mobileApp.password.weakRules')).toBeTruthy();
    expect(screen.queryByText('mobileApp.password.weakPwned')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'common.continue' }));
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
    cleanup();

    resetMobileMocks();
    password = await reachPassword();
    fireEvent.change(password, { target: { value: 'correct-horse' } });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.signIn' }));
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
    expect(screen.queryByRole('heading', { name: 'mobileApp.password.weakTitle' })).toBeNull();
  });

  it('gives a new password sign-in its own second-factor throttle window', async () => {
    const user = userEvent.setup();
    mobile.bootstrap.mockResolvedValueOnce(owed({ methods: ['totp'] }));
    mobile.verifySecondFactor.mockRejectedValueOnce({
      code: 'rate_limited',
      message: 'slow down',
      retry_after_seconds: 900,
    });
    render(<MobileOnboarding />);
    await user.type(await screen.findByLabelText('mobileApp.twoFactor.totpLabel'), '287082');
    expect((await screen.findByRole('alert')).textContent).toBe('mobileApp.twoFactor.rateLimited:15');
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.twoFactor.differentAccount' }));

    // The next account signs in with its password and owes its own second factor.
    mobile.signInWithPassword.mockResolvedValueOnce(owed({ methods: ['totp'], email: 'sam@example.com' }));
    fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    fireEvent.change(screen.getByLabelText('mobileApp.email.label'), {
      target: { value: 'sam@example.com' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.entry' }));
    fireEvent.change(await screen.findByLabelText('mobileApp.password.label'), {
      target: { value: 'correct-horse' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.signIn' }));

    // Its sixth digit sends the code; the old account's window does not hold it.
    await user.type(await screen.findByLabelText('mobileApp.twoFactor.totpLabel'), '123456');
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
    expect(mobile.verifySecondFactor).toHaveBeenCalledTimes(2);
    expect(mobile.verifySecondFactor).toHaveBeenLastCalledWith('totp', '123456');
  });

  it('drops a pending weak-password notice when the sign-in ends before the instances', async () => {
    mobile.signInWithPassword.mockResolvedValueOnce({
      ...owed({ methods: ['totp'] }),
      weak_password: { reasons: ['pwned'] },
    });
    const password = await reachPassword();
    fireEvent.change(password, { target: { value: 'correct-horse' } });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.password.signIn' }));
    fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.twoFactor.differentAccount' }));

    // A new email sign-in owes no notice for the old password.
    fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    fireEvent.change(screen.getByLabelText('mobileApp.email.label'), {
      target: { value: 'alex@example.com' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
    fireEvent.change(await screen.findByLabelText('mobileApp.code.label'), {
      target: { value: '123456' },
    });
    expect(await screen.findByRole('button', { name: /Personal Avibe/ })).toBeTruthy();
    expect(screen.queryByRole('heading', { name: 'mobileApp.password.weakTitle' })).toBeNull();
    expect(mobile.logout).toHaveBeenCalledTimes(1);
  });

  describe('open-source licenses', () => {
    const licensesData = {
      schema_version: 1 as const,
      native: { state: 'published' as const, release_tag: 'iroh-apple-v1.2.0-1' },
      web: { sha256: 'a'.repeat(64), packages: 1 },
      components: 3,
      sources: [
        {
          version: '0.31.2',
          upstream: 'https://github.com/mozilla/uniffi-rs/tree/0000000000000000000000000000000000000000',
          crates: [
            { name: 'uniffi', registry: 'https://static.crates.io/crates/uniffi/uniffi-0.31.2.crate' },
            { name: 'uniffi_core', registry: 'https://static.crates.io/crates/uniffi_core/uniffi_core-0.31.2.crate' },
          ],
        },
      ],
      groups: [
        {
          title: 'MIT',
          text: 'Copyright (c) 2018 Carl Lerche\n\nPermission is hereby granted.',
          components: [{ name: 'bytes', version: '1.10.1', origin: 'native' as const }],
        },
        {
          title: 'MIT',
          text: 'Permission is hereby granted.',
          components: [
            { name: 'anyhow', version: '1.0.98', origin: 'native' as const },
            { name: 'objc2', version: '0.6.5', origin: 'native' as const, authors: ['Mads Marquart'] },
          ],
        },
      ],
    };

    it('shows no About entry when the App carries no license data', async () => {
      await openAccount('#account');
      await settle();
      expect(screen.queryByRole('button', { name: 'mobileApp.licenses.title' })).toBeNull();
    });

    it('opens the page from Account, keeps each text as its own group, and opens source links natively', async () => {
      appLicenses.load.mockResolvedValue(licensesData);
      mobile.openExternal.mockResolvedValue({ opened: true });
      await openAccount('#account');
      fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.licenses.title' }));

      expect(await screen.findByRole('heading', { name: 'mobileApp.licenses.title' })).toBeTruthy();
      expect(screen.getAllByText('MIT')).toHaveLength(2);
      // Components of one text are listed together, with declared authors for a canonical text.
      expect(
        screen.getByText(
          'mobileApp.licenses.crate:anyhowmobileApp.licenses.separatormobileApp.licenses.withAuthors',
        ),
      ).toBeTruthy();
      expect(screen.getByText('mobileApp.licenses.crate:bytes')).toBeTruthy();
      expect(screen.getByText('Copyright (c) 2018 Carl Lerche')).toBeTruthy();

      fireEvent.click(screen.getByRole('link', { name: 'mobileApp.licenses.sourceFor:mobileApp.licenses.family:uniffi' }));
      fireEvent.click(screen.getByRole('link', { name: 'mobileApp.licenses.archiveFor:mobileApp.licenses.crate:uniffi_core' }));
      expect(mobile.openExternal.mock.calls).toEqual([
        ['https://github.com/mozilla/uniffi-rs/tree/0000000000000000000000000000000000000000'],
        ['https://static.crates.io/crates/uniffi_core/uniffi_core-0.31.2.crate'],
      ]);

      fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
      expect(await screen.findByRole('heading', { name: 'mobileApp.account.title' })).toBeTruthy();
    });
  });
});

// The instance sheet native opens over the selected instance (ui/design: mobile-app/switcher/*).
describe('mobile instance sheet', () => {
  const lab = {
    id: 'lab',
    name: 'Lab',
    host: 'lab-app.avibe.bot',
    url: 'https://lab-app.avibe.bot',
    relationship: 'owner' as const,
    owner_email: null,
    available: true,
  };
  /** Native's snapshot: the selected instance and the rest by recent use on this device. */
  const inSheet = (): Extract<MobileSessionState, { status: 'signedIn' }> => {
    const base = signedIn();
    return { ...base, selected_instance_id: 'owned', instances: [base.instances[0], lab, base.instances[1]] };
  };
  const openSheet = async (state = inSheet(), hash = '#sheet') => {
    window.history.replaceState({}, '', `/${hash}`);
    mobile.bootstrap.mockResolvedValueOnce(state);
    mobile.refresh.mockResolvedValue(state);
    render(<MobileOnboarding />);
    // The sheet's header is drawn from the first frame; the list once the snapshot is read.
    await screen.findByText('mobileApp.sheet.youreIn');
  };
  const rowNames = () => Array.from(document.querySelectorAll('main button'))
    .map((button) => button.textContent ?? '')
    .filter((text) => /Personal Avibe|Lab|Shared Research Avibe/.test(text));

  it('opens on the list over the current instance, never on Account or the first-use page', async () => {
    await openSheet();
    expect(screen.queryByRole('heading', { name: 'mobileApp.account.title', level: 1 })).toBeNull();
    expect(screen.queryByRole('heading', { name: 'mobileApp.instances.title' })).toBeNull();
    expect(screen.getByText('mobileApp.sheet.youreIn')).toBeTruthy();
    // The current instance first, then the others in native's recent order.
    const names = ['Personal Avibe', 'Lab', 'Shared Research Avibe'];
    expect(rowNames().map((text) => names.find((name) => text.startsWith(name)))).toEqual([
      'Personal Avibe', 'Lab', 'Shared Research Avibe',
    ]);
    // One background refresh, while the list is already usable.
    await waitFor(() => expect(mobile.refresh).toHaveBeenCalledTimes(1));
  });

  it('scrolls its document, so native can hand a pull at the top to the sheet', async () => {
    await openSheet();
    const main = screen.getByRole('main');
    expect(main.classList.contains('h-dvh')).toBe(false);
    expect(main.classList.contains('overflow-y-auto')).toBe(false);
  });

  it('returns to the current instance with Close or its row, without selecting it again', async () => {
    await openSheet();
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.sheet.close:Personal Avibe' }));
    await waitFor(() => expect(mobile.dismiss).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.sheet.returnTo:Personal Avibe' }));
    await waitFor(() => expect(mobile.dismiss).toHaveBeenCalledTimes(2));
    expect(mobile.selectInstance).not.toHaveBeenCalled();
  });

  it('opens another instance, and reports a failure on its row with a retry', async () => {
    await openSheet();
    const opening = deferred<{ instance: typeof lab }>();
    mobile.selectInstance.mockReturnValueOnce(opening.promise);
    fireEvent.click(screen.getByRole('button', { name: /^(mobileApp.instances.online\s*)?Lab/ }));
    await waitFor(() => expect(mobile.selectInstance).toHaveBeenCalledWith('lab'));
    expect(await screen.findByText('mobileApp.sheet.opening')).toBeTruthy();

    opening.reject({ code: 'network', message: 'The instance did not answer.' });
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toBe('mobileApp.sheet.openFailed:Lab');
    // The list stays; the current instance is still one tap away.
    expect(screen.getByRole('button', { name: 'mobileApp.sheet.returnTo:Personal Avibe' })).toBeTruthy();

    mobile.selectInstance.mockResolvedValueOnce({ instance: lab });
    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    await waitFor(() => expect(mobile.selectInstance).toHaveBeenCalledTimes(2));
    expect(mobile.dismiss).not.toHaveBeenCalled();
  });

  it('explains an offline instance in place instead of opening it', async () => {
    await openSheet();
    const offline = screen.getByRole('button', { name: /Shared Research Avibe/ });
    fireEvent.click(offline);
    expect(offline.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByText('mobileApp.sheet.offlineBody:Shared Research Avibe')).toBeTruthy();
    expect(mobile.selectInstance).not.toHaveBeenCalled();
  });

  it('keeps the list usable when its refresh fails, with a banner that retries', async () => {
    window.history.replaceState({}, '', '/#sheet');
    mobile.bootstrap.mockResolvedValueOnce(inSheet());
    mobile.refresh.mockRejectedValueOnce({ code: 'network', message: 'offline' });
    render(<MobileOnboarding />);
    expect(await screen.findByText('mobileApp.sheet.stale')).toBeTruthy();
    // No blanket "can't reach avibe.bot": the cached list is still there.
    expect(screen.queryByText('mobileApp.errors.network')).toBeNull();
    expect(screen.getByRole('button', { name: /^(mobileApp.instances.online\s*)?Lab/ })).toBeTruthy();

    mobile.refresh.mockResolvedValueOnce(inSheet());
    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    await waitFor(() => expect(screen.queryByText('mobileApp.sheet.stale')).toBeNull());
    expect(mobile.refresh).toHaveBeenCalledTimes(2);
  });

  it('pushes Account and Add inside the sheet, each with a Back the edge swipe presses', async () => {
    await openSheet();
    fireEvent.click(screen.getByRole('button', { name: /alexander\.with\.a\.very\.long/ }));
    await screen.findByRole('heading', { name: 'mobileApp.account.title' });
    // The list already names the current instance; Account does not repeat it.
    expect(screen.queryByText('mobileApp.account.current')).toBeNull();
    // Back names the list it returns to, not the App (ui/design: mobile-app/switcher/account).
    expect(screen.queryByText('mobileApp.brand.name')).toBeNull();
    expect(screen.queryByText('mobileApp.brand.agentOs')).toBeNull();
    const back = screen.getByRole('button', { name: 'mobileApp.sheet.title' });
    expect(back.hasAttribute('data-mobile-back')).toBe(true);
    fireEvent.click(back);
    await screen.findByRole('heading', { name: 'mobileApp.sheet.title' });
    expect(mobile.returnToInstance).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: /mobileApp\.sheet\.add/ }));
    await screen.findByRole('heading', { name: 'mobileApp.empty.title' });
    fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
    await screen.findByRole('heading', { name: 'mobileApp.sheet.title' });
  });

  it('waits for the background refresh before it opens an instance or signs out', async () => {
    const refreshing = deferred<MobileSessionState>();
    window.history.replaceState({}, '', '/#sheet');
    mobile.bootstrap.mockResolvedValueOnce(inSheet());
    mobile.refresh.mockReturnValueOnce(refreshing.promise);
    render(<MobileOnboarding />);
    await screen.findByText('mobileApp.sheet.updating');

    fireEvent.click(screen.getByRole('button', { name: /^(mobileApp.instances.online\s*)?Lab/ }));
    expect(await screen.findByText('mobileApp.sheet.opening')).toBeTruthy();
    // Native runs one account operation at a time: the open waits rather than failing as busy.
    expect(mobile.selectInstance).not.toHaveBeenCalled();
    refreshing.resolve(inSheet());
    await waitFor(() => expect(mobile.selectInstance).toHaveBeenCalledWith('lab'));
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('signs out and refreshes again only once the background refresh has settled', async () => {
    const refreshing = deferred<MobileSessionState>();
    window.history.replaceState({}, '', '/#sheet');
    mobile.bootstrap.mockResolvedValueOnce(inSheet());
    mobile.refresh.mockReturnValueOnce(refreshing.promise);
    render(<MobileOnboarding />);
    await screen.findByText('mobileApp.sheet.updating');

    fireEvent.click(screen.getByRole('button', { name: /mobileApp\.sheet\.add/ }));
    fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.empty.refresh' }));
    await Promise.resolve();
    expect(mobile.refresh).toHaveBeenCalledTimes(1);
    refreshing.resolve(inSheet());
    await waitFor(() => expect(mobile.refresh).toHaveBeenCalledTimes(2));
    cleanup();

    resetMobileMocks();
    const again = deferred<MobileSessionState>();
    window.history.replaceState({}, '', '/#sheet');
    mobile.bootstrap.mockResolvedValueOnce(inSheet());
    mobile.refresh.mockReturnValueOnce(again.promise);
    render(<MobileOnboarding />);
    await screen.findByText('mobileApp.sheet.updating');
    fireEvent.click(screen.getByRole('button', { name: /alexander\.with\.a\.very\.long/ }));
    fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.account.signOut' }));
    await Promise.resolve();
    expect(mobile.logout).not.toHaveBeenCalled();
    again.resolve(inSheet());
    await waitFor(() => expect(mobile.logout).toHaveBeenCalledTimes(1));
  });

  it('joins a second refresh to the one in flight', async () => {
    const refreshing = deferred<MobileSessionState>();
    window.history.replaceState({}, '', '/#sheet');
    mobile.bootstrap.mockResolvedValueOnce(inSheet());
    mobile.refresh.mockReturnValueOnce(refreshing.promise);
    render(<MobileOnboarding />);
    await screen.findByText('mobileApp.sheet.updating');
    fireEvent.click(screen.getByRole('button', { name: /Shared Research Avibe/ }));
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.sheet.refreshList' }));
    await Promise.resolve();
    expect(mobile.refresh).toHaveBeenCalledTimes(1);

    refreshing.resolve(inSheet());
    await waitFor(() => expect(screen.queryByText('mobileApp.sheet.updating')).toBeNull());
    expect(screen.queryByText('mobileApp.sheet.stale')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /^(mobileApp.instances.online\s*)?Lab/ }));
    await waitFor(() => expect(mobile.selectInstance).toHaveBeenCalledWith('lab'));
  });

  it('returns a refresh from Add an instance to the sheet list', async () => {
    await openSheet();
    await waitFor(() => expect(mobile.refresh).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole('button', { name: /mobileApp\.sheet\.add/ }));
    await screen.findByRole('heading', { name: 'mobileApp.empty.title' });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.empty.refresh' }));
    await waitFor(() => expect(mobile.refresh).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole('heading', { name: 'mobileApp.sheet.title' })).toBeTruthy();
    // Still the sheet: Close returns to the instance.
    expect(screen.getByRole('button', { name: 'mobileApp.sheet.close:Personal Avibe' })).toBeTruthy();
  });

  it('keeps its sections when a refresh drops the current instance, down to none at all', async () => {
    window.history.replaceState({}, '', '/#sheet');
    mobile.bootstrap.mockResolvedValueOnce(inSheet());
    mobile.refresh.mockResolvedValueOnce({ ...inSheet(), instances: [] });
    render(<MobileOnboarding />);
    expect(await screen.findByText('mobileApp.sheet.noOthers')).toBeTruthy();
    expect(screen.getByText('mobileApp.sheet.others')).toBeTruthy();
    expect(screen.queryByText('mobileApp.sheet.youreIn')).toBeNull();
  });

  it('opened from the instance name, lists the instances without the account', async () => {
    await openSheet(inSheet(), '#sheet-instances');
    expect(screen.queryByRole('button', { name: /alexander\.with\.a\.very\.long/ })).toBeNull();
    expect(screen.getByRole('button', { name: /^(mobileApp.instances.online\s*)?Lab/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'mobileApp.sheet.close:Personal Avibe' })).toBeTruthy();
    // It scrolls its document, as the avatar's sheet does.
    expect(screen.getByRole('main').classList.contains('overflow-y-auto')).toBe(false);
  });

  // Opened from the avatar where Home's header names the instance (ui/design: mobile-app/switcher/b-account).
  describe('opened on the Account page', () => {
    const openAccountRoot = async () => {
      window.history.replaceState({}, '', '/#sheet-account');
      mobile.bootstrap.mockResolvedValueOnce(inSheet());
      mobile.refresh.mockResolvedValue(inSheet());
      render(<MobileOnboarding />);
      await screen.findByText('mobileApp.account.signedInAs');
    };

    it('pushes Account and data inside the sheet, whose Back names Account for the edge swipe', async () => {
      await openAccountRoot();
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.accountData.title' }));
      await screen.findByRole('heading', { name: 'mobileApp.accountData.title', level: 1 });
      const back = document.querySelector('[data-mobile-back]') as HTMLButtonElement;
      expect(back.textContent).toBe('mobileApp.account.title');
      expect(screen.getByRole('button', { name: 'mobileApp.account.delete' })).toBeTruthy();

      fireEvent.click(back);
      await screen.findByRole('heading', { name: 'mobileApp.account.title', level: 1 });
      expect(document.querySelector('[data-mobile-back]')).toBeNull();
    });

    it('switches instance from the sheet\'s Account to its list, whose account row leads back', async () => {
      await openAccountRoot();
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.account.switch' }));
      await screen.findByText('mobileApp.sheet.youreIn');
      expect(screen.getByText('Personal Avibe')).toBeTruthy();
      fireEvent.click(screen.getByRole('button', { name: /alexander\.with\.a\.very\.long\.address@example\.com/ }));
      await screen.findByRole('heading', { name: 'mobileApp.account.title', level: 1 });
    });

    it('offers Switch instance only on the Account the avatar\'s sheet opens on', async () => {
      await openSheet();
      fireEvent.click(screen.getByRole('button', { name: /alexander\.with\.a\.very\.long\.address@example\.com/ }));
      await screen.findByRole('heading', { name: 'mobileApp.account.title', level: 1 });
      // Account pushed from the list has Back to it instead.
      expect(screen.queryByRole('button', { name: 'mobileApp.account.switch' })).toBeNull();
    });

    it('is the sheet\'s root: Account with Close, and no Back for the edge swipe to press', async () => {
      await openAccountRoot();
      expect(screen.getByRole('heading', { name: 'mobileApp.account.title', level: 1 })).toBeTruthy();
      expect(screen.queryByRole('button', { name: 'mobileApp.sheet.title' })).toBeNull();
      expect(screen.queryByRole('button', { name: 'common.back' })).toBeNull();
      expect(document.querySelector('[data-mobile-back]')).toBeNull();
      // Not the list, and not the full-screen Account with its current instance.
      expect(screen.queryByText('mobileApp.sheet.youreIn')).toBeNull();
      expect(screen.queryByText('mobileApp.account.current')).toBeNull();
      expect(screen.getByRole('main').classList.contains('overflow-y-auto')).toBe(false);

      fireEvent.click(screen.getByRole('button', { name: 'common.close' }));
      await waitFor(() => expect(mobile.dismiss).toHaveBeenCalledTimes(1));
      expect(mobile.returnToInstance).not.toHaveBeenCalled();
    });

    it('refreshes once as it opens, and leaves for the full-screen flow when the account signed out elsewhere', async () => {
      await openAccountRoot();
      await waitFor(() => expect(mobile.refresh).toHaveBeenCalledTimes(1));
      cleanup();

      resetMobileMocks();
      window.history.replaceState({}, '', '/#sheet-account');
      mobile.bootstrap.mockResolvedValueOnce(inSheet());
      mobile.refresh.mockResolvedValueOnce({ status: 'signedOut' });
      render(<MobileOnboarding />);
      expect(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' })).toBeTruthy();
      expect(mobile.refresh).toHaveBeenCalledTimes(1);
    });

    it('draws Account\'s title and Close from the first frame', () => {
      window.history.replaceState({}, '', '/#sheet-account');
      mobile.bootstrap.mockReturnValueOnce(new Promise(() => {}));
      render(<MobileOnboarding />);
      expect(screen.getByRole('heading', { name: 'mobileApp.account.title', level: 1 })).toBeTruthy();
      expect((screen.getByRole('button', { name: 'common.close' }) as HTMLButtonElement).disabled).toBe(true);
    });

    it('pushes the licenses and comes back to the Account root', async () => {
      appLicenses.load.mockResolvedValue({
        schema_version: 1,
        native: { state: 'published', release_tag: 'iroh-apple-v1.2.0-1' },
        web: { sha256: 'a'.repeat(64), packages: 1 },
        components: 0,
        sources: [],
        groups: [],
      });
      await openAccountRoot();
      // The sheet's one refresh as it opens (on a timer): let it run before going anywhere.
      await waitFor(() => expect(mobile.refresh).toHaveBeenCalledTimes(1));
      fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.licenses.title' }));
      expect(await screen.findByRole('heading', { name: 'mobileApp.licenses.title' })).toBeTruthy();
      fireEvent.click(screen.getByRole('button', { name: 'common.back' }));
      expect(await screen.findByRole('heading', { name: 'mobileApp.account.title', level: 1 })).toBeTruthy();
      expect(screen.getByRole('button', { name: 'common.close' })).toBeTruthy();
      expect(document.querySelector('[data-mobile-back]')).toBeNull();
      // Coming back is not opening: the sheet refreshed once.
      expect(mobile.refresh).toHaveBeenCalledTimes(1);
    });

    it('signs out as the avatar\'s sheet does', async () => {
      await openAccountRoot();
      mobile.logout.mockResolvedValueOnce({ status: 'signedOut' });
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.account.signOut' }));
      await waitFor(() => expect(mobile.logout).toHaveBeenCalledTimes(1));
      expect(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' })).toBeTruthy();
    });
  });

  // The full page with an instance selected but none open, say after one failed to load: the
  // sheet's list in a page (ui/design: mobile-app/switcher/page-switching).
  describe('the full page with a selection', () => {
    const openPage = async (state = inSheet()) => {
      mobile.bootstrap.mockResolvedValueOnce(state);
      render(<MobileOnboarding />);
      await screen.findByText('mobileApp.sheet.youreIn');
    };

    it('shows the sheet\'s list: where you are, then the others by recent use, under the sheet\'s title', async () => {
      await openPage();
      expect(screen.getByRole('heading', { name: 'mobileApp.sheet.title', level: 1 })).toBeTruthy();
      expect(screen.queryByText('mobileApp.sheet.firstRunSubtitle')).toBeNull();
      expect(screen.queryByText('mobileApp.instances.subtitle')).toBeNull();
      expect(screen.getByRole('button', { name: 'mobileApp.sheet.reopen:Personal Avibe' }).textContent)
        .toContain('mobileApp.instances.current');
      expect(screen.getByText('mobileApp.sheet.recent')).toBeTruthy();
      // The others are listed once each; the current instance only in its block.
      expect(screen.getAllByRole('button', { name: /^(mobileApp.instances.online\s*)?Lab/ })).toHaveLength(1);
      expect(screen.queryAllByRole('button', { name: /^(mobileApp.instances.online\s*)?Personal Avibe/ })).toHaveLength(0);
      // Nothing is behind the page to close to.
      expect(screen.queryByRole('button', { name: /mobileApp\.sheet\.close/ })).toBeNull();
      // The account button is the account's initial, as on Home, and opens Account.
      const account = screen.getByRole('button', { name: 'mobileApp.account.title' });
      expect(account.textContent).toBe('A');
      fireEvent.click(account);
      expect(await screen.findByText('mobileApp.account.signedInAs')).toBeTruthy();
    });

    it('opens the current instance again, and reports a failure on its block with a retry', async () => {
      await openPage();
      const opening = deferred<{ instance: MobileInstance }>();
      mobile.selectInstance.mockReturnValueOnce(opening.promise);
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.sheet.reopen:Personal Avibe' }));
      await waitFor(() => expect(mobile.selectInstance).toHaveBeenCalledWith('owned'));
      expect(await screen.findByText('mobileApp.sheet.opening')).toBeTruthy();
      expect(mobile.dismiss).not.toHaveBeenCalled();

      opening.reject({ code: 'network', message: 'The instance did not answer.' });
      expect((await screen.findByRole('alert')).textContent).toBe('mobileApp.sheet.openFailed:Personal Avibe');
      mobile.selectInstance.mockResolvedValueOnce({ instance: inSheet().instances[0] });
      fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
      await waitFor(() => expect(mobile.selectInstance).toHaveBeenCalledTimes(2));
    });

    it('explains a current instance that is offline, in place', async () => {
      const state = inSheet();
      state.instances[0] = { ...state.instances[0], available: false };
      await openPage(state);
      // Tapping explains rather than opens, so the block is named by its lines, offline included.
      expect(screen.queryByRole('button', { name: 'mobileApp.sheet.reopen:Personal Avibe' })).toBeNull();
      const current = screen.getByRole('button', { name: /^Personal Avibe.*mobileApp\.sheet\.offlineLine/ });
      fireEvent.click(current);
      expect(current.getAttribute('aria-expanded')).toBe('true');
      expect(screen.getByText('mobileApp.sheet.offlineBody:Personal Avibe')).toBeTruthy();
      expect(mobile.selectInstance).not.toHaveBeenCalled();
    });

    it('keeps the list under the banner when a refresh fails, and says Updating while it runs', async () => {
      await openPage();
      const refreshing = deferred<MobileSessionState>();
      mobile.refresh.mockReturnValueOnce(refreshing.promise);
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.instances.refresh' }));
      expect(await screen.findByText('mobileApp.sheet.updating')).toBeTruthy();
      refreshing.reject({ code: 'network', message: 'offline' });
      expect(await screen.findByText('mobileApp.sheet.stale')).toBeTruthy();
      expect(screen.queryByText('mobileApp.instances.unavailable')).toBeNull();
      expect(screen.getByRole('button', { name: /^(mobileApp.instances.online\s*)?Lab/ })).toBeTruthy();
      expect(screen.getByRole('button', { name: 'mobileApp.sheet.reopen:Personal Avibe' })).toBeTruthy();

      mobile.refresh.mockResolvedValueOnce(inSheet());
      fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
      await waitFor(() => expect(screen.queryByText('mobileApp.sheet.stale')).toBeNull());
      expect(mobile.refresh).toHaveBeenCalledTimes(2);
    });

    it('over a live instance, returns to it from the current block, as the sheet does', async () => {
      window.history.replaceState({}, '', '/#runtime-account');
      mobile.bootstrap.mockResolvedValueOnce(inSheet());
      render(<MobileOnboarding />);
      fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.account.switch' }));
      fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.sheet.returnTo:Personal Avibe' }));
      await waitFor(() => expect(mobile.returnToInstance).toHaveBeenCalledTimes(1));
      expect(mobile.selectInstance).not.toHaveBeenCalled();
    });

    it('keeps the others under their label when the selected instance left the list', async () => {
      const state = { ...inSheet(), instances: inSheet().instances.slice(1) };
      mobile.bootstrap.mockResolvedValueOnce(state);
      render(<MobileOnboarding />);
      await screen.findByRole('button', { name: /^(mobileApp.instances.online\s*)?Lab/ });
      expect(screen.getByRole('heading', { name: 'mobileApp.sheet.title', level: 1 })).toBeTruthy();
      expect(screen.getByText('mobileApp.sheet.others')).toBeTruthy();
      expect(screen.queryByText('mobileApp.sheet.youreIn')).toBeNull();
    });

    it('on first use lists the rows only: no current block and no recency', async () => {
      mobile.bootstrap.mockResolvedValueOnce(signedIn());
      render(<MobileOnboarding />);
      // The boot page shares the title; the rows say the list is drawn.
      await screen.findByRole('button', { name: /^(mobileApp.instances.online\s*)?Personal Avibe/ });
      expect(screen.getByRole('heading', { name: 'mobileApp.instances.title', level: 1 })).toBeTruthy();
      expect(screen.getByText('mobileApp.sheet.firstRunSubtitle')).toBeTruthy();
      expect(screen.queryByText('mobileApp.sheet.youreIn')).toBeNull();
      expect(screen.queryByText('mobileApp.sheet.others')).toBeNull();
      expect(screen.queryByText('mobileApp.sheet.recent')).toBeNull();
      expect(screen.getByRole('button', { name: /^(mobileApp.instances.online\s*)?Personal Avibe/ })).toBeTruthy();

      // A refresh says Updating above the rows, as the sheet does in its header.
      const refreshing = deferred<MobileSessionState>();
      mobile.refresh.mockReturnValueOnce(refreshing.promise);
      fireEvent.click(screen.getByRole('button', { name: 'mobileApp.instances.refresh' }));
      expect(await screen.findByText('mobileApp.sheet.updating')).toBeTruthy();
      expect(screen.queryByText('mobileApp.sheet.recent')).toBeNull();
      refreshing.resolve(signedIn());
      await waitFor(() => expect(screen.queryByText('mobileApp.sheet.updating')).toBeNull());
    });
  });

  it('pulls to refresh only on the full-screen list', async () => {
    mobile.bootstrap.mockResolvedValueOnce(signedIn());
    render(<MobileOnboarding />);
    await screen.findByRole('heading', { name: 'mobileApp.instances.title' });
    // Once the first read has settled and the list is live.
    await waitFor(() => expect(
      (screen.getByRole('button', { name: 'mobileApp.instances.refresh' }) as HTMLButtonElement).disabled,
    ).toBe(false));
    const main = screen.getByRole('main');
    fireEvent.touchStart(main, { touches: [{ clientY: 10 }] });
    fireEvent.touchMove(main, { touches: [{ clientY: 100 }] });
    expect(screen.getByText('mobileApp.sheet.releaseToRefresh')).toBeTruthy();
    fireEvent.touchEnd(main);
    await waitFor(() => expect(mobile.refresh).toHaveBeenCalledTimes(1));
    // A short pull, or one that starts below the top, refreshes nothing.
    await waitFor(() => expect(
      (screen.getByRole('button', { name: 'mobileApp.instances.refresh' }) as HTMLButtonElement).disabled,
    ).toBe(false));
    fireEvent.touchStart(main, { touches: [{ clientY: 10 }] });
    fireEvent.touchMove(main, { touches: [{ clientY: 40 }] });
    fireEvent.touchEnd(main);
    Object.defineProperty(main, 'scrollTop', { configurable: true, value: 200 });
    fireEvent.touchStart(main, { touches: [{ clientY: 10 }] });
    fireEvent.touchMove(main, { touches: [{ clientY: 100 }] });
    fireEvent.touchEnd(main);
    expect(mobile.refresh).toHaveBeenCalledTimes(1);
    // Scrolling back up to the top counts only the travel past the top as a pull.
    fireEvent.touchStart(main, { touches: [{ clientY: 10 }] });
    fireEvent.touchMove(main, { touches: [{ clientY: 60 }] });
    Object.defineProperty(main, 'scrollTop', { configurable: true, value: 0 });
    fireEvent.touchMove(main, { touches: [{ clientY: 111 }] });
    fireEvent.touchEnd(main);
    expect(mobile.refresh).toHaveBeenCalledTimes(1);
    cleanup();

    resetMobileMocks();
    await openSheet();
    await waitFor(() => expect(mobile.refresh).toHaveBeenCalledTimes(1));
    const sheetMain = screen.getByRole('main');
    fireEvent.touchStart(sheetMain, { touches: [{ clientY: 10 }] });
    fireEvent.touchMove(sheetMain, { touches: [{ clientY: 100 }] });
    fireEvent.touchEnd(sheetMain);
    expect(mobile.refresh).toHaveBeenCalledTimes(1);
  });
});

// A second factor owed at launch, after which native has restored the saved selection (E4).
describe('mobile launch second factor', () => {
  const passAtLaunch = async (
    owedEmail: string | null,
    after: Extract<MobileSessionState, { status: 'signedIn' }>,
  ) => {
    mobile.bootstrap.mockResolvedValueOnce(owed({ email: owedEmail, methods: ['totp'] }));
    mobile.verifySecondFactor.mockResolvedValueOnce(after);
    render(<MobileOnboarding />);
    fireEvent.change(await screen.findByLabelText('mobileApp.twoFactor.totpLabel'), {
      target: { value: '287082' },
    });
    await waitFor(() => expect(mobile.verifySecondFactor).toHaveBeenCalledWith('totp', '287082'));
  };
  const email = signedIn().account.email;

  it('continues into the restored instance', async () => {
    await passAtLaunch(email, { ...signedIn(), selected_instance_id: 'owned' });
    await waitFor(() => expect(mobile.selectInstance).toHaveBeenCalledWith('owned'));
    expect(mobile.selectInstance).toHaveBeenCalledTimes(1);
  });

  it('shows the list when nothing was restored', async () => {
    await passAtLaunch(email, signedIn());
    expect(await screen.findByRole('heading', { name: 'mobileApp.instances.title' })).toBeTruthy();
    expect(mobile.selectInstance).not.toHaveBeenCalled();
  });

  it('shows the list when another account passed', async () => {
    await passAtLaunch('alex@example.com', { ...signedIn(), selected_instance_id: 'owned' });
    expect(await screen.findByRole('heading', { name: 'mobileApp.sheet.title' })).toBeTruthy();
    expect(mobile.selectInstance).not.toHaveBeenCalled();
  });

  it('shows the list after a second factor owed by a sign-in on this page', async () => {
    // Owed at launch, but the person signs in again on this page instead.
    mobile.bootstrap.mockResolvedValueOnce(owed({ email, methods: ['totp'] }));
    mobile.verifyOtp.mockResolvedValueOnce(owed({ email, methods: ['totp'] }));
    mobile.verifySecondFactor.mockResolvedValueOnce({ ...signedIn(), selected_instance_id: 'owned' });
    render(<MobileOnboarding />);
    fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.twoFactor.differentAccount' }));
    fireEvent.click(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    fireEvent.change(screen.getByLabelText('mobileApp.email.label'), { target: { value: email } });
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.email.send' }));
    fireEvent.change(await screen.findByLabelText('mobileApp.code.label'), { target: { value: '123456' } });
    fireEvent.change(await screen.findByLabelText('mobileApp.twoFactor.totpLabel'), {
      target: { value: '287082' },
    });
    expect(await screen.findByRole('heading', { name: 'mobileApp.sheet.title' })).toBeTruthy();
    expect(mobile.selectInstance).not.toHaveBeenCalled();
  });
});

describe('Account Apple Health row', () => {
  it('shows Not connected on iOS, opens the native Health sheet, and updates when synced', async () => {
    window.location.hash = '#account';
    mobile.bootstrap.mockResolvedValueOnce(signedIn());
    mobile.readHealthStatus.mockResolvedValueOnce({
      available: true,
      connected: false,
      synced_instance_id: null,
      synced_instance_name: null,
      can_connect: true,
    });
    mobile.openHealth.mockResolvedValueOnce({
      available: true,
      connected: true,
      synced_instance_id: 'owned',
      synced_instance_name: 'Mac Studio',
      can_connect: true,
    });

    render(<MobileOnboarding />);
    await screen.findByRole('heading', { name: 'mobileApp.account.title' });

    const row = await screen.findByRole('button', { name: /mobileApp\.account\.health/ });
    expect(row.textContent).toContain('mobileApp.account.healthOff');
    expect(row.querySelector('[data-row-value="below"]')).toBeTruthy();

    fireEvent.click(row);
    await waitFor(() => expect(mobile.openHealth).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(row.textContent).toContain('mobileApp.account.healthOn'));
  });

  it('omits the Apple Health row on Android', async () => {
    window.location.hash = '#account';
    mobile.platform.mockReturnValue('android');
    mobile.bootstrap.mockResolvedValueOnce(signedIn());

    render(<MobileOnboarding />);
    await screen.findByRole('heading', { name: 'mobileApp.account.title' });
    expect(mobile.readHealthStatus).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: /mobileApp\.account\.health/ })).toBeNull();
  });
});

describe('sign-in Terms of Use and Privacy Policy line', () => {
  it('stays hidden and keeps original Welcome spacing on iPhone sign-in', async () => {
    mobile.platform.mockReturnValue('ios');
    mobile.bootstrap.mockResolvedValueOnce({ status: 'signedOut', providers: ['google', 'github', 'apple'], passkey: true });
    const view = render(<MobileOnboarding />);
    expect(await screen.findByRole('button', { name: 'mobileApp.welcome.continueWithEmail' })).toBeTruthy();
    expect(screen.queryByText('signIn.legal')).toBeNull();
    expect(screen.queryByRole('button', { name: 'signIn.legal.terms' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'signIn.legal.privacy' })).toBeNull();
    expect(view.container.querySelector('.py-8')).toBeTruthy();
    expect(view.container.querySelector('.py-4')).toBeNull();
  });

  it('opens Terms and Privacy as native pages on Android Welcome, ignores busy retries, and hides on later steps', async () => {
    mobile.platform.mockReturnValue('android');
    mobile.bootstrap.mockResolvedValueOnce({ status: 'signedOut' });
    const view = render(<MobileOnboarding />);
    const terms = await screen.findByRole('button', { name: 'signIn.legal.terms' });
    const privacy = screen.getByRole('button', { name: 'signIn.legal.privacy' });
    expect(view.container.querySelector('.py-4')).toBeTruthy();
    expect(view.container.querySelector('.py-8')).toBeNull();

    fireEvent.click(terms);
    await waitFor(() => expect(mobile.openPage).toHaveBeenCalledWith('termsOfUse'));

    fireEvent.click(privacy);
    await waitFor(() => expect(mobile.openPage).toHaveBeenCalledWith('privacyPolicy'));
    expect(mobile.refresh).not.toHaveBeenCalled();

    // A second press while the Custom Tab is opening answers "busy" and is absorbed silently.
    mobile.openPage.mockRejectedValueOnce({ code: 'busy', message: 'busy' });
    fireEvent.click(terms);
    await waitFor(() => expect(mobile.openPage).toHaveBeenCalledTimes(3));
    expect(screen.queryByRole('alert')).toBeNull();

    // Later sign-in steps do not repeat the line.
    fireEvent.click(screen.getByRole('button', { name: 'mobileApp.welcome.continueWithEmail' }));
    expect(screen.getByLabelText('mobileApp.email.label')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'signIn.legal.terms' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'signIn.legal.privacy' })).toBeNull();
  });
});
