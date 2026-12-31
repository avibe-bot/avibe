import { useEffect } from 'react';
import { useTranslation } from 'react-i18next';

import { useApi } from '../context/ApiContext';
import { useInstanceAuthorization } from '../context/InstanceAuthorizationContext';
import { useToast } from '../context/ToastContext';
import { APP_LANGUAGES, forgetInstanceLanguage, keepLanguage, rememberLanguageChoice } from '../i18n/options';
import { setConfigField } from './configMutations';
import { useLatestRef } from './useLatestRef';

export interface LanguageOption {
  code: string;
  label: string;
}

export interface LanguageSelection {
  languages: LanguageOption[];
  current: LanguageOption;
  /** Apply the pick to this browser immediately, then persist it as the instance
   *  language when that is the caller's to decide. There is no Save button,
   *  so a failed save is reported where the user can act on it instead of being
   *  swallowed under a page that claims changes save themselves. The local
   *  change still stands: the pick they can see is the one they made. */
  select: (code: string) => Promise<void>;
}

/** The interface a language belongs to. Structural on purpose: the key is the
 *  i18n instance itself, the one thing in this stack that lasts as long as the
 *  interface it names. */
type LanguageHost = {
  language: string;
  changeLanguage: (code: string) => unknown;
};

/** What a mounted control lends the operation. Every field is read when a write
 *  actually runs, never captured when it is queued: the control that queued a
 *  save may be gone or replaced when it runs, and the user's authority can
 *  change while a save waits. */
type LanguageConsumer = {
  /** Asked twice on purpose: once as the pick is made, which decides whether it
   *  is an instance decision at all, and again when its write actually runs, so
   *  authority taken away in between is never spent. Neither answer stands in
   *  for the other. */
  canPersist: () => boolean;
  persist: (code: string) => Promise<unknown>;
  reportFailure: (retry: () => void) => void;
};

type LanguageOperation = {
  /** The controls on screen now. Any of them can serve the queue — they read the
   *  same providers — which is the point: the operation belongs to the language,
   *  not to whichever control the user happened to have open. */
  serving: Set<LanguageConsumer>;
  /** The last one to have served, kept after it unmounts so a save already under
   *  way still has an api to finish through. */
  last: LanguageConsumer | null;
  tail: Promise<void>;
  /** Generations, not language codes: A -> B -> A has to stay three decisions,
   *  and a failure has to name the pick that caused it. */
  picks: number;
  latest: number;
  failed: number | null;
  /** The language last asked of the interface, while that change is still on
   *  its way: the Web UI downloads a language's copy before it switches
   *  (src/i18n/app.ts), and the language on screen until then is not what the
   *  interface is becoming. */
  asked: string | null;
};

// MODULE scope on purpose, the way `useCoalescedWrite` owns a chat's writes: the
// language is one instance-wide value and a save outlives the control that
// started it. Settings unmounts the moment the user leaves it, so a queue owned
// by the component let the next control fire a second POST beside the first and
// let the older one commit last. Keyed by the i18n instance rather than by the
// api, because the instance is what the language belongs to and an api object
// need not outlive the change being ordered; a WeakMap rather than a singleton so
// two independent interfaces cannot serialize each other's writes.
const operations = new WeakMap<LanguageHost, LanguageOperation>();

/** The instance behind what a component is holding. `useTranslation` does not
 *  hand out the i18n instance: on every language change it returns a fresh copy
 *  of it — same prototype, same own properties, the instance kept as
 *  `__original` — so the object a control holds is replaced by the very
 *  operation being ordered, exactly like `ApiContext`'s value. Resolved at the
 *  boundary so everything below this line means the instance; a copy is what an
 *  interface looks like from inside a render, not what it is. If a future
 *  react-i18next stops copying, the object already is the instance and this is a
 *  no-op — and the consumer tests fail loudly if neither holds. */
const instanceOf = (held: LanguageHost): LanguageHost =>
  (held as { __original?: LanguageHost }).__original ?? held;

const operationFor = (host: LanguageHost): LanguageOperation => {
  const existing = operations.get(host);
  if (existing) return existing;
  const created: LanguageOperation = {
    serving: new Set<LanguageConsumer>(),
    last: null,
    tail: Promise.resolve(),
    picks: 0,
    latest: 0,
    failed: null,
    asked: null,
  };
  operations.set(host, created);
  return created;
};

/** Asks the interface for a language. When the change lands, or fails, it is no
 *  longer pending; a later request has already taken its place if there was one,
 *  and i18next lets only the latest request land. */
const ask = (host: LanguageHost, operation: LanguageOperation, code: string): void => {
  operation.asked = code;
  void Promise.resolve(host.changeLanguage(code))
    .catch(() => undefined)
    .finally(() => {
      if (operation.asked === code) operation.asked = null;
    });
};

/** The language an interface is becoming: the one asked of it while that change
 *  is pending, otherwise the one it shows. A pick is judged against this, so
 *  going back to the language on screen while another one downloads is still a
 *  pick, and it wins. */
const becoming = (host: LanguageHost): string => operationFor(host).asked ?? host.language;

/** Lends a mounted control to its interface's language operation for as long as
 *  it is on screen. Returns the release, for an effect cleanup. */
export const serveLanguageOperation = (
  held: LanguageHost,
  consumer: LanguageConsumer,
): (() => void) => {
  const operation = operationFor(instanceOf(held));
  operation.serving.add(consumer);
  operation.last = consumer;
  return () => {
    operation.serving.delete(consumer);
  };
};

const activeConsumer = (operation: LanguageOperation): LanguageConsumer | null => {
  let active: LanguageConsumer | null = null;
  for (const consumer of operation.serving) active = consumer;
  return active;
};

const enqueue = (operation: LanguageOperation, code: string, pick: number): Promise<void> => {
  const run = async () => {
    // A pick the user has already moved past is not worth a request.
    if (operation.latest !== pick) return;
    // The control that started this may be gone; the interface still has to
    // finish the save, so fall back to the last one that served. Its authority
    // is read now rather than remembered from when the pick was queued — a
    // write must not outlive the permission behind it. An already-sent request
    // is not recalled; this is about what is still ours to send.
    const consumer = activeConsumer(operation) ?? operation.last;
    if (!consumer || !consumer.canPersist()) return;
    try {
      await consumer.persist(code);
      operation.failed = null;
    } catch {
      if (operation.latest !== pick) return;
      operation.failed = pick;
      consumer.reportFailure(() => retryLanguageSave(operation, code, pick));
    }
  };
  // Both arms run the next save: one refusal must not strand everything queued
  // behind it.
  operation.tail = operation.tail.then(run, run);
  return operation.tail;
};

const retryLanguageSave = (operation: LanguageOperation, code: string, pick: number): void => {
  // Inert unless this is still both the current choice and the current failure:
  // after a newer pick — the same code picked again included — the toast is a
  // record of something that no longer describes the interface.
  if (operation.latest !== pick || operation.failed !== pick) return;
  // Nothing is on screen to own a retry. The pick itself still stands locally;
  // it is the save that is not re-attempted on the authority of a control that
  // is no longer there.
  if (!activeConsumer(operation)) return;
  void enqueue(operation, code, pick);
};

/**
 * Records a user's language pick for one interface: local first, then persisted
 * once, in order, however the controls come and go.
 */
export const selectLanguage = (held: LanguageHost, code: string): Promise<void> => {
  const host = instanceOf(held);
  const operation = operationFor(host);
  operation.picks += 1;
  const pick = operation.picks;
  operation.latest = pick;
  // The pick they can see is the one they made, whatever the save does next —
  // and it retires any older failure, including for a user who persists nothing.
  // It is also the only language this browser keeps: one it merely detected is
  // never stored (src/i18n/options.ts).
  ask(host, operation, code);
  rememberLanguageChoice(code);
  // Whether this pick is an instance decision at all is settled here, by the
  // authority the user held while making it, and never revisited: a member
  // changing their own interface is choosing something local, so authority
  // arriving later — a promotion, a re-read, a second tab — must not turn that
  // into a write they never asked for. Only a control on screen can answer for
  // them; a pick made with none is nobody's authority to spend.
  const chooser = activeConsumer(operation);
  if (!chooser || !chooser.canPersist()) return Promise.resolve();
  return enqueue(operation, code, pick);
};

/**
 * The language an interface is showing or about to show, a pick still loading
 * included. For code that runs later than the render it was handed `i18n` in:
 * the object a component holds is a copy frozen at that render.
 */
export const languageChoice = (held: LanguageHost): string => becoming(instanceOf(held));

/**
 * Adopts the persisted instance language on load. A config read can answer late
 * — and the shell starts another one whenever `api` changes identity, which a
 * language change does — so it may only ever speak before the user has: once
 * this interface has a pick of its own, that pick is the answer.
 */
export const adoptPersistedLanguage = (held: LanguageHost, code: unknown): void => {
  if (typeof code !== 'string' || !code) return;
  const host = instanceOf(held);
  const operation = operationFor(host);
  if (operation.picks > 0) return;
  if (code === becoming(host)) return;
  ask(host, operation, code);
  // The instance's saved language is a stored choice, not a detection: keep it
  // so the next load starts in it rather than in the browser's language.
  keepLanguage(code);
};

/**
 * The language of a page on somebody else's Avibe: the visitor's own pick here,
 * else their browser's, which is what the first frame already shows. Only a
 * browser that an earlier version gave the instance's language still has to
 * leave it, once.
 */
export const followVisitorLanguage = (held: LanguageHost): void => {
  const host = instanceOf(held);
  const operation = operationFor(host);
  if (operation.picks > 0) return;
  const own = forgetInstanceLanguage();
  if (own && own !== becoming(host)) ask(host, operation, own);
};

/**
 * One owner for "which language is this, and what happens when you pick another"
 * — shared by the compact header switcher and the General settings selector, so
 * the two cannot drift on persistence or on which codes exist.
 */
export const useLanguageSelection = (): LanguageSelection => {
  const { i18n, t } = useTranslation();
  const { mutateConfig } = useApi();
  const { capabilities, ownsInstance } = useInstanceAuthorization();
  const { showToast } = useToast();

  const latest = useLatestRef({
    i18n,
    mutateConfig,
    showToast,
    // A visitor's pick is for their own browser: saved, it would be the owner's language on the next load. While it
    // is not known whose the Avibe is, a pick counts as a visitor's.
    canManage: capabilities.can_manage_instance && ownsInstance === true,
  });
  useEffect(() => serveLanguageOperation(i18n, {
    canPersist: () => latest.current.canManage,
    persist: (code) => latest.current.mutateConfig([setConfigField(['language'], code)]),
    reportFailure: (retry) => {
      const { showToast: toast, i18n: active } = latest.current;
      // Translated when it is shown, not when the save was started: by now the
      // interface is already in the language that failed to save.
      toast(active.t('settings.general.languageSaveFailed'), 'error', {
        label: active.t('common.retry'),
        onClick: retry,
      });
    },
  }), [i18n, latest]);

  // Every language the app ships, not only those this instance has loaded: the
  // Web UI downloads one language's copy at a time (src/i18n/app.ts).
  const languages = APP_LANGUAGES.map((code) => ({
    code,
    label: t(`language.${code}`, { defaultValue: code }),
  }));
  const current = languages.find((lang) => lang.code === i18n.language) || languages[0];

  // Every language a control offers is ready to show by the time it is picked:
  // the Web UI downloads one language's copy at a time (src/i18n/app.ts), and
  // these controls sit off the first screen.
  useEffect(() => {
    void Promise.resolve(i18n.loadLanguages([...APP_LANGUAGES])).catch(() => undefined);
  }, [i18n]);

  const select = (code: string): Promise<void> => {
    if (code !== becoming(instanceOf(i18n))) return selectLanguage(i18n, code);
    // Picking the language already on screen changes nothing here, but it is
    // still the reader's choice: from now on this browser keeps it instead of
    // following its environment.
    rememberLanguageChoice(code);
    return Promise.resolve();
  };

  return { languages, current, select };
};
