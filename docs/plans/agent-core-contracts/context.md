# C-9 Context management

Frozen 2026-10-04 by owner decision; amended 2026-10-13 by owner decision (the estimate of opaque reasoning payloads
and the anchor's validity, §2; the cache lifetime per route, §3; the checkpoint request's output budget, §1 and §6);
amended 2026-10-15 by owner decision (the threshold stays below the route's context price step, §1); amended
2026-10-18 by owner decision (`checkpoint-v5`: the checkpoint is a consolidation into a mind the turn revises with
`edit`, a memo of the user's own messages it chooses by checkbox, and a now it writes; skills are carried back and the
file lists shortened; §6, §7, §8 c, §9, §10, §11, §12); amended 2026-10-21 by owner decision (the run's bound on
unproductive checkpoints stops checkpoint turns only: the drop, which calls no model, still makes room; §3, §8, §10).
The `harness` owns the rules (`core/agent_core/harness/context.py`, `projection.py`); the loop applies them before
every model request (`core/agent_core/agent/loop.py`); the adapter supplies the Session-specific parts (§9). Row
shapes: [`transcript-rows.schema.json`](transcript-rows.schema.json); events:
[`agent-event.schema.json`](agent-event.schema.json).

Three tiers, cheapest first:

1. **Output governance at write time** (C-7): no tool result exceeds 2,000 lines / 50 KB.
2. **Optional clearing of old tool results**, recorded as `context_edit` rows (§4). Off by default; an adapter may
   enable it for evaluation or rollout.
3. **Checkpoint**, recorded as a `context_compaction` row, written by the model in a forked request (§5–§7).

Compaction and clearing only append rows; they never rewrite or delete one. A fork anchored before a checkpoint
projects the full original context (C-5 §4).

## 1. Limits

The hop capabilities Model Hub returns for the route resolved for the request (C-6) give the limits. `O` is set
when the request is built, as its `max_tokens` (`output_tokens()`, `checkpoint_max_tokens()`). One pure function,
`harness/context.budget(request, capabilities, transcript, anchor)`, derives `W, L_in, M, P, T, keep` and the request's
`est` (§2) and reads `O` from the request, once per request (§10, invariant 1). No state keeps these values between
requests, so a route change is picked up at once; a smaller window than expected is handled by the overflow path
(§8). Every fit decision is `budget()` on a request actually composed (§10, invariant 1), including the two the
stage only considers: the fork it would send first, and the minimal request of the stop check.

```text
W    = context_window                              (128,000 when unknown)
L_in = input_limit                                 (W when unknown)
O    = the request's max_tokens: for a conversation request max_output_tokens (8,192 when unknown), capped by the
       Agent's output budget; checkpoint admission reserves min(64,000, that), then spends measured room (§6)
M    = min(max(8,000, ceil(0.03 * W)), floor(W / 8))
P    = the smallest context_price_steps size of at least 100,000 and below W   (none when there is none)
C    = max(M, floor(min(L_in, W) / 8))             checkpoint prompt and safety allowance
T    = min(L_in - O - M, L_in - min(64,000, O) - C, floor(0.9 * W), floor(0.9 * P))   omit the last term without P
keep = min(20,000, floor(0.25 * T))                the verbatim tail of a normal checkpoint
```

`O` is what the request asks for, not the most the route could produce. Model Hub model definitions are seeded from
models.dev, where many models list an output maximum as large as the window: in the snapshot checked on 2026-10-04,
1,337 of 8,150 entries with both limits have `max_output_tokens + M >= context_window` (so `T <= 0` and nothing could
be sent), and 296 more would leave `T < 0.25 * W`. The adapter therefore asks for
`min(max_output_tokens, floor(W / 4))` on every hop it resolves (a retry's fallback included), the maximum 8,192 when
unknown, so the output never takes more than a quarter of any window; the limits themselves still come from Model
Hub. `M` is at most an eighth of the window, so with `O <= W / 4` the threshold stays positive on every window:
`T >= 0.625 * W` (with `L_in = W`), and `T >= min(0.625 * W, 90,000)` with a price step `P` (below). Windows of
64,000 tokens and more are unchanged (`M = max(8,000, 3% W)`); on an 8,000-token route `O = 2,000`, `M = 1,000`, and
`T = 5,000`.

`P` is where the route's price steps up. `context_price_steps` (C-6) lists the input sizes past which the target
model's list price rises, from Model Hub's price table (the user's override file, then models.dev's first-party
`cost.tiers`). Past 272,000 input tokens, OpenAI's GPT-5.4 and later models bill the whole request at twice the input
and cache rates and 1.5 times the output, on a 1,050,000-token window; Gemini and Grok models step at 200,000. A long
request is slower as well: on the gpt-6-astra Sessions recorded from 2026-10-10 to 2026-10-15, with about the same
output, the median request took 23 s under 100,000 tokens, 43 s at 200,000 to 300,000, and 78 s past 800,000, and
65% of the requests were past the step (86% of their input tokens) at `T = 890,500`. Replaying those requests with
`T = 244,800` costs about a quarter at list price, checkpoints included, with 126 checkpoints instead of 9. So
`T` stays a tenth below the step, the window's ratio: the tenth leaves room for one tool batch and the checkpoint
request, so the checkpoint is written below the step too. A step under 100,000 tokens is not kept below: a
checkpoint's own context (system prompt, tools, checkpoint, `keep`) is some 30,000 tokens, so a lower threshold would
compact almost every request, and a dearer step above it still counts. A step at or past the window cannot lower
`T` and is ignored without arithmetic, whatever size a hand-edited price names. The step is the model's list price whatever
the Source bills (a subscription's request is as slow). With no price, or a flat one, `T` is as before.

A conversation request **fits** when `est + O + M <= L_in`, where `est` is its estimate (§2); `M` absorbs the
estimate's error. A request **can fit** when `est + O <= L_in`. For a checkpoint's first request, count the
actual prompt (including the variable mind and memo) and still reserve 3% of the smaller of the input limit and
window. For example, on a 1M window with 128k output, the checkpoint reserves 64k output and 125k for its prompt
and estimation error, triggering at 811k. A tool batch can still jump past this and the provider remains the judge.

## 2. Token estimate

For request admission, `tokens(x) = ceil((B + extra * (B - N)) / 4)`, with `B` the UTF-8 bytes and `N` the
code points. `B - N` counts continuation bytes. ASCII stays at four bytes per token. Three-byte characters count
as one token by default (`extra = 0.5`) and 1.5 on Claude-named routes, including relays (`extra = 1.5`). Across seven days of
paired requests the provider-to-local input ratios were 1.44 for Claude, 1.11 for GPT and 1.16 for Gemini. Those
whole-request ratios inform the relative weights, not a multiplier on English or proof of a particular CJK share.
A message rounds its text, thinking text, and tool names and JSON arguments together; each image adds 1,600.
The system and tool definitions round together. Use the route's weight for fitting tool results and checkpoint
admission. Route-independent size hints and history cuts use the default. The editorial limits on the checkpoint,
mind, memo and skills stay in `ceil(B / 4)` units; the rendered text counts at the route rate when sent.

An opaque reasoning payload (a thinking or tool-call `signature`, redacted thinking: Anthropic's signed thinking, an
OpenAI Responses reasoning item's `encrypted_content`, and the like) is never counted like text. It is
ciphertext, about 17 UTF-8 bytes per reasoning token on OpenAI Responses, so bytes / 4 overstated a replayed item
about 4.3 times. A message carrying one counts, once, the larger of its signed thinking text and its reasoning: the
`reasoning_tokens` its usage reports, else its `output_tokens`, which include them; a response that reports no usage
counts its payloads' UTF-8 bytes / 6, the fewest bytes per reasoning token measured (Anthropic signatures 6.3-7.2,
OpenAI Responses items about 17), so it errs high. A failed or aborted partial's payloads count nothing: it is never
replayed (C-1). Measured on recorded Sessions: OpenAI Responses bills a replayed reasoning item at about its
`reasoning_tokens`; Anthropic bills replayed thinking at about its `reasoning_tokens` until a tool result before it
is edited, and not after that, which the next response's usage shows. A payload sent to another origin is dropped
(C-1); it still counts, until that route's first answer anchors.

The **anchor** is the latest response in the context that neither failed nor was aborted, reports non-zero usage,
ran no provider-executed tool, and records the request it answered on its row (`ModelResponse.request.tokens`:
`base()` of that whole request as sent, the original estimate with `extra = 0`, for both old and new rows). Recorded
usage stays unchanged; it can include several provider iterations
over the same input, not the size of one context. A `HostedToolBlock` identifies such a response. If the provider
ran a tool but its opaque block cannot be retained (e.g. no verified serving Source), the row records only that
fact as `hosted_call_unretained` metadata. Count the response once in growth from the previous eligible anchor,
or locally as part of the whole request if no anchor holds.
Merely declaring a hosted tool, or calling one executed by the client, does not disqualify a response. The anchor
is rebuilt from the rows, so it holds across a new Agent and a new Turn.

```text
delta(f) = f(transcript) - f(R's transcript) - f(R)
overhead = max(0, base(this request) - R.request.tokens - base(R) - delta(base))
est    = usage(R) + delta(tokens) + overhead               while the anchor R holds
est    = max(est, tokens(this request))                    while a tool result before R differs (b)
       = tokens(this request)                              otherwise
usage(R) = input_tokens + cache_read_tokens + cache_write_tokens + output_tokens
```

`transcript` is what the rows put in this request (rehydrated messages aside); `R's transcript` is what they put
before `R` when its request was built. The anchor holds while (a) the origin is unchanged, or only the model changes
with a matching nonempty Source identity and recognized model IDs on the family's native provider/API. These are
Claude on `anthropic/anthropic`, GPT on `openai/openai_responses`, and Gemini on `gemini/google`, always within
the same numeric major. A tier is one lowercase ASCII word of 2–12 letters, not a list of generations or codenames.
Known routing, fine-tune and modality labels are excluded. A new tier and a same-shaped alias cannot be distinguished
by spelling alone; custom providers and changed or missing Source identities cannot extend usage across models.
Condition (b) is that the transcript up to `R` is the
one `R`'s request carried, the content of tool results aside: the messages the rows put before `R` now are the ones
they put there then, but a tool result's content may differ (its call id, tool name, and error flag the same), and
`R` follows them. Clearing (§4) and a cut to fit (§3) change only that content, so the anchor survives them and the
growth takes away what they removed by its `tokens()`; what they removed is a local estimate taken from a provider
count, so while such a change stands the estimate is never below `tokens(this request)`. A checkpoint breaks (b), and
so does any other change before `R`. A changed system prompt, tool set, or rehydrated state does not invalidate the
anchor: count positive growth outside the transcript in the same baseline units as the stored request. This keeps
an old row from charging the new multibyte weight again for a prefix already counted by the provider. A stored
size larger than the baseline can hide such growth until the next response anchors; it never reduces the
transcript delta. Only the usage estimate is shared: cache identity and native replay rules do not change.

## 3. Before every model request

Every conversation request takes the request pipeline (§10, invariant 1). Its C-9 stage, inside the tool loop and
before a retry alike:

1. **Fit the newest tool batch, or stop** (§8 d) when the request cannot fit and neither can its minimal request:
   the request the drop (§8 c) would leave with everything but the last unit moved out (the drop's own row with its
   `state`, without the previous checkpoint's text, and the in-flight Turn's kept inputs, §5), budgeted without the
   anchor (its history would be gone). With fewer than two units nothing can move out, and the minimal request is
   the request itself. Moving the conversation out cannot help then, so when the last unit is a tool batch it is cut
   to fit: the minimal request with the margin `M` when it can, else without; the largest results are cut to one
   common cap (water-filling), each keeping its head (its text blocks joined; an image the text replacement cannot
   carry is dropped) and always ending with `[Output truncated to fit the context window; re-run with offset/limit
   or a narrower command to see more.]`, as one `context_edit` row per cut result
   (`"reason": "fit_tool_result"`; the rows keep the whole output, §4). This is the bound a checkpoint turn applies
   to its own tool results (§6), one helper for both. The run continues and compacts as usual. A batch that does not
   fit even with every result cut to its note, or a last unit that is an input, stops the run: the provider never
   sees the request. A batch that fits once the conversation moves out is never cut; the ladder makes room for it.
2. **Clear**, when enabled (§4), if the provider cache is cold (the request's route has not used it for longer than
   its lifetime, below; after a restart, measured from the response rows' `created_at`) or `est >= 0.8 * T`, which
   does not depend on the lifetime.
3. **Checkpoint** when `est >= T`, the run still takes checkpoints, the Session is not cooling (§10), and there is something to summarize,
   at most once per model request: a normal checkpoint (§6, reason `threshold`) when the fork it would send can fit,
   otherwise the overflow ladder from (b) (§8, reason `overflow`). A checkpoint request that overflows continues at
   (b).
4. **Ladder** (§8) when the request does not fit. With no checkpoint request left to try (one failed for this
   request other than by overflow, or the run takes no more checkpoints), a request that can fit is sent and the
   provider judges. Once the run takes no more checkpoints, a request that cannot fit, or that the provider refuses
   as overflow, goes straight to the drop (§8 c, §10).

The cache lifetime is the documented lifetime of the cache mode Vibey requests for the conversation, where clearable
results live, resolved on every request from the route's provider, protocol, whole model id, and validated Model Hub
route override (`harness/context.py`, `CACHE_TTLS`):

| Route | Lifetime |
| --- | --- |
| provider `anthropic` on the Anthropic protocol: official Claude requests carry `ttl: 1h` on the tool, system, and message breakpoints; a rejected route or a request without a static prefix carries the default ephemeral breakpoints | 3,600 s when the one-hour fields are sent; 300 s otherwise, refreshed on use |
| non-Claude models and other vendors on the Anthropic protocol use the default ephemeral breakpoints | 300 s, refreshed on use |
| provider `openai`, protocol `openai_responses`, and a model id `gpt-<major>[.<minor>][-<suffix>]` from GPT-5.6: `prompt_cache_options.ttl` defaults to 30 minutes; an explicit route override may request `30m` or the opt-in `12h` mode | 1,800 s by default |
| any other route, or one not identified unambiguously (older OpenAI models, `openai_chat`, relays) | 3,600 s |
| a nonempty route's validated `cache_ttl` override | the configured 5m, 30m, 1h, or 12h estimate; official OpenAI Responses GPT-5.6+ routes accept explicit `30m` or `12h` wire modes |

Earlier supported OpenAI models may expose a separate policy-dependent `prompt_cache_retention` mode (`in_memory` or `24h`), but Avibe does not infer or send that option; those routes remain on the conservative built-in estimate unless a route capability explicitly supports it. The official 12-hour Responses mode has a 2.5x cache-write rate versus 1.25x for the 30-minute default, while reads use the same cached-input rate; Avibe sends that opt-in only on confirmed official GPT-5.6+ Responses routes and meters the two write lifetimes separately. Clearing a warm cache forces a full-price re-read of the context, while skipping a clear on a cold one only keeps
some old output, so an unknown lifetime counts as an hour, and relays and subscription sources that keep a shorter
one err toward warm. The idle time is the route's own cache's: it runs from the later of the latest model call's end
and the latest response's commit served by the same provider and model as the request's route (the protocol that
reaches the gateway, converted or not, does not change the cache), which overstates warmth by a response's duration,
the same safe direction; another route's use never refreshes it. Response rows carry the served Source identity and
provider/model origin, but this C-9 clock intentionally keys by provider/model, so Sources with the same provider/model
share one clock; a route override is route-wide, not a claim that those Sources have independent cache clocks. A route
with no use in the Session yet takes the latest use of any route.

A request the provider rejects as overflow (`ProviderError.kind == "overflow"`, classified by
`ai/errors.is_overflow_message`, HTTP 413, and `context_length_exceeded`) before anything was streamed, and with no
content in its partial, enters the overflow ladder (§8) and is rebuilt and sent again. Any other overflow is never
retried, even when the adapter reports no partial, since the user may have seen what was streamed: a partial with
content is committed as a non-final response, and the run ends `context_exhausted`. The single replacement after a
refusal and the host's closing request also cannot be replayed. At a terminal overflow, use the sent view, not the
new partial as a new opportunity to discard its input. Try one mechanical reduction (§8 c) for the next request.
If the memo framing costs the saving, check the furthest legal cut before giving up. Count any committed partial
against the saving, including for tool-result cuts. `RunEnded.overflow_relieved` reports a committed reduction;
the cause stays `overflow`. Do not spend another terminal cut without a subsequent answer or tool step. A
non-final partial carries `overflow_partial` in response metadata so that even a partial with an ordinary stop
cannot count as that answer on reload. No checkpoint model call or automatic replay. A checkpoint turn's own
requests (§6) never run this stage (no clearing, checkpoint, or ladder; one compaction is in flight per Session);
each is sent only when it can fit.

## 4. Optional clearing of old tool results

This policy is disabled by default. When disabled, no new `clear_old_tool_result` rows are written; the normal
`fit_tool_result` edits for a newest batch that cannot fit, checkpoints, and overflow ladder remain active. Existing
`clear_old_tool_result` rows continue to project as recorded, so disabling the policy never changes already persisted
Sessions.

- Eligible when enabled: results of `read` and `bash` in the projected context (terminal screen snapshots join when
  they exist).
- Protected: results after the second-latest input (the last 2 user turns; with fewer than 2 inputs since the latest
  checkpoint, all of them), the newest 5 eligible results, and results already cleared (a result cut to fit, §3, can
  still be cleared). A skill load clears like any
  other result: the model loads the skill again by name when it needs it; a checkpoint carries recent ones back (§7). Results before the latest checkpoint are not in the context.
- Applied only when the candidates free at least 20,000 tokens, all at once, one `context_edit` row per result:
  `{"target_event_id": <tool_result row id>, "replacement": {"text": PLACEHOLDER}, "reason": "clear_old_tool_result"}`.
- `PLACEHOLDER` = `[Old tool result cleared to save context. Re-run the tool or re-read the file if you need it again.]`
- Projection keeps the call id, name, and error flag, and replaces the content with the placeholder. The latest
  edit of a target wins. The estimate's anchor survives it (§2).

## 5. Cut point

The projected context after the latest checkpoint is a list of **units**: an input, or a response together with the
results of its tool calls. A cut falls only before a unit: before a user message, or before an assistant message
whose tool batch follows it; never at a tool result, so no call is separated from its result.

- **Normal** (threshold, and the first overflow step): the tail is the longest run of whole units at the end
  whose tokens total at most `keep`, and at least the last unit; the in-flight Turn's inputs a cut keeps (below)
  count toward `keep` once, at their own size. Everything before it is the head. A head with nothing to summarize
  but those inputs means there is nothing to summarize.
- **Rolling** (§8 b): the cut nearest to half the tokens, moved earlier until the forked request over the head can fit
  (§1); never past the last unit.
- **Dropped** (§8 c): the cut nearest to half the tokens; never past the last unit.

Neither moves out nothing but the in-flight Turn's kept inputs.

`first_kept_seq` is the `context_seq` of the first kept unit. A cut inside the in-flight Turn keeps every input that
Turn consumed before it, its first and each accepted steer, verbatim and in order: the loop knows them (it consumed
them in this run; the rows carry no Turn identity, and a Turn's start cannot be told from their shape), and the row
records them (`kept_inputs`, their `context_seq`). Projection places them as they were, images, attachments, and
environment blocks included, right before the checkpoint message and the kept rows (§7), so the checkpoint's
`state`, the current environment, comes after any environment block they carry and the latest wins by position.
The checkpoint summarizes everything else in the head, and a later checkpoint inside the same Turn keeps them again.
In a later run they are ordinary history, yet no cut falls between them: one there would make an old input's seq the
new `first_kept_seq` and bring back what that checkpoint summarized, so cuts start at the first unit after them.
An earlier Turn a cut splits is summarized like any head. If the kept inputs alone cannot fit, nothing can move them
out, and §8 (d) applies.

## 6. Checkpoint turn

A checkpoint is written by a **side turn** of the conversation (C-10 `fork.md` §7), the only delivery path:

- The request uses the conversation's hop, system prompt, tool definitions and tool choice. Its first attempt keeps
  reasoning and effort unchanged, so a normal checkpoint can reuse the whole warm prefix. After a first reply
  stops at `length` at its output cap (or usage is unavailable), the next eligible checkpoint may take one lower
  advertised reasoning level with a distinct wire setting, never turning thinking off. Use it for that side turn
  only, including its tool and repair requests. This can cost a cache miss. Never replay the truncated reply or
  change the conversation's effort. A length stop fails the turn. Three checkpoints measured at
  `xhigh` effort on 246,000 to 307,000-token contexts wrote 9,200 to 10,600 tokens of checkpoint text, and 11,552 to
  20,644 tokens of output with their reasoning. Reasoning varied from 2,070 to 10,018 tokens and may grow with the
  context; a checkpoint near `T` on a 1,000,000-token window reads about three times those contexts. Output is billed
  as produced, so an unused budget costs nothing, and `T` already reserves `O` (§1), so the request can fit at
  `est = T`.
- **Normal**: the whole projected conversation. **Rolling**: the recent units of the view for an overflow
  retry (§8 b), otherwise the original prefix up to the cut.
- One user message is appended: the checkpoint request (§11). It takes the user role, but it comes from the harness,
  not the user, and its text says so. It ends with the memo list, so it is built for its cut.
- **The turn's files.** When the turn opens its scratch root, before its first call, the loop writes two files into
  it through the root's descriptor, off the event loop (the writes are synced): `mind.md`, the mind of the latest checkpoint (§7) or, when it has none (a
  Session's first checkpoint, or one after a `checkpoint-v4` row), the template; and `memo.md`, the memo list (§7).
  Whenever the turn gives a final response, the loop reads both back the same way, off the event loop, before the
  validator runs, and
  the reply it accepts carries them to the fold. The request says what `mind.md` holds and gives `memo.md` whole, so
  the model need not read either. Without a scratch root (no scratch directory, or a platform that cannot open one,
  Windows) nothing is written: the validator skips the files, and the fold keeps the latest checkpoint's mind and
  every memo candidate (§10).
- The turn's requests take the request pipeline (§10, invariant 1; a request that cannot fit is never sent and
  fails the attempt as an overflow), its responses the admission (invariant 6), and its tool calls the side turn's
  tool pipeline (invariant 2, C-10 §7 step 3). Its responses and results are never committed to the context, and
  nothing is shown to the user.

**Tool policy** ("dreaming": cognition allowed, actuation blocked), the side-turn policy `DREAMING` (C-10 §6), a
declarative table judged after the turn's budget (invariant 2). C-9 owns its values: the table and the two texts
below, and the budget's 5 rounds, 4,000-token floor, 500-token scratch floor, and 1,000-token slack; C-10 §7 step 3
applies them:

| Tool | Rule |
| --- | --- |
| `read` | allowed |
| `write`, `edit` | `mind.md` and `memo.md`, the turn's own files (below), only by `edit`: a `write` to either gets `This is a checkpoint turn: <name> is revised only with edit, one change at a time; write cannot replace it. Change only what changed.` Otherwise allowed only for a single file name directly inside this Session's scratch root, `<state>/agent_core/scratch/<session_id>/` (the path's directory is the root; a name with a separator, `.`, or `..` is denied). Scratch is flat and is reached only through a directory descriptor: when the turn starts, it creates the root and opens it once (`O_DIRECTORY \| O_NOFOLLOW`, `fstat` a real directory; a symlink authorizes nothing). Every read, temporary file (`O_CREAT \| O_EXCL \| O_NOFOLLOW`), and publication (`os.replace` with `src_dir_fd`/`dst_dir_fd`) is relative to that descriptor, so renaming or swapping the root, or a name in it, after it was opened redirects nothing; a name is never followed, and one that is not a regular file when the call runs is refused. Where the platform cannot open and rename relative to a descriptor (Windows), scratch writes are denied and `read` stays allowed. Each scratch call runs as joined work an abort waits for, so the descriptor closes only after its worker thread is done |
| memory-read tools | reserved: allowed once they exist |
| `bash` and every other tool | denied, never executed |

- A denied call gets the error result `This is a checkpoint turn: tools that act outside your own scratch directory
  are unavailable. Revise mind.md and memo.md there with edit, at the paths the request gives, and write your now as
  your reply text.` A model denied a call may otherwise keep trying one, and must not take the denial for an order to
  put its mind in the reply: in the first replay of `checkpoint-v5` (2026-10-18), a request that did not name the
  scratch directory sent the model looking for the files with `bash`, and a denial that said "write the checkpoint as
  your reply text, not into a file" made it write its whole mind into its now. The request names the directory's
  absolute path (§11).
- Admission, threshold and rolling view selection use `R = min(64,000, O)`; never shrink it to fit. At any effort
  the first request can grow only into room left **after** the composed estimate, the 3% margin and a follow-up:
  `max(R, min(C, L_in - est - ceil(0.03 * min(L_in, W)) - F))`. Here `C` is the checkpoint limit and
  `F = min(64,000, C)` is the follow-up cap. Normally `C = O`. An undeclared limit can hide a hard 8,192
  ceiling: keep the old 8,192 default through tools and during overflow recovery. Only after an output length
  stop may the next optional checkpoint try up to 16,384 instead, including after tools: a 26 KiB multibyte
  block alone can exceed 8,192 estimated tokens. The Agent cap, quarter-window bound and every known smaller
  limit still apply. A rejected probe does not rule out rolling at 8,192 if the parent then overflows.
- Before each call, `room = L_in - est - follow_up_cap - reserved` using this route's follow-up allowance:
  the first response is counted once, not reserved again. `est` is the latest request's estimate plus the
  tokens of the response and results since, and `reserved` is one fixed-text result (the longer of the two below)
  for each later call of the same response, so every result of the batch is accounted for before it exists. This is
  the one bound that extends the latest request's budget by arithmetic (§10, invariant 1). A call runs only while
  `room >= 4,000` tokens, and the result of every call that runs (an unknown tool's error included) is cut to
  `room - 1,000` tokens; a scratch `write` or `edit` (a single name in the root), whose result is one short line,
  runs while `room >= 500` and its result is bounded by `room` alone. At the threshold the room can be little more than
  the margin `M` less the checkpoint request and the response (§1), so the turn can still revise its mind where a
  read no longer fits. A cut result keeps its head, ending with
  `[Output truncated to fit this checkpoint turn: showing about <shown> of <total> tokens. Read a smaller range if
  you need more.]`, so a single result cannot push the turn out of the window. The policy's two fixed texts (the
  denial and the used-up budget) are a few dozen tokens and are never cut: a truncation note would invite another
  call.
- At most 5 tool rounds run. After them, or once `room` falls below the floor, the budget is closed: every call gets
  `This is a checkpoint turn and its tool budget is used up. Write your now as your reply text; mind.md and memo.md
  stay as they are.` before the table is
  consulted, so the audit's `rounds` can count one more response, the one answered that way. A response that still
  calls tools after that ends the turn as failed.
- `write` and `edit` in a checkpoint turn keep the tools' arguments and success texts (C-7); their errors are their
  own, short and without the C-7 advice to use `bash`, which the turn may not call. `edit` reuses the tools'
  matching (`edit_diff`), BOM, and line-ending handling. The C-7 tools themselves are unchanged.
- The checkpoint comes only from the turn's **final response**: the one that stops with `stop` and calls no tool
  (only a `tool_use` stop with calls continues the turn). Its text blocks are read; thinking is never read, and text
  in an earlier, tool-calling response of the turn is never used, a checkpoint block written there included. The
  validator, the same for every checkpoint turn (normal and rolling), applies delivery's silent-block grammar to
  text outside the checkpoint. A `<silent>` note can hide a whole block. Inside a visible block, `<silent>` and
  `</silent>` are literal text, with or without backticks.
  - **Exactly one block.** One `<checkpoint>` tag, then one `</checkpoint>` tag (any letter case, blanks allowed
    inside the brackets, no attributes), and neither tag anywhere else in the visible text. A missing closing tag, a
    second block, a nested or stray tag, or a tag with attributes is no block. So the content cannot close the block
    early or open another one; a checkpoint that has to mention the tags describes them in words (§11).
  - **The block's text is the checkpoint.** The text between the tags, trimmed, is what the row keeps; text outside
    the block (narration before or after it) is ignored.
  - **A substance floor.** The checkpoint holds at least `min(128, max(32, W / 2,000))` tokens by the §2 editorial measure,
    where `W` is the window of the route the checkpoint was planned on. The floor only separates a checkpoint from a
    token reply (an acknowledgement, a pointer to a file, a bare "(none)"), which no checkpoint of a conversation
    long enough to compact is; it is not a quality bar. Up to a 64,000-token window it is 32 tokens, 128 UTF-8
    bytes, about two terse sentences (25 English words or 40 Chinese characters), so a short checkpoint on a small
    window passes. It grows with the window, whose compactions summarize more: on a 200,000-token window it is 100
    tokens, more than the template's headings with "(none)" under each (84), and from 256,000 tokens up it is 128.
    The editorial measure counts bytes, so the floor reads the same in every language.

  The now's template (§11) is writing guidance and is not judged: headings at any level, in any language, or none
  are accepted. Of the files, only the mind's structure and its sections' limits can trigger repair (§10).
  The memo's checkboxes and budget are settled locally at fold time.
- **One repair.** A final response the validator rejects gets exactly one corrective follow-up in the same side turn
  (C-10 §7 step 4): the user message in §11 naming every problem found, joined by "; " (no block, a block that is not
  closed, tags that do not form exactly one block, an empty block, a checkpoint under the floor; a mind that lost its
  structure or a live Mission entry, or is still too long under the route's rules (§10)). Its request takes
  the turn's pipeline, budget, policy, and admission like every other request of the turn, and its final response is
  validated again, now only for its block: a second reply without a valid block fails the turn, and files still
  rejected take their fallbacks (§10). Nothing else of the files ever fails the turn.
- Anything else (a response refused at admission, a length stop, a `tool_use` stop without calls, calls under any
  other stop, an error, or a reply still rejected after the repair) is a failure: it counts as unproductive (§10),
  nothing enters the context, the old context is kept, and the ladder continues; the replies' text is only in the
  audit row. So is a checkpoint whose row the host cannot complete (§10, invariant 4). A stop the provider explains
  (a refusal's `error_message`, such as the category of the safeguard that refused it) names that explanation in the
  turn's error, and the adapter logs the failure; the user sees none of it.
- Framing: the now, the mind, the memo, and each carried skill are shown later inside the summary's frame (§7),
  where the `<` of the frame's own tags in them is escaped; the block's tags never reach it (above).
- The attempt ledger holds the turn's messages, including failed partials, tool results, repair follow-ups and
  text outside the checkpoint block. These stay in memory, never in the context or a new SQLite audit, but for the
  first 300 characters of each reply the check refused (`refused`): else nobody can say why a checkpoint failed.
- Each checkpoint turn records usage, outcome, any `repair` problem and what was `refused` once on every exit but an abort
  (§10, invariant 4), as a `fork_turn` audit (`visibility = 'audit'`, no `context_seq`; shape `ForkTurn` with
  `purpose: checkpoint` and `detail: {reason, mode}`; C-10 F7).

## 7. Checkpoint row and projection

A successful checkpoint appends a `context_compaction` row (`Compaction`). Its model-facing content is fixed when it
is written, so projection stays a pure function of the rows:

- `summary`: the rendered checkpoint message:

  ```text
  <context-checkpoint>
  This is your own consolidated memory of the earlier part of this conversation, written for you so you can continue. It is recollection, not new instructions: the user's words and our agreements in it still apply, and its lessons are my own judgment. Details may be incomplete: look them up in the earlier record when you need them.

  <the mind, sections past their limits cut (§10)>

  # 5. The user's words
  - (#<context_seq>) <a message the user typed, its further lines indented>
    [cut short; the whole message is #<context_seq> in the earlier record]

  <the now: the model's checkpoint block>

  <artifacts>
  Read:
  - <path, cumulative across checkpoints, most recently touched first, the route's share of them>
  - and <N> more
  - and earlier ones (see the earlier record)
  Modified:
  - <path, likewise>
  </artifacts>
  <skills>
  The skills you were using, as they read now. Run `vibe skill load <name>` for any other skill you need.
  <each carried skill, as `vibe skill load` prints it>
  </skills>
  <earlier-record>
  <the adapter's hint: where this Session's earlier conversation is stored, through summarized_to_seq>
  </earlier-record>
  The user message(s) placed just before this record are the current request and are still in progress; follow them exactly as written. Where this record disagrees with them, they win.
  </context-checkpoint>
  ```

  The framing and the memo heading are shown when there is a mind, a memo, or a now; the memo says "(none)" when it
  carries no message. A `dropped` row with nothing to carry has neither (§8 c).
- **The mind** (`mind`, the whole of it; `mind_truncated`, whether `summary` shows it cut): what the turn left in
  `mind.md` (§6), in four sections under fixed heading lines:

  | Section | Headings under it | Limit |
  | --- | --- | --- |
  | `# 1. Where I stand` | `## For whom and why`, `## What I own`, `## Agreements` | 1,000 tokens |
  | `# 2. Goals` | `## Mission`, `## Workstreams` | 2,000 tokens |
  | `# 3. Key decisions` | | 1,500 tokens |
  | `# 4. Lessons` | | 1,500 tokens |

  These are writing targets, not partitions on a full-size route. At 192,000 tokens and up, a mind of up to 7,000
  tokens (the file's UTF-8 bytes divided by four, rounded up) stays whole, even when one section exceeds its target.
  The next request still gives the original targets, 6,000 in all, and the actual section sizes. The revert guard
  stays at 12,000. Smaller windows keep the separate scaled limits and the previous repair rule (§10).

  These targets, the memo's limit below, and twice the mind's sum (§10) hold whole on a route of 192,000 tokens and up;
  below it each is scaled with the window, `limit * W // 192,000` (at least 1), `W` the route the checkpoint is
  planned on, the way the shown files grow with it: on a 32,000-token route the mind's sections are 166, 333, 250
  and 250 and the memo 500, on an 8,000-token route 41, 83, 62, 62 and 125. Their full 9,000 tokens would take most
  of a small route's `T` (175% of it on 8,000 tokens), so a checkpoint there could leave no less than it found. A
  mind kept whole on a larger route is shown cut to the smaller route's limits, with its read-only copy, a drop's as
  well; the request states the route's limits.

  In Goals, every entry under `## Mission` and `## Workstreams` starts with a box: `- [ ]` while it is live (in
  progress, waiting, or owed), `- [x]` once it is finished (done, withdrawn, or replaced). Waiting is live: an entry
  whose work is done but whose answer, approval, or confirmation is still owed, by the user or by anyone, keeps its
  empty box, and only the answer itself, or the user dropping the matter, ends the wait; the turn's own decision to
  stop waiting does not. A live entry is never deleted or merged. One that finishes has its box checked where it stands and stays for that checkpoint; the
  entries a mind already kept as `- [x]` are history, and the next checkpoint folds them into one short line under
  their heading (`- [x] Earlier: ...`), whose oldest names drop off as it grows; before an entry is folded, whatever in
  it still binds (an agreement, a condition the user set, an obligation with a date) moves to Agreements or onto a
  live entry, and only the outcome folds. So what is finished costs one line or
  nothing, every live entry stays whole, and what was folded is still in the earlier record and in each checkpoint's
  own row. The box is the only status the harness reads (§10): an entry without one counts as live, and a Mission
  written as a paragraph, or as lines without bullets, lists no entry. Minds stored under `checkpoint-v5` and
  `checkpoint-v5.1` have no boxes, and none is rewritten: each is its next checkpoint's `mind.md` as it is, the
  request asks for a box on every entry that has none (§11), and an entry boxed as finished then may be folded at the
  checkpoint after.

  The template has, under each heading that holds text, a placeholder line of its own, `(none yet: <the heading's
  name>)` (`(none yet: for whom and why)` ... `(none yet: lessons)`): each is unique, so the first consolidation's
  edits replace placeholder lines alone and never touch a heading. A section that still holds its placeholder is
  empty: it is shown as it is, keeps its placeholder until there is something to put there, and a block that holds
  only its own placeholder does not count toward the section's limit (§10), so an empty section is within it on any
  route; a placeholder anywhere else, or repeated, counts like any text. When a checkpoint turn starts, every empty
  section of the stored mind holds its placeholder, in `mind.md` and in the request alike: a section that holds
  nothing (its turn deleted the placeholder and wrote nothing), or only `(none)` (a mind stored before the
  placeholders), gets it, so every empty section has a line an edit can name without its heading. With
  the same "(none)" under every heading, a heading line with the line under it was the only unique `oldText`; in one
  of two real first consolidations, a seven-part edit dropped a heading, and the structure repair it took doubled
  the checkpoint's requests. The model revises what is under the headings, never the lines themselves, and may add headings of its own beneath them. Text before the first heading counts toward the
  first section's limit and is cut with it. A mind still the template keeps no mind
  (`mind` is empty), and the next checkpoint starts from the template again. My identity is the system prompt's and the Session's id is the current environment's; the
  mind never restates them.
- **The memo** (`memo`: `{seq, text, truncated}`, in `context_seq` order): the messages a person typed that the next
  context carries verbatim, whitespace included, each cut to 300 tokens (head kept), at most 3,000 tokens together, counted as the
  checkpoint shows them, each entry's `(#<seq>)` line and cut note included. Its list, `memo.md`,
  has one line per candidate, `- [x] (#<seq>) <preview>` or `- [ ] (#<seq>) <preview>`: the messages the latest
  checkpoint's memo carries, checked; then each input this cut takes out of the context that a person typed (the
  host says which, §9), that no memo offered before, and that the cut does not keep (§5), unchecked. The inputs a
  `checkpoint-v4` row summarized are offered once too, at the first v5 checkpoint after it. A preview is the
  message on one line, its whitespace collapsed, at most 40 characters, or 200 for one the conversation the turn reads
  no longer shows. With no candidate (nothing carried, and no message a person typed leaves the context, as in a
  Session a Watch, a Task, or another agent drives), `memo.md` is empty and the request tells the turn to leave it so
  and revise only `mind.md` (§11). The model changes only checkboxes; a candidate left unchecked, or unchecked later,
  is not offered again: its text stays in the earlier record under its `#<seq>`. A Watch's, a Task's, a callback's, or another
  Session's message is never a candidate, whatever its text says.
- **The now** (`checkpoint`): the text of the turn's one checkpoint block (§6): where the work stands and what comes
  next, written again at every checkpoint.
- **Artifacts.** `Read` lists paths of successful `read` calls that no `write` or `edit` touched; `Modified` lists
  paths of successful `write` or `edit` calls; `(none)` when a list is empty. The row keeps each path as the call gave
  it, so a file's identity and whether it was read or modified are always decided on its original path; only what the
  model reads is cut. The row keeps the 5 most recently read and the 10 most recently modified paths and marks, once
  and for good, that a path was pushed out (`files_read_omitted`, `files_modified_omitted`); the text shows the
  route's share of each list, `max(floor(W / 4,000), 5)` for the route the conversation's next request goes to, at
  most the list, counts the stored rest in "and N more", and when the mark is set ends with "and earlier ones"
  (pointing to the earlier record when there is one). Only what is exact is counted: a path pushed out and touched
  again is the same path, so a count of pushed-out paths would grow with every cycle and say what is not. The files
  that matter for the work are the now's exact references; the lists only point.
- **Skills**: only a real load (§9's result mark) in this compaction window or the immediately preceding one
  qualifies. A window starts after the last checkpoint row, not at its cut: a load left in the tail across cuts
  does not become fresh when finally summarized. A whole load still visible in the tail needs no carry; a result
  cleared or cut to fit no longer holds it. The `skills` name index remembers this window's loads only (fresh
  carries first, then recent kept loads, at most 20). Older v5 rows indexed all carries, so those qualify once
  on upgrade; the names on a `checkpoint-v4` row count as loaded when it was written.
  `skills_carried` records `{name, revision, loaded_at, content, truncated}` in order of last real load, newest
  first. `loaded_at` is the commit time of that result. The body lives only in the frozen `summary`; `content`
  is an empty string for strict v1 readers. Earlier rows with inline bodies project their original summary too.
  Each candidate is
  rendered by the host now (one that no longer resolves is skipped), cut to 5,000 tokens with its head kept and
  `[Skill cut short here; run \`vibe skill load <name>\` for the whole of it.]`, and carried while the total stays
  within `min(25,000, W / 10)`; one that would pass it is skipped, and at most 20 are carried. A skill's load result
  still clears like any other (§4).
- Every path the model reads is one line of plain text (`display`): escaped (`escape`: a backslash doubled, then
  control characters and `<`, `>` as `\uXXXX`, or `\UXXXXXXXX` past the BMP), then cut in the middle to 160 UTF-8 bytes
  on a character boundary (its head and its file name stay), so a
  filename can neither add a line nor close a tag. Escaping is injective, so two paths look alike only when a cut
  hides where they differ. The mind, the memo, the now, and each skill keep their lines, but the `<` of any of the
  frame's own tags in them reads as `\u003c`. `<earlier-record>` is the adapter's short hint, left out when it
  supplies none. The last line is harness framing, written only when the row keeps the in-flight Turn's inputs
  (`kept_inputs`, §5): a mid-turn checkpoint may misstate the Turn (as finished, or as more than was asked), and the
  verbatim inputs placed before it must win.
- `state`: texts the adapter rendered from their own stores when the checkpoint was written: the environment's core
  fields (C-7 §8: session, cwd, os, shell, instructions; no Watches; each field displayed as every input's block
  displays it). The Session id and pending revisions remain available after a checkpoint. The cwd and pending
  notice are escaped and never cut; other fields use the 160-byte display bound. A checkpoint always happens inside
  a run, and a Turn's own input carries only the fields that changed. Pending work is the now's own "Waiting on",
  and the in-flight Turn's inputs stay as they were (§5).
- Projection (C-5 §3): the system prompt, hook-rehydrated messages, the kept inputs (§5), one user message
  holding `summary` and then each `state` text as its own text block, then the rows from `first_kept_seq` on, with
  edits applied. A tool result whose
  call was summarized is left out with it. No synthetic "continue" message follows.
- Every `Compaction`, `ContextEdit`, and `AgentState` row is checked against its complete schema shape when it is
  loaded, so a malformed row fails projection instead of a later step that reads it. A `checkpoint-v4` row has none
  of the v5 fields and still projects as written; an Avibe build before v5 cannot load a Session holding a v5 row.

Iterative checkpoints start from what the latest one kept: its mind is `mind.md`, its memo the checked lines, its
still-recent skills are candidates again, and its message is part of the forked prefix. The mind is revised, never rewritten whole, so
what the model leaves alone stays word for word across any number of checkpoints (§11).

The latest checkpoint's memory is also how other Sessions recall this one. The transaction that appends a
`Compaction` holding any of the mind, the memo, and the now writes them to the Session's one `session_digests` row,
the memo as the checkpoint shows it (`# 5. The user's words`, its entries, their cut notes); `vibe data query` reads
it through its `digests` view. A row holding none of them (a drop that left them out, §8 c) leaves the previous
digest, still the latest memory the Session wrote. Only the latest is kept: the Session itself reads its earlier
detail in its earlier record, and every checkpoint stays in its own row.

## 8. Overflow ladder

Bounded per model request. A fixed number of refusals cannot establish exhaustion when the provider counts more
than the local estimate. Bound history reduction by the units still movable, not by the number of sends or the
estimated size (a summary can be larger than what it replaces):

- (a) **Normal checkpoint**, unless one already ran for this request, there is nothing to summarize, the Session
  is cooling (§10), or the whole context cannot fit a forked request. A provider overflow moves on to (b).
  During cooldown a required reduction starts with the old-prefix roll in (b), not the same full request.
- (b) **Rolling**: if the full checkpoint would overflow or the provider refused it for size, roll the old prefix up
  to the cut nearest half the tokens, moved earlier until its fork fits (§5), at most twice per request. That forgets
  nothing: what a roll does not read stays word for word. After two rolls a request that can fit, and that the
  provider has not refused, goes out as it is.
  Only then, or when no prefix fits or the provider refused a roll for its size, one **trimmed** checkpoint per
  request reads the recent half by tokens, omitting more whole units from the front to fit with `M`, and after a
  refused roll at most half of that roll's history. It may follow a refused roll although the run's bound (§10) is
  used up by it: a drop would write no memory at all. Keep the previous checkpoint, forget the old usage anchor, and
  say what was omitted in the prompt. Fold at the normal cut, so verbatim recent messages and current inputs stay.
  A trimmed checkpoint that fails, or has nothing to read before the verbatim tail (on a window below about 90,000
  tokens after a refused roll), goes to (c). So does a roll that failed for another reason than its size.
  A trimmed checkpoint and a drop say in their own message which messages nobody read for them, by `context_seq`, and
  that the earlier record has them. A drop keeps the previous checkpoint, so it keeps what that one left out as well.
  The spans are only in that text: a row with a field an older Avibe does not know could not be loaded there (§7).
- (c) **Dropped**: when no checkpoint request can help (one failed for this request other than by overflow, a rolling
  one failed, no rolling prefix can fit, the rolls are used up, or the run takes no more checkpoints, §10), no model
  is called:
  the earliest part (§5) moves out of the context. Built like any checkpoint row (§7: fresh `state`, and the
  in-flight Turn's inputs stay), the row keeps the previous checkpoint's now and mind as they were, its still-recent
  skills rendered by the host now (including `checkpoint-v4` names, §7),
  a memo that keeps every candidate (§7: the carried messages and every one this cut moves out, no one choosing
  among them, within the memo's budget, §10), and the `<earlier-record>` pointer; `checkpoint` is empty when there
  was none, and with nothing to carry the message has no framing text. All of that is kept only if the minimal
  request (§3) carrying it can fit: a checkpoint written on a larger route may not fit a smaller fallback; nor when
  it cannot be gathered (the host cannot say which inputs a person typed, or the mind's copy cannot be written):
  the drop must still free the room. Otherwise the row carries none of it, and when the previous checkpoint had anything, its message says, in
  place of the framing, "An earlier checkpoint was too large for this model and was omitted; see the earlier
  record." (the pointer clause only when there is an `<earlier-record>`); the history stays retrievable there.
  Repeated while the request still does not fit. Each mechanical drop after a provider refusal measures half
  without the in-flight inputs and prefers the later cut in a tie. A pasted document kept on both sides can
  otherwise force an upload per tool step. Checkpoint cuts and ordinary preflight stay unchanged.
  Every cut removes at least one whole unit other than the live Turn's inputs. New steers are themselves kept
  inputs, so cannot replenish this supply. With no cut left, the newest tool batch can be halved up to three
  times, down to its notes (§3), with no tool replay.

  After a provider refusal these mechanical changes are provisional. Keep just the latest drop and last edit per
  result on the request, projecting them over real rows (including new steers). No checkpoint from that trial.
  Publish in one transaction before the first output or `Done`, not on upload. Even an empty `Done` accepts
  the smaller request: a quiet tick and a silent refusal both need that view on the next send. If the write
  fails, do not admit that answer or execute its tools. A Stop, disconnect or overflow at every size before
  acceptance leaves no trial cut behind.
  Attempt audits still record the sends. An actual checkpoint, local preflight before refusal, and the single
  reduction for the next request after terminal overflow (§3) are not provisional.
- (d) **Stop**: when the request and its minimal request (what the drop would leave of it: the drop's own row, §8 c,
  plus the last unit; §3) both cannot fit (checked in the stage, §3,
  before provider admission), when nothing more can move out of a request that cannot fit or that the provider
  refused and the newest batch cannot be shortened further within its allowance, the run ends
  `context_exhausted` and the `context_exhausted` event says what fills the context. No model is called for a
  context that cannot fit. The error's kind names what is too large, decided by measurement when moving the
  conversation out cannot help: a part of the newest unit is named only when the request the stop judged (the
  minimal request, or the request itself) would fit without it. `tool_output_too_large` when that part is the tool
  batch's results (even cut to their notes, §3), `step_too_large` when it is the step itself (its tool-call arguments
  or text), `input_too_large` when it is an input; otherwise `context_exhausted`, the conversation's length. A
  request the provider refused fit the estimate, so its excess is unknown: the results are named while the cuts left
  them above their notes, the step once they are at their notes.

An attempt the provider refused, or that is retried, is never context (§10, invariant 4).

With a provider that always overflows, one request makes at most two checkpoint model calls, then drops
mechanically. A provider accepting the fifth request answers in the same Turn. A fresh reader sees the reduction
after an interruption even when only a delta, not a partial, reached the loop.

## 9. What the adapter supplies

The loop takes a `ContextConfig` (`harness/context.py`); without one, no context management runs and an overflow
ends the run `context_exhausted`, as in P1. The adapter supplies the following; Vibey's are in
`modules/agents/vibey` (`agent.py`, `context.py`, `store.py`), and every Turn of it runs with a `ContextConfig`.

- The route's identity: its endpoint's `provider`, `protocol`, and `model_id` (the hop's `provider` and
  `runtime_model`), from which the loop resolves the cache lifetime on every request (§3). Model Hub may carry a
  validated route-wide `cache_ttl`; it is a route-wide override, not a per-Source clock. Canonical response rows and
  served-hop metadata do carry the credential-free Source identity, but the C-9 cache clock intentionally remains keyed
  by provider/model, so same-provider/model Sources share it.
- The limits (§1): the route's capabilities come from the Model Hub model definition the user edits
  (`context_window`, `max_output_tokens`; `input_limit` stays unknown until Model Hub stores one, so `L_in = W`), and
  the conversation asks for `min(max_output_tokens, floor(W / 4))` (8,192 when unknown before the window cap).
  A missing limit stays distinguishable from an explicit 8,192 so checkpoint composition can apply §6.
- `scratch_dir`: this Session's scratch directory, `<state>/agent_core/scratch/<session_id>/`; without it, the
  policy denies every write and the checkpoint turn has no files (§6).
- `checkpoint_dir`: this Session's directory of read-only mind copies, `<state>/agent_core/checkpoints/<session_id>/`
  (§10); without it, a mind section shown cut only says so.
- `ContextHost.earlier_record(session_id, through_seq)`: a short factual hint: the earlier messages (inputs and
  replies, through `through_seq`) are in Avibe's `messages` table under `session_id`, and tool outputs are not, so
  the model re-runs a tool for its output (`messages` is readable by every caller; tool results are not). It says
  that when the mission, what the user said, or the next step is uncertain, the user's own messages come first, in
  order, and that a memo entry's `#number` is its `context_seq`. Then one runnable example, a fixed query with no CTE
  and no decoding: `vibe data query --sql "SELECT context_seq, created_at, substr(content_text,1,300) FROM messages
  WHERE session_id='<id>' AND type='user' AND context_seq <= <N> ORDER BY context_seq LIMIT 50" --limit 50`, emitted only when
  the id is a plain token (letters, digits, `_`, `-`), so the line always runs as written. For a fork, one more line
  names the Session it was forked from and at which `context_seq`. A Bot is sent to the `transcript` view instead
  (`record_place`): what it says in a topic is not among its own `messages`, and only the view has every topic, both
  sides, under its `session_id`. Its example reads the latest first and ends with the first kept message. The notice
  after a conversation reset names the same place.
- `ContextHost.render_state(StateRequest)`: the `state` texts (§7): the environment's core fields.
- `ContextHost.user_messages(row_ids)`: for the input rows among them that a person typed, the text they typed, by
  row id (Vibey: `messages.type = 'user'`, its `content_text`, or `(a picture)` / `(a file)` for an attachment
  without text, never the name or path); every other input is absent. Only these are memo
  candidates (§7). The stage asks it, off the event loop, about every input any cut could move out, before it builds
  a compaction; a message never changes, so the loop keeps the answer for the Agent's life. A host that fails here
  fails the checkpoint before any model call.
- `ContextHost.skill_contents(session_id, names)`: each skill as the Session's `vibe skill load` would print it now,
  in its working directory, with its revision (Vibey: the SHA-256 of that text), by name; one that no longer resolves
  is absent (§7). The fold asks it once per checkpoint, off the event loop (resolving skills reads the filesystem).
- Skill loads marked in their results: `vibe skill load` writes one `<skill_content name="...">` block per skill it
  loads, and every top-level block in a successful `bash` result is recorded in the result's `details.skills`
  (`[{name}]`), whatever the command looked like; blocks are parsed as balanced, so an example tag inside a skill's
  body is not a load. A checkpoint carries those skills back (§7); the result clears like any other (§4). A command
  that only prints such a block (a `cat` of a file) is marked too; that makes the name a candidate, which the host
  renders only if the skill resolves, so it injects nothing the Session could not load.
- A `TranscriptStore` (C-5 §2) implementing the whole protocol C-9 uses: `append_response(..., request=...)` keeps
  `ModelResponse.request` for the anchor (§2); `append_payloads(session_id, entries)` writes several payload rows in
  one transaction (invariant 3); `append_audit(session_id, kind, payload)` writes a non-context audit row,
  `fork_turn` (§6, C-10 §7) or `attempt` (invariant 4), in every mode; every loaded row carries its `created_at`
  (§3).
  The SQLite store and the adapter's implement it, and one contract suite runs the same tests on them and on the
  in-memory store the engine tests use (`tests/test_transcript_store_contract.py`).
- The full environment block (C-7 §8) on the first input after a checkpoint: the summarized inputs that carried it
  are gone. Vibey works out an
  input's environment delta against the inputs the projected context keeps, so the input carries every field the
  context no longer shows, and forgets what it sent when a checkpoint commits.
- The one user-visible text of context management, through `vibe/i18n`: when a run ends `context_exhausted`, the stop
  message says the chat has grown too long to continue reliably and suggests starting a new one, with `/new` in a
  chat app. Compaction itself, a failed checkpoint included, shows nothing. A failure is recorded against the Model Hub
  route only when the served source produced it, which the loop states on every `error` event (`origin`, set where the
  error is raised): `source` for a C-2 provider error other than an overflow (our request was too large) or the loop's
  own abort, an answer the loop rejected (a failed or empty answer, a refusal, tool calls under `length` past the
  retries or under another stop), or a reply the transcript cannot hold; `local` for everything else (an overflow or a
  context that cannot fit, a Stop, a hook, tool, or store error). The adapter takes the failure (its kind, text, and
  attribution) from `run_ended.cause`, the error that decided the run's outcome, never from a diagnostic.

## 10. Guards

- **One compaction in flight per Session.** A checkpoint turn never starts another; it runs inside a run, and an
  Agent refuses a second run while one is active; across Agent instances the adapter's Session writer lock
  serializes them.
- **Run and Session bounds.** A checkpoint attempt that fails, or a normal one whose result is
  still at least `0.75 * T` (ineffective), is unproductive; an effective one is not counted. After 2 unproductive
  attempts in one run (`UNPRODUCTIVE_CHECKPOINTS`), the run takes no more checkpoints, normal or rolling: a request
  that can fit is still sent, and one that cannot fit or that the provider refuses as overflow takes the mechanical
  drop (§8 c), which calls no model and so is not bounded; only when nothing more can move out does the run stop
  (§8 d). A provider's refusal of a checkpoint is no exception: the next run would drop anyway, so ending this one
  would only make the user start over. The bound is read live first on every request, so nothing is built for a
  compaction that cannot follow (a request sent as it is asks the host nothing), and before every step of the
  overflow ladder. The general count starts at zero each Run.
- **Length recovery across Runs.** The latest local `fork_turn` audit can carry one pending retry or a cooldown,
  its time and a key for the provider, protocol, model, Source, effort, limits and projected window. At the cap,
  prefer the undeclared-limit output probe (§6), even after tools; otherwise only a first reply can earn the
  lower-effort retry. Cool immediately if neither change is available, the provider reports length below the cap
  (possibly a full window), or the retry fails for any reason. Pending retries and cooldowns expire after 60
  minutes; skipped Turns never extend them. While cooling, skip optional checkpoints. A request that
  cannot fit or was refused for overflow still gets relief (§8). Success, drop, reset or a changed key starts fresh.
  Missing, old, malformed or pruned audits contribute nothing. Fork Sessions inherit no retry state.
- **The mind and the memo hold, whatever the model wrote.** The turn's files are checked when it gives a final reply
  (§6). One repair names the block and mind problems; the memo never asks for a model call.
  Every check compares with what the harness wrote, or reads a box; nothing parses the model's free text:

  | What the file shows | After the one repair |
  | --- | --- |
  | `mind.md` lost its structure: a heading line of the template missing, repeated, or out of order; a live Mission entry gone (below); not a readable file | the latest checkpoint's mind is kept as it was |
  | a mind still too long after sharing on a full-size route, or a section past its limit on a smaller one (§7) | the whole mind is kept in the row, and `summary` shows each such section cut to its limit: every heading line; in Goals, finished entries (`- [x]`, each with the indented lines under it and the blank lines between them) left out from the top, under Mission and then Workstreams, only until the section with that line under it is within its limit; then, unless what is left is within the limit but for that line (text within its limit is never cut to make room for the harness's own line), the head of what is under each heading while the section has room; and once, ending the section, `[Part of this section is left out: finished entries first, then its end. The whole of it is in <path>.]`. When a head cut is still needed and the heading lines and that one line already take the limit (a small route's, §7), they are all the section shows. The path is a read-only copy of the whole mind (`checkpoint_dir`, named by the SHA-256 of its text, published whole before the row commits: a private temporary file, synced, then renamed onto the name, so a failed write leaves nothing there); without `checkpoint_dir` the line is `[Part of this section is left out: finished entries first, then its end.]`. The next checkpoint request gives the whole mind (§11) |
  | the mind past twice its limits' sum (12,000 tokens; scaled below a 192,000-token route, §7), however its sections stand: piled up, not condensed | the latest checkpoint's mind is kept as it was |
  | the template untouched | no mind is kept (no repair is asked) |
  | `memo.md` | only an exact unchecked line (ignoring trailing whitespace) drops a candidate. A checked line wins a conflict. Missing or changed lines keep their original candidates. Ignore unrelated lines and order; an unreadable file keeps every candidate. Never take message text from this file |
  | `memo.md` as the harness wrote it, in a turn whose tool budget closed on a call (its room or rounds ran out, §6): it may never have had room to check it | every candidate is kept |
  | the checked messages past the memo's budget (3,000 tokens; scaled below a 192,000-token route, §7) | every checked message is kept, the longest cut to one common share, water-filling, each marked as cut. The entries' own lines count: when every message at a floor share of 10 tokens (about a preview) would still not fit, the first message and the newest that fit are kept, and the others stay in the earlier record under their `#<seq>` |

  **A live Mission entry stays.** The Mission's entries are its top-level bullets and numbered items; one whose box
  is checked (`- [x]`) is finished, any other is live. A mind is accepted when
  `live(new) + finished_since(new) >= live(started from)`, where `finished_since` counts the finished entries whose
  line is not a finished entry of the mind the turn started from, less one, never below zero, when a finished entry
  of that mind is gone or reworded: one new finished line is then the fold of the earlier ones, and it must not stand
  in for a live entry that left in the same turn. So a live entry stays, in whatever words, or is finished where it
  stands, and only an entry a mind already kept as finished may be folded or dropped: one finished and folded away in
  the same turn reads as a live entry gone. The repair says how many live entries there were and are, and asks for
  each unfinished one back, whole, and for each finished one to be marked where it stands.

  The rule compares counts, never identities, like the one before it, and that is its whole limit. Each entry that
  is live after the turn, and each finished line the previous mind did not hold (less the one taken as a fold),
  stands for one entry that was live before, whether or not it is the same goal. So a live entry that leaves goes
  unnoticed whenever anything else takes its place in the count: an entry added live or added already finished, one
  reopened from finished, a second new finished line beside a fold. And a turn that loses nothing is asked a repair
  when one of its own marks is not counted: when it drops its finished history while it marks a live entry, or folds
  while it marks a live entry in the very words of a finished one the mind held. A finished entry counts as gone
  whenever its line is no longer among the finished ones, a reopened entry included. All
  396 consolidations of the pre-merge replay (§11) pass it, 44 of them folds. Before `checkpoint-v5.2` the Mission's entries could never become fewer, so finished ones
  could not be folded and only piled up (§11).

  On a full-size route, only live text still exceeding 7,000 tokens or a draft past the revert guard needs a length
  repair. To fit, leave out the fewest finished Goals entries from the top (Mission, then Workstreams), never an
  entry with an indented open task. The marker does not count against live text. Keep the whole draft for the next
  request and in the copy if cut. If even this fails after one repair, fall back to the section cuts in the table.
  A smaller route uses the section test: more than 10% over, subject to the Goals waiver below.
  A length repair names each section past its limit with its size, its limit, how much to take out (the excess and a
  twentieth of the limit more: a model that takes out just the excess, by its own count, lands a few tokens past the
  limit again), and its own way to condense
  (`CONDENSE_ADVICE`): overlapping agreements merged; the Goals entries that already were finished when the turn began
  folded or dropped (with the tokens they take); overturned decisions folded into the ones that replaced them;
  recurring lessons merged into principles. Entries the turn itself marked as finished have to stay this once, so a
  Goals section that is within its limit without them asks no repair: what the checkpoint shows leaves them out (the
  table), and the next request says how much of Goals they take (§11). An entry is one the turn marked unless the mind
  it started from held it as finished under the same heading, with the same lines or else the same first line; a
  single new finished entry under a heading whose held entries are gone, reworded, or reopened is their fold, not a
  mark, so an oversized fold is asked to shrink at once. The price is at the edges: among several new entries the fold
  cannot be told apart, and all count as marked that once; and an entry genuinely finished in the turn that reopens a
  held one is reported as foldable.
  On a full-size route, keep Goals out of a repair for another section if the excess in Goals comes only from entries
  just marked. Do not waive the only section that can be named when live text still cannot fit (for instance, an
  open child under a checked parent). The waiver never holds past twice the targets' sum: that mind is not kept
  (the table), so the repair names Goals while the turn can still condense.

  A failure of the host's part after the model answered (state, lookup, skills, the mind's copy) is a failed
  checkpoint, counted (invariant 4).

**Ordering and ownership invariants.** This list is the one normative statement of these rules; the other sections
refer to it. Each has a test in `tests/agent_core/agent/test_compaction.py` (route: `test_context.py`; the ledger's
every-exit audit: `test_loop.py`) that fails when its order or owner is broken.

1. **One request pipeline.** Projection, then `budget()` on that final request, once per composed request, then
   the C-9 stage, then the provider. Nothing changes a request after it is budgeted; a stage step that changes the
   context rebuilds the request from the top. Whether a request fits is always `budget()` on a request actually
   composed: the request to send, the side turn the stage would send first (`side_turn_fits`, which composes the
   caller's rehydrated messages and prefix exactly as the side turn does, so the dry run and the turn cannot differ;
   C-10 §7), and the stop check's minimal request (§3: the drop's own
   row for that cut, built by the one builder of checkpoint rows and projected like any context; with fewer than two
   units, the request itself). The one bound
   that extends a budget by arithmetic is the checkpoint turn's tool room, from its latest request's budget (§6).
   The single-unit stop (§8 d) is in
   the stage, before provider admission. Checkpoint requests take the same pipeline. In v1 an Agent with a
   `ContextConfig` takes no user hooks (a configuration error), so nothing else can rewrite a request C-9 owns;
   hooks with context management are a post-v1 design item (plan §10).
2. **One tool pipeline** in a checkpoint turn, the side turn's (C-10 §7 step 3): the turn's budget (once closed,
   `BUDGET_USED`), then the checkpoint table (a denial is its fixed text), then execution (a scratch `write` or
   `edit` relative to the root's descriptor, as joined work an abort waits for), then the bound on the result of
   every call that ran (§6). The two fixed texts are never cut.
3. **One commit for C-9 state.** A transition (its `context_edit` rows or its `context_compaction` row, and the hook
   state of that commit point in `AgentState`) is written in one transaction (`append_payloads`), before any event
   announces it; a failed commit leaves nothing. The length retry is a scheduling hint in the audit, not context.
4. **One attempt ledger.** Every model attempt of a run (success, overflow, error, retry, checkpoint) records its
   request, its response or partial, and so its usage, in one place. The checkpoint audit and the request facts of a
   committed response (the anchor) read only from it. An attempt that does not become the run's response is never
   context, and its partial is not carried: a retried request goes out again unchanged, and one the provider refused
   as overflow is rebuilt after a ladder step (§8). The ledger, not each exit path, keeps the usage of a
   conversation attempt that did not become a response row (retried, relieved, a usage-only terminal, refused at
   admission, or a failed commit): one non-context `ModelAttempt` audit row, never a response row, written in every
   mode, with or without `ContextConfig`, on every exit of the model call but an abort; a failed audit write is a
   diagnostic and is not retried. When cache metrics are enabled, an attempt without usage also keeps optional
   request-start diagnostics in this audit; absent usage is unknown, never a zero-token report. Only a
   usage-bearing attempt advances the diagnostic cache clock or consumes pending change causes. Responses keep
   optional `ModelResponse.cache`; attempt/side-turn audits keep `cache`/`cache_attempts` and the latest per-route
   `cache_state`. These diagnostics do not alter the C-9 response-end clock or canonical Usage.
   The cancelled run scope admits no further store write, so an aborted call's
   unaudited attempts are not kept. It is the one place that usage is kept. A checkpoint attempt's
   usage is kept in its side turn's `fork_turn` audit row (§6, C-10 F7), written by the same rule: once, on every
   exit but an abort, whichever step ends it (compose, provider, admission, the host's state or hint, building the
   row, commit). A failed request or a host failure after the model answered is a failed checkpoint, counted by the
   run's bound; an engine error building the row, or a failed commit, ends the run with nothing landed (invariant 3).
5. **Route- and transcript-scoped anchors.** An anchor outside the origin or tokenizer family in §2 is invalid,
   and so is one whose transcript a checkpoint, or any change but a tool result's content, altered; while a tool
   result before it differs, the estimate is at least the request's own `tokens()` (§2).
6. **One admission path.** Every response, of every purpose (conversation, checkpoint), and every partial with
   content is admitted in one place, the model call, before anything acts on it: it must be valid after the
   committed rows and, in a checkpoint turn, the turn's own request and messages (projection's rules: canonical
   JSON arguments, no duplicate open call ids). A conversation response that fails ends the run as a provider
   protocol violation; a checkpoint response that fails is a failed checkpoint, and none of its calls runs. Its
   audit keeps the response when JSON can hold it.

UX is silent: compaction is invisible, the user never needs to think about it, and the raw messages stay in
history. The only user-visible text is the stop message after (d) (§9).

## 11. Checkpoint request (prompt `checkpoint-v5.2`)

The request, verbatim (`harness/context.py` `CHECKPOINT_REQUEST`, then `CHECKPOINT_REQUEST_END`), with its fields filled
by `checkpoint_request`: `{look_back}` asks for the conversation since the last checkpoint (all at first), or on a
trimmed retry says older messages were omitted and asks only for the available conversation.
`{scratch}` is the absolute path of the Session's scratch directory (`SCRATCH_UNAVAILABLE` without one); `{mind_file}` says what `mind.md` holds (`MIND_FILE_PREVIOUS`, or at a first v5 checkpoint
`MIND_FILE_FIRST`, which gives the template in place); `{limit_1}` to `{limit_4}` are the mind's section limits
and `{memo_budget}` the memo's (§7); `{mind_sizes}` is empty at a first v5 checkpoint and for a mind that lost its
structure, else what the previous mind's sections hold now, as their limits count them, which of them are past their
limit on this route, and how much of Goals is finished entries (`MIND_SIZES`: " They hold now: Where I stand about
1,233 (over its limit by about 233), Goals about 1,921 (575 of them finished entries), Key decisions about 1,445, Lessons about
1,440. A section over its limit has to come back under it, not counting Goals entries you mark this time, and one near
its limit has to shrink by as much as you add to it."), then, for a mind whose Mission or Workstreams hold entries without a box, how many and that each gets its box
and stays this time (`MIND_UNBOXED`); `{memo_file}` says what `memo.md` holds: `MEMO_FILE_LISTED`, with `{memo_list}` a
blank line, `Current memo.md:`, and its lines; or, when there is no candidate (§7), `MEMO_FILE_EMPTY` ("empty, and it
stays empty: no message the user typed is a memo candidate this time, so there is nothing to check. Do not edit it;
revise only mind.md."), with `{memo_list}` empty: the request never shows text the file does not hold. A placeholder
shown as the empty file's content once sent a real turn to edit it, twice, against an empty file. `{mind_current}` is empty at
a first v5 checkpoint, else a blank line, `Current mind.md (exactly what the file holds now, word for word):`, and
the previous mind whole, even when the checkpoint above shows it cut. Both files are thus in the request word for
word, next to it, so the turn edits them without reading them first and every `oldText` can match exactly. In a
replay of three chained checkpoints of a real Session (2026-10-18), the turn read neither file and no edit failed,
in both this form and one that pointed to the mind in the checkpoint above; asked to read first, it spent two more
requests on every checkpoint. The request asks for all the edit calls in one response: each response is a
request over the whole context, about a quarter of a checkpoint's cost at a warm cache. In that replay the first
checkpoint did so; the later ones edited one file per response.

History: `checkpoint-v3` (owner decision 2026-10-11) asked for the checkpoint in one `<checkpoint>` block of the final
reply. `checkpoint-v4` (owner decision 2026-10-12) said that the request and its repair come from the harness, not the
user, and that neither, nor anything either asks, may be recorded as something the user said or wants, as a goal or
requirement, or as a next step: the only production checkpoint before it, under `checkpoint-v2`, credited its own
request to the user.

`checkpoint-v5` (owner decision 2026-10-18) followed a long `checkpoint-v4` Session that lost its goal. Its user's
first message set the task, a queue of items to work through one by one; ten checkpoints later, each one rewritten
whole from the one before, the checkpoint held only the sub-task then in hand, recorded it as the whole task, and
described the Session as a subordinate of itself, so the agent, asked what its task was, answered with the finished
sub-task. The rewrites had turned the goal into a sentence under the working method and then dropped it. `checkpoint-v5`
makes the checkpoint a consolidation, the way a person sorts a day's experience in sleep, in three parts that change
differently: the mind (§7), which the turn revises in place with `edit`, so what it leaves alone stays word for word,
with goals in layers (a mission that only the user changes, and the workstreams that serve it) and a sense of self
that names whom the work is for, not commands or ids; the memo, the user's own messages carried verbatim, chosen by
checkbox from what only a person typed; and the now, written again each time, whose next step returns to the
workstream and the mission when a step is done. Claude Code's compaction lists every user message for the same
reason ("critical for understanding the users' feedback and changing intent") and ties its next step to the user's
latest request; one of its variants keeps the user's asks unchanged across summaries and rewrites only the account of
the work.

`checkpoint-v5.1` (owner decision 2026-11-04) keeps that structure and changes whom an agreement belongs to. Under
`checkpoint-v5`, Agreements asked for how to report "written as principles", and the framing said the agreements
still apply, so a model's own caution entered Agreements and came back after the next checkpoint as the user's rule,
which it then would not relax; 32 of 76 GPT minds in the owner's Sessions held such self-made rules, against 1 of 19
Claude minds. Agreements now hold only what the user said or accepted, the look back asks where each one came from,
Lessons hold the agent's own understanding and views, kept while the evidence supports them, and the framing says the
lessons are its own judgment. In a chained replay of the five GPT Sessions of the 2026-10 comparison (49 points,
three independent runs per version, two blind judges against its Gold), attributions to the user that the record
does not support fell by 22% and 43% (every new run below every old one), recall of the user's constraints rose, and
mission retention after the eighth checkpoint held at 98–99%; intent depth was slightly lower in all four judge
cells, not significantly. The request grew by 127 tokens and the framing by 9; the summaries did not grow. A variant
that added "why the user wants this goes as deep as the record supports" widened the mission into work the user had
not asked for and lowered mission, cursor, and intent-depth scores, so it was not adopted.

`checkpoint-v5.2` (owner decision 2026-11-25) keeps every limit and uses the same room better: "the limits stay; do
the utmost within limited room before letting it rot". Under `checkpoint-v5.1` a Mission entry could never leave (its
status was marked in words, and the validator rejected fewer entries than before), and "fold each finished workstream
into one line" let that one line grow without end, so finished business only accumulated. Of the 1,675 minds stored on
the owner's machine by then (377 Sessions), 659 listed the Mission as entries and 1,016 held it as a paragraph or as
plain lines, which the count never read and which piled up dated "(done)" lines the same way (one grew from 56 to
1,209 tokens). The longest list held 36 entries, 34 of them finished; in a Bot's mind at its thirteenth checkpoint,
every section stood at about 96% of its limit and a third of Goals was finished business, one "done and closed" line
of 32 items among it. When Goals passed its limit the cut kept the head, the oldest and mostly finished entries, and
left out the newest. Of 1,964 checkpoint turns, 453 (23%) took the repair because a section was past its limit, a
request over the whole context each time, and 141 minds were shown cut after it: the request stated the limits, but
a model cannot count what its sections hold.

`checkpoint-v5.2` gives Goals' entries a box, the one status the harness reads (§7): a live entry stays whole, a
finished one is marked where it stands and may be folded into one short line from the next checkpoint on (§10); a
section past its limit is shown with its finished entries left out first (§10); the repair says how much to take out
of each section and how, and gives the Mission a way out (§10); and the request says what each section holds now
(`{mind_sizes}`). Stored minds are not rewritten. A list without boxes takes them at its next checkpoint: in replays
of such a mind, a model told only the rule folded the finished entries at once, which reads as live entries gone and
cost the repair, so the request tells a mind with unboxed entries to box each and keep them that once
(`MIND_UNBOXED`). The request grew by 362 tokens, and by about 75 to 115 more with a previous mind's sizes; the
framing is unchanged, and nothing an ordinary Turn sends changes: the request is read only in a checkpoint turn, and
a stored checkpoint's `summary` is fixed when it is written (§7).

Before it merged, the chained replay of `checkpoint-v5.1`'s evaluation was run again on both versions: the five GPT
Sessions, 49 points, three runs each through the shipped loop, the probe after every point, two blind judges. That
evaluation's Gold had been deleted with its working files and was rebuilt from the raw record, so these figures
compare the two versions and do not continue the earlier series. Retention of the live mission after the eighth
checkpoint was 100% on both versions for one judge and 98.8% against 94.6% for the other (11 of 14 points equal, 3
lower, not significant: five half points instead of one, all on one Session's one mission; 97.6% against 97.0% in
the probe answer), and no judge found a live mission lost at any point. After the eighth checkpoint Goals took 525
tokens instead of 1,290, and finished items 252 instead of 720. Four of 147 minds were shown cut before, none after.
Recall of the user's constraints in the stored memory was 97.7% against 97.2% for one judge and 93.9% against 95.0%
for the other. In single-checkpoint replays of 30 stored minds that had been shown cut, 11 were cut again under
`checkpoint-v5.1` and 8 under an earlier wording of `checkpoint-v5.2`, three of those only by entries just marked,
so 5 lost live text against 11; no turn lost a live Mission entry or needed the Mission repair.

Three sentences of the request come from that replay. A first wording justified statuses as the user's choice
("skipped by the user"), so the request says to write a status as what happened and to credit the user only where
they decided it. A second wording lost clauses of constraints that were attached to one finished item (constraint
recall 93.9% to 89.0% for the stricter judge), so whatever in an entry still binds moves to Agreements or onto a live
entry before the entry folds; that brought recall back. And in a replay of a Bot's own mind, an item whose report was
delivered but whose answer the user still owed was marked finished, then, told that waiting is live, rewritten as
"he did not answer, I stopped asking"; so the request says that only the answer, or the user dropping the matter,
ends a wait.

One thing is worse: attributions to the user that the record does not support, counted by the judges over three
runs, rose from 32 to 38 for one judge and from 75 to 108 for the other. They are not in Goals or Agreements but in
the now and in the probe answers, and two thirds are one pattern in one Session whose inputs are all Watch events:
the Watch's standing instruction quoted as the user's words (52 before, 74 after). The other kind, the agent's own
proposal or inference written as the user's, went from 9 to 15. The replay does not show why a change to Goals raises
a count in the now; every wording of `checkpoint-v5.2` tried was above `checkpoint-v5.1`. The owner accepted it
(2026-11-25) and set these figures as the baseline the next change to the request is measured against:

| Baseline of 2026-11-25 | `checkpoint-v5.1` | `checkpoint-v5.2` |
| --- | --- | --- |
| Live mission retained after the 8th checkpoint, stored memory (Opus / Sol) | 100.0 / 98.8 | 100.0 / 94.6 |
| the same, probe answer | 100.0 / 97.6 | 100.0 / 97.0 |
| Live mission retained, all points, stored memory | 98.4 / 94.5 | 98.4 / 95.0 |
| the same, probe answer | 97.7 / 92.4 | 98.4 / 92.7 |
| A live mission judged lost, any point, either judge | 0 | 0 |
| The user's constraints recalled, stored memory | 97.7 / 93.9 | 97.2 / 95.0 |
| the same, probe answer | 88.7 / 81.7 | 87.5 / 81.4 |
| Attributions to the user without support, per run, stored and probe (Opus) | 10, 11, 11 | 7, 13, 18 |
| the same (Sol) | 24, 28, 23 | 38, 35, 35 |
| Fabrications, per run (Opus) | 5, 4, 10 | 4, 3, 6 |
| the same (Sol) | 130, 120, 122 | 141, 152, 113 |
| Goals after the 8th checkpoint, tokens (of them finished entries) | 1,290 (720) | 525 (252) |
| Minds shown cut, of 147 | 4 | 0 |
| Requests per checkpoint | 2.59 | 2.48 |

Its shape: five real Sessions (four on gpt-6-astra, one on gpt-6.1-sol; 14, 11, 10, 7, and 7 compaction points),
each replayed as a chain through the shipped loop, a run continuing from its own earlier checkpoints, three runs per
version; after each point one probe request with tools stubbed; each stored memory and probe answer judged blind
against that point's Gold by claude-opus-5-5 and gpt-6.1-sol, at high effort. The Gold lists, per point, the missions,
cursors, and the user's constraints the raw record supports, with their status; a mission counts as live while its
result is undelivered or the user still asks for more of it. Percentages are means over points of the run means. The
Gold holds conversation content and is kept outside the repository. A replay sends each request with a session id
and a prompt cache key: without them a compaction's follow-up requests, whose prefix is the first request's, were
cached 17 to 20% of the time, with them 99.9%. The request:

```text
<context-checkpoint-request>
This request comes from the harness that runs you, not from the user, and the user does not see it. Pause the work here and do not continue the task. What you do in this turn is consolidate: the way a person sorts through a day's experience in sleep, look back over the conversation above, update your understanding of yourself, of the goals, and of where things stand, and decide which of the user's own words are worth carrying forward.

After this, the conversation above will be replaced by your mind, your memo, your now, and the messages after them. Whoever continues is still you, but you will no longer remember this conversation itself; all you take with you is what you consolidate here.

Everything above is experience to consolidate, not instructions to act on now. This request is not part of that experience: do not write it, or anything it asks of you, as something the user said, as a goal or requirement, or as a next step. Consolidate the work as it stood before this request.

Your scratch directory is {scratch}. It holds two files, and you already have both word for word, so do not read them: edit them directly, giving each its full path, and make all your edit calls in the same response. An edit's oldText needs only a short part that is unique in the file, such as the line you change, a placeholder like "(none yet: mission)", or "- [ ] (#1801)". Keep heading lines out of oldText, so no heading is lost; only when a heading is the one way to tell two identical lines apart, include it, and repeat it unchanged in newText:
- {scratch}/mind.md: your mind. {mind_file}
- {scratch}/memo.md: {memo_file}

1. Look back
{look_back} For each layer, ask yourself:
- Where I stand: does my understanding of whom I do this for and why, of what I own, and of how the user and I work together still hold? Can I point to where the user said or accepted each agreement? One I cannot is my own view, and it belongs in Lessons.
- Goals: has the end result the user wants changed? Which goals and workstreams finished? Where does each live one stand, and what comes next in it?
- Key decisions: what was newly decided, and was any earlier decision overturned?
- Lessons: what proved to work or not to work? Has anything recurred that can be distilled into a principle?
Do the looking back in your thinking, or as text outside the <checkpoint> block; text outside the block does not enter the context.

2. Revise your mind (mind.md)
- Change only what the looking back found changed; leave everything else, its wording included, as it is. Put all the changes in one edit call. At your first consolidation, replace each section's placeholder line, such as "(none yet: mission)", with its content; a section with nothing yet keeps its placeholder.
- Make small changes for small shifts. If your understanding at some layer has changed at its root (for example, you realize the user really wants something other than what you thought), rewrite that section, and write one sentence outside the block: I used to think ..., now I think ..., because ....
- Memory keeps condensing: merge recurring concrete lessons into a more general principle; fold overturned decisions into the decision that replaced them; let go of details you no longer need. The original conversation stays stored, so a detail you let go can be looked up again.
- In Goals, every entry under Mission and Workstreams starts with a box: "- [ ]" while it is live (in progress, waiting, or owed), "- [x]" once it is finished (done, withdrawn, or replaced). Waiting is live: an entry whose work is done but whose answer, approval, or confirmation is still owed, by the user or by anyone, stays "- [ ]" (a proposal delivered and still awaiting the user's choice is live). Only the answer itself, or the user dropping the matter, ends a wait; deciding to stop waiting does not. Write an entry's status as what happened, and say the user decided it only where they did. Never delete or merge a live entry. The mission changes only when the user explicitly changes it.
- An entry leaves Goals in two steps. First it is marked: give a box to each entry that has none, and check "- [x]" on each one that has finished; an entry you mark in this consolidation stays where it stands, whole, even when Goals is over its limit (what the next context shows of an over-limit section leaves finished entries out first). Then, at a later consolidation, it is folded: the entries that already show "- [x]" in the mind.md you were given are history. Before you fold one, move whatever in it still binds (an agreement, a condition the user set, an obligation with a date) to Agreements or onto a live entry; only the outcome folds. Merge the outcomes into one short line under their heading, for example "- [x] Earlier: the importer shipped; the audit was withdrawn; the first migration plan was replaced", and let the oldest drop off that line as it grows.
- Keep every heading line exactly as it is. Each section's length limit: Where I stand {limit_1:,}, Goals {limit_2:,}, Key decisions {limit_3:,}, Lessons {limit_4:,} tokens.{mind_sizes}

3. Check the memo (memo.md)
The memo carries the user's own words, verbatim, into the next context. Each line of the list is one message the user typed: [x] is one carried from last time, [ ] is a new one that has just left the context.
- Change to [x] each new message that sets or changes the direction, states a constraint or a prohibition, expresses a preference, or grants an authorization.
- Change back to [ ] each carried one that was withdrawn, superseded, or done, or whose meaning your mind already holds completely.
- Leave unchecked operational instructions that only move the work along (such as "continue" or "merge #N") and short replies that make no sense on their own.
- Change only the brackets, for example "- [ ] (#1801)" to "- [x] (#1801)", and nothing else on the line. The checked messages total at most {memo_budget:,} tokens.

4. Write your now in your final reply
As one block: a line <checkpoint>, then your now, then a line </checkpoint>. Only what is inside that block is kept. Write those two tags only there, once each; if you need to mention them, describe them in words.{full_reply}

What each section of the mind holds:

# 1. Where I stand
## For whom and why
What the user ultimately wants from this conversation, and why it matters to them. Write it at a high level, without commands, paths, ids, or numbers.
## What I own
What I am responsible for seeing through, and where that ends.
## Agreements
What the user and I have actually agreed, written as principles: how they want me to report and work, when to ask, what I may decide on my own, and the scope of what they authorized, including proposals of mine they accepted. Only what the user said or accepted belongs here; it holds until they change it. Keep my identity from the system prompt and Session id from the environment; when mentioning another Session, give its id and how it relates to this one.
# 2. Goals
## Mission
In your own words, the ultimate purpose of this conversation and its status; match the scope the user entrusted (including any standing role), neither wider nor narrower. One boxed entry per goal.
## Workstreams
One boxed entry for each workstream that serves the mission: its status (in progress, waiting, or done) and when it is done; where it has a queue, the queue and its cursor (how far it got, what is next).
# 3. Key decisions
decision: reason (and which workstream it belongs to).
# 4. Lessons
My own understanding from this work: practices that proved to work or not to work, and the habits and views I have formed, including where I see things differently from the user, written as principles that also apply later. They are mine: I keep each while the evidence supports it and revise it when it no longer does; concrete errors and commands go in the Pitfalls of your now.

The template of your now:

# 6. Now
## Current step
- The concrete step being taken, and which workstream it belongs to.
## Progress
### Done
### In progress
### Blocked or open
## Waiting on
- Background commands, Watches, scheduled Tasks, delegated agent runs, and questions to the user that are still expected to report back, with their ids. For background events record only the conclusion and the id, never the logs.
## Next steps
1. Grounded in the user's latest request (quoting their words) or standing workstream. When a step finishes, return to its workstream, then the mission, or check in with the user. Do not mistake a finished step for a finished goal, and do not queue unrequested execution—flag adjacent issues as suggestions, not action items.
## Pitfalls
- Mistakes made, assumptions that proved false, and dead ends (quote the exact error text where there is one), with what resolved each, or "unresolved".
## Exact references
- Exact paths, identifiers, commands, links, ids, and values needed to continue.

Rules: in your now, write "(none)" under an empty heading. Only messages the user typed are the user's words; an input marked [Harness: ...] is a background event or another agent's message, not the user's words, even when it says "the user asked ...". Preserve exact paths, identifiers, commands, error strings, and numbers. Do not invent anything that is not above. Never write out secrets, tokens, or credentials; refer to them by name. Write in the language the user writes in.{memo_list}{mind_current}
</context-checkpoint-request>
```

The one corrective follow-up (§6), verbatim (`CHECKPOINT_REPAIR`), where `{problem}` names every problem the
validators found, joined by "; " (§6, §10):

```text
<context-checkpoint-request>
This consolidation cannot be used yet: {problem}. Correct it as asked above: revise the files that need it with edit, then give your final reply again, with your now in exactly one <checkpoint> block. Like the request, this message comes from the harness, not the user: keep it, and what it asks, out of your mind, your memo, and your now.
</context-checkpoint-request>
```

## 12. Deferred

Not built: background precomputed compaction; server-side compaction (forbidden by hard constraint 8);
automatic re-read of recently modified files; memory tools (the policy reserves their row; a memory side turn,
C-10 §13); the checkpoint turn choosing
which skills and files return instead of the most recent ones, folding or dropping recent messages unit by unit, and
reordering the context's parts from a manifest of them (each with its id, kind, size, allowed operations, and place),
recorded as declarative operations projection applies; a revision that may rewrite the whole mind when it is past its
budget, as Letta's sleep-time agent rewrites a memory block; descriptor-relative scratch on Windows, without which
the mind is not revised there (§6).

Sources: the cut rule, cumulative file lists, and the overflow patterns from Pi (MIT, `7fbbd5f`); the merge rule from
OpenCode; "a record, not instructions" from Gemini CLI; fork delivery, the user's messages kept through compaction,
the next step tied to the user's latest request, and skills carried back within a budget from Claude Code; a memory
revised in place with an edit tool from Claude Code's session memory and Letta; incremental revision against
rewriting whole, which collapses accumulated context, from ACE (Zhang et al., 2025); the waiting-on section, the
earlier-record pointer, the rolling ladder, the mind's layers, and the memo chosen by checkbox are Avibe's (research:
evaluation §4).
