# Browser publication evidence across downgrade (#6212)

A Controller publishes on A and loses the reply to its next PUT. A v1 Controller must not erase that attempt or regain permission to send. The next v2 must prove its exact predecessor or leave the channel closed. Both release switches remain false. This change owns only publication storage and its tests; account transport, platform durability and deployed-service acceptance are separate.

## Files and write order

`browser-publication.json` remains a six-field v1 checkpoint. Once migration starts it is `blocked`, never `ready`. It carries the acknowledged account binding, or the binding excluded by a replacement until the next binding is proven. Its opaque incarnation is the first 32 hex characters of the SHA-256 of the canonical final v2 document, not a Controller grant. `browser-publication-v2.json` alone holds the high-water mark, exact SQLite stamp, frozen PUT/claim and acknowledgment. A format marker in existing SQLite metadata prevents a missing v2 file from being mistaken for a legacy install. No table or schema change.

Under the registration/config/writer locks, every write must confirm the file and parent directory. The old reader must see a blocked checkpoint **before** any v2 record appears.

1. On a fresh installation, write the blocked witness, then the v2 record. On migration from a proven retired pairing, first block the exact v1 checkpoint without dropping its binding. No v1 receipt is promoted into an ordered acknowledgment.
2. For an update with an existing witness, strictly write the new v2 record with a temporary preparation. It names the previous witness digest and checksums that digest together with the target document. Strictly replace the v1 witness with the target, then strictly write the final v2 document **without** the preparation. This last write prevents a subsequent rollback to the preceding witness from looking like a crash. A retry of the same document still synchronizes both files.
3. A reservation precedes the SQLite commit. Commit its Controller stamp and the v2 marker together, then finalize the reservation. A sender must durably confirm the exact PUT or claim before writing to the account, and must persist the acknowledgment before forgetting its intent. No counter comes from an account observation.

## Recovery boundaries

| Local evidence | Result |
| --- | --- |
| Exact finalized pair, matching SQLite and restore stamp | Ordinary recovery and account verification. |
| Valid preparation with the exact preceding or target witness | Startup can recover the recorded state. In-flight recovery may inspect a frozen intent, but must confirm the pair before a mutation. A preparation cannot authorize a cached receipt. |
| Interrupted reservation before or after SQLite commit | Accept only the exact prior or proposed stamp. Skip the reserved number on restart. |
| First installation interrupted after the witness alone | Stay closed. There is no proof of a completed first reservation. |
| Old reader advances SQLite and rewrites the blocked witness | Keep the journal and receipt; refuse admission and publication. Never infer continuity from a higher number or align it from GET. |
| Missing, damaged or independently replaced file, unmatched SQLite or known restore | Stay closed. `note_restore` records a new marker if either file or the identity slot exists. |
| Exact old witness, proven retirement, changed local binding and epoch | Permit replacement with the old account binding excluded. Never inherit authority or a receipt. |

The checks detect inconsistent local evidence, not a coordinated rollback of all files and the database. The in-place development v2 shape is not a released v1 checkpoint; it fails closed rather than being interpreted as a fresh install.

## Evidence

`tests/test_browser_publication_downgrade.py` uses the frozen v1 reader and writer from `d890c3fad9` against disposable state. It exercises both lost-response methods, single-file loss, corruption and rollback, interrupted migration and updates, and the replacement binding. The existing Controller subprocess cases cover both SQLite commit boundaries. The backup tests exercise `note_restore` with each file alone.

For an independent round trip, run the unmodified `d890c3fad9` Controller in a separate Python process against a disposable database and a synthetic account. Publish on A, retire A, switch to v2 and publish on B, then lose the reply to a PUT or POST. Run the old Controller again: its checkpoint stays blocked with B, it advances SQLite, and it sends nothing. The final v2 startup must refuse, preserve the exact journal and receipt bytes, and make zero account calls. No production credentials, browser, or live instance participate.
