# Reading a Gemini subscription's family declaration

With the installed Avibe Python interpreter and the normal instance home, run:

```sh
python -m core.handlers.model_hub.families
```

This reads local files only. It does not connect to the service, start the engine, refresh discovery, or contact a provider. The JSON identifies Sources by their local Source IDs, not account names or grant handles. Each current binding can have two observations:

- `first_candidate`: the first ordinary listing from this credential generation to report family support. `null` means there is no such proof yet. Do not substitute `latest` for this observation when verifying a release.
- `latest`: the last ordinary listing, for the current menu and routing view. `null` means no retained observation. `legacy` means no status was declared, `unavailable` means grouping was not established, and `complete` means the credential reported its grouping. Only `complete` with no family memberships proves that no selectable family was declared in that listing.

`models` contains registered transport IDs, optional family ID and level, explicit default markers, and tier roles. A tier role alone is not a selectable level. The snapshot is disposable and separate from saved config; an older installation continues to see the literal transport rows. A Source or credential generation change does not inherit another binding's observation.
