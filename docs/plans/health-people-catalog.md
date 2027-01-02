# Health metadata in the Devices list

The main registry already limits which devices the caller may see. Keep that admission, and add only the selected phone's Health metadata to an existing row. A person can change their own connection; the verified instance owner can also see other people's connections without a change permission. Neither a role label alone nor a shared legacy storage scope establishes ownership. A closed connection is hidden even from the owner.

`health_history` concerns only the caller's days on this instance. The right to clear follows the person's retained days across a same-owner rebind, even when they do not count as history here. A remote caller with their own days or consent can clear them, including a viewer or someone with a closed connection. Keep the existing owner and unusable-store rules. Never add a member's channel to unlinked owner enrollments. This projection grants neither a read of a measurement nor mutation authority. Keep it out of mutation and activity snapshots.

Verify with the actual list route over temporary paired stores: ordinary and pending phones, interrupted access and return, stopped history, instance repair, pre-partition enrollment, damaged sibling and unavailable private storage. Check no issuer call, no grant write, no values or counts, and no on-read partition.
