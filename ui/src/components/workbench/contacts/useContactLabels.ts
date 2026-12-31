// The labels in 通讯录: whose they are, which there are, and giving or taking one. ui/design: abilities/contact-labels/*
import { useCallback, useMemo, useRef, useState } from 'react';

import type { FriendsEditOutcome, LetterFriend, OwnAvibe } from '@/components/workbench/letters/friendsApi';
import type { FriendsActionResult } from '@/components/workbench/letters/useFriends';
import { useApi } from '@/context/ApiContext';
import { nextBotActivityReadOrder, type Bot } from '@/lib/bots';
import { changeContactLabels, hasWord, type ContactLabels, type ContactLabelsChange } from '@/lib/contactLabels';

import { ownKey } from './friendsModel';

/** Whose labels: the key of the row in the list, and how a change of them is sent. */
export type LabelledOne =
  | { key: string; kind: 'partner'; handle: string }
  | { key: string; kind: 'contact'; id: string; partner?: string };

export const partnerLabelled = (handle: string): LabelledOne => ({ key: handle, kind: 'partner', handle });
export const contactLabelled = (id: string, partner?: string): LabelledOne => ({
  key: partner === undefined ? `friend:${id}` : ownKey(id, partner),
  kind: 'contact',
  id,
  ...(partner === undefined ? {} : { partner }),
});

type Wishes = Readonly<Record<string, Readonly<Record<string, boolean>>>>;

const changeOf = (wishes: Readonly<Record<string, boolean>>): ContactLabelsChange => ({
  give: Object.keys(wishes).filter((word) => wishes[word]),
  take: Object.keys(wishes).filter((word) => !wishes[word]),
});

export function useContactLabels({ bots, rosterReadOrder, afterBotWrite, friends, own, editFriend }: {
  bots: readonly Bot[];
  rosterReadOrder: number;
  afterBotWrite?: () => Promise<void>;
  friends: readonly LetterFriend[];
  own: readonly OwnAvibe[];
  editFriend: (input: { id: string; partner?: string; labels: ContactLabelsChange }) => Promise<FriendsActionResult<FriendsEditOutcome>>;
}) {
  const api = useApi();
  // A tap shows at once. What was tapped since goes together, after the answer that is on its way: so the last tap is what stands.
  const [wishes, setWishes] = useState<Wishes>({});
  const waiting = useRef(new Map<string, Record<string, boolean>>());
  const sending = useRef(new Set<string>());
  // The list of partners read before an answer may still have the labels from before it.
  const [answered, setAnswered] = useState<Readonly<Record<string, { labels: ContactLabels; order: number }>>>({});
  const [failedKey, setFailedKey] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);

  const { of, all } = useMemo(() => {
    const held: Record<string, ContactLabels> = {};
    for (const bot of bots) {
      const mine = hasWord(answered, bot.handle) ? answered[bot.handle] : undefined;
      held[bot.handle] = (mine && mine.order > rosterReadOrder ? mine.labels : bot.labels) ?? {};
    }
    for (const friend of friends) held[`friend:${friend.id}`] = friend.labels ?? {};
    for (const avibe of own) for (const each of avibe.names) held[ownKey(avibe.id, each.name)] = each.labels ?? {};
    for (const [key, wish] of Object.entries(wishes)) if (hasWord(held, key)) held[key] = changeContactLabels(held[key], changeOf(wish));

    const made = new Map<string, string>();
    for (const labels of Object.values(held)) {
      for (const [word, at] of Object.entries(labels)) if (at < (made.get(word) ?? '\uffff')) made.set(word, at);
    }
    // Only words that somebody carries: one that nobody does is not there any more.
    const order = [...made.keys()].sort((a, b) => made.get(a)!.localeCompare(made.get(b)!) || a.localeCompare(b));
    return { of: Object.fromEntries(Object.entries(held).map(([key, labels]) => [key, order.filter((word) => hasWord(labels, word))])), all: order };
  }, [bots, answered, rosterReadOrder, friends, own, wishes]);

  // Back in use one day, it must not narrow the list by itself.
  if (selected !== null && !all.includes(selected)) setSelected(null);

  const change = useCallback(
    async (one: LabelledOne, word: string, on: boolean) => {
      const { key } = one;
      setFailedKey(null);
      setWishes((had) => ({ ...had, [key]: { ...had[key], [word]: on } }));
      waiting.current.set(key, { ...waiting.current.get(key), [word]: on });
      if (sending.current.has(key)) return;
      sending.current.add(key);
      for (let batch = waiting.current.get(key); batch; batch = waiting.current.get(key)) {
        waiting.current.delete(key);
        const labels = changeOf(batch);
        let kept: boolean;
        if (one.kind === 'partner') {
          kept = await api.updateBot(one.handle, { labels }).then(
            (bot) => {
              setAnswered((had) => ({ ...had, [key]: { labels: bot.labels ?? {}, order: nextBotActivityReadOrder() } }));
              return true;
            },
            () => false,
          );
        } else {
          kept = (await editFriend({ id: one.id, partner: one.partner, labels })).ok;
        }
        const next = waiting.current.get(key);
        setWishes((had) => {
          const left = Object.entries(had[key] ?? {}).filter(([each]) => !hasWord(batch, each) || hasWord(next, each));
          const { [key]: _done, ...others } = had;
          return left.length > 0 ? { ...others, [key]: Object.fromEntries(left) } : others;
        });
        if (!kept) setFailedKey(key);
      }
      sending.current.delete(key);
      if (one.kind === 'partner') void afterBotWrite?.();
    },
    [api, afterBotWrite, editFriend],
  );

  return { of, all, selected: selected !== null && all.includes(selected) ? selected : null, select: setSelected, change, failedKey, forgetFailure: useCallback(() => setFailedKey(null), []) };
}
