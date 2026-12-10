# Device input origin (#4510 P1-A)

`here` identifies the device that sent an input. It is not a credential,
capability grant, or permission to send a result. This slice records and reads
the origin; it does not change device selection, dispatch, or output routing.

- At Workbench admission the server resolves the logical device from the
  authenticated account, binding, and live SID registry row. Only the
  logical device ID is stored, in the original private Delivery admission
  event. Message metadata, native prompts and subprocess environments do not
  carry an authoritative device identity. Old rows, local and IM chat, and
  standalone Tasks with no attested input have no origin device.
- The private storage reader accepts the exact durable Turn or Run ID and its
  Session. A Turn uses its initial Deliveries, never later steering; if its
  inputs disagree, including an unknown origin, it reports no single device.
  A Harness Run uses its own Delivery, never its parent Run or the Session's
  latest Turn. Existing same-Session retry, retained input and carry records
  identify continuations, not caller metadata. The reader does not grant
  authority based on those aliases.
- A future voice adapter supplies the same fact from authenticated device
  admission, then checks current reach, ownership and permissions before
  sending completion back. Nothing in this slice enables a voice producer,
  new delivery path, or output disclosure.

The optional history fact changes neither SQLite schema nor compatibility
epoch (4). Older readers ignore it.
