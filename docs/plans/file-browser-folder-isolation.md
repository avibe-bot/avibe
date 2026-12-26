# File browser folder isolation

A folder waiting for a system answer can occupy every shared web worker. A timeout by itself would also let an abandoned save replace a newer file, or close the request's upload beneath its writer.

* Keep `/api/files/*` and the three `/api/browse` operations off shared executors. Use the folder helper for short accesses, giving waiting reads a turn between chunks of long operations. Exclude healthy queues from the silence clock. Keep the worker, open handles and existing locks through actual completion.
* Fence publication against expiration. Report a read, a certainly unstarted write and a possibly completed write separately (HTTP 423, no retry signal). Preserve known batch results. The page translates the codes and owns the macOS hint; an older page gets the English sentence.
* Check isolation with the only shared worker occupied, verify a cancelled upload, exercise expiration on both sides of publication, and compare ordinary streaming, ranges, conflict, undo and picker behavior. Verify neither the shipped client nor the tunnel repeats a mutation on this status. No controller transactions in a detached worker.
