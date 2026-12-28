# OpenCode Restored Owner Cleanup

A refused restart owner holds the logical Turn's admission fence until its native execution and durable resources are retired. Normal dead-poll settlement and refused-owner confirmation previously maintained separate teardown paths. As those paths evolved, confirmation removed the active poll but left caller bindings, native V2 inbox attempts, and IM acknowledgements behind.

`RESTORED_OWNER_CLEANUP` in the OpenCode adapter owns the sequence for both paths. A new owner footprint must be classified here and, if teardown owns it, added to the executable registry and the footprint test inventory.

| Footprint | Created by / storage | Exact cleanup and failure policy |
| --- | --- | --- |
| V2 inbox | Native start and steer submissions, shared OpenCode database | Cancel the start attempt and every durable steer attempt and verify their absence with a second list. An unreadable inventory, unavailable compatible server, or pending item defers proof. Check native status only after the inbox has been checked. |
| IM acknowledgement | Processing indicator, addressed by the durable poll snapshot | Remove the original reaction or acknowledgement message before deleting the poll. Transport failure is best effort. |
| Caller context | Caller binding in the generation's binding file | Remove the native session entry under the binding lock only for its generation (or an untagged legacy entry). Preserve a newer generation's entry. A missing file is already clean; an unreadable file defers proof. Persist the original binding file location in the poll and retirement identity when available so an adopted generation's path survives a force-stop retry. |
| Native run marker | Generation run registration and its JSON record | Remove the original generation's session marker after native inactivity proof. A proven dead generation has no marker to remove. A write failure defers proof. |
| Active poll | SessionsFacade, SQLite runtime records | Compare the canonical five-field owner and delete in a single writer transaction. Keep the poll until all mandatory preceding steps have completed. An owner mismatch preserves the successor and defers proof. |

Normal dead-poll settlement keeps the poll until durable terminal settlement succeeds. Refused-owner confirmation leaves terminal settlement to the coordinator after proof. All operations are retryable. Admission remains closed throughout retirement.

Activity, leases, unrelated generation bindings, outside-turn acquisitions, other sessions' markers and caller bindings, and in-flight requests are independent work. They are force-stop exclusion signals and are never removed on behalf of the retired owner. The runtime stop lock and temporary force-stop claim are released by their existing scopes. Process-local request registries and renewal tasks are either never created after a refused gate or released by their own restored-task cleanup. The retirement checkpoint is deleted with terminal settlement; the Turn's receipt remains audit history. Session continuity markers remain session properties.

The registry drives the footprint and failure-injection tests against a real SessionsFacade, SQLite store, caller binding files and generation records. The V2 loopback scenario queues old attempts while the native session is idle, retires the owner through the durable coordinator, then dispatches the next real Turn to the simulated native prompt endpoint. The successor executes only its own input after verified cancellation of the old attempts.

Existing missing-start retirement and already-terminal poll cleanup remain separate paths. Missing-start reconciliation proves a different condition (the initial native attempt was never written), and terminal cleanup can run after the teardown has already finished. Their legacy cleanup behavior is outside this change's four-route contract. Registration of future footprints is a code review obligation; the parameterized suite enforces coverage for every registered footprint.
