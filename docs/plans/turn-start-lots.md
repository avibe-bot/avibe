# Pace automatic Turn starts

A burst of unrelated letters can start every backend at once, competing with the writer that admits the next letter. Use the existing `SessionTurnManager` batch claim under the SQLite writer, not a model-call semaphore or per-transport queues. Pace automatic starts one at a time. A person's own words bypass the gate, including retries, carries and continuations that keep the question in context. Reactions and outage trials still count as automatic. Explicit promotion, Stop and already-running work do not wait. Keep the Session picker, authorization and the visible durable queue.

Only a Turn ID and monotonic start time belong to the manager. Look up that primary key, not history. The native receipt materializes the initial input and leaves `starting` in one commit. A failure, missing row after rollback or retirement likewise ceases to count. A slow or orphaned start stops holding the next one after 3 s, without cancellation. This bounds the hold per start, not total queue time or concurrent work. Wake the Session delivery lane after commit and use its existing delayed recheck for expiry. No new scheduler, settings or schema. Restart needs no saved permits: unclaimed rows remain queued, existing owners resume normally.

## Choosing the width

[Isolated CI sweep](https://github.com/avibe-bot/avibe/actions/runs/53301770222), four CPUs, one 28,006,567,936-byte SQLite file with 284 synthetic Sessions and 27,264 prior Turns including generated weather-station tool results. Release 40 already-claimed Agent Runs at once, bypassing the scheduler's ordinary claim pacing. Use the real Session gate, recovery lane, Vibey and transcript store, a thin handler and a fake provider. Submit a person's input on Turn start 20. Baseline bb181bb914 includes #7791; candidates also include #7808. Sweep 1/2/4/8 then 4/2/1/8 between two baseline bursts on the same file.

Worst of two runs per width, milliseconds. Writer is the longest explicit SQLite writer reservation, not end-to-end latency. Loop is excess delay on a 5 ms heartbeat. Person is from the midpoint signal to Turn start. Admission includes the backoff after a refused reservation. Transcript is time through commit including retries. All 41 Turns completed once in every burst; **the burst did not reproduce the four field failures**. A separate forced-lock test in #7808 reproduces that stack.

| Width | Writer | Loop | Person | Admission | Transcript | Drain |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Before | 2631 | 348 | 932 | — | 9349 | 14758 |
| 1 | 2030 | 198 | 123 | 6281 | 1437 | 14413 |
| 2 | 2230 | 200 | 220 | 11924 | 6695 | 15717 |
| 4 | 1830 | 209 | 216 | 14194 | 7342 | 16675 |
| 8 | 2231 | 342 | 445 | 13252 | 10658 | 15869 |

One gave the shortest person delay, transcript wait and total drain, not the shortest individual reservation. Both zero-timeout writers made progress: across the two width-one bursts, 80 admissions and 164 transcript writes completed, with 354 and 101 busy retries respectively. No transcript write exceeded five seconds (32 before). This is a finite contention test, not a starvation guarantee. No change to the transcript retry policy.

## Slow receipts

[Second isolated sweep](https://github.com/avibe-bot/avibe/actions/runs/53315961925), same setup with a fresh synthetic history. Delay the letters before native dispatch by 2 s (20), 3.5 s (10), 5.6 s (8) and 15 s (2); do not delay the person. One burst per candidate, before and after baselines combined by maximum. All times in ms. Letter waits are from dispatch to Turn start, including admission; p90 is index 36 of 40, zero-based. The delay simulates slow receipts, not additional SQLite work.

| Width / bound | Writer | Loop | Person | Admission | Transcript | Letter p90 | Letter max | Drain |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Before | 2431 | 261 | 395 | — | 9717 | 1601 | 1758 | 16713 |
| 1 / 15 s | 829 | 144 | 49 | 3780 | 213 | 139225 | 150691 | 154361 |
| 1 / 3 s | 829 | 172 | 69 | 3362 | 205 | 92518 | 99697 | 114874 |
| 2 / 15 s | 530 | 153 | 38 | 3977 | 79 | 59316 | 64818 | 66978 |
| 2 / 3 s | 729 | 158 | 38 | 3347 | 71 | 37982 | 41760 | 47066 |

Every burst completed all 41 Turns. At width one the shorter bound cut the longest letter wait by 51 s without giving back the writer gain. All 40 admissions and 82 transcript writes finished (100 and 14 busy retries). Pairs did better on slow receipts but the fast sweep saw a 6.7 s transcript wait with pairs versus 1.4 s with singles. Keep singles with the 3 s bound to protect the writer during fast bursts. The cost is real: the last of 40 simultaneous slow letters waited nearly 100 s.

Local regressions hold the first backend before its receipt, then check a person's input, canceling a queued Run, a fresh manager after restart, a non-lock start failure and expiry. Without pacing the next letter launches instead of appearing in the Session queue in all five cases. With fresh-only priority both scan and claim blocked a person's returned message and a continuation with a question in context. Both now pass while a returned letter and a reaction wait.
