# Recover a worker after an unreadable identity

After a crash, a single denied environment read can leave a command working
unowned. The Watch recheck used to wait for the command to exit even once the
marker was readable again.

- Retry only unreadable evidence, using one small budget for the recorded tree.
  Reopen the process each time. Never retry a negative answer or a signal.
  A denied environment need not pin a reused supervisor PID: a different real
  UID on POSIX or a Windows creation stamp over a second apart proves reuse.
  Neither can authorize a signal. A changed POSIX birth time alone proves nothing.
- Use the same proof on a Watch recheck as at startup, including the surviving
  group when the supervisor exited. Keep unconfirmed records blocked. The next
  scan is itself the retry; never sleep between reads during a later scan.
- Treat denial of a stamped home lookup as uncertain, not as a move. Neither
  a recorded server, a job wrapper nor a marker sweep may signal on it.
- A Task fire is not restart recovery. It must defer behind possible survivors
  (SCT-040), not kill the previous run. Keep the existing next-start retry and
  attempt cap (SCT-029); a long-lived survivor can delay fires until restart.
- Check both services with and without the leader, copied and local homes,
  temporary and lasting denial, and changed proof just before a signal.
