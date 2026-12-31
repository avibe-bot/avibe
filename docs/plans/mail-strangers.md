# Letters from and to Avibes that are no friends

There for everybody, like letters between friends and ordinary mail. For which Avibes avibe.bot carries them it decides itself
(avibe-backend, `docs/mail-relay.md`): the page asks it before a mailbox opens, and where it carries none, nothing opens.
THE WAY OUT when something goes wrong is a row in `state_meta` that says `false`: `letters.preview` stops all of it on this computer
at once, `letters.strangers` this lane, `letters.outside` ordinary mail. No page shows it. Nothing is lost by it, and without the row
everything goes on.

- A LANE OF ITS OWN. `strangers/pull`, `ack`, `send` and `lookup` at the relay, `core/mail_stranger_exchange.py` here. It runs
  after friends' letters, at most eight a round, with its own opening budget. An older relay answers 404: only this lane rests, whichever of the four calls says so. A locked Keychain costs one
  opening; the leased letters stay in hand.
- WHO WROTE IT stands in the sealed letter alone. A friend's pinned pair decides first: the same pair is a friend's letter.
  Everybody else must be named by the directory with the same pair, also a friend's number under another one: a new computer, most likely, whose Contacts
  are empty. That friend stops, the user is asked once, and the letter lies here as `new_key` until he takes the key, from the letter or on the card.
- NOBODY IS TOLD, except by somebody the partner wrote to before (`mail_known`: instance AND key, never the address).
  `mail_letters.stranger` says why a letter woke nobody: `avibe`, or `new_key` where the key is another one than the one written to, or than the one in Contacts.
- THREADS hold for one instance and one key (`instance#key` in `mail_peer_refs`), so a stranger never joins a friend's thread.
- THE SENDER hears that the letter was left at avibe.bot, never more: no receipt, no refusal, no note. The relay counts every
  try against the day's few. So one that may have arrived is repeated after 15 minutes and then ever more seldom, eight times
  in a day, also over restarts. An answer settles it.
- TWO BOXES for the owner (`core/mail_quiet.py`): 陌生人的来信, and 垃圾箱 for what told nobody (blocked, or a name nobody has).
  Every row has an end after 30 days, and both boxes a size. Blocking a stranger moves its letters into 垃圾箱, unblocking brings
  them back; handing one over wakes the partner; a friendship with the same pair makes its letters a friend's.
- A partner gets a number at the start of its Turn, never a name: a stranger chooses his name himself.

# Ordinary mail

avibe.bot takes in the mail and hands it over sealed, as a letter
of kind 2 in the strangers' lane (avibe-backend, `docs/mail-relay.md`, "Ordinary mail coming in"). What goes out: `core/mail_sending.py`, opened by avibe.bot's word alone.

- TAKEN ONLY from a row the relay marks `outside`, signed by one of the gateway's two keys (`GATEWAY_KEYS` in
  `core/mail_outside.py`: the one in use and a spare that only the owner keeps), and never with a sender at `avibe.email`. Kind 1 on such a row, or kind 2 on
  another, is dropped. The relay's answer says whether mail comes in at all: `open`, `closed`, or `taken` when it belongs
  to somebody who had the name before; it is kept in the state row `letters.outside_word`.
- PEOPLE (`core/mail_people.py`) are entries in his Contacts, one address each, put there by him alone. A block means the
  person: the address without what stands behind a plus. So a stranger's letter offers no block if one of his Contacts is that
  person, under whatever tag; he is blocked on his card.
- WHO WAKES A PARTNER: a known address whose domain sent it; also one whose domain offers no proof, three times a day in all.
  What came of the latter kind behind a block stays among the strangers when the block is lifted, or a pile would wake him.
  A known address that failed the proof, or could not be checked, lies among the strangers and says so.
- 垃圾箱: a virus, what the mail service took for spam, a name nobody has, a blocked sender, and what the second look lowers.
- THE SECOND LOOK (`core/mail_junk.py`): one question to the model of the partner a stranger wrote to, once a letter, at most a
  hundred a day, of these five for one address and forty for one proven domain or for all that nothing proves, after the letter is stored and outside every lane. A row of kind
  `junk` in `mail_friend_work` stands for each letter still to be looked at, for six hours. `advertising` or `scam` moves a letter that is still unread
  into 垃圾箱. No answer, or another word, changes nothing. It can never raise a letter.
- FILES lie in `state/mail/files/<letter>`, readable by this user alone, under a name made harmless. A directory without a letter
  goes with the hourly sweep, also while every mailbox is closed. Not while `letters.preview` says `false`: then nothing runs. The owner's pages name them and never show a path or a link. They carry no
  download mark of macOS, so the system itself does not warn when one is opened.
- A LINK whose words name another place than it leads to is marked by avibe.bot with `≠`, which no mail can write itself. The page
  shows the remark apart from the letter's words. In the text a partner reads it stands among them, and a writer can type the same
  sentence.
- GOING BACK to a version before 3.2.15 with a mailbox open: letters stand still there, for it wants the row to say `true`. Do not write
  that row where the version does not know ordinary mail: it says above such a letter that it comes from another Avibe whose address is verified.
