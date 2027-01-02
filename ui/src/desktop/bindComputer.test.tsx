// @vitest-environment jsdom
// AV-8: binding this computer in the shell's claim view, which the Workbench's 「开启远程访问」
// opens. Native owns every decision; these tests hold the page to its half: what it calls on its
// own (observe, then one review only when nothing is bound), what only a press calls, and what it
// draws for each native answer. The Account page only reads.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { desktopEn as en } from '../i18n/desktop';
import { AccountApp } from './AccountApp';
import { factorCode } from './useDesktopClaim';
import { DESKTOP_CLIENT_STATE_EVENT, type DesktopClientRequest, type DesktopClientState } from './bridge';
import states from './__fixtures__/instance-client-v1/states.json';
import replies from './__fixtures__/instance-client-v1/replies.json';

const i18n = createInstance();
await i18n.init({ lng: 'en', resources: { en: { translation: en } }, interpolation: { escapeValue: false } });
afterEach(() => { cleanup(); window.history.replaceState(null, '', '/'); vi.unstubAllGlobals(); vi.useRealTimers(); });

const copy = en.desktopAccount.bind;
const signedIn = states.signed_in as unknown as DesktopClientState;
type Action = { type: string } & Record<string, unknown>;
type Answer = unknown | ((action: Action) => unknown);
/** Throwing a `{ code }` is how a Tauri command refuses. */
const refuse = (code: string) => () => { throw { code }; };

/** Every action that can reach avibe.bot with a decision, or resume a sign-in. */
const DECIDING = ['confirm', 'send_proof_code', 'submit_proof_code', 'submit_factor_code', 'submit_factor_passkey', 'finish_totp_setup', 'resume'];

const review = (screen: Record<string, unknown>, revision = 'rev-1') => ({
  revision, account_email: 'xiaoming@example.test', device_name: '小明的 Mac', screen,
});
const NEW = (prefix: string | null, extra: Record<string, unknown> = {}) => ({ state: 'new', prefilled_prefix: 'xiaoming', prefix, taken: false, names: null, ...extra });

function mount(answers: Record<string, Answer>, state: DesktopClientState = signedIn, documentView = 'claim') {
  window.history.replaceState(null, '', `/account/index.html?view=${documentView}`);
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', state);
  const actions: Action[] = [];
  const leaves: string[] = [];
  const invoke = vi.fn(async (command: string, { request }: { request: { action: Action } & Partial<DesktopClientRequest> }) => {
    if (command === 'desktop_client_request') {
      if (['cancel', 'return_local', 'sign_out'].includes(request.action.type)) leaves.push(request.action.type);
      const client = answers[`client:${request.action.type}`];
      if (client !== undefined) {
        actions.push({ ...request.action, type: `client:${request.action.type}` });
        const reply = await (typeof client === 'function' ? (client as (a: Action) => unknown)(request.action) : client);
        return { ...(reply as object), request_id: request.request_id };
      }
      return { ...replies.success, state, request_id: request.request_id };
    }
    const action = request.action;
    actions.push(action);
    const key = command === 'desktop_account_recovery' ? `recovery:${action.type}` : action.type;
    const answer = key in answers ? answers[key] : key === 'recovery:inspect' ? { state: 'unavailable' } : key === 'observe_current_binding' ? { state: 'no_published_binding' } : null;
    return typeof answer === 'function' ? (answer as (a: Action) => unknown)(action) : answer;
  });
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  const view = render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  return { actions, leaves: () => [...leaves], types: () => actions.map((each) => each.type), view };
}

/** The claim view opens its review itself once it has observed nothing bound: wait for the dialog. */
const opened = async () => { await screen.findByRole('dialog'); };
const broadcast = (state: DesktopClientState) => act(async () => {
  window.dispatchEvent(new CustomEvent(DESKTOP_CLIENT_STATE_EVENT, { detail: state }));
});

it('the claim view opens one review by itself, once; re-showing and reconnecting decide nothing', async () => {
  const deciding = Object.fromEntries(DECIDING.map((type) => [type, () => { throw new Error(`${type} without a press`); }]));
  const page = mount({ ...deciding, open: { receipt: 'r' }, read: review(NEW('xiaoming')) });
  await screen.findByText(en.domainField.free);
  // Observe first; open only because nothing is bound. The prefilled name is the read's own.
  expect(page.types()).toEqual(['inspect', 'observe_current_binding', 'open', 'read']);
  // A newer snapshot of the same account (a reconnect, a broadcast) opens nothing again.
  await broadcast({ ...signedIn, revision: signedIn.revision + 1 });
  await broadcast({ ...signedIn, generation: signedIn.generation + 1, revision: signedIn.revision + 2 });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
  expect(page.types().filter((type) => type === 'open')).toEqual(['open']);
  expect(page.types().filter((type) => DECIDING.includes(type))).toEqual([]);
});

it('an accepted sign-in waiting to be saved comes first in the claim view, and nothing resumes without a press', async () => {
  const deciding = Object.fromEntries(DECIDING.map((type) => [type, () => { throw new Error(`${type} without a press`); }]));
  const page = mount({ ...deciding, 'recovery:inspect': { state: 'available', receipt: 'rec-1' } });
  await screen.findByRole('button', { name: en.common.continue });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
  expect(page.types()).toEqual(['inspect']);
});

it.each([
  ['owner_observed', () => screen.findByRole('heading', { name: copy.boundTitle })],
  ['bound_owner_unconfirmed', () => screen.findByText(copy.otherAccount)],
  ['legacy_review_required', () => screen.findByRole('link', { name: 'support@avibe.bot' })],
  ['legacy_recovery_required', () => screen.findByText(copy.repair)],
])('the claim view opens no review over what native observed: %s', async (answer, shown) => {
  const page = mount({ observe_current_binding: { state: answer } });
  await shown();
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
  expect(page.types().filter((type) => type === 'open')).toEqual([]);
});

it('the claim view opens a review only when native observed exactly no_published_binding', async () => {
  const page = mount({ observe_current_binding: { state: 'no_published_binding' }, open: { receipt: 'r' }, read: review(NEW('xiaoming')) });
  await screen.findByText(en.domainField.free);
  expect(page.types().filter((type) => type === 'open')).toEqual(['open']);
});

it.each(['legacy_wait', 'legacy_publication_pending'])('an older attempt (%s) is waited out: Check again, no review', async (answer) => {
  let observes = 0;
  const page = mount({ observe_current_binding: () => { observes += 1; return { state: observes === 1 ? answer : 'no_published_binding' }; },
    open: { receipt: 'r' }, read: review(NEW('xiaoming')) });
  await screen.findByText(copy.problem.busy);
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
  expect(page.types()).not.toContain('open');
  fireEvent.click(screen.getByRole('button', { name: copy.checkAgain }));
  await screen.findByText(en.domainField.free);
  expect(page.types().filter((type) => type === 'open')).toEqual(['open']);
});

it('the claim view sends its one review once: after a failure the way on is closing', async () => {
  const page = mount({ open: { receipt: 'r' }, read: review(NEW('xiaoming')), confirm: refuse('network_unavailable') });
  fireEvent.click(await screen.findByRole('button', { name: copy.confirm }));
  await screen.findByRole('alert');
  expect(screen.queryByRole('button', { name: copy.restart })).toBeNull();
  expect(screen.getAllByRole('button', { name: en.common.close }).length).toBe(2);
  expect(page.types().filter((type) => type === 'open')).toEqual(['open']);
});

it('a failed read of the binding is unknown, never unbound: Check again, no review', async () => {
  let observes = 0;
  const page = mount({ observe_current_binding: () => { observes += 1; if (observes === 1) throw { code: 'network_unavailable' }; return { state: 'no_published_binding' }; },
    open: { receipt: 'r' }, read: review(NEW('xiaoming')) });
  await screen.findByText(copy.unknown);
  expect(page.types()).not.toContain('open');
  fireEvent.click(screen.getByRole('button', { name: copy.checkAgain }));
  await screen.findByText(en.domainField.free);
  expect(page.types().filter((type) => type === 'open')).toEqual(['open']);
});

it('signed out, the claim dialog starts with the App sign-in, then opens the name once', async () => {
  const signedOut = states.signed_out as unknown as DesktopClientState;
  const page = mount({ open: { receipt: 'r' }, read: review(NEW('xiaoming')) }, signedOut);
  const dialog = await screen.findByRole('dialog');
  expect(dialog.querySelector('[data-account-login]')).toBeTruthy();
  // The dialog's own heading over the same ways in; not the App's welcome.
  expect(within(dialog).getByRole('heading', { name: copy.signInTitle })).toBeTruthy();
  expect(within(dialog).queryByRole('img')).toBeNull();
  expect(within(dialog).queryByText(en.mobileApp.welcome.titleLine1)).toBeNull();
  expect(within(dialog).getByRole('button', { name: en.mobileApp.welcome.continueWithEmail })).toBeTruthy();
  expect(within(dialog).getByRole('button', { name: en.common.cancel })).toBeTruthy();
  expect(within(dialog).queryByRole('button', { name: en.desktopAccount.continueLocal })).toBeNull();
  expect(page.types().filter((type) => type !== 'refresh_sign_in_methods')).toEqual([]);
  await broadcast({ ...signedIn, revision: signedOut.revision + 1 });
  await screen.findByText(en.domainField.free);
  expect(page.types().filter((type) => type === 'open')).toEqual(['open']);
});

it('closing the claim dialog cancels its review and returns to the Workbench', async () => {
  const page = mount({ open: { receipt: 'r-close' }, read: review(NEW('xiaoming')) });
  await screen.findByText(en.domainField.free);
  fireEvent.click(screen.getAllByRole('button', { name: en.common.cancel })[0]);
  await waitFor(() => expect(page.actions.find((each) => each.type === 'cancel')).toEqual({ type: 'cancel', receipt: 'r-close' }));
  await waitFor(() => expect(page.leaves()).toEqual(['cancel']));
});

it.each(['header', 'Escape'])('leaving a claim document from its update view (%s) still cancels the review', async (how) => {
  const page = mount({ open: { receipt: 'r-up' }, read: review({ state: 'local_runtime_upgrade_required' }) });
  fireEvent.click(await screen.findByRole('button', { name: en.update.action.check }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  if (how === 'header') fireEvent.click(screen.getByRole('button', { name: en.desktopAccount.backWorkbench }));
  else fireEvent.keyDown(window, { key: 'Escape' });
  await waitFor(() => expect(page.actions.find((each) => each.type === 'cancel')).toEqual({ type: 'cancel', receipt: 'r-up' }));
  await waitFor(() => expect(page.leaves()).toEqual(['cancel']));
});

it('the Account page follows the address native projects after observing it bound', async () => {
  mount({ observe_current_binding: { state: 'owner_observed' } }, { ...signedIn, local: { ...signedIn.local, instance_id: 'mac-1', remote_access: 'off', remote_access_url: null } }, 'account');
  await waitFor(() => expect(document.querySelector('[data-computer-binding="bound"]')).toBeTruthy());
  expect(screen.queryByRole('link', { name: 'xiaoming-app.avibe.bot' })).toBeNull();
  // The connector starts: native publishes remote access on, with its URL.
  await broadcast({ ...signedIn, revision: signedIn.revision + 1,
    local: { ...signedIn.local, instance_id: 'mac-1', remote_access: 'on', remote_access_url: 'https://xiaoming-app.avibe.bot' } });
  expect((await screen.findByRole('link', { name: 'xiaoming-app.avibe.bot' })).getAttribute('href')).toBe('https://xiaoming-app.avibe.bot');
  // Turned off: the address stays, the link goes.
  await broadcast({ ...signedIn, revision: signedIn.revision + 2,
    local: { ...signedIn.local, instance_id: 'mac-1', remote_access: 'off', remote_access_url: 'https://xiaoming-app.avibe.bot' } });
  await waitFor(() => expect(screen.queryByRole('link', { name: 'xiaoming-app.avibe.bot' })).toBeNull());
  expect(screen.getByText('xiaoming-app.avibe.bot')).toBeTruthy();
});

it('a typed second factor native cannot take is corrected in place, never sent', () => {
  expect(factorCode('totp', ' 123 456 ')).toBe('123456');
  expect(factorCode('totp', '12345')).toBeNull();
  expect(factorCode('recovery', 'abcde-12345')).toBe('abcde-12345');
  // Several saved recovery codes pasted at once: longer than native's 32 UTF-16 units.
  expect(factorCode('recovery', 'abcde-12345 fghij-67890 klmno-13579')).toBeNull();
  expect(factorCode('recovery', '   ')).toBeNull();
});

it('the Account page only reads, and shows this computer only when bound', async () => {
  const page = mount({ observe_current_binding: { state: 'owner_observed' } }, signedIn, 'account');
  await waitFor(() => expect(document.querySelector('[data-computer-binding="bound"]')).toBeTruthy());
  expect(page.types()).toEqual(['observe_current_binding']);
  expect(screen.queryByRole('button', { name: copy.action })).toBeNull();
  cleanup();
  for (const state of ['no_published_binding', 'bound_owner_unconfirmed', 'legacy_review_required', 'legacy_recovery_required']) {
    const other = mount({ observe_current_binding: { state }, 'recovery:inspect': { state: 'available', receipt: 'rec' } }, signedIn, 'account');
    await waitFor(() => expect(other.types()).toEqual(['observe_current_binding']));
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect(document.querySelector('[data-computer-binding]')).toBeNull();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(other.types()).toEqual(['observe_current_binding']);
    cleanup();
  }
});

it('binds the exact name the person saw, only when they press Bind', async () => {
  const page = mount({
    open: { receipt: 'receipt-1' },
    read: review(NEW(null)),
    check: (action: Action) => review(NEW(action.prefix as string), 'rev-2'),
    confirm: { state: 'bound' },
  });
  await opened();
  await screen.findByText(en.domainField.free);
  expect(page.types().filter((type) => type !== 'observe_current_binding' && type !== 'inspect')).toEqual(['open', 'read', 'check']);
  fireEvent.click(screen.getByRole('button', { name: copy.confirm }));
  await screen.findByRole('heading', { name: copy.boundTitle });
  expect(page.actions.find((each) => each.type === 'confirm')).toEqual({ type: 'confirm', receipt: 'receipt-1', revision: 'rev-2' });
  expect(document.querySelector('[data-bind-dialog] [data-domain-field]')?.textContent).toBe('xiaoming-app.avibe.bot');
});

it('a name someone else took stays editable and gets no number added', async () => {
  mount({ open: { receipt: 'r' }, read: review(NEW('xiaoming')), confirm: { state: 'name_taken', revision: 'rev-edit' } });
  await opened();
  fireEvent.click(await screen.findByRole('button', { name: copy.confirm }));
  await screen.findByText(en.domainField.taken);
  expect((screen.getByRole('textbox') as HTMLInputElement).value).toBe('xiaoming');
  expect((screen.getByRole('button', { name: copy.confirm }) as HTMLButtonElement).disabled).toBe(true);
});

it('sends the code only on its own press, keeps a wrong code in place, and binds after verification', async () => {
  let codes = 0;
  const page = mount({
    open: { receipt: 'r' }, read: review(NEW('xiaoming')),
    confirm: { state: 'confirmation_required', offer: 'offer-1' },
    send_proof_code: { state: 'mail_accepted', delivery: 'delivery-1' },
    submit_proof_code: () => { codes += 1; if (codes === 1) throw { code: 'invalid_or_expired' }; return { state: 'verification_accepted', submission: 'sub-1' }; },
    review_after_proof: { state: 'bound' },
  });
  await opened();
  fireEvent.click(await screen.findByRole('button', { name: copy.confirm }));
  await screen.findByRole('heading', { name: copy.proofTitle });
  expect(page.types()).not.toContain('send_proof_code');
  fireEvent.click(screen.getByRole('button', { name: copy.sendCode }));
  const field = await screen.findByLabelText(en.mobileApp.code.label);
  const user = userEvent.setup();
  vi.spyOn(navigator.clipboard, 'readText').mockResolvedValue('111111');
  await user.click(screen.getByRole('button', { name: en.mobileApp.code.paste }));
  expect((field as HTMLInputElement).value).toBe('111111');
  expect(page.types()).not.toContain('submit_proof_code');
  fireEvent.click(screen.getByRole('button', { name: en.mobileApp.twoFactor.verify }));
  await screen.findByText(copy.problem.codeInvalid);
  // Still the code step, with the same email's delivery; not a restart.
  fireEvent.change(screen.getByLabelText(en.mobileApp.code.label), { target: { value: '222222' } });
  fireEvent.click(screen.getByRole('button', { name: en.mobileApp.twoFactor.verify }));
  await screen.findByRole('heading', { name: copy.boundTitle });
  const submits = page.actions.filter((each) => each.type === 'submit_proof_code');
  expect(submits.map((each) => [each.delivery, each.code])).toEqual([['delivery-1', '111111'], ['delivery-1', '222222']]);
  expect(page.types().filter((type) => type === 'open' || type === 'confirm' || type === 'send_proof_code')).toEqual(['open', 'confirm', 'send_proof_code']);
  expect(page.actions.find((each) => each.type === 'review_after_proof')).toEqual({ type: 'review_after_proof', receipt: 'r', submission: 'sub-1' });
});

it('after verification, a changed review says what changed and waits for another press', async () => {
  mount({
    open: { receipt: 'r' }, read: review(NEW('xiaoming')),
    confirm: { state: 'confirmation_required', offer: 'o' },
    send_proof_code: { state: 'mail_accepted', delivery: 'd' },
    submit_proof_code: { state: 'verification_accepted', submission: 's' },
    review_after_proof: review(NEW('xiaoming', { taken: true }), 'rev-3'),
  });
  await opened();
  fireEvent.click(await screen.findByRole('button', { name: copy.confirm }));
  fireEvent.click(await screen.findByRole('button', { name: copy.sendCode }));
  fireEvent.change(await screen.findByLabelText(en.mobileApp.code.label), { target: { value: '123456' } });
  fireEvent.click(screen.getByRole('button', { name: en.mobileApp.twoFactor.verify }));
  await screen.findByText(copy.changed.replace('{{fields}}', copy.field.availability));
  await screen.findByText(en.domainField.taken);
});

it('another account owning this computer is told, with nothing more called', async () => {
  const page = mount({ open: { receipt: 'r' }, read: review({ state: 'owner_conflict' }) });
  await opened();
  await screen.findByRole('heading', { name: copy.conflictTitle });
  expect(page.types().filter((type) => DECIDING.includes(type) || type === 'check')).toEqual([]);
});

it('an error is one sentence and one next step, never a code', async () => {
  mount({ open: { receipt: 'r' }, read: review(NEW('xiaoming')), confirm: refuse('authentication_required') });
  await opened();
  fireEvent.click(await screen.findByRole('button', { name: copy.confirm }));
  await screen.findByText(copy.problem.signedOut);
  expect(screen.queryByText(/authentication_required/)).toBeNull();
  expect(screen.getAllByRole('button', { name: en.common.close }).length).toBeGreaterThan(0);
});

it('an accepted sign-in waiting to be saved shows as Continue, resumes only on the press, then opens the name', async () => {
  const page = mount({ 'recovery:inspect': { state: 'available', receipt: 'rec-1' }, 'recovery:resume': { state: 'saved' },
    open: { receipt: 'r' }, read: review(NEW('xiaoming')) });
  const button = await screen.findByRole('button', { name: en.common.continue });
  expect(screen.getByText(copy.recovery)).toBeTruthy();
  expect(page.types()).not.toContain('resume');
  fireEvent.click(button);
  await waitFor(() => expect(page.actions.find((each) => each.type === 'resume')).toEqual({ type: 'resume', receipt: 'rec-1' }));
  await screen.findByText(en.domainField.free);
  expect(page.types().filter((type) => type === 'open')).toEqual(['open']);
  // Saved, it observed again before opening.
  expect(page.types().slice(page.types().indexOf('resume'))).toEqual(['resume', 'observe_current_binding', 'open', 'read']);
});

it('an accepted sign-in saved onto a computer already bound opens no review', async () => {
  let observes = 0;
  const page = mount({ 'recovery:inspect': { state: 'available', receipt: 'rec-2' }, 'recovery:resume': { state: 'saved' },
    observe_current_binding: () => { observes += 1; return { state: 'owner_observed' }; } });
  fireEvent.click(await screen.findByRole('button', { name: en.common.continue }));
  await screen.findByRole('heading', { name: copy.boundTitle });
  expect(observes).toBe(1);
  expect(page.types()).not.toContain('open');
});

/** Opens binding and verifies a code, up to the moment avibe.bot accepted it. */
async function verify() {
  await opened();
  fireEvent.click(await screen.findByRole('button', { name: copy.confirm }));
  fireEvent.click(await screen.findByRole('button', { name: copy.sendCode }));
  fireEvent.change(await screen.findByLabelText(en.mobileApp.code.label), { target: { value: '123456' } });
  fireEvent.click(screen.getByRole('button', { name: en.mobileApp.twoFactor.verify }));
}
const proofAnswers = {
  open: { receipt: 'r' }, read: review(NEW('xiaoming')),
  confirm: { state: 'confirmation_required', offer: 'o' },
  send_proof_code: { state: 'mail_accepted', delivery: 'd' },
  submit_proof_code: { state: 'verification_accepted', submission: 's' },
};

it('waits for the accepted sign-in to be published before reading the ticket again', async () => {
  let published = false;
  const page = mount({ ...proofAnswers, review_after_proof: () => (published ? { state: 'bound' } : { state: 'publishing' }) });
  await verify();
  await screen.findByText(copy.saving);
  expect(screen.queryByText(copy.problem.expired)).toBeNull();
  published = true;
  await broadcast({ ...signedIn, revision: signedIn.revision + 5 });
  await screen.findByRole('heading', { name: copy.boundTitle });
  expect(page.types().filter((type) => type === 'submit_proof_code' || type === 'send_proof_code')).toEqual(['send_proof_code', 'submit_proof_code']);
});

it('a published sign-in that still owes a second factor asks for it, with the same submission', async () => {
  let published = false;
  const page = mount({ ...proofAnswers,
    review_after_proof: () => (published ? refuse('authentication_required')() : { state: 'publishing' }),
    submit_factor_code: { state: 'verification_accepted', submission: 's2' } });
  await verify();
  await screen.findByText(copy.saving);
  published = true;
  await broadcast({ ...signedIn, revision: signedIn.revision + 5,
    account: { ...signedIn.account, status: 'second_factor_required', gate: 'challenge', methods: ['totp'] } });
  const field = await screen.findByLabelText(en.mobileApp.twoFactor.totpLabel, undefined, { timeout: 5000 });
  fireEvent.change(field, { target: { value: '654321' } });
  fireEvent.click(screen.getByRole('button', { name: en.mobileApp.twoFactor.verify }));
  await waitFor(() => expect(page.actions.find((each) => each.type === 'submit_factor_code'))
    .toEqual({ type: 'submit_factor_code', receipt: 'r', submission: 's', method: 'totp', code: '654321' }));
});

it('a recovery code native cannot take is marked wrong in place: nothing sent, the claim stays', async () => {
  const page = mount({ ...proofAnswers, review_after_proof: refuse('authentication_required') });
  await verify();
  await broadcast({ ...signedIn, revision: signedIn.revision + 3,
    account: { ...signedIn.account, status: 'second_factor_required', gate: 'challenge', methods: ['totp'] } });
  fireEvent.click(await screen.findByRole('button', { name: en.mobileApp.twoFactor.useRecovery }, { timeout: 5000 }));
  // Several saved codes pasted at once: over native's 32 UTF-16 units.
  fireEvent.change(await screen.findByLabelText(en.mobileApp.twoFactor.recoveryLabel), { target: { value: 'abcde-12345 fghij-67890 klmno-13579' } });
  fireEvent.click(screen.getByRole('button', { name: en.mobileApp.twoFactor.verify }));
  await screen.findByText(en.mobileApp.twoFactor.recoveryInvalid);
  expect(page.types()).not.toContain('submit_factor_code');
  expect(page.types()).not.toContain('cancel');
  // Still the same claim: a code native takes goes out with its submission.
  fireEvent.change(screen.getByLabelText(en.mobileApp.twoFactor.recoveryLabel), { target: { value: 'abcde-12345' } });
  fireEvent.click(screen.getByRole('button', { name: en.mobileApp.twoFactor.verify }));
  await waitFor(() => expect(page.actions.find((each) => each.type === 'submit_factor_code'))
    .toEqual({ type: 'submit_factor_code', receipt: 'r', submission: 's', method: 'recovery', code: 'abcde-12345' }));
});

it.each<[string, keyof typeof en.domainField]>([
  ['a', 'short'], ['ab', 'short'], ['a-b', 'short'], ['ab--cd', 'doubleHyphen'], [`${'a'.repeat(47)}`, 'long'], ['-ab', 'hyphenEnds'], ['ab-', 'hyphenEnds'], ['max well', 'invalid'],
])('keeps %s in the field, says why, and never checks it', async (typed, reason) => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const page = mount({ open: { receipt: 'r' }, read: review(NEW('xiaoming')) });
  await opened();
  const field = await screen.findByRole('textbox');
  const checks = page.types().filter((type) => type === 'check').length;
  fireEvent.change(field, { target: { value: typed } });
  await act(async () => { vi.advanceTimersByTime(1000); });
  expect(page.types().filter((type) => type === 'check')).toHaveLength(checks);
  expect((screen.getByRole('textbox') as HTMLInputElement).value).toBe(typed);
  expect(screen.getByText(en.domainField[reason])).toBeTruthy();
  expect((screen.getByRole('button', { name: copy.confirm }) as HTMLButtonElement).disabled).toBe(true);
});

it('an emptied name says nothing, is never checked, and cannot be bound', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const page = mount({ open: { receipt: 'r' }, read: review(NEW('xiaoming')) });
  await opened();
  await screen.findByText(en.domainField.free);
  const checks = page.types().filter((type) => type === 'check').length;
  fireEvent.change(screen.getByRole('textbox'), { target: { value: '' } });
  await act(async () => { vi.advanceTimersByTime(1000); });
  expect(page.types().filter((type) => type === 'check')).toHaveLength(checks);
  expect(document.querySelector('[data-domain-field] [role="status"]')?.textContent).toBe('');
  expect((screen.getByRole('button', { name: copy.confirm }) as HTMLButtonElement).disabled).toBe(true);
});

it('a resumed sign-in that still needs saving keeps its new receipt for the next press', async () => {
  let resumes = 0;
  const page = mount({ 'recovery:inspect': { state: 'available', receipt: 'rec-1' },
    'recovery:resume': () => (++resumes === 1 ? { state: 'available', receipt: 'rec-2' } : { state: 'saved' }) });
  fireEvent.click(await screen.findByRole('button', { name: en.common.continue }));
  await waitFor(() => expect(resumes).toBe(1));
  fireEvent.click(await screen.findByRole('button', { name: en.common.continue }));
  await waitFor(() => expect(page.actions.filter((each) => each.type === 'resume')).toEqual([
    { type: 'resume', receipt: 'rec-1' }, { type: 'resume', receipt: 'rec-2' }]));
});

it('an accepted sign-in stays reachable while its account still owes a second factor', async () => {
  const owing = { ...signedIn, account: { ...signedIn.account, status: 'second_factor_required', gate: 'challenge', methods: ['totp'] } } as DesktopClientState;
  const page = mount({ 'recovery:inspect': { state: 'available', receipt: 'rec-3' } }, owing);
  await screen.findByRole('button', { name: en.common.continue });
  expect(page.types()).toContain('inspect');
  expect(page.types()).not.toContain('observe_current_binding');
});

it('an accepted sign-in stays reachable when the binding cannot be observed', async () => {
  mount({ observe_current_binding: refuse('claim_in_progress'), 'recovery:inspect': { state: 'available', receipt: 'rec-4' } });
  await screen.findByRole('button', { name: en.common.continue });
});

it('recovery codes from a binding hold the document until they are saved', async () => {
  const page = mount({ ...proofAnswers,
    review_after_proof: (action: Action) => (action.submission === 's' ? refuse('authentication_required')() : { state: 'bound' }),
    prepare_totp_setup: { state: 'totp_setup', setup: 'setup-1', manual_key: 'KEY-FIXTURE', qr_payload: 'otpauth://totp/fixture' },
    finish_totp_setup: { state: 'enrollment_accepted', submission: 's2', recovery: { state: 'issued', codes: ['•••••-••001', '•••••-••002'] } } });
  await verify();
  await broadcast({ ...signedIn, revision: signedIn.revision + 3,
    account: { ...signedIn.account, status: 'second_factor_required', gate: 'enroll', methods: [] } });
  fireEvent.click(await screen.findByRole('button', { name: en.desktopAccount.addAuthenticator }, { timeout: 5000 }));
  const field = await screen.findByLabelText(en.desktopAccount.authenticatorCode);
  const user = userEvent.setup();
  vi.spyOn(navigator.clipboard, 'readText').mockResolvedValue('012345');
  await user.click(screen.getByRole('button', { name: en.mobileApp.code.paste }));
  expect((field as HTMLInputElement).value).toBe('012345');
  expect(page.types()).not.toContain('finish_totp_setup');
  fireEvent.click(screen.getByRole('button', { name: en.desktopAccount.finishFactor }));
  await screen.findByText('•••••-••001');
  expect(screen.queryByRole('button', { name: en.desktopAccount.backWorkbench })).toBeNull();
  fireEvent.keyDown(window, { key: 'Escape' });
  fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
  expect(screen.getByText('•••••-••001')).toBeTruthy();
  expect(page.actions.some((each) => each.type === 'cancel')).toBe(false);
  fireEvent.click(screen.getByRole('button', { name: en.desktopAccount.savedCodes }));
  await screen.findByRole('heading', { name: copy.boundTitle }, { timeout: 5000 });
});

it('an authenticator setup finishing holds the document until its recovery codes are drawn', async () => {
  let answer: (value: unknown) => void = () => {};
  const page = mount({ ...proofAnswers,
    review_after_proof: (action: Action) => (action.submission === 's' ? refuse('authentication_required')() : { state: 'bound' }),
    prepare_totp_setup: { state: 'totp_setup', setup: 'setup-1', manual_key: 'KEY-FIXTURE', qr_payload: 'otpauth://totp/fixture' },
    finish_totp_setup: () => new Promise((resolve) => { answer = resolve; }) });
  await verify();
  await broadcast({ ...signedIn, revision: signedIn.revision + 3,
    account: { ...signedIn.account, status: 'second_factor_required', gate: 'enroll', methods: [] } });
  fireEvent.click(await screen.findByRole('button', { name: en.desktopAccount.addAuthenticator }, { timeout: 5000 }));
  fireEvent.change(await screen.findByLabelText(en.desktopAccount.authenticatorCode), { target: { value: '123456' } });
  fireEvent.click(screen.getByRole('button', { name: en.desktopAccount.finishFactor }));
  await waitFor(() => expect(page.types()).toContain('finish_totp_setup'));
  // On its way: no way out, by key, by the dialog or by the header.
  await waitFor(() => expect(screen.queryByRole('button', { name: en.desktopAccount.backWorkbench })).toBeNull());
  fireEvent.keyDown(window, { key: 'Escape' });
  fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
  // The corner close is hidden by style; even pressed, it closes nothing.
  for (const close of screen.queryAllByRole('button', { name: en.common.close })) fireEvent.click(close);
  expect(screen.getByLabelText(en.desktopAccount.authenticatorCode)).toBeTruthy();
  expect(page.actions.some((each) => each.type === 'cancel')).toBe(false);
  expect(page.leaves()).toEqual([]);
  await act(async () => { answer({ state: 'enrollment_accepted', submission: 's2', recovery: { state: 'issued', codes: ['•••••-••003'] } }); });
  await screen.findByText('•••••-••003');
  expect(page.leaves()).toEqual([]);
});

it('an authenticator code that is not six digits stays in place and is never sent', async () => {
  const page = mount({ ...proofAnswers,
    review_after_proof: refuse('authentication_required'),
    prepare_totp_setup: { state: 'totp_setup', setup: 'setup-1', manual_key: 'KEY-FIXTURE', qr_payload: 'otpauth://totp/fixture' } });
  await verify();
  await broadcast({ ...signedIn, revision: signedIn.revision + 3,
    account: { ...signedIn.account, status: 'second_factor_required', gate: 'enroll', methods: [] } });
  fireEvent.click(await screen.findByRole('button', { name: en.desktopAccount.addAuthenticator }, { timeout: 5000 }));
  fireEvent.change(await screen.findByLabelText(en.desktopAccount.authenticatorCode), { target: { value: '12 34' } });
  fireEvent.click(screen.getByRole('button', { name: en.desktopAccount.finishFactor }));
  await screen.findByText(copy.problem.codeInvalid);
  expect(screen.getByText('KEY-FIXTURE')).toBeTruthy();
  expect(page.types()).not.toContain('finish_totp_setup');
});

it('a binding not under this account offers signing in with that account, or checking again', async () => {
  mount({ observe_current_binding: { state: 'bound_owner_unconfirmed' } });
  await screen.findByRole('button', { name: copy.signInOther });
  expect(screen.getByRole('button', { name: copy.checkAgain })).toBeTruthy();
});

it('the instances account card signs out without opening an Account document or sending claim commands', async () => {
  const page = mount({}, signedIn, 'instances');
  fireEvent.click(await screen.findByText(signedIn.account.identity!.email));
  expect(document.querySelector('[data-account-details]')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: en.desktopClient.signOut }));
  expect(page.leaves()).toEqual(['sign_out']);
  expect(page.actions).toEqual([]);
});

it.each(['decision_changed', 'claim_in_progress'])('treats %s after verification as final, asking no more', async (code) => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const page = mount({ ...proofAnswers, review_after_proof: refuse(code) });
    await verify();
    await screen.findByText(code === 'claim_in_progress' ? copy.problem.busy : copy.problem.expired);
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(page.types().filter((type) => type === 'review_after_proof')).toHaveLength(1);
  } finally {
    vi.useRealTimers();
  }
});

it('asks again only while native says publishing, one request at a time', async () => {
  let inFlight = 0; let most = 0; let asks = 0;
  const page = mount({ ...proofAnswers, review_after_proof: async () => {
    inFlight += 1; most = Math.max(most, inFlight); asks += 1;
    await new Promise((resolve) => setTimeout(resolve, 5));
    inFlight -= 1;
    return asks < 3 ? { state: 'publishing' } : { state: 'bound' };
  } });
  await verify();
  await broadcast({ ...signedIn, revision: signedIn.revision + 7 });
  await broadcast({ ...signedIn, revision: signedIn.revision + 8 });
  await screen.findByRole('heading', { name: copy.boundTitle }, { timeout: 5000 });
  expect(most).toBe(1);
  expect(page.types().filter((type) => type === 'submit_proof_code')).toHaveLength(1);
});

it('a factor accepted while an earlier snapshot still owes one waits for this sign-in, then reads the ticket once', async () => {
  const owing = { ...signedIn, account: { ...signedIn.account, status: 'second_factor_required', gate: 'challenge', methods: ['totp'] } } as DesktopClientState;
  let saved = false;
  let afterSave = 0;
  const page = mount({ ...proofAnswers,
    review_after_proof: (action: Action) => {
      if (action.submission === 's') return refuse('authentication_required')();
      if (!saved) return { state: 'publishing' };
      afterSave += 1;
      return { state: 'bound' };
    },
    submit_factor_code: { state: 'verification_accepted', submission: 's2' } });
  await verify();
  // The email code's sign-in is published and owes a factor.
  await broadcast({ ...owing, revision: signedIn.revision + 3 });
  fireEvent.change(await screen.findByLabelText(en.mobileApp.twoFactor.totpLabel), { target: { value: '654321' } });
  fireEvent.click(screen.getByRole('button', { name: en.mobileApp.twoFactor.verify }));
  await screen.findByText(copy.saving);
  // The ordinary save lags: broadcasts still carry the snapshot that owes a factor.
  await broadcast({ ...owing, revision: signedIn.revision + 4 });
  await broadcast({ ...owing, revision: signedIn.revision + 5 });
  expect(screen.queryByLabelText(en.mobileApp.twoFactor.totpLabel)).toBeNull();
  saved = true;
  await broadcast({ ...signedIn, revision: signedIn.revision + 6 });
  await screen.findByRole('heading', { name: copy.boundTitle }, { timeout: 5000 });
  expect(page.types().filter((type) => type === 'submit_factor_code')).toHaveLength(1);
  expect(afterSave).toBe(1);
});

it.each(['passkey_cancelled', 'passkey_unavailable', 'invalid_passkey_assertion'])('a passkey that did not finish (%s) stays for another try with the same submission', async (code) => {
  let tries = 0;
  const page = mount({ ...proofAnswers,
    review_after_proof: (action: Action) => (action.submission === 's' ? refuse('authentication_required')() : { state: 'bound' }),
    submit_factor_passkey: () => (++tries === 1 ? refuse(code)() : { state: 'verification_accepted', submission: 's2' }) });
  await verify();
  await broadcast({ ...signedIn, revision: signedIn.revision + 3,
    account: { ...signedIn.account, status: 'second_factor_required', gate: 'challenge', methods: ['passkey', 'totp'] } });
  fireEvent.click(await screen.findByRole('button', { name: en.mobileApp.twoFactor.usePasskey }, { timeout: 5000 }));
  await screen.findByText(en.mobileApp.twoFactor.passkeyFailed);
  fireEvent.click(screen.getByRole('button', { name: en.mobileApp.twoFactor.usePasskey }));
  await screen.findByRole('heading', { name: copy.boundTitle }, { timeout: 5000 });
  expect(page.actions.filter((each) => each.type === 'submit_factor_passkey').map((each) => each.submission)).toEqual(['s', 's']);
});

it('an unverifiable passkey challenge is final: the claim view closes rather than opening again', async () => {
  mount({ ...proofAnswers,
    review_after_proof: refuse('authentication_required'),
    submit_factor_passkey: refuse('invalid_passkey_challenge') });
  await verify();
  await broadcast({ ...signedIn, revision: signedIn.revision + 3,
    account: { ...signedIn.account, status: 'second_factor_required', gate: 'challenge', methods: ['passkey'] } });
  fireEvent.click(await screen.findByRole('button', { name: en.mobileApp.twoFactor.usePasskey }, { timeout: 5000 }));
  await screen.findByRole('alert');
  expect(screen.queryByRole('button', { name: copy.restart })).toBeNull();
  expect(screen.getAllByRole('button', { name: en.common.close }).length).toBe(2);
});

it('a real 429 on a second factor waits in place with its own time', async () => {
  mount({ ...proofAnswers,
    review_after_proof: refuse('authentication_required'),
    submit_factor_passkey: () => { throw { code: 'rate_limited', retry_after_seconds: 120 }; } });
  await verify();
  await broadcast({ ...signedIn, revision: signedIn.revision + 3,
    account: { ...signedIn.account, status: 'second_factor_required', gate: 'challenge', methods: ['passkey', 'totp'] } });
  fireEvent.click(await screen.findByRole('button', { name: en.mobileApp.twoFactor.usePasskey }, { timeout: 5000 }));
  await screen.findByText(en.mobileApp.twoFactor.rateLimited.replace('{{count}}', '2'));
  expect(screen.getByRole('button', { name: en.mobileApp.twoFactor.usePasskey })).toBeTruthy();
});

it('a new generation while an action is on its way leaves the dialog usable', async () => {
  let answer: (value: unknown) => void = () => {};
  mount({ open: () => new Promise((resolve) => { answer = resolve; }) });
  await opened();
  await screen.findByRole('heading', { name: copy.title });
  await broadcast({ ...signedIn, generation: signedIn.generation + 1, revision: signedIn.revision + 1 });
  await act(async () => { answer({ receipt: 'late' }); });
  // The old review's reply is dropped; its one review was sent, so the way on is closing.
  await screen.findByRole('alert');
  expect(screen.queryByRole('button', { name: copy.restart })).toBeNull();
  expect(screen.getAllByRole('button', { name: en.common.close }).every((each) => !(each as HTMLButtonElement).disabled)).toBe(true);
});

it('a review that changed in no field it shows still says it changed, and waits for a press', async () => {
  const page = mount({ ...proofAnswers, review_after_proof: review(NEW('xiaoming', { prefilled_prefix: 'xiaoming-mac' }), 'rev-9') });
  await verify();
  await screen.findByText(copy.changedPlain);
  expect(page.types().filter((type) => type === 'confirm')).toHaveLength(1);
  fireEvent.click(screen.getByRole('button', { name: copy.confirm }));
  await waitFor(() => expect(page.actions.filter((each) => each.type === 'confirm').at(-1)).toEqual({ type: 'confirm', receipt: 'r', revision: 'rev-9' }));
});

it('a 429 on the email code waits in place', async () => {
  mount({ ...proofAnswers, submit_proof_code: () => { throw { code: 'rate_limited', retry_after_seconds: 30 }; } });
  await verify();
  await screen.findByText(en.mobileApp.code.rateLimited);
  expect(screen.getByLabelText(en.mobileApp.code.label)).toBeTruthy();
});

it('a 429 keeps the step locked until its wait ends', async () => {
  let tries = 0;
  const page = mount({ ...proofAnswers,
    review_after_proof: refuse('authentication_required'),
    submit_factor_code: () => { tries += 1; if (tries === 1) throw { code: 'rate_limited', retry_after_seconds: 1 }; return { state: 'verification_accepted', submission: 's2' }; } });
  await verify();
  await broadcast({ ...signedIn, revision: signedIn.revision + 3,
    account: { ...signedIn.account, status: 'second_factor_required', gate: 'challenge', methods: ['totp'] } });
  fireEvent.change(await screen.findByLabelText(en.mobileApp.twoFactor.totpLabel, undefined, { timeout: 5000 }), { target: { value: '111111' } });
  fireEvent.click(screen.getByRole('button', { name: en.mobileApp.twoFactor.verify }));
  await screen.findByText(/Try again in 1 minute/);
  expect((screen.getByLabelText(en.mobileApp.twoFactor.totpLabel) as HTMLInputElement).disabled).toBe(true);
  await waitFor(() => expect((screen.getByLabelText(en.mobileApp.twoFactor.totpLabel) as HTMLInputElement).disabled).toBe(false), { timeout: 3000 });
  expect(page.types().filter((type) => type === 'submit_factor_code')).toHaveLength(1);
});

it('keeps one name check on its way at a time while the person types', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    let inFlight = 0; let most = 0;
    const pending: Array<() => void> = [];
    const page = mount({ open: { receipt: 'r' }, read: review(NEW('xiaoming')),
      check: async (action: Action) => {
        inFlight += 1; most = Math.max(most, inFlight);
        await new Promise<void>((resolve) => { pending.push(resolve); });
        inFlight -= 1;
        return review(NEW(action.prefix as string), `rev-${action.prefix as string}`);
      } });
    await opened();
    const field = await screen.findByRole('textbox');
    fireEvent.change(field, { target: { value: 'maxa' } });
    await act(async () => { await vi.advanceTimersByTimeAsync(450); });
    expect(pending).toHaveLength(1);
    expect(inFlight).toBe(1);
    // While the first check is still in flight, later debounces must queue rather than overlap.
    fireEvent.change(field, { target: { value: 'maxab' } });
    await act(async () => { await vi.advanceTimersByTimeAsync(450); });
    expect(most).toBe(1);
    fireEvent.change(field, { target: { value: 'maxabc' } });
    await act(async () => { await vi.advanceTimersByTimeAsync(450); });
    expect(most).toBe(1);
    // Release the first check; the follow-up check for the latest typed prefix runs next.
    await act(async () => { pending.shift()?.(); });
    await waitFor(() => expect(pending).toHaveLength(1));
    expect(most).toBe(1);
    await act(async () => { pending.shift()?.(); });
    await waitFor(() => expect(screen.getByText(en.domainField.free)).toBeTruthy(), { timeout: 5000 });
    expect((screen.getByRole('textbox') as HTMLInputElement).value).toBe('maxabc');
    expect(most).toBe(1);
    expect(page.actions.filter((each) => each.type === 'check').at(-1)?.prefix).toBe('maxabc');
  } finally {
    vi.useRealTimers();
  }
});

it('a publication that stopped after verification offers the account recovery, not a new code', async () => {
  let inspects = 0;
  const page = mount({ ...proofAnswers, review_after_proof: refuse('decision_changed'),
    'recovery:inspect': () => (++inspects === 1 ? { state: 'unavailable' } : { state: 'available', receipt: 'rec-9' }), 'recovery:resume': { state: 'saved' } });
  await verify();
  const go = await screen.findByRole('button', { name: en.common.continue }, { timeout: 5000 });
  expect(screen.getByText(copy.recovery)).toBeTruthy();
  fireEvent.click(go);
  await waitFor(() => expect(page.actions.find((each) => each.type === 'resume')).toEqual({ type: 'resume', receipt: 'rec-9' }));
  expect(page.types().filter((type) => type === 'send_proof_code')).toHaveLength(1);
});

it('a computer avibe.bot no longer accepts is a dead end that names the support address as a mail link', async () => {
  const page = mount({ open: { receipt: 'r' }, read: refuse('binding_unavailable') });
  await opened();
  const link = await screen.findByRole('link', { name: 'support@avibe.bot' });
  expect(link.getAttribute('href')).toBe('mailto:support@avibe.bot');
  expect(screen.queryByRole('button', { name: copy.restart })).toBeNull();
  expect(page.types().filter((type) => type === 'read')).toHaveLength(1);
});

it('offers held names other than the one already typed', async () => {
  const names = { holding: { limit: 10, held_count: 3, active_count: 1, at_limit: false, reason: null, earliest_release_at: null },
    eligible: [{ prefix: 'maxlab', hostname: 'maxlab-app.avibe.bot', release_at: null }, { prefix: 'maxhome', hostname: 'maxhome-app.avibe.bot', release_at: null }] };
  mount({ open: { receipt: 'r' }, read: review(NEW('maxlab', { prefilled_prefix: 'maxlab', names })) });
  await opened();
  await screen.findByText(en.domainField.reclaim);
  expect(screen.queryByRole('button', { name: 'maxlab' })).toBeNull();
  expect(screen.getByRole('button', { name: 'maxhome' })).toBeTruthy();
});

it('allows typing or picking a held short own name (ab, a-b) while rejecting other short names', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const names = { holding: { limit: 10, held_count: 3, active_count: 1, at_limit: false, reason: null, earliest_release_at: null },
    eligible: [
      { prefix: 'ab', hostname: 'ab-app.avibe.bot', release_at: null },
      { prefix: 'a-b', hostname: 'a-b-app.avibe.bot', release_at: null },
    ] };
  const page = mount({
    open: { receipt: 'r' },
    read: review(NEW('maxwell', { prefilled_prefix: 'maxwell', names })),
    check: (action) => review(NEW(String(action.prefix ?? ''), { prefilled_prefix: 'maxwell', names }), 'rev-2'),
  });
  await opened();
  await screen.findByText(en.domainField.free);

  // Non-held short names (2 chars, or 2 chars + hyphen) stay rejected and are never checked.
  const field = screen.getByRole('textbox');
  for (const shortName of ['xy', 'x-y']) {
    fireEvent.change(field, { target: { value: shortName } });
    await act(async () => { vi.advanceTimersByTime(600); });
    expect(screen.getByText('At least 3 characters')).toBeTruthy();
  }
  expect(page.actions.filter((each) => each.type === 'check')).toHaveLength(0);

  // Clicking the held two-letter chip checks and selects it directly.
  fireEvent.click(screen.getByRole('button', { name: 'ab' }));
  await screen.findByText(en.domainField.reclaim);
  expect((screen.getByRole('textbox') as HTMLInputElement).value).toBe('ab');
  expect(page.actions.filter((each) => each.type === 'check')).toContainEqual({ type: 'check', revision: 'rev-1', prefix: 'ab' });
  expect((screen.getByRole('button', { name: copy.confirm }) as HTMLButtonElement).disabled).toBe(false);

  // Typing a held `a-b` name also checks and settles on reclaim.
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'a-b' } });
  await act(async () => { vi.advanceTimersByTime(600); });
  await screen.findByText(en.domainField.reclaim);
  expect(page.actions.filter((each) => each.type === 'check')).toContainEqual({ type: 'check', revision: 'rev-2', prefix: 'a-b' });
});

it('pressing a take-back chip while a check is already running checks the picked name next', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const names = { holding: { limit: 10, held_count: 3, active_count: 1, at_limit: false, reason: null, earliest_release_at: null },
    eligible: [{ prefix: 'maxhome', hostname: 'maxhome-app.avibe.bot', release_at: null }] };
  let finishFirst!: (value: unknown) => void;
  const page = mount({
    open: { receipt: 'r' },
    read: review(NEW('maxwell', { prefilled_prefix: 'maxwell', names })),
    check: (action) => {
      if (action.prefix === 'maxlab') {
        return new Promise((resolve) => { finishFirst = resolve; });
      }
      return review(NEW(String(action.prefix ?? ''), { prefilled_prefix: 'maxwell', names }), 'rev-3');
    },
  });
  await opened();
  await screen.findByText(en.domainField.free);

  // Type a new name and let its check go in flight.
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'maxlab' } });
  await act(async () => { vi.advanceTimersByTime(450); });
  await waitFor(() => expect(page.actions.filter((each) => each.type === 'check')).toEqual([
    { type: 'check', revision: 'rev-1', prefix: 'maxlab' },
  ]));

  // Press the take-back chip while `maxlab` is still checking: the press is not dropped.
  fireEvent.click(screen.getByRole('button', { name: 'maxhome' }));
  expect((screen.getByRole('textbox') as HTMLInputElement).value).toBe('maxhome');

  // When the first check resolves, showReview immediately checks the picked chip and settles on reclaim.
  await act(async () => { finishFirst(review(NEW('maxlab', { prefilled_prefix: 'maxwell', names }), 'rev-2')); });
  await screen.findByText(en.domainField.reclaim);
  expect(page.actions.filter((each) => each.type === 'check')).toEqual([
    { type: 'check', revision: 'rev-1', prefix: 'maxlab' },
    { type: 'check', revision: 'rev-2', prefix: 'maxhome' },
  ]);
  expect((screen.getByRole('button', { name: copy.confirm }) as HTMLButtonElement).disabled).toBe(false);
});

it.each(['local_instance_conflict', 'pairing_recovery_required'])('an older attempt still holding this computer (%s) says to wait, not to start again', async (code) => {
  mount({ open: { receipt: 'r' }, read: refuse(code) });
  await opened();
  await screen.findByText(copy.problem.busy);
  expect(screen.queryByRole('button', { name: copy.restart })).toBeNull();
});

it('an app that an Agent opened says so, and offers no second try that would end the same', async () => {
  mount({ open: { receipt: 'r' }, read: refuse('agent_opened_this') });
  await opened();
  await screen.findByText(copy.problem.agentOpened);
  expect(screen.queryByRole('button', { name: copy.restart })).toBeNull();
});

it('a sign-in that no longer matches the account asks to sign in again', async () => {
  mount({ open: { receipt: 'r' }, read: review(NEW('xiaoming')), confirm: refuse('subject_mismatch') });
  await opened();
  fireEvent.click(await screen.findByRole('button', { name: copy.confirm }));
  await screen.findByText(copy.problem.signedOut);
});

it('an older record that ended without a result is a dead end on the card: support, no Bind', async () => {
  const page = mount({ observe_current_binding: { state: 'legacy_review_required' } });
  const link = await screen.findByRole('link', { name: 'support@avibe.bot' });
  expect(link.getAttribute('href')).toBe('mailto:support@avibe.bot');
  expect(screen.queryByRole('button', { name: copy.action })).toBeNull();
  expect(page.types().filter((type) => type === 'open')).toEqual([]);
});

it('a 429 while adding an authenticator keeps its key and QR, locked until the wait ends', async () => {
  let finishes = 0;
  mount({ ...proofAnswers,
    review_after_proof: refuse('authentication_required'),
    prepare_totp_setup: { state: 'totp_setup', setup: 'setup-1', manual_key: 'KEY-FIXTURE', qr_payload: 'otpauth://totp/fixture' },
    finish_totp_setup: () => { finishes += 1; throw { code: 'rate_limited', retry_after_seconds: 1 }; } });
  await verify();
  await broadcast({ ...signedIn, revision: signedIn.revision + 3,
    account: { ...signedIn.account, status: 'second_factor_required', gate: 'enroll', methods: [] } });
  fireEvent.click(await screen.findByRole('button', { name: en.desktopAccount.addAuthenticator }, { timeout: 5000 }));
  fireEvent.change(await screen.findByLabelText(en.desktopAccount.authenticatorCode), { target: { value: '123456' } });
  fireEvent.click(screen.getByRole('button', { name: en.desktopAccount.finishFactor }));
  await screen.findByText(/Try again in 1 minute/);
  expect(screen.getByText('KEY-FIXTURE')).toBeTruthy();
  expect((screen.getByLabelText(en.desktopAccount.authenticatorCode) as HTMLInputElement).disabled).toBe(true);
  await waitFor(() => expect((screen.getByLabelText(en.desktopAccount.authenticatorCode) as HTMLInputElement).disabled).toBe(false), { timeout: 3000 });
  expect(finishes).toBe(1);
});

it('an accepted sign-in shown as Continue and cancelled is offered again in the next claim view', async () => {
  const page = mount({ 'recovery:inspect': { state: 'available', receipt: 'rec-5' } });
  await screen.findByRole('button', { name: en.common.continue });
  fireEvent.click(screen.getAllByRole('button', { name: en.common.cancel })[0]);
  await waitFor(() => expect(page.leaves()).toEqual(['cancel']));
  cleanup();
  const again = mount({ 'recovery:inspect': { state: 'available', receipt: 'rec-5' } });
  await screen.findByRole('button', { name: en.common.continue });
  expect([...page.types(), ...again.types()]).not.toContain('open');
  expect([...page.types(), ...again.types()]).not.toContain('resume');
});

// 升级并重试 (owner, 2026-11-25): Avibe on this computer is too old for the claim protocol.
const TOO_OLD = refuse('local_runtime_too_old');
/** desktop_client_request's reply to upgrade_local_runtime. */
const upgradeReply = (outcome: 'upgraded' | 'desktop_update' | string, state: DesktopClientState = signedIn) => outcome === 'upgraded' || outcome === 'desktop_update'
  ? { ...replies.success, state: { ...state, revision: state.revision + 1 }, ok: true, result: { type: 'local_runtime_upgrade', state: outcome } }
  : { ...replies.success, state: { ...state, revision: state.revision + 1 }, ok: false, error: { code: outcome } };
describe('upgrade and retry', () => {
  it('says one plain sentence about this computer, with 升级并重试 first and 继续使用本机 second', async () => {
    mount({ observe_current_binding: TOO_OLD });
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(copy.upgrade)).toBeTruthy();
    expect(within(dialog).queryByRole('alert')).toBeNull();
    expect(dialog.textContent).not.toMatch(/那台电脑|that computer/);
    const buttons = within(dialog).getAllByRole('button').map((each) => each.textContent).filter((text) => text && text !== en.common.close);
    expect(buttons.slice(-2)).toEqual([en.desktopAccount.continueLocal, copy.upgradeAndRetry]);
  });

  it('upgrades, shows 正在升级… meanwhile, then does the step again from observing', async () => {
    let finish: (value: unknown) => void = () => {};
    let observes = 0;
    const page = mount({
      observe_current_binding: () => { observes += 1; if (observes === 1) throw { code: 'local_runtime_too_old' }; return { state: 'no_published_binding' }; },
      'client:upgrade_local_runtime': () => new Promise((resolve) => { finish = resolve; }),
      open: { receipt: 'r' }, read: review(NEW('xiaoming')),
    });
    fireEvent.click(await screen.findByRole('button', { name: copy.upgradeAndRetry }));
    await screen.findByText(copy.upgrading);
    expect((screen.getByRole('button', { name: copy.upgradeAndRetry }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: en.desktopAccount.continueLocal }) as HTMLButtonElement).disabled).toBe(true);
    await act(async () => { finish(upgradeReply('upgraded')); });
    await screen.findByText(en.domainField.free);
    expect(page.types().filter((type) => type !== 'inspect')).toEqual(['observe_current_binding', 'client:upgrade_local_runtime', 'observe_current_binding', 'open', 'read']);
  });

  it.each(['local_runtime_upgrade_failed', 'local_runtime_upgrade_timed_out', 'local_runtime_still_too_old'])('says it did not upgrade (%s), with the same button', async (code) => {
    const page = mount({ observe_current_binding: TOO_OLD, 'client:upgrade_local_runtime': upgradeReply(code) });
    fireEvent.click(await screen.findByRole('button', { name: copy.upgradeAndRetry }));
    await screen.findByText(copy.upgradeFailed);
    expect(screen.queryByRole('alert')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: copy.upgradeAndRetry }));
    await waitFor(() => expect(page.types().filter((type) => type === 'client:upgrade_local_runtime')).toHaveLength(2));
  });

  it('an upgrade that leaves it still too old says it did not upgrade', async () => {
    mount({ observe_current_binding: TOO_OLD, 'client:upgrade_local_runtime': upgradeReply('upgraded') });
    fireEvent.click(await screen.findByRole('button', { name: copy.upgradeAndRetry }));
    await screen.findByText(copy.upgradeFailed);
  });

  it('a Desktop-managed Avibe is upgraded by the App\'s own update', async () => {
    mount({ observe_current_binding: TOO_OLD, 'client:upgrade_local_runtime': upgradeReply('desktop_update') });
    fireEvent.click(await screen.findByRole('button', { name: copy.upgradeAndRetry }));
    // The App's own update view, in place of the dialog.
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('any other reason to update keeps its own face', async () => {
    mount({ observe_current_binding: refuse('local_runtime_upgrade_required') });
    await screen.findByRole('button', { name: en.update.action.check });
    expect(screen.queryByRole('button', { name: copy.upgradeAndRetry })).toBeNull();
  });

  it('in Instances, this computer too old to name its domain says so on its row and upgrades there', async () => {
    const tooOld = { ...signedIn, local: { ...signedIn.local, instance_id: null, runtime_too_old: true } } as DesktopClientState;
    let answer: (value: unknown) => void = () => {};
    const page = mount({ 'client:upgrade_local_runtime': () => new Promise((resolve) => { answer = resolve; }) }, tooOld, 'instances');
    const row = await screen.findByText(copy.needsUpdate);
    expect(row.closest('[data-this-computer]')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: copy.upgradeAndRetry }));
    await screen.findByText(copy.upgrading);
    await act(async () => { answer(upgradeReply('local_runtime_upgrade_failed', tooOld)); });
    await screen.findByText(copy.upgradeFailed);
    // Told on the row, not as an error on the page.
    expect(screen.queryByRole('alert')).toBeNull();
    expect(page.types()).toEqual(['client:upgrade_local_runtime']);
  });

  it('in Instances, once upgraded the row reads as usual, with nothing done again', async () => {
    const tooOld = { ...signedIn, local: { ...signedIn.local, instance_id: null, runtime_too_old: true } } as DesktopClientState;
    const page = mount({ 'client:upgrade_local_runtime': upgradeReply('upgraded') }, tooOld, 'instances');
    fireEvent.click(await screen.findByRole('button', { name: copy.upgradeAndRetry }));
    await waitFor(() => expect(screen.queryByText(copy.needsUpdate)).toBeNull());
    expect(screen.queryByText(copy.upgradeFailed)).toBeNull();
    expect(page.types()).toEqual(['client:upgrade_local_runtime']);
  });

  it('in Instances, a too-old computer whose domain native could still read shows its row as usual', async () => {
    const known = { ...signedIn, local: { ...signedIn.local, instance_id: 'local-id', runtime_too_old: true } } as DesktopClientState;
    mount({}, known, 'instances');
    await screen.findByRole('heading', { name: en.desktopAccount.instancesTitle });
    expect(screen.queryByRole('button', { name: copy.upgradeAndRetry })).toBeNull();
    expect(screen.queryByText(copy.needsUpdate)).toBeNull();
  });
});

describe('choose in browser (elsewhere)', () => {
  it('hides the line when native does not offer elsewhere', async () => {
    mount({ open: { receipt: 'r' }, read: review(NEW('xiaoming')) });
    await screen.findByText(en.domainField.free);
    expect(screen.queryByRole('button', { name: copy.elsewhere })).toBeNull();
  });

  it('shows the line on name and limit steps when native offers elsewhere, and pressing it hands over to open_elsewhere and closes', async () => {
    for (const screenBody of [
      NEW('xiaoming', { elsewhere: true }),
      { state: 'name_holding_limit_reached', prefilled_prefix: 'xiaoming', names: null, elsewhere: true },
    ]) {
      const page = mount({ open: { receipt: 'r-1' }, read: review(screenBody), open_elsewhere: null });
      const button = await screen.findByRole('button', { name: copy.elsewhere });
      fireEvent.click(button);
      await waitFor(() => expect(page.leaves()).toEqual(['cancel']));
      expect(page.actions.filter((a) => a.type === 'open_elsewhere')).toEqual([{ type: 'open_elsewhere', receipt: 'r-1' }]);
      expect(page.types()).not.toContain('cancel');
      cleanup();
    }
  });

  it('leaves the window untouched when native cannot cancel the claim for open_elsewhere', async () => {
    const page = mount({
      open: { receipt: 'r-2' },
      read: review(NEW('xiaoming', { elsewhere: true })),
      open_elsewhere: refuse('claim_in_progress'),
    });
    const button = await screen.findByRole('button', { name: copy.elsewhere });
    fireEvent.click(button);
    await waitFor(() => expect(page.types()).toContain('open_elsewhere'));
    expect(page.leaves()).toEqual([]);
    expect(screen.getByRole('button', { name: copy.elsewhere })).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('clears pending name checks and shows a problem when browser launch fails after cancel', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const page = mount({
      open: { receipt: 'r-3' },
      read: review(NEW('xiaoming', { elsewhere: true })),
      open_elsewhere: refuse('browser_unavailable'),
    });
    const input = await screen.findByRole('textbox');
    fireEvent.change(input, { target: { value: 'xiaoming-lab' } });
    fireEvent.click(screen.getByRole('button', { name: copy.elsewhere }));
    await screen.findByText(copy.problem.unknown);
    expect(page.leaves()).toEqual([]);
    // Advancing past the 400ms changeName debounce must send no late check on the dead claim.
    await act(async () => { vi.advanceTimersByTime(600); });
    expect(page.types()).not.toContain('check');
  });

  it.each(['expired', 'stale_generation', 'decision_changed'])('tells the person when the claim ended under them (%s)', async (code) => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const page = mount({
      open: { receipt: 'r-4' },
      read: review(NEW('xiaoming', { elsewhere: true })),
      open_elsewhere: refuse(code),
    });
    const input = await screen.findByRole('textbox');
    fireEvent.change(input, { target: { value: 'xiaoming-home' } });
    fireEvent.click(screen.getByRole('button', { name: copy.elsewhere }));
    await screen.findByText(copy.problem.expired);
    expect(page.leaves()).toEqual([]);
    await act(async () => { vi.advanceTimersByTime(600); });
    expect(page.types()).not.toContain('check');
  });

  it('blocks a same-tick click on elsewhere after confirm before React re-renders busy', async () => {
    let settleConfirm: (value: unknown) => void = () => {};
    const page = mount({
      open: { receipt: 'r-5' },
      read: review(NEW('xiaoming', { elsewhere: true })),
      confirm: () => new Promise((resolve) => { settleConfirm = resolve; }),
      open_elsewhere: null,
    });
    // Last to come: the confirm button stands there greyed out while the answer is still being read.
    const elsewhereBtn = await screen.findByRole('button', { name: copy.elsewhere });
    const confirmBtn = screen.getByRole('button', { name: copy.confirm });
    fireEvent.click(confirmBtn);
    fireEvent.click(elsewhereBtn);
    expect(page.types()).toContain('confirm');
    expect(page.types()).not.toContain('open_elsewhere');
    await act(async () => { settleConfirm({ state: 'bound' }); });
    await screen.findByRole('heading', { name: copy.boundTitle });
  });
});
