// Where in 「邮件」 the reader is, as an address: which tab, narrowed to which card or partner, and which letter is open.
// The addresses from before there was one list (`?view=quiet`, `?letter=`, `?friend=&with=`, ...) open the same thing in it.
import type { ListedLetter } from '../letters/lettersListApi';
import type { LettersTab } from './LettersListView';

export type OpenLetter =
  /** With a friend or a person he knows. Without `id`: the newest. */
  | { box: 'letters'; id: string | null; card: string; bot: string }
  | { box: 'strangers' | 'junk'; id: string };

export interface MailSelection {
  tab: LettersTab;
  card: string | null;
  /** With a card of 「我的实例」: one partner of that Avibe. */
  name?: string | null;
  bot: string | null;
  /** Narrowed to whoever wrote this letter of the tab. Strangers have no card to narrow it by. */
  like?: string | null;
  open: OpenLetter | null;
}

/** Where a row of the list opens. `null`: nowhere, its card is gone. */
export const opened = (row: ListedLetter): OpenLetter | null => {
  if (row.box !== 'letters') return { box: row.box, id: row.id };
  // An Avibe that is no friend has no card: there the letter itself names its correspondence.
  return row.partner.bot ? { box: 'letters', id: row.id, card: row.who.id ?? row.id, bot: row.partner.bot } : null;
};

export function readMailSelection(params: URLSearchParams): MailSelection | null {
  const get = (key: string) => params.get(key) || null;
  const view = get('view');
  const stranger = get('stranger');
  const junk = get('letter');
  if (view === 'mail') {
    const tab = get('tab');
    const like = get('like');
    const card = get('of');
    const bot = get('by');
    return {
      tab: tab === 'strangers' || tab === 'junk' ? tab : 'all',
      card: get('friend'),
      ...(get('friend') && get('name') ? { name: get('name') } : {}),
      bot: get('with'),
      ...(like && !get('friend') && (tab === 'strangers' || tab === 'junk') ? { like } : {}),
      open: stranger
        ? { box: 'strangers', id: stranger }
        : junk
          ? { box: 'junk', id: junk }
          : card && bot
            ? { box: 'letters', id: get('read'), card, bot }
            : null,
    };
  }
  if (view === 'quiet' || view === 'strangers') {
    // It named a sender without a card by one of his letters. A card's id is a UUID, a letter's is not.
    const sender = get('sender');
    const card = sender?.includes('-') ? sender : null;
    return { tab: view === 'quiet' ? 'junk' : 'strangers', card, bot: null, ...(sender && !card ? { like: sender } : {}), open: null };
  }
  if (stranger) return { tab: 'strangers', card: null, bot: null, open: { box: 'strangers', id: stranger } };
  if (junk) return { tab: 'junk', card: null, bot: null, open: { box: 'junk', id: junk } };
  const friend = get('friend');
  const partner = get('with');
  return friend && partner
    ? { tab: 'all', card: friend, bot: partner, open: { box: 'letters', id: get('at'), card: friend, bot: partner } }
    : null;
}

export function mailPath({ tab, card, name, bot, like, open }: MailSelection): string {
  const query = new URLSearchParams({ view: 'mail' });
  if (tab !== 'all') query.set('tab', tab);
  if (card) query.set('friend', card);
  if (card && name) query.set('name', name);
  if (bot) query.set('with', bot);
  if (like) query.set('like', like);
  if (open?.box === 'strangers') query.set('stranger', open.id);
  if (open?.box === 'junk') query.set('letter', open.id);
  if (open?.box === 'letters') {
    query.set('of', open.card);
    query.set('by', open.bot);
    if (open.id) query.set('read', open.id);
  }
  return `/contacts?${query}`;
}
