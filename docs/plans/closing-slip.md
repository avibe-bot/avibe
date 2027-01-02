# The closing slip

Owner, 2026-12-27. Nobody reads the final message of a Session that speaks with `vibe send`. It is a slip for the
system: one JSON object, every key optional, left out means unchanged.

| Key | Meaning | Where it goes |
| --- | --- | --- |
| `doing` | what the Session has in hand, by name: a line each, or `{"done": "..."}`, `{"dropped": "..."}` | `session_matters`; its line in `vibe who` is made of them |
| `next` | what it waits for, by name: `{"after", "message"}`; named again = changed, `null` = dropped | `session_waits` |

Every backend alike (owner, 2026-12-30): Vibey, Claude Code, Codex, OpenCode and Antigravity read the same words, and their slip
is taken in one place, where the Turn of each of them ends (`core/message_dispatcher.py`, `closing_slip.end_of_turn`). They
differ in two things. How the last text is got: the other four hand it over, Vibey names it beside its empty end (`SAID`),
and of what stood before it Vibey has its memory, while the others' slips beside their work are kept with the Turn
(`beside`). And in the way back: Vibey's Turn goes on for one step, that of the others is over with their last text, so the
same line is the next input of the Session (`ask_again`), once.

On for everybody since 3.3.0, with speaking by `vibe send` in every Session of the Web. For one version it can be switched off again, for all at once: `vibe bot speaking +slip off`. The setting is read when a Turn
starts and kept with it (`slip` beside `speaks_by_send`). It holds for a Turn only if the prompt of that very Turn asks
for the slip: a prompt still in the cache can be older than the setting, and then a partner's own JSON is its own.

## Reading

`core/closing_slip.py` parts every text of such a Turn into its slip and its words, before anybody is shown it: also
the text beside a tool call and one that broke off. A slip opens with one of its own keys. An object that
opens with another key, or a list, is an answer with all that stands in it. A fence is allowed. A slip that was cut off or is no valid JSON is neither
shown nor taken, and the next input says so. Behind a bracket that stays open it may be part of an answer: it stays in
the words, and is not taken either. Words behind it are kept, where its end can be found. The time to read a text grows
with its length and with nothing else. All slips of a Turn count in their order, a later key over an earlier one, and
are taken when the Turn ends, with the mark that it was done (`closing` in the facts of the Turn), in one transaction. Of a
Turn that failed or was stopped nothing is taken but what it had said beside its work. What a text beside a command says of
`doing` is taken at once as well: a Turn can go on for an hour, and somebody waits. Taken again at the end it changes nothing. `did` is asked for no
more; a slip from an older memory that has it is still a slip.

**Who ends a Turn as ever.** The habit of a long memory outweighs the prompt. The first time a Session that was asked for a
slip ends with other words, `<silent>` ones too, its next input says so (`closing_slip.NEWS`), once in its life (`slip_news`
of the Session, set when an input has taken the line; a fork hears it for itself). Nothing is counted, and it costs no
step. The empty slip and an empty text are not told.

## Words that reached nobody

Where a person asked and was told nothing, the Session is asked about it once, as an input of the same Turn: `[The user has
been told nothing since their last message: nobody reads the final message. Say it with vibe send ADDRESS; that is no tool
use. If there is nothing to say, end again without a word.]` What counts is what was accepted, not what was tried. ADDRESS is where the person of this Turn spoke last,
also in a room of a chat app.

It does not matter whether the last text has words. "Without running any tools" was obeyed by Codex with a bare slip, and
he was told nothing (2026-12-30; before that only words came back). An end without words is left alone where he sees something
since his last words: an emoji of the Session, a card of the Vault or with a mail that waits for him, a to-do struck with a
reason. A notice is none of these: nearly all of them say that something failed. It is left alone in a group of a chat app
too, where the Session may leave anybody without an answer. Without the slip an end without words says that there is nothing
to say.

For a program other than Vibey the line is its next input, and begins a Turn of its own at once.

From that moment the work of the Turn is done, and it completes whatever becomes of the line: no notice, no Retry, no
wait for a quota. The loop asks each request once that has only the line to answer (`Agent.closed`). The answer in which the
words stood is then the Turn's final (`committed_final`), so a restart ends the Turn there without a request, also when
somebody had pressed Stop.

This holds only while the line is the last thing that came in. A message that joins the Turn later is new work: it is
asked for with all the usual tries, its failure is told, and its answer can come back once as well.

## Who waits for whom

Owner, 2026-12-29. `storage/matters.py` acts on written facts alone. It never guesses from words that somebody waits. The one
time in it is the half hour a maker rests before he is asked.

- **A name** is found without regard to capitals and spaces. `after` is one of three (Product, 2027-01-02:
  of 92 refused plans 74 had named a letter or another Session, and a letter came every time):
  `SESSION/NAME`, as `vibe who` shows it, until that matter ends; a message of its own, by its number, until the user or that
  Session answers it, asked for or not; or a Session, until its next letter comes. Where a name stands
  behind it that is not among those it has in hand, the wait comes back with that list, for 9 of 16 such writers then found
  the one they had meant; where it has nothing in hand, it is its next letter too, or the end of a matter of that name, if it
  is taken in hand meanwhile. The end of the matter that a letter began is the answer to it as well. A letter wakes its
  receiver anyway, so nobody is woken for it: the Session's own words stand
  before the letter, in `vibe inbox read` too, and the line above them says what they were written for. A letter that names no
  number counts as the answer, one that answers another letter, or was written before the question, does not. "Got it, I
  start" uses them up: the same wait written again in that Turn stands for the next word.
  Every wait of the Turn that would not be kept comes back in the same Turn, once, with the reason (`closing_slip.refused`):
  nobody would ever wake a Session that sleeps on its own matter, on an answer it has had, or on a Session that is not there.
- **An end** (`done`, `dropped`, or `null`) takes the matter out of hand and wakes everybody who waits for it, once, with
  the maker's words and the waiter's own `message`. The last twenty ends stay to be found: who names one meanwhile is woken
  at once. An end that is said again tells nobody, and the same wait, word for word, for an end its Session was told of is
  not kept: by habit it would wake its own Session without end. New words for that end mean the next one of its name, so they
  come back in the same Turn: it is not in hand yet. A circle is told once.
- **`done` and nobody waits** is told to the Session whose letter began the Turn in which the name first stood, if the maker
  read `write back when done` above that letter and has not written to it since. News asked for nothing.
- **The maker** reads `[8 are waiting for your rc36]` above an input when the number has grown. He is asked once for each
  matter that somebody waits for: when he has done nothing for half an hour and waits for nothing himself, or after ten Turns
  in which the words stayed the same. A lead always has a Watch, so he is never idle.
- **The user's answer** to a message is a quote of it, a button on it, or a strike on his list. The Session's own words
  then stand before that very input. Preparing an input only reads; the transaction in which a Turn accepts it binds them
  to the message, which has them also when a restart reads it again. Anything else he says there ends no wait; but from then
  on the wait no longer keeps others from being told that the Session rests. An hour after his words, when every Turn that took
  such words in has done its work and the wait still stands, the Session is asked once whether the answer has come. After a
  Stop or a failure it is not: there the last word may be one he called off. His words are those of the person the wait was
  written for, in that very room. A wait written anew after
  his words is a word of its own, and is not asked about.
- **A circle** is told to everybody in it, and only where it is certain: a matter waits for another one if its Session wrote
  a wait of the same name. **A Session that is put away** takes its matters with it, and whoever waited is told.
- What the system has to tell stands in `matter_news` from the transaction that found it until the one that queues the
  input (`core/handlers/matter_news.py`), so a restart neither loses it nor tells it twice.
- What a Session told itself comes back as `[Next, written by you 12-29 16:30, not by the user]`: its own word, nobody's
  consent. Written in the Turn of somebody with less rights than the owner, it comes as an input of its own, with those rights;
  written while a stranger spoke in a room of a chat app, it comes by itself too. A message keeps the rights it was written
  with: who changes only `after` in another person's Turn must write it again.
- **The maker's words** come along only to a wait of the same person. Where nobody waits, and in the question to the maker,
  the input has the rights of the Turn that wrote the line, as a letter from there has.
- **A reset ends both**: what the partner had in hand, of which whoever waits is told, and without a word what it waited for
  itself. It would not know any more what its own notes mean.
- **Whoever is there no more**, put away by an older version too, or a partner who was removed, is found from the waits.
- **A Session that waits is not idle**: `X is idle, your 50412 has no answer` is not said of it while the user or somebody
  who is at work can still end its wait.
- The names stand in the environment block (`matters:`, `waits:`), so that a Session knows them after a checkpoint.

## Limits

- An answer written into the slip itself stays lost.
- Words that his next message overtook, before the Turn ended, do not come back: no text is held back for that check.
- A process that dies between the line and its answer ends the Turn there: those words stay lost.
- A matter that its Session never ends is asked about once. After that whoever waits for it goes on waiting.
- A program connected over ACP writes no slip: nobody can wait for a matter of its by name.
- A letter is answered by the first matter it began whose end its sender is told of, also when others are still in hand.
- Switched off again, what stands stays as it is, and what has ended is still told. Nobody is asked any more, and an answer the
  user gives in that time ends no wait.
