# Bound periodic SQLite ownership reads

The stale-run sweep can start at almost every accepted delivery, and ownership snapshots and Watch polls can traverse terminal history. Keep the same snapshot, scope, participants, ordering contracts, notice filters and fail-closed treatment of unknown durable states. Do not change eviction timing, schema, or index availability requirements.

- Drive settlement and shutdown from live Runs; at startup expand live/owed candidates back to **all** accepted participants of each distinct terminal Turn.
- Seek nonterminal ownership using status/state indexes and disjoint Turn partial indexes. HFR-133/134/148 require retaining drifted values, even outside today's CHECK constraints. Seek over the distinct index keys rather than checking history row by row.
- Rank only unsettled rows per definition, keeping the HFR-078 anchor and inclusive staleness cutoff in SQL.
- Compare emitted SQL with the former queries on seeded data, including missing-index fallback. Existing behavior tests do not catch a history-driven plan with identical results; explain bound queries both before and after ANALYZE and guard state coverage against the storage definitions.
