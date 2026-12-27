# The closing slip

Owner, 2026-12-27. Nobody reads the final message of a Session that speaks with `vibe send`. It is a slip for the
system: one JSON object, every key optional, left out means unchanged.

| Key | Meaning | Where it goes |
| --- | --- | --- |
| `doing` | what the Session has in hand, one line | its line in `vibe who`, cut to the length of that line |
| `did` | what this Turn did | the metadata of the Turn's last answer (`closing.did`); nobody is shown it |
| `next` | plans by name: `{"at", "after", "message"}`; named again = changed, `null` = dropped | the Session's own one-time Tasks (`core/session_plans.py`) |

Internal and off by default: `vibe bot speaking +slip on`, for every partner at once. The setting is read when a Turn
starts and kept with it (`slip` beside `speaks_by_send`). It holds for a Turn only if the prompt of that very Turn asks
for the slip: a prompt still in the cache can be older than the setting, and then a partner's own JSON is its own.

## Reading

`core/closing_slip.py` parts every text of such a Turn into its slip and its words, before anybody is shown it: also
the text beside a tool call, one that a new input overtook, and one that broke off. A fence is allowed. A slip that was
cut off is neither shown nor taken. All slips of a Turn count in their order, a later key over an earlier one, and are
taken once, when the Turn ends.

## Words that reached nobody

If the last text still has words and they reached nobody, they come back to the Session once, as an input of the same
Turn: `[Nobody reads the final message. To say this to the user: vibe send ADDRESS]`. "Reached": in a Turn that a
person's input began or joined, something went to a person; in any other, something went out at all. What counts is what
was accepted, not what was tried. A silent Turn, and one that ends with a slip alone, is left alone.

From that moment the Turn has completed, whatever becomes of the one extra request: no notice, no Retry, no wait for a
quota, no second try.

## Plans

A plan is set and dropped through `vibe task add --at` and `vibe task remove`, as the Session could do it itself: the
same reader of times, the same rights, judged again when it starts. It comes back as
`[Next, written by you 12-27 10:30]`, its Session's own word and nobody's consent.

- `after` names a message this Session sent. When its answer is taken into a Turn, the plan's words stand before the
  answer and its Task goes in the same transaction. Without a time of its own it comes back after seven days, and its
  header says `no answer came`.
- What cannot be kept (no message, no time, a time that has passed, a message it never sent, more than 20 plans, more
  than 4,000 characters) starts nothing and is told in the next input, once.
- The names and times of its plans stand in the environment block (`plans:`), so that a Session still knows them after
  a checkpoint.
- Five Turns in a row may begin from its own plans with nothing from outside between them. From then on one an hour,
  until something comes from outside. The plan that was put off says so. Nothing is dropped.
