# Partner room message numbers

A new visible row in a partner's main conversation or one of its topics gets one local number, from the same counter as direct Agent messages. The room is always the receiver. A room record is not an envelope: no Run, body, pending delivery, expiry, or reply request. A hidden Delivery mirror is not another room message. Old rows keep their ids. Downgrading must not reuse numbers or mistake room references for Agent mail.

- Allocate in the write that first displays the row, including accepted user input and a hidden row becoming visible. Keep the reference on edits. Do not change frozen input snapshots or model history.
- Return the number on live rows and history, search and find. Resolve by room and id together; authorization remains with the room reader. Batch page lookups by indexed message id.
- Check direct Agent and room writes interleaved, duplicate admission, statement and transaction failure, hidden versus visible copies, and a downgrade writer followed by upgrade. Existing Agent Run tests cannot detect double allocation on a topic or a missed direct insert at input acceptance. Pin both the insert count and the lookup plan.
