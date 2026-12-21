# Planned restart: hold clock fires, not the clock

The restart supervisor atomically publishes a scheduled job before spawn; the child confirms its identity before sleeping. Today a scheduled command or Turn can start during that delay and be interrupted moments later. The controller quiesces only at shutdown.

- Keep recording real fires during the delay, including atomic one-shot retirement and the one-unstarted-successor limit. Persist the hold fact with the queued Run, not a second replay queue. Use the existing scheduled-input late warning even below five minutes for those fires.
- Check the same restart owner at request admission and the execution boundary, including the claim race. Gate unstarted scheduled Delivery heads too. Reuse the ordinary bounded recovery lanes after failure, cancellation, stale supervisor or successful restart. Do not park a worker per fire or touch accepted work, manual runs or Watches.
- Test the delayed cron, claim race, command, repeated recovery, stale/cancelled release, and queued Delivery boundaries. Existing shutdown and missed-one-shot tests start at shutdown or later and miss the interval before it. Exercise a delayed restart on an isolated regression target.

Not a due cursor or downtime replay. No change to the fate of already running work, ordinary stops or scheduling while offline.
