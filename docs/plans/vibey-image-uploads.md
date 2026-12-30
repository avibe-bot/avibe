# Smaller uploads for new context images

A large screenshot can be sent many times. Preserve the original snapshot, path,
MIME type and transcript, including when a file is read again or a Session forks.
A model copy must be smaller **than the fitted upload**, not just the source.

- At first send only, try quality-90 WebP on eligible static PNGs, including
  opaque RGBA16 desktop screenshots at their 8-bit display precision. Leave
  16-bit grayscale and RGB alone. There is no reliable screenshot flag for
  a file read; this is a format rule, not a photo classifier. Keep fitted
  dimensions, coordinate note, alpha and ICC. Require at least 10% savings.
- Mark only newly minted original tokens as pending, atomically with registration.
  Never encode in input admission: a later message could overtake that input and
  Stop would wait for every attachment. The cancellable request loader makes the
  copy and commits one decision before sending. Reused tokens keep their decision;
  older readers see the unmodified original. The copy shares the original's scope
  and sweep. Verify both files; fall back to ordinary fitting on a copy failure.
- On an image refusal naming a copy or naming nothing when copies went out,
  switch the whole run back to ordinary fits once. This costs at most one extra
  pre-output request, not one per picture. Preserve both ordinary omission retries.
  Remember the switch for that Source only on an immediate answer with the
  originals present. Count limits and named non-copy refusals keep their old path.
- Check wire bytes across adapters, cold replay, old-token reuse, refused images,
  missing and damaged files, and scratch-only cleanup. Existing fitting tests
  do not exercise the durable token boundary. No new prompt or UI; no change to
  raw-image guardrails. Lossy encoding saves upload, not necessarily tokens or time.
