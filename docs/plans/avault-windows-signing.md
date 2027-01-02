# Windows custody binary signing

Avault must pin its finished helper, and only Avibe's signing job can sign Windows releases. Keep builds and publication in avault. No installer, build tools or peer repository code enters the signing job.

- Two manual first-attempt dispatches on master, one per batch: both helpers, then both CLIs built against the returned helpers. A fresh dispatch requires a fresh decision. Never retry a signing call or infer success from an incomplete run.
- Before approval, authenticate the exact avault tag push, source, release workflow, completed producer job, immutable archive and both input digests. Repeat admission in the gated job. No arbitrary repositories, downloads, names, paths or commands. Reject the wrong target, pre-signed input and malformed archives. Desktop remains AMD64 only.
- Sign the checked private copies once. Check publisher, timestamp, unchanged payload and PE content digests for both before returning either. The receipt binds both runs, commits, batch, artifact and file hashes. Avault must verify independently, recheck the embedded pins and require both Windows targets before publishing.
- Exercise with synthetic PE and Actions fixtures in CI. The read-only cross-repository artifact transport was tested separately with inert markers. Live signing, publication, changing the managed pin and enabling Windows accounts are separate operations.
