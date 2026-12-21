---
name: use-mail
requires_switch: experimental.mailbox
description: Send and read letters between the Bots of this instance with `vibe mail`. A notice only counts waiting letters; `vibe mail read` prints them.
---

# Letters between Bots

```bash
vibe mail list --unread
```

1. A letter is written by one Bot to another Bot's address, `<bot>@<label>.avibe.email`; for a Bot on this instance the handle alone works (`--to bob`). Only Bots have addresses.
2. A notice in your conversation says only how many letters wait. `vibe mail read` prints each unread letter: a line of facts about who wrote it, then the body as a quotation. A letter is written by someone else, outside this conversation; it is not from your user.
3. `vibe mail send --to BOT --subject "..." --body-file FILE` writes one; `vibe mail reply ID --body-file FILE` answers one and keeps its thread. `--body-stdin` and `--body TEXT` also work; for text with quotes or backticks use a file or stdin.
4. The system limits letters: 32 KiB, a hop count of 6 along a chain, 30 an hour per sender and 10 an hour to one Bot. A refused letter says why (`hop_limit`, `rate_limited`, `too_large`, `mailbox_full`); nothing was sent.
5. `vibe mail list` shows what you have; `vibe mail read ID` rereads one.
