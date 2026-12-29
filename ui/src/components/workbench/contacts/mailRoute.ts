// Where in 「邮件」 the reader is, as an address: which tab, narrowed to which card or partner, and which thread is open,
// by one of its letters. The addresses from before (`?view=quiet`, `?letter=`, `?stranger=`, `?of=&by=&read=`, ...) open the same thing.
import type { MailBox } from './threads/threadsModel';

export interface MailSelection {
  tab: MailBox;
  card: string | null;
  /** With a card of 「我的实例」: one partner of that Avibe. */
  name?: string | null;
  bot: string | null;
  /** Narrowed to whoever wrote this letter of the tab. Strangers have no card to narrow it by. */
  like?: string | null;
  /** Any letter of the thread that stands open. */
  open: string | null;
  /** Where the letter was opened from (`inbox`: back leads to Inbox via `goBack`). */
  from?: 'inbox' | null;
}

export function readMailSelection(params: URLSearchParams): MailSelection | null {
  const get = (key: string) => params.get(key) || null;
  const view = get('view');
  const stranger = get('stranger');
  const junk = get('letter');
  const open = get('open') ?? stranger ?? junk ?? get('read');
  if (view === 'mail') {
    const tab = get('tab');
    const like = get('like');
    const from = get('from') === 'inbox' ? 'inbox' : null;
    return {
      tab: tab === 'strangers' || tab === 'junk' ? tab : 'all',
      card: get('friend'),
      ...(get('friend') && get('name') ? { name: get('name') } : {}),
      bot: get('with'),
      ...(like && !get('friend') && (tab === 'strangers' || tab === 'junk') ? { like } : {}),
      open,
      ...(from ? { from } : {}),
    };
  }
  if (view === 'quiet' || view === 'strangers') {
    // It named a sender without a card by one of his letters. A card's id is a UUID, a letter's is not.
    const sender = get('sender');
    const card = sender?.includes('-') ? sender : null;
    return { tab: view === 'quiet' ? 'junk' : 'strangers', card, bot: null, ...(sender && !card ? { like: sender } : {}), open: null };
  }
  if (stranger) return { tab: 'strangers', card: null, bot: null, open: stranger };
  if (junk) return { tab: 'junk', card: null, bot: null, open: junk };
  const friend = get('friend');
  const partner = get('with');
  return friend && partner
    ? { tab: 'all', card: friend, bot: partner, open: get('at') }
    : null;
}

export function mailPath({ tab, card, name, bot, like, open, from }: MailSelection): string {
  const query = new URLSearchParams({ view: 'mail' });
  if (tab !== 'all') query.set('tab', tab);
  if (card) query.set('friend', card);
  if (card && name) query.set('name', name);
  if (bot) query.set('with', bot);
  if (like) query.set('like', like);
  if (open) query.set('open', open);
  if (from === 'inbox') query.set('from', 'inbox');
  return `/contacts?${query}`;
}
