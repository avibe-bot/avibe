# A byte ceiling for model uploads

A token window and the context's raw-media guardrail do not bound an encoded
request. A small thread continuation can also represent a history much larger
than the upload itself. Apply the ceiling to what the adapter is about to send,
not an estimate or the full history from which it selected a delta.

- Check the final encoded POST (including native Responses) before recording or
  sending it. Allow 24 MiB inclusive. A larger request takes overflow relief.
- Before ordinary overflow relief, a full body which cannot fit may leave out
  one oldest batch of historical images. Aim for 16 MiB to leave growth room.
  A genuine upstream 413 may mean a smaller unknown ceiling. Keep text, paths,
  calls, recent results, unanswered input, original downloads and rows intact.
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
  its ordinary result text. A local refusal must not mark inputs sent or erase
  an earlier physical attempt. Never retry a closing-only request.
- No new prompt, setting or transcript shape. A size refusal is not evidence
  against an image or Source. Never spend the image recovery budget, replay
  output, or send an oversize fallback.
- Check actual sends on all four protocols, private and ordinary continuations,
  both sides of the Hub, Stop and cold replay. Count bytes saved and changed
  prefixes separately; neither is a measured provider cache bill.
