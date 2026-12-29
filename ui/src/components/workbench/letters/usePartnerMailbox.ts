// Partner mailbox hook + shared copy-with-selection-fallback hook.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { useLatestRef } from '@/lib/useLatestRef';
import { copyTextToClipboard } from '@/lib/utils';

import { LettersApiError } from './lettersWire';
import {
  defaultPartnerMailboxClient,
  hasAnyOpenMailbox,
  isLastOpenMailbox,
  selectElementText,
  type MailboxRefusal,
  type PartnerMailboxBot,
  type PartnerMailboxesSnapshot,
} from './partnerMailboxApi';
import { useLettersResource, useMountedRef } from './useLettersResource';

export type MailboxActionResult =
  | { ok: true; entry: PartnerMailboxBot }
  | { ok: false; refusal: MailboxRefusal; timedOut?: boolean };

const COPY_FEEDBACK_MS = 2000;
/** While it is being registered: how soon the page looks again. Whatever ends it is told; that it does not end is told by nobody. */
const REGISTERING_MS = 15_000;
const REFETCH_REFUSALS: ReadonlySet<string> = new Set([
  'name_taken', 'name_kept', 'last_name', 'writes_from', 'changed',
  'not_paired', 'pair_again', 'not_offered', 'forbidden', 'unknown',
]);

/** Shared address-copy state (2 s checkmark + text-selection fallback when clipboard denies). */
export function useCopyAddressFeedback() {
  const mountedRef = useMountedRef();
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [selectFallback, setSelectFallback] = useState(false);
  const timerRef = useRef<number | null>(null);

  useEffect(() => () => {
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
  }, []);

  const copy = useCallback(
    async (address: string, key: string, fallbackNode: HTMLElement | null): Promise<boolean> => {
      const ok = await copyTextToClipboard(address);
      if (!mountedRef.current) return ok;
      if (ok) {
        setSelectFallback(false);
        setCopiedKey(key);
        if (timerRef.current !== null) window.clearTimeout(timerRef.current);
        timerRef.current = window.setTimeout(() => {
          if (!mountedRef.current) return;
          setCopiedKey(null);
          timerRef.current = null;
        }, COPY_FEEDBACK_MS);
        return true;
      }
      selectElementText(fallbackNode);
      setCopiedKey(null);
      setSelectFallback(true);
      return false;
    },
    [mountedRef],
  );

  return { copiedKey, selectFallback, copy };
}

function mergeBotEntry(prev: PartnerMailboxesSnapshot, entry: PartnerMailboxBot): PartnerMailboxesSnapshot {
  const idx = prev.bots.findIndex((item) => item.bot === entry.bot);
  const bots = idx === -1 ? [...prev.bots, entry] : prev.bots.map((item, i) => (i === idx ? entry : item));
  return { ...prev, bots };
}

export function usePartnerMailbox(bot: string) {
  const resource = useLettersResource<PartnerMailboxesSnapshot, MailboxRefusal>({
    read: defaultPartnerMailboxClient.listMailboxes,
    event: 'mailboxes',
    shouldRefetchOnRefusal: (refusal) => REFETCH_REFUSALS.has(refusal.error),
  });
  const { act, enabled, snapshot } = resource;

  const entry = useMemo(() => snapshot?.bots.find((item) => item.bot === bot) ?? null, [snapshot, bot]);
  const entryRef = useLatestRef(entry);
  const snapshotRef = useLatestRef(snapshot);

  // Remember the exact `entry` object (or `snapshot` when unopened) standing at the moment
  // a mutation fails without a server answer. Holds across sheet close/reopen and across all
  // names of this partner until the follow-up GET replaces that object.
  const [uncertainMark, setUncertainMark] = useState<{
    entry: PartnerMailboxBot | null;
    snapshot: PartnerMailboxesSnapshot | null;
    hidesSwitch: boolean;
  } | null>(null);

  const runBotMutation = useCallback(
    async (
      dedupeKey: string,
      task: () => Promise<PartnerMailboxBot>,
      options?: { hidesSwitch?: boolean },
    ): Promise<MailboxActionResult> => {
      // One serial queue per partner (`bot:<bot>`) so cross-name mutations such as
      // switching `writes_from` across two names always execute in tap order.
      let noServerAnswer = false;
      let entryAtNoAnswer: PartnerMailboxBot | null = null;
      let snapshotAtNoAnswer: PartnerMailboxesSnapshot | null = null;
      const res = await act(
        { dedupeKey, mark: `bot:${bot}`, serialize: true },
        async () => {
          try {
            return await task();
          } catch (err) {
            if (!(err instanceof LettersApiError) || err.noServerAnswer) {
              noServerAnswer = true;
              entryAtNoAnswer = entryRef.current;
              snapshotAtNoAnswer = snapshotRef.current;
            }
            throw err;
          }
        },
        mergeBotEntry,
      );
      if (res.ok) return { ok: true, entry: res.data };
      if (noServerAnswer) {
        setUncertainMark((prev) => {
          const sameAnchor =
            prev !== null &&
            (entryAtNoAnswer !== null
              ? prev.entry === entryAtNoAnswer
              : prev.entry === null && prev.snapshot === snapshotAtNoAnswer);
          return {
            entry: entryAtNoAnswer,
            snapshot: snapshotAtNoAnswer,
            hidesSwitch: (sameAnchor && prev.hidesSwitch) || options?.hidesSwitch === true,
          };
        });
        return { ok: false, refusal: res.refusal, timedOut: true };
      }
      return res;
    },
    [act, bot, entryRef, snapshotRef],
  );

  const suggestName = useCallback(
    async (signal?: AbortSignal): Promise<string | null> => {
      if (!enabled) return null;
      try {
        return (await defaultPartnerMailboxClient.suggestName(bot, signal)) || null;
      } catch {
        return null;
      }
    },
    [bot, enabled],
  );

  const openMailbox = useCallback(
    (name: string) =>
      runBotMutation(
        `open:${JSON.stringify({ bot, name })}`,
        () => defaultPartnerMailboxClient.openMailbox({ bot, name }),
      ),
    [bot, runBotMutation],
  );
  const reopenMailbox = useCallback(
    () =>
      runBotMutation(
        `open:${JSON.stringify({ bot })}`,
        () => defaultPartnerMailboxClient.openMailbox({ bot }),
      ),
    [bot, runBotMutation],
  );
  const addName = useCallback(
    (name: string, note: string) =>
      runBotMutation(
        `add:${JSON.stringify({ bot, name, note })}`,
        () => defaultPartnerMailboxClient.addName({ bot, name, note }),
      ),
    [bot, runBotMutation],
  );
  const restoreName = useCallback(
    (name: string) =>
      runBotMutation(
        `add:${JSON.stringify({ bot, name })}`,
        () => defaultPartnerMailboxClient.addName({ bot, name }),
      ),
    [bot, runBotMutation],
  );
  const changeName = useCallback(
    (input: { name: string; note?: string; writes_from?: boolean }) =>
      runBotMutation(
        `change:${JSON.stringify({ bot, ...input })}`,
        () => defaultPartnerMailboxClient.changeName({ bot, ...input }),
        { hidesSwitch: input.writes_from !== undefined },
      ),
    [bot, runBotMutation],
  );
  const closeName = useCallback(
    (name: string) =>
      runBotMutation(
        `close:${JSON.stringify({ bot, name })}`,
        () => defaultPartnerMailboxClient.closeMailbox({ bot, name }),
      ),
    [bot, runBotMutation],
  );
  const closeMailbox = useCallback(
    () =>
      runBotMutation(
        `close:${JSON.stringify({ bot })}`,
        () => defaultPartnerMailboxClient.closeMailbox({ bot }),
      ),
    [bot, runBotMutation],
  );

  const uncertainPending =
    enabled &&
    uncertainMark !== null &&
    (uncertainMark.entry !== null
      ? uncertainMark.entry === entry
      : entry === null && uncertainMark.snapshot === snapshot);
  const writesFromUncertain = uncertainPending && uncertainMark.hidesSwitch;

  const registering = snapshot?.registering === true || entry?.registering === true;
  const { refresh } = resource;
  useEffect(() => {
    if (!enabled || !registering) return undefined;
    const timer = window.setInterval(() => void refresh(), REGISTERING_MS);
    return () => window.clearInterval(timer);
  }, [enabled, registering, refresh]);

  const isFirstMailbox = useMemo(() => !hasAnyOpenMailbox(snapshot), [snapshot]);
  const isLastMailbox = useMemo(() => isLastOpenMailbox(snapshot, bot), [snapshot, bot]);

  return {
    enabled,
    snapshot,
    entry,
    loading: resource.loading,
    loadError: resource.loadError,
    uncertainPending,
    writesFromUncertain,
    isFirstMailbox,
    isLastMailbox,
    registering,
    refresh,
    suggestName,
    openMailbox,
    reopenMailbox,
    addName,
    restoreName,
    changeName,
    closeName,
    closeMailbox,
  };
}

export type PartnerMailboxState = ReturnType<typeof usePartnerMailbox>;
