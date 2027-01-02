# Read aloud (「念出来」)

A partner's message is read from beginning to end when somebody presses 「念出来」 on it. Nothing is ever read by
itself. Decided by the owner on 2026-12-30; the form is `ui/design`: chat/read-aloud/*.

## Who holds what

- **avibe.bot says whether it is offered**, in the answer to the regular report (`read_aloud: true`,
  avibe-backend `READ_ALOUD_INSTANCES`). A missing word is a no. `core/read_aloud.py` keeps the last answer for this
  instance, `GET /api/asr/status` tells the page (`read_aloud`, absent while it is not offered), and the route refuses
  without it. So it is opened and shut for everybody without a new version.
- **The host holds who may**: `POST /api/sessions/{id}/messages/{id}/aloud` with `{"piece": n}`. Whoever may write in
  that chat, for what a partner said there, asked again on every piece. The page never sends words.
- **The account is asked once, for voice both ways** (`core/voice_consent.py`): where one's own words go and where the text
  of a message goes that is read aloud. One answer; whoever gave it at the microphone, in an installed App or long ago is
  never asked again (the owner, 2026-12-30). A no is no reading.
- **The voice** is the partner's own, also in its topics; in an ordinary chat the default one.

## Pieces

`pieces()` cuts the message at the ends of sentences. The first piece is waited for, so it ends as soon as it has
about 10 Chinese characters, at a comma too; the second may end at a comma as well, so that it is there in time; later
ones are whole sentences up to about 50 characters. Through avibe.bot a piece takes about 0.8 s and 0.28 s for each
second of sound to make (test-app, 2026-12-31), and the first one after a longer pause about 1.5 s more. The page asks
for one while the one before it plays, never for more, so a stop costs at most one piece nobody heard. Tables, blocks
of code, pictures, addresses, hashes and ids are left out; the words of a link and a short name set as code are said.

### While it is being made

A page whose browser can fill a player by itself (`MediaSource`, on an iPhone `ManagedMediaSource`, with `audio/mpeg`) says
`"stream": true` with the number and plays from the first bit of sound on, however long the piece is. So for it the pieces
are whole sentences from the first on, and it asks for the next one when five seconds are left to sound.

avibe.bot sends the sound as events (`X-Avibe-Speech-Stream: 1`; `core/speech_stream.py` reads them), and the host sends the
same events on to the page as they come: `audio` with a number and the sound, then exactly one last event, `done` or
`abort`. Only `done` ends a piece well. The answer's type says whether it is so: an avibe.bot or a model that has a piece only
whole answers as ever. A failure before the first sound is an ordinary refusal and may be tried again; one after it was paid
for, so only another tap asks for it. What has come is still heard, then the corner says that it failed.

The voice's maker stalls now and then in the middle of a piece (2 of 152 calls in the evening of 2026-12-31, for up to
9 s). The player goes on by itself; after half a second of silence the sign shows the waiting it is.

An iPhone has only the managed source, and has it under Apple's Lockdown Mode too (iOS 27.2, simulator). Where a browser has
none, the sound is WAV, or the player refuses before anything has sounded, the page
reads in whole pieces as described above, in the same tap and for as long as the page stands. A first piece
that has come whole by then is played, not asked for again, and the next ones are cut as it was (`"stream": true`, each
waited for whole).

Each comes as MP3 where avibe.bot can give it (`Accept: audio/mpeg`), else as WAV: MP3 is less than half the size, and
under Apple's Lockdown Mode a player refuses WAV. The silence that opens the player is MP3 for the same reason.

**The line is opened before the press** (`core/cloud_line.py`). A new one to avibe.bot takes 0.45 s, about a third of the wait
for the first sound (test-app, 2027-01-01). When the button for a message comes into sight, in the bar or beside the
bubble, the page says so to the same route with `{"soon": true}`, at most once in half a minute and not before voice is
allowed. The host looks who may as for a piece, then fetches one file from avibe.bot, with no credential and no word of the
message, and keeps that line for a minute. A press within about 0.7 s of the bar opens its own, as does anything that fails.

If no sound of the first piece has come after 8 seconds, because the way out of the home is dead or the voice stands still, the
host gives up, the corner says so, and the next press goes over a new line. A later piece is waited for as long as avibe.bot
may take: what has begun to sound goes on by itself when the way is back.

A 502 is tried once more after a second (the provider's limit counts by the second, for all Avibes together). A 429 is
the month's limit: reading may use a part of it, which the header `X-Avibe-Speech-Use: read-aloud` tells avibe.bot, and
the rest stays for the voice box. The answer names the first day of the next month in UTC, when it begins anew.

## The page

`ui/src/lib/readAloud.ts` holds the one reading of the page: what is drawn, the player and the stop. How it is read,
`readAloudPart.ts`, is not in the first load; an open chat fetches it when it is idle. A press before that opens the player
in the tap all the same, on silence, and shows the waiting; if the part cannot be loaded, the corner says that it failed and
the next press tries again. The tap opens one player: on a source that the pieces go into one
after the other as they come (`soundFlow.ts`), so nothing stands between two; or on silence, and every whole piece is given to
that player, because a phone lets a sound out a second later only from a player the tap has opened. Should it refuse all the
same, the piece is kept and the next tap plays it. One sound at a time (`oneSound.ts`): the microphone, a voice's sample, a
film, a call, or leaving the chat ends the reading, and the host then breaks off what it still asks avibe.bot for.

## Known by design

- A message its Agent rewrites while it is being read goes on in the new words from the next piece.
- A locked phone may end the reading after the piece that is playing: the page cannot ask for the next.
