# Frozen RC Performance Harness

The three workload files in this directory are verbatim copies of the `rc4-remote-ui` v3 guest harness produced by lane `ses4kyanr7hx6`:

| File | Frozen SHA-256 |
| --- | --- |
| `workload.py` | `ef949279698afa71d178b70bd17256a0f818933750596b600303834032169ba5` |
| `viewers.py` | `88b707186cf573564ed73d3a259906756da19e9658c9e7c89535276483c0b5c7` |
| `verify_delivery.py` | `0538bd16bf99a8ffaaa59cbfd30782e7393f185de1b6f1f38004983c7808b8a4` |

Keep `workload.py`, `viewers.py`, and `verify_delivery.py` frozen so per-RC records remain directly comparable across cuts. The 60 s standing RC window drives `workload.py` with `--cycles 30 --period 2.0` (30 absolute ticks at 2 s spacing) against 3 page-scoped simulated remote tabs (`owner_a1:0,owner_a1:1,owner_a2:2`).
