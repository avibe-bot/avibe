import type { SignInAdapter, SignInOutcome, SignInStep } from '@/sign-in/types';

import {
  canResumeMobileSignIn,
  mobilePlatform,
  refreshMobileSession,
  requestMobileOtp,
  resumeMobileSignIn,
  signInMobileWithPasskey,
  signInMobileWithPassword,
  signInMobileWithProvider,
  type MobileSessionState,
  verifyMobileOtp,
  verifyMobilePasskey,
  verifyMobileSecondFactor,
} from './bridge';
import { EMAIL_ONLY } from './useSignInMethods';

/** The flow's step for the App's session. */
export const mobileSignInStep = (session: MobileSessionState): SignInStep => {
  if (session.status === 'signedOut') return { status: 'signedOut' };
  if (session.status === 'twoFactorRequired') {
    return { status: 'secondFactor', email: session.email, gate: session.gate, methods: session.methods };
  }
  return { status: 'signedIn' };
};

const outcome = (session: MobileSessionState): SignInOutcome<MobileSessionState> => ({
  step: mobileSignInStep(session),
  session,
});

const passwordOutcome = ({ weak_password: weakPassword, ...session }: Awaited<ReturnType<typeof resumeMobileSignIn>>) => ({
  ...outcome(session as MobileSessionState),
  ...(weakPassword ? { weakPassword: weakPassword.reasons } : {}),
});

/**
 * The mobile half of the shared sign-in flow: each call is one closed `avibeMobile` method,
 * whose native coordinator owns the account generation, the account store and late results.
 */
export const mobileSignInAdapter: SignInAdapter<MobileSessionState> = {
  get platform() { return mobilePlatform(); },
  get resume() {
    return canResumeMobileSignIn()
      ? async (id: string, email: string | null) => passwordOutcome(await resumeMobileSignIn(id, email))
      : undefined;
  },
  // Email only by itself: the page passes what `useMobileSignInMethods` read from native.
  methods: EMAIL_ONLY,
  requestCode: (email) => requestMobileOtp(email),
  verifyCode: async (email, code, attemptId) => outcome(await verifyMobileOtp(email, code, ...(attemptId ? [attemptId] : []))),
  signInWithPassword: async (email, password, attemptId) =>
    passwordOutcome(await signInMobileWithPassword(email, password, ...(attemptId ? [attemptId] : []))),
  signInWithProvider: async (provider) => outcome(await signInMobileWithProvider(provider)),
  signInWithPasskey: async () => outcome(await signInMobileWithPasskey()),
  verifySecondFactor: async (method, code, attemptId, email) =>
    outcome(attemptId
      ? await verifyMobileSecondFactor(method, code, attemptId, email)
      : await verifyMobileSecondFactor(method, code)),
  verifySecondFactorPasskey: async () => outcome(await verifyMobilePasskey()),
  refresh: async () => outcome(await refreshMobileSession()),
};
