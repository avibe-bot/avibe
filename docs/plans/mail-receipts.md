# Exchange delivery evidence

An accepted send says the relay accepted it, not that the other instance stored it. The sender also cannot tell whether a submission whose response was lost reached the relay.

- [ ] Store a single retry envelope with its recipient key and time. Keep it private and out of history reads. Commit possible departure before the first request byte. Revalidate admission for every send; never re-seal after possible departure or extend the original day by approving a change. Clear retry material on all terminal transitions.
- [ ] Return the stored receipt with the lease decision only after the transaction commits. Collect both kinds of news and retire only processed rows. Match on binding, letter and the original random value. A later match can correct an uncertain outcome and withdraw its failure notice. No receipt means no positive delivery evidence.
- [ ] Exercise restart, changed keys, lost replies, expiry, purge and a late correction in isolated stores. Check the additive migration against preceding data and measure durable writes separately from transport.
- [x] Notify both the local ring worker and the controller after a committed mailbox change. Keep the web reply independent of key refresh and IPC.

This does not enable mail, transmit receipts as separate letters or expire replay decisions. Friendship synchronization and request handling are separate changes.
