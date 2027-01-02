// The owner's passkey as third way in (docs/plans/new-device-sign-in.md, Part 3): where a page can ask for it, and the asking.
// A passkey belongs to one address, and this one to this Avibe's own: it is made and touched on a page there and nowhere else.
import { useCallback, useEffect, useRef } from 'react';

import { apiFetch } from '@/lib/apiFetch';
import { isDesktopShell } from '@/lib/desktopShell';
import { isStandalonePwa } from '@/lib/platform';

/** What this Avibe asks: to make the key, or to touch it. Good once and for five minutes. `id`: which key to touch. */
export type Question = { do: 'make' | 'touch'; n: string; id?: string };
const ASKED_ANEW_MS = 90_000;

/** Whether this page can ask for the passkey itself. The iPhone App has a word of its own for it, and may do so for addresses under avibe.bot only;
 *  the Desktop app's window cannot, and a page on the home screen has not been tried. */
export function touchesHere(): boolean {
  if (window.location.protocol !== 'https:' || !('PublicKeyCredential' in window) || !navigator.credentials) return false;
  if (window.avibeNative) return (window.avibeNative.capabilities.homePasskey ?? 0) >= 1 && window.location.hostname.endsWith('.avibe.bot');
  return !isDesktopShell() && !isStandalonePwa();
}

/** Whether it can be made from the settings on this page: at the computer itself the browser beside it opens this Avibe's own address. */
export const madeFromHere = (remote: boolean): boolean => !remote || touchesHere();

/** A question that is there before the press: Safari asks for a passkey only straight from one, and the way to this Avibe would lie in between.
 *  `ask`: null while there is no button to press. */
export function useQuestion<T>(ask: (() => Promise<T>) | null): () => Promise<T | null> {
  const held = useRef<{ said: Promise<T>; at: number } | null>(null);
  const fresh = useCallback((now = Date.now()) => held.current !== null && now - held.current.at < ASKED_ANEW_MS, []);
  useEffect(() => {
    if (!ask) return undefined;
    const keep = () => {
      if (document.visibilityState !== 'visible' || fresh()) return;
      const said = ask();
      said.catch(() => undefined);  // Said at the press, which asks once more.
      held.current = { said, at: Date.now() };
    };
    keep();
    const timer = window.setInterval(keep, 5_000);
    document.addEventListener('visibilitychange', keep);
    return () => {
      held.current = null;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', keep);
    };
  }, [ask, fresh]);
  return useCallback(async () => {
    if (!ask) return null;
    const { said } = fresh() && held.current ? held.current : { said: ask() };
    return said.catch(ask);
  }, [ask, fresh]);
}

const bytes = (value: string) => Uint8Array.from(atob(value.replaceAll('-', '+').replaceAll('_', '/')), (each) => each.charCodeAt(0));
const text = (raw: ArrayBuffer) => btoa(String.fromCharCode(...new Uint8Array(raw))).replaceAll('+', '-').replaceAll('/', '_').replaceAll('=', '');

/** In the iPhone App the system did not ask him at all: pressing again there brings nothing. */
export class NeverAsked extends Error {}
const TOO_SOON_MS = 700;

/** The browser asks him for it, and what it gives is the answer this Avibe judges. `name`: how a store of his lists the key. Rejects where he breaks it off,
 *  and this Avibe's log gets the browser's word for it. That word is often the same for a sheet he closed and for one that never came; the time tells them apart. */
export async function touch(question: Question, name: string): Promise<Record<string, unknown>> {
  const began = performance.now();
  const pressed = navigator.userActivation?.isActive;  // Where the question was late, a browser may refuse because the press is too long ago: the next one helps.
  try {
    return await asksHim(question, name);
  } catch (error) {
    const after = Math.round(performance.now() - began);
    void apiFetch('/auth/new-device/passkey', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ broken: { name: String((error as Error | null)?.name), after, do: question.do, pressed } }) }).catch(() => undefined);
    throw window.avibeNative && after < TOO_SOON_MS && pressed !== false ? new NeverAsked() : error;
  }
}

async function asksHim(question: Question, name: string): Promise<Record<string, unknown>> {
  const challenge = bytes(question.n);
  const id = window.location.hostname;
  if (question.do === 'make') {
    // Under another holder at every press: a store puts a key in the place of one with the same, also where this Avibe does not take it.
    const holder = crypto.getRandomValues(new Uint8Array(16));
    const made = await navigator.credentials.create({ publicKey: {
      challenge, rp: { id, name: 'Avibe' }, user: { id: holder, name, displayName: name }, attestation: 'none',
      pubKeyCredParams: [{ type: 'public-key', alg: -7 }, { type: 'public-key', alg: -257 }],
      authenticatorSelection: { residentKey: 'required', requireResidentKey: true, userVerification: 'required' },
    } }) as PublicKeyCredential;
    const said = made.response as AuthenticatorAttestationResponse;
    return { rawId: text(made.rawId), type: made.type, response: {
      clientDataJSON: text(said.clientDataJSON), attestationObject: text(said.attestationObject), transports: said.getTransports?.() ?? [] } };
  }
  const key = await navigator.credentials.get({ publicKey: {
    challenge, rpId: id, allowCredentials: [{ type: 'public-key', id: bytes(question.id ?? '') }], userVerification: 'required' } }) as PublicKeyCredential;
  const said = key.response as AuthenticatorAssertionResponse;
  return { rawId: text(key.rawId), type: key.type, response: {
    clientDataJSON: text(said.clientDataJSON), authenticatorData: text(said.authenticatorData), signature: text(said.signature) } };
}
