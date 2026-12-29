# Retrying a person's Stop

A finished, unconfirmed Stop used to look like an in-flight one forever, except for a particular adapter failure. Retry on a fresh press against the same live Turn. Preserve one signal owner through the receipt, including the deferred recovery wake and a writer that outlives its caller. Never infer that an ambiguous signal ended the Turn or that a different Turn may be stopped. Do not change queue retirement, End, reset, or the rules for finding a runtime after restart.

- Reproduce through the real command handler and each adapter. Existing adapter-only checks miss the exception before the adapter, and contention tests enter through the early path, not the ordinary claim.
- Race two presses, a late writer and a successor. A later failed receipt must not turn an overlapping press into a retry; a stale runtime key must not adopt the next token. Check a fresh manager on the same database with an independently verified live owner: an unknown receipt records no confirmation, an abandoned claim no outcome, an accepted receipt no further work to signal.
- Exercise held SQLite writers and a hung folder lookup. Bound the pre-signal read, not an interrupt or its cleanup. Keep acceptance separate from person intent: a rolled-back receipt must neither replay a signal on a press nor retire a replacement on its own.
- Check recovery separately. It can still repeat an interrupt to heal a missing terminal. An inconclusive repeat does not erase acceptance. After an ambiguous interrupt, distinguish a confirmed child exit from a missing local handle.
- Run the Stop suites, including replacement supersession, unread inputs and late terminal delivery.
