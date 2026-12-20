# UI startup during database preparation (AUTH-SETUP-941)

A bound UI used to reconcile anonymous push policy before starting Uvicorn. The reconciliation entered SQLite bootstrap and waited behind the service migration. Binding a socket alone could not serve the migration response.

- Detect the live preparation phase or a busy database migration lock without waiting or changing lock ownership. Concurrent readers must not mistake each other for a migration.
- Serve the shell and public liveness, keep progress private, and refuse database-backed work before session resolution. Keep transport startup independent of database-backed pollers.
- On ordinary startup retain synchronous reconciliation. When deferred, fence anonymous registration, repair and delivery across processes until the listener verifies the current policy or commits retirement and a new receipt. Retry from the existing worker.
- Exercise production listener startup with both locks held. In-process request tests alone bypass the blocking listener context. Check the post-lock, pre-attestation gap with a previously valid receipt and a narrower environment; check the OS probe separately because the service phase can mask a broken lock probe. Check revision polling separately because an idle SQLite database may have no context due for a write.
