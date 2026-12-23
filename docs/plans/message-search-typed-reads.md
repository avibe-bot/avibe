# Message search: bound ledger reads by requested types

Short substrings and very broad trigram queries can spend the page budget on unrelated inbox activity, then repeat the work in a planner-dependent ledger scan. Keep the catalog (including `output`), permissions, snapshot, ordering, snippets and optional FTS journal contract unchanged. No new stored state.

- Seed eligible sessions from requested author/type prefixes. Reuse the transcript's covering page merge; advance over raw keys even when the platform or returned-context filter rejects a whole page.
- Fence exhaustive LIKE reads behind eligible sessions and keyed type lookups; retain exact results on older schemas. Keep broad FTS fallback and selective candidate verification.
- Compare full responses with the authoritative query. Existing tests don't bound work behind unrelated activity, check a whole cross-platform page, or guard exhaustive query plans after ANALYZE. Exercise these cases, ties and index loss, and measure synthetic common, rare and broad searches.
