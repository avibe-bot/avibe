# Organization instances: device discovery and scheduling (#4510)

An iPhone can already link to an organization instance, but discovery and
scheduling inherited the Health proof's personal-instance requirement.

- The live owner observation proves the scheduling scope for either instance
  kind without changing any witness, binding, pairing, generation, age, or
  transfer fence. Phone proof unavailability does not hide the host.
- An invocation can use only its account's phones, items and requests: the
  signed subject remotely, the proved Cloud owner locally. Native leases
  and continuations retain their original targets and Sessions.
- Health endorsement and new use remain personal-only. Existing disconnect
  and erase authority is unchanged.

Validate both instance kinds across discovery, native claim/result, account
isolation, proof outage, revocation and transfer. Verify the CLI envelope
against disposable state and keep that evidence separate from real iPhone use.
