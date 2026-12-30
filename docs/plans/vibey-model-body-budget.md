# A byte target for model uploads

A token window and the context's raw-media guardrail do not bound an encoded
request. A small thread continuation can also represent a history much larger
than the upload itself. Measure the POST the adapter is about to send (including
native Responses), not an estimate or the full history behind a delta.

- Above 24 MiB, if there are eligible historical images with known savings,
  leave out one oldest batch aiming for 16 MiB to leave growth room. This
  threshold is not a reason to reject a question or trigger compaction. If
  nothing more can be left out, send even above the target: the provider may
  accept it. A real pre-output 413 may mean a smaller unknown ceiling; try
  the remaining eligible images as one batch before ordinary overflow relief.
  Keep text, paths, calls, recent results, unanswered input, originals and rows.
  A new occurrence of the same picture is not the old occurrence.
- Keep an unchanged cut across appends rather than moving it one picture per
  step. A fold already replaces the prefix. Never edit an image on a fitting
  wire merely to reduce the upload. Keep side work separate from chat.
- Protect every input of the active Turn through intervening tool calls, plus
  the last image-bearing Read batch of unfinished work even after a text-only
  tool. A completed answer ends Read protection. A side request inherits chat
  omissions read-only; further cuts are its own. In the next accepted cut save
  only occurrence hashes still in this history, not a lifetime list or moving
  ordinal. There is no omission notice: a Read keeps the path in its call and
  its ordinary result text. Local planning must not mark inputs sent or erase
  an earlier physical attempt. Never retry a closing-only request.
- No new prompt, setting or transcript shape. A size refusal is not evidence
  against an image or Source. Never spend the image recovery budget or replay
  output. The provider can still refuse a question or unfinished Read that is
  too large by itself; the existing ladder can exhaust or drop context then.
- Check actual sends on all four protocols, private and ordinary continuations,
  both sides of the Hub, Stop and cold replay. Count bytes saved and changed
  prefixes separately; neither is a measured provider cache bill.
