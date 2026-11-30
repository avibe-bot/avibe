Run sensitive-proof: Health reads, withdrawal and erasure share a consent boundary across the device registry and the private Health store.
Run sensitive-proof: the device pool shares the released sign-in authorization predicates in vibe/remote_access.py and adds a non-waiting config lock mode.
Run sensitive-proof: the sign-out and Health owner-check workers now wake after commit and use a read-only fallback instead of taking write locks every three seconds.
