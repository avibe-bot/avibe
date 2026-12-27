# The closing slip

Owner, 2026-12-27. Nobody reads the final message of a Session that speaks with `vibe send`. It is a slip for the
system: one JSON object, every key optional, left out means unchanged.

| Key | Meaning | Where it goes |
| --- | --- | --- |
| `doing` | what the Session has in hand, one line | its line in `vibe who`, cut to the length of that line; empty or `null` takes the line away |
| `did` | what this Turn did | the metadata of the Turn's last answer (`closing.did`); nobody is shown it |
| `next` | plans by name: `{"at", "after", "message"}`; named again = changed, `null` = dropped | the Session's own one-time Tasks (`core/session_plans.py`) |

Internal and off by default: `vibe bot speaking +slip on`, for every partner at once. The setting is read when a Turn
starts and kept with it (`slip` beside `speaks_by_send`). It holds for a Turn only if the prompt of that very Turn asks
for the slip: a prompt still in the cache can be older than the setting, and then a partner's own JSON is its own.

## Reading

`core/closing_slip.py` parts every text of such a Turn into its slip and its words, before anybody is shown it: also
the text beside a tool call and one that broke off. A slip opens with one of its own keys. An object that
opens with another key, or a list, is an answer with all that stands in it. A fence is allowed. A slip that was cut off or is no valid JSON is neither
shown nor taken, and the next input says so. Behind a bracket that stays open it may be part of an answer: it stays in
the words, and is not taken either. Words behind it are kept, where its end can be found. The time to read a text grows
with its length and with nothing else. All slips of a Turn count in their order, a later key over an earlier one, and
are taken when the Turn ends: the plans first, then the rest with the mark that it was done, in one transaction. A
process that dies in between sets the same plans again by name, and nothing twice.

## Words that reached nobody

If the last text still has words and they reached nobody, they come back to the Session once, as an input of the same
Turn: `[Nobody reads the final message. To say this to the user: vibe send ADDRESS]`. "Reached": in a Turn that a
person's input began or joined, something went to a person; in any other, something went out at all. What counts is what
was accepted, not what was tried. A silent Turn, and one that ends with a slip alone, is left alone. ADDRESS is where
the person of this Turn spoke last; for a chat app the command is `reply` with its room.

From that moment the work of the Turn is done, and it completes whatever becomes of the line: no notice, no Retry, no
wait for a quota. The loop asks each request once that has only the line to answer (`Agent.closed`). The answer in which the
words stood is then the Turn's final (`committed_final`), so a restart ends the Turn there without a request, also when
somebody had pressed Stop.

This holds only while the line is the last thing that came in. A message that joins the Turn later is new work: it is
asked for with all the usual tries, its failure is told, and its answer can come back once as well.

## Plans

A plan is set and dropped through `vibe task add --at` and `vibe task remove`, as the Session could do it itself: the
same reader of times, the same rights, judged again when it starts. It comes back as
`[Next, written by you 12-27 10:30, not by the user]`, its Session's own word and nobody's consent. The line of every
other Task says the same (`storage/harness_delivery.py:whose_note`), with the Session that wrote it.

- Named again, a plan stays the same Task (`vibe task update`) and keeps what is not said anew. `null` for `at` or
  `after` takes that one away. One that came within the last day is a new Task by then, and still keeps its message: he puts a
  reminder off when it has just come.
- `after` names a message this Session sent. It is answered by the letter that answers its number, or by what a person
  says in that room after it. The plan's words stand before the answer. Preparing an input only reads; the transaction
  in which a Turn accepts it ends the Task and binds the words to the accepted message, which still has them when a
  restart reads it again. A fault in that step is undone and logged, and the input is accepted all the same. A steer that
  is refused, a withdrawal or a Stop leaves the plan standing, and while an answer is on its way the clock waits. An
  answer that has not moved for a day waits for a person and holds nothing. Without a time of its own a plan comes back after seven days, and its header says `no answer came`.
- A plan carries the Turn that wrote it: one that ends again after a restart sets nothing twice.
- A plan from the Turn of somebody with less rights than the owner is not told in another person's Turn. When its answer
  comes, it comes too, as its own Task with its own rights (`the answer came`).
- A machine that slept through the time of a plan runs it late, unlike other one-time Tasks.
- What cannot be kept (no message, no time, a time that has passed, a message it never sent, more than 20 plans, more
  than 4,000 characters, or a refusal of the command itself) starts nothing and is told in the next input, once.
  Where a time is given beside a message it never sent, the time is kept, the message left out, and that is told.
- The names and times of its plans stand in the environment block (`plans:`), so that a Session still knows them after
  a checkpoint.
- Five Turns in a row may begin from its own plans with nothing from outside between them; those that wait to begin
  count too. From then on one an hour, until something comes from outside. It is decided in the transaction that would
  queue the plan. The plan that was put off says so. Nothing is dropped.

## Limits

- An answer written into the slip itself stays lost.
- Words that his next message overtook, before the Turn ended, do not come back: no text is held back for that check.
- A process that dies between the line and its answer ends the Turn there: those words stay lost.
- A plan that has already come cannot be taken back with `null`.
- After a letter or a read receipt a sentence of prose above a slip comes back too, and may become a message nobody
  needed (2 of 64 such Turns in the trial). Leaving it alone was built and taken out: the letter can be the answer he is
  waiting for, and a plan that comes with its answer looks like that letter.
- Switched off again, plans that stand still come at their time, under their own header. That header is quoted in other
  people's words also while the key is off; nothing else differs.
