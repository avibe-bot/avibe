# Pace automatic Turn starts

A burst of unrelated letters can start every backend at once, competing with the writer that admits the next letter. Use the existing `SessionTurnManager` batch claim under the SQLite writer, not a model-call semaphore or per-transport queues. Admit one automatic start at a time. A person's fresh Web or IM input, explicit promotion, Stop and already-running work do not wait. Keep the Session picker, authorization and the visible durable queue.

Only a Turn ID and monotonic start time belong to the manager. Look up that primary key, not history. The native receipt materializes the initial input and leaves `starting` in one commit. A failure, missing row after rollback or retirement likewise ceases to count. A 15 s upper bound releases a hung start without canceling it. Wake the Session delivery lane after commit and use its existing delayed recheck for expiry. No new scheduler, settings or schema. Restart needs no saved permits: unclaimed rows remain queued, existing owners resume normally.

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

Local regressions hold the first backend before its receipt, then check a person's input, canceling a queued Run, a fresh manager after restart, a non-lock start failure and expiry. Without pacing the next letter launches instead of appearing in the Session queue in all five cases.
