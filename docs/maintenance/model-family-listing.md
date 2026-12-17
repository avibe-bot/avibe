# Model families

## Credential-declared subscription families

A Gemini Hub subscription can declare a family in its ordinary credential model listing. Source models, candidate supplier pairs, saved Agent rows, probes and requests keep their exact IDs. The family ID is a label, not a model alias. A registered model whose literal ID happens to equal a family label remains an ordinary model.

The optional response fields are `family_id`, `family_efforts`, `family_default` (true only), and `selectable` (`no` only). The eligible default or, otherwise, the lowest eligible exact ID represents a new family offer on one credential. The labels do not migrate settings or select a different member for an effort. Learned refusals still apply to the exact route. No declaration means the old presentation and capabilities.

The Hub presents family and provider catalog efforts weakest to strongest using `REASONING_EFFORT_VOCABULARY`. Unrecognized levels follow in declaration order. The retained listing keeps its original order; neither the selected effort nor the exact transport member is translated by this ordering.

To inspect the sanitized first candidate and latest listing in the local state directory without starting the service, engine or a provider request, run `python -m core.handlers.model_hub.member_declarations`. A missing observation is not an empty complete declaration. Evidence is scoped to the Source and credential identity. This command does not prove what an engine binary dispatches upstream.

## API-key relays

The diagnostic above does not cover relay families. The Hub infers them separately from each Source's live discovered inventory. The catalog row's ID is the bare menu key and `family_id` repeats that key for display. Its supplier echo is the exact default member. On automatic routes, and on manual routes where a bare menu key targets that bare ID, the selected effort picks the resolved member before hop inspection (unset uses the same default as automatic; an unsupported effort uses a listed bare ID or skips that hop) without rewriting the stored menu key or saved manual hop. Explicit suffixed menu keys, explicit suffixed manual hops (always pinned), unrelated manual mappings, OpenCode, and subscriptions stay literal. Source inventory rows retain their literal IDs and carry no inferred declaration. See [the routing contract](../plans/model-hub-relay-efforts.md).
