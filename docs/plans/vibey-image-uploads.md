# Smaller uploads for new context images

A large screenshot can be sent many times. Preserve the original snapshot, path,
MIME type and transcript, including when a file is read again or a Session forks.
A model copy must be smaller **than the fitted upload**, not just the source.

- At snapshot time only, try quality-90 WebP on eligible static PNGs, including
  opaque RGBA16 desktop screenshots at their 8-bit display precision. Leave
  16-bit grayscale and RGB alone. There is no reliable screenshot flag for
  a file read; this is a format
  rule, not a photo classifier. Keep fitted dimensions, coordinate note, alpha
  and ICC. Require at least 10% savings. Leave other formats alone.
- Store the copy under the same content addressing and sweep contract. Bind only
  a newly minted original token, atomically with registration, never a reused
  token. Older readers see the unmodified original. New readers verify both
  original and copy, falling back to normal fitting if the optimization fails.
- Check wire bytes across adapters, cold replay, old-token reuse, refused images,
  missing and damaged files, and scratch-only cleanup. Existing fitting tests
  do not exercise the durable token boundary. No new prompt or UI; no change to
  raw-image guardrails. Lossy encoding saves upload, not necessarily tokens or time.
