# Letters from and to Avibes that are no friends

Off unless the state row `letters.strangers` stands beside `letters.preview`. The relay has its own switch for the same
thing (avibe-backend, `docs/mail-relay.md`).

- A LANE OF ITS OWN. `strangers/pull`, `ack`, `send` and `lookup` at the relay, `core/mail_stranger_exchange.py` here. It runs
  after friends' letters, at most eight a round, with its own opening budget. An older relay answers 404: only this lane rests, whichever of the four calls says so. A locked Keychain costs one
  opening; the leased letters stay in hand.
- WHO WROTE IT stands in the sealed letter alone. A friend's pinned pair decides first: the same pair is a friend's letter,
  another pair under a friend's number is thrown away. Everybody else must be named by the directory with the same pair.
- NOBODY IS TOLD, except by somebody the partner wrote to before (`mail_known`: instance AND key, never the address).
  `mail_letters.stranger` says why a letter woke nobody: `avibe`, or `new_key` where the key is not the one written to.
- THREADS hold for one instance and one key (`instance#key` in `mail_peer_refs`), so a stranger never joins a friend's thread.
- THE SENDER hears that the letter was left at avibe.bot, never more: no receipt, no refusal, no note. The relay counts every
  try against the day's few. So one that may have arrived is repeated after 15 minutes and then ever more seldom, eight times
  in a day, also over restarts. An answer settles it.
- TWO BOXES for the owner (`core/mail_quiet.py`): 陌生人的来信, and 垃圾箱 for what told nobody (blocked, or a name nobody has).
  Every row has an end after 30 days, and both boxes a size. Blocking a stranger moves its letters into 垃圾箱, unblocking brings
  them back; handing one over wakes the partner; a friendship with the same pair makes its letters a friend's.
- A partner gets a number at the start of its Turn, never a name: a stranger chooses his name himself.
