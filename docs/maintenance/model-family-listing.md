# Credential-declared model families

A Gemini Hub subscription can declare a family in its ordinary credential model listing. Source models, candidate supplier pairs, saved Agent rows, probes and requests keep their exact IDs. The family ID is a label, not a model alias. A registered model whose literal ID happens to equal a family label remains an ordinary model.

The optional response fields are `family_id`, `family_efforts`, `family_default` (true only), and `selectable` (`no` only). The eligible default or, otherwise, the lowest eligible exact ID represents a new family offer on one credential. The labels do not migrate settings or select a different member for an effort. Learned refusals still apply to the exact route. No declaration means the old presentation and capabilities.

The Hub presents family and provider catalog efforts weakest to strongest using `REASONING_EFFORT_VOCABULARY`. Unrecognized levels follow in declaration order. The retained listing keeps its original order; neither the selected effort nor the exact transport member is translated by this ordering.

To inspect the sanitized first candidate and latest listing in the local state directory without starting the service, engine or a provider request, run `python -m core.handlers.model_hub.member_declarations`. A missing observation is not an empty complete declaration. Evidence is scoped to the Source and credential identity. This command does not prove what an engine binary dispatches upstream.
