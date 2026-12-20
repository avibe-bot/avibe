# 现场 (the live board) · Design plan

> **Status**: design approved by the owner on 2026-12-19, on a prototype he used on
> his phone (「不错，就这版了」). On 2026-12-20 he asked for fewer numbers on the
> summary and picked the form without column counts (section 4.1). Nothing is
> built yet.
> **Design**: `ui/design/frames/board/` (`ui/design: board/*`), kit in
> `ui/design/kit/board/`. Frame ids are listed in section 11.

## 1. What it is

现场 answers one question for the person who runs several Bots: what is going on
right now, and what is waiting for me. It is a situation board, not a task
system. Nothing is dragged and nothing is created on it; a card moves by itself
when the Session it stands for says something new about its own state.

It has two forms, and they are one thing at two sizes:

- **The summary** sits at the top of the Inbox, where the list of to-do rows used
  to be. It is the board shrunk: the same Bots and the same dots, in the same
  order, without the column counts.
- **The board** is what the summary opens into. The summary grows into it; it is
  not a second page (section 7).

The page, the summary and the board are all called 「现场」.

A Bot can also put the same pieces on a Show Page it writes about one matter
(section 4.8).

Three tests decide every element on it, in this order: it carries information
(taking it away would make the reader misread the state), it still works in
English, and it looks right standing still. Motion is extra.

## 2. The model

| Thing | What it is on the board |
| --- | --- |
| Column | A state: 等你 · 卡住 · 推进中 · 等待中 · 今天完成 (`you`, `stuck`, `go`, `wait`, `done`) |
| Lane | A Bot |
| Card | A Session of that Bot (one it runs or one it dispatched) |
| Dot | The same Session, where there is no room for a card |

- A Session's column comes from its own self-description. The board never asks
  the reader to file anything.
- **等你 holds only Sessions that have stopped for the reader.** A question that
  does not stop its Session stays on the card as a small 「问你」 with the shape
  of the question (section 5).
- **What a Bot wants from the reader is a count on the Bot, not a column**:
  「N 件找你」. N is the Bot's own asks plus those of the Sessions it dispatched,
  including what only the reader can do by hand. It opens that Bot's list
  (section 4.5).
- **Only Bots have faces.** A Session has no avatar anywhere: its identity is
  its title.
- The two quiet columns (等待中, 今天完成) use two-line cards and show at most
  five per lane on a desktop, then 「还有 N」. A phone column scrolls instead.

## 3. Marks

Shape says what kind of thing it is. Colour says only how pressing it is.
Nothing carries a lasting glow, halo or ring around it to mark a state, and
there is no accent bar on any edge; weight comes from position (first) and font
weight. Two things move, and neither is a lasting light: the working dot pulses
slowly, and a card gives one short cue when it moves to a new column (section
3.1).

| Mark | Meaning | Token |
| --- | --- | --- |
| Flat warm dot | A Session stopped for the reader | `--color-warm` (`#ffb224`, the owner's pick) |
| Red dot | Stuck | `destructive` |
| Mint dot, pulsing slowly | Working | `mint` |
| Mint ring | Waiting on someone or something else | `mint` at 80% |
| Grey dot | Done today | `muted` at 35% |
| Mint outline on a card | This card's panel is open (selection, not state) | `shadow-live-card-open` |

The dot is 8 px on a card or a line and 6 px in a dot field; it is the same mark
at both sizes. On the board, a count of 0 in 等你 or 卡住 turns grey and the two
quiet counts are always the softer ink.

Question types, as the shape of the control (`TypeGlyph`): a circle is pick one,
a square is pick several, a line is write something, a fingerprint is approve
with Passkey, a hand is something only the reader can do. A shape is ringed in
ink while it is the open question and filled mint once answered. A row of
shapes (`Signature`) says how much is asked and how far along the reader is.

### 3.1 What moves

Both motions were in the prototype the owner approved. The numbers are that
prototype's.

| | The working dot's slow pulse | The cue on arrival |
| --- | --- | --- |
| What | The mint dot of a Session in 推进中, on its card and in a dot field | A band of colour that spreads outward from the edge of a card and fades |
| When | All the time the Session is working. It is the only thing on 现场 that moves while nothing changes | Once, when a card moves to a new column because its Session's state changed while 现场 is open (the prototype shows it by replaying a day) |
| Motion | Opacity 0.45 → 1 → 0.45 in 3.2 s, ease-in-out, endless | The band widens from 0 to 14 px outside the card while it fades to nothing, in 1.8 s, ease-out. It follows the card's corner radius and takes no pointer events |
| Colour | `mint`, unchanged | Starts at `mint` 55% for a card landing in 推进中, 等待中 or 今天完成, and at ink (`foreground`) 30% for one landing in 等你 or 卡住 |
| Detail | Each Session's dot starts at its own fixed point in the cycle (from its id), so a column of dots does not blink in step | Full and two-line cards alike. The card itself travels to its new place on a spring (190 / 26, mass 0.95), and so does its dot in a dot field. The cue starts with the move and outlasts it, so most of it plays at the new place |
| Reduced motion | Still, at full opacity | None |

- The dot has no glow and no ring, and the card around a working dot does not
  light up.
- The cue is over in under two seconds and leaves nothing behind. A state is
  never marked by a light that stays around a card.
- The warm dot, the red dot, the waiting ring and the grey dot do not move.
- Frames are stills: they draw the working dot at full opacity and no cue.

## 4. Components and their states

All kit components take props only; every state a frame shows is a prop.

### 4.1 Summary: `Glance` (`kit/board/glance.tsx`)

One sheet of glass: strips joined by hairlines. The shadow belongs to the whole
sheet and the mint refraction only to its bottom edge (stacked translucent
pieces would grey each other).

| Part | Content |
| --- | --- |
| Head strip | 「现场」. On a day with nothing for the reader it also says 「没有事找你」, at its right end |
| One strip per Bot | Avatar, name, the Bot's one sentence, its Sessions as one row of wordless dots, 「N 件找你」 at the end |
| Lines inside a Bot's strip | One line per Session stopped for the reader (warm dot) and per stuck Session (red dot): title, then what it waits for. Each opens that Session's panel |
| Foot | The handle (section 6) |

**No column counts.** The first form (approved 2026-12-19) had the five counts
with their column names in the head and the dots in five columns under them. The
owner found that too many numbers (2026-12-20) and picked this form. Each of
those numerals repeated something already on the sheet: three counted the dots
drawn under them, and 等你 and 卡住 counted the lines listed right below. The
counts stay on the open board, where the quiet columns fold and a count says
something that is not drawn.

- **The one number left** is 「N 件找你」, beside the Bot who asks. It is absent
  at 0.
- **The dot row** is in the board's column order: 等你, 卡住, 推进中, 等待中,
  今天完成. Dots of one state sit 3 px apart; the next state starts after 10 px
  (8 px on a phone). A state with no Sessions leaves no gap. A long row wraps.
- **The words on this surface**: 等你 and 卡住 are not labels here. A stopped
  Session is its warm dot and its own line; a stuck one is its red dot and
  「卡在 …」. 找你 is the only counted word.
- **Desktop**: one row per Bot. The name keeps its width and the sentence, to
  its right, ends in an ellipsis when it does not fit. The dot row (284 px) and
  the count (116 px) are fixed columns, so they line up from one Bot to the
  next.
- **Phone**: the name and 「N 件找你」 on one row, the sentence under them (at
  most two lines), then the dot row; each line of a stopped or stuck Session
  wraps to two rows.

States, each drawn on a desktop and a phone:

| State | What shows |
| --- | --- |
| A heavy day | Both Bots have a count; lines for two stopped Sessions and one stuck one |
| A normal day | One stopped Session; the second Bot has no line, only its own row |
| Nothing for the reader | No Bot has anything for them, no Session has stopped for them and none is stuck: the head says 「没有事找你」, there is no line and no count, and no numeral is on the sheet. Each Bot keeps its sentence and its dots |

With no Sessions today the summary is absent and the Inbox is as it ships
(proposed; not drawn).

Placement: the first thing under the Inbox page head; on a phone, which shows no
page head, the first thing on the page, above the search field. It replaces the
to-do rows.

### 4.2 Board on a desktop: `LivePage`, `Board`, `SessionCard`, `LaneHead` (`kit/board/board.tsx`)

- Opened, the board takes over the page: the Inbox's head and rows are gone and
  the sidebar stays.
- Column heads are one floating capsule of glass (count, mark, name). It stays
  put while the lanes scroll under it, which is why it may blur (section 9).
  With `counts={false}` a head is the mark and the name alone (section 4.8).
- A lane is one sheet of glass per Bot: its head (avatar, name, the sentence to
  the right of the name, 「N 件找你」), then five columns of cards.
- `SessionCard` full (等你, 卡住, 推进中): mark and title (at most two lines; the
  age yields), what it is doing (at most two lines), then in ink what it stopped
  for or what it is stuck on, then 「X 派出」 when another Session dispatched it.
- `SessionCard` dense (等待中, 今天完成): title, then 「等 X」 or what came of it,
  one line each. An open question that does not stop it shows as 「问你」 and the
  question's shape after the title.
- Selected card: mint outline. Nothing else changes.

### 4.3 Board on a phone: `BoardPhone`, `Strip` (`kit/board/board.tsx`)

- The board is the whole screen. It covers the brand header and the tab bar.
- `Strip`, at the top, is the whole board: five counts, each with its column
  name and one row of dots per Bot. The picked column is the raised cell. It is
  sticky. With `counts={false}` a cell is the name over its dots (section 4.8).
- Below it, one column at a time at 85% width, so the next column shows its
  edge; inside a column, cards are grouped by Bot under a compact lane head.
- An empty column says 「这一列现在没有会话」 when it is the one in front; as the
  edge of the next column it stays blank.
- Swiping between columns is the baseline in section 8 and must not change.

### 4.4 Session panel: `SessionPanel` (`kit/board/panel.tsx`)

Opens from a card, or from a line in the summary. A desktop shows it as a panel
of glass at the board's right edge (`form="side"`); a phone as a bottom sheet
(`form="sheet"`).

Top to bottom: Bot › dispatching Session and the close control; the Session's
title; its state and 「它 {age}写的」; its self-description as labelled short
paragraphs in its own words (在做, 停在哪); 「它问你」 with the compact decision
row when it has one; then 「问它一句…」 and 「去它的对话」.

「问它一句」 goes into that Session's own conversation and the answer comes back
to the panel. The interface never promises a duration and never says read-only
or do-not-interrupt.

### 4.5 A Bot's list: `AsksList`, `AsksPopover`, `AsksSheet`, `AsksEntry` (`kit/board/stack.tsx`)

「N 件找你」 opens it from three places: a Bot's strip in the summary, its lane
head on the board, and `AsksEntry`, a small pill above the composer in that
Bot's conversation (absent when nothing waits; there the list also links to
现场).

- Head: 「找你」 and the count.
- Rows: `DecisionRow`, most pressing first.
- Foot: 「还有 N 件要你亲手做」, folded.
- Desktop: the shipped popover surface under whatever opened it. Phone: the
  shipped bottom sheet over the shipped dialog scrim.

### 4.6 Decision card, compact: `DecisionRow` (`kit/board/decision.tsx`)

One row: the shapes of its questions, its title, who asked when a dispatched
Session did (「A › B 提的」), and one small line that says what the answer is
holding up (`Hold`: warm dot when a Session has stopped for it, an ink dot when
it is for today, plain grey when there is no hurry).

States: default; quick (a single pick-one question with two short options is
answered on the row, the two options as buttons); settled (a mint check, the
title in grey, 「已定：…」 with the answer in a few words, and when).

### 4.7 Decision card, full: `DecisionSheet`, `DecisionSheetPhone` (`kit/board/decision.tsx`)

A small form that carries its own background, for a reader who has not seen the
thread. The asking Agent writes each background line in at most two phone
lines; depth lives behind 「问它一句」 and 「看原文」.

| Part | Content |
| --- | --- |
| Head | Who asks (Bot, then the dispatch chain or where the material came from), the title, the hold line |
| Read | 现在 · 为什么要你定 · 不定会怎样; attachments as small pieces that open (a change, a document, screenshots, a Vault item); 「看原文」 |
| 问它一句 | Three preset questions and a field. Sent: 「已送达」; when the Session is mid-step, 「它忙完这一步就答」; then the answer stays on the card and the field reads 「接着问…」 |
| Answer | One question open at a time. Under each option, what happens once it is chosen. The asker's suggestion is one line with its face and never pre-selects. An answered question folds to one line and the next opens |
| Foot | The shapes as progress, 「还差 N 题」, 提交 (disabled until every required question is answered) |

Layout: a desktop shows two panes side by side, read on the left and answer on
the right. A phone shows one column in a bottom sheet and opens one part at a
time: 背景 first with 「开始回答」, then each question.

Question types and their states:

| Type | Control | States drawn |
| --- | --- | --- |
| Pick one | Circles | Open, chosen, folded. A wording option shows its text; chosen, it can be rewritten (「你加了一句」, 「恢复原文」) |
| Pick several | Squares | Open with some chosen, folded to the short names |
| Write | A field | Empty with its placeholder; optional ones say 「可以不填」 |
| Own words | 「用自己的话说」 under any question | Spoken: the words, the length, 「用你的原话交给它」 |
| Approve | Fingerprint | The one thing the Passkey signs as from → to, what each of the two outcomes means; buttons 不改 and 「用 Passkey 批准」; pending 「等你的 Passkey…」 |

After submit the card closes, its row in the list becomes 「已定」, the Bot's
count drops by one, and a Session that had stopped for it goes back to 推进中.

### 4.8 The page of one matter: `MatterHead`, `Steps` (`kit/board/matter-head.tsx`)

A Bot can write a Show Page about one thing it runs (a release, an incident).
The page is built from the board's own pieces, so the two read as one family.
It has three bands:

| Band | Content |
| --- | --- |
| The Bot's words | Who wrote them and how long ago, the matter's name, one sentence of where it stands, and the dates ahead (`Steps`) |
| 找你 | `AsksList` for this matter only, as a sheet of the page's glass. It is answered there: a quick question on its row, any other opens the full card |
| The board | `Board` on a desktop, `BoardPhone embedded` on a phone, holding only the Sessions that work on this matter, whichever Bot runs them |

- The first band is all the Bot writes. The list and the board are live, as
  they are on 现场.
- `Steps` uses the board's marks: grey is behind us, mint is what is being
  worked towards, a ring is still ahead. A hairline runs from each date to the
  next.
- Lane heads carry no 「N 件找你」 here (`asks={false}`): the list is on the page.
- Column heads carry no counts here (`counts={false}`). A matter has few
  Sessions, so every card is in view and a count would only repeat the cards
  under it. A desktop head is the mark and the column's name, in semibold ink
  where the column holds cards. An empty column's head steps back as a whole:
  medium weight, `muted` at 60%, its mark at 35% opacity, so a red or warm mark
  over nothing does not call. A phone cell is the name over its dots. On 现场
  itself the board keeps its counts.
- Desktop: the bands sit on the board's five columns. The words take the first
  two and the dates start where the third begins; each row of the list is one
  line (`AsksList wide`).
- Phone: one column. The board is one part of the page: the strip, then one
  column with the next showing its edge. A column with no Sessions says so when
  it is in front and stays blank when it only shows its edge.
- The page uses the console glow as its background, so the glass reads as it
  does on the board.
- The Show Page window and route that hold the page are the shipped ones,
  unchanged.

Open: how a Session comes to belong to a matter (the Bot names them, or they
are tagged when dispatched) is not decided. The page only needs the list.

## 5. Copy

Chinese is the copy. English is a working translation whose only job so far is
to prove the layout holds; the English name of 现场 is open ("Board" stands in).
A phone column name has about 54 px: eight letters sit well, nine or ten need
the cell's side padding cut, as the English frames do.

Keys already used by the kit (`kit/board/copy.ts`):

| Key | zh | Working en |
| --- | --- | --- |
| `live.title` | 现场 | Board |
| `live.count` | {bots} 位伙伴 · {sessions} 个会话 | {bots} Bots · {sessions} Sessions |
| `live.phase.you` | 等你 | Needs you |
| `live.phase.stuck` | 卡住 | Stuck |
| `live.phase.go` | 推进中 | Working |
| `live.phase.wait` | 等待中 | Waiting |
| `live.phase.done` | 今天完成 | Done today |
| `live.asks` | {n} 件找你 | {n} for you |
| `live.clear` | 没有事找你 | Nothing for you |
| `live.expand` | 展开 | Open |
| `live.collapse` | 收起 | Close |
| `live.more` | 还有 {n} | {n} more |
| `live.empty` | 这一列现在没有会话 | Nothing here right now |
| `live.card.from` | {who} 派出 | from {who} |
| `live.card.stuckOn` | 卡在 {what} | Stuck on {what} |
| `live.card.waitFor` | 等 {what} | Waiting for {what} |
| `live.card.asksYou` | 问你 | asks you |
| `live.panel.wrote` | 它 {age}写的 | it wrote this {age} |
| `live.panel.asksYou` | 它问你 | It asks you |
| `live.panel.ask` | 问它一句… | Ask it… |
| `live.panel.toChat` | 去它的对话 | Open its chat |
| `live.panel.close` | 关闭 | Close |
| `live.matter.wrote` | {age}写的 | wrote this {age} |

Strings the list and the decision card draw in Chinese only, with the key each
would take:

| Proposed key | zh |
| --- | --- |
| `live.asks.title` | 找你 |
| `live.asks.byHand` | 还有 {n} 件要你亲手做 |
| `live.asks.toBoard` | 现场 |
| `live.decision.now` | 现在 |
| `live.decision.why` | 为什么要你定 |
| `live.decision.ifNot` | 不定会怎样 |
| `live.decision.source` | 看原文 |
| `live.decision.askedBy` | {chain} 提的 |
| `live.decision.background` | 背景 |
| `live.decision.backgroundMeta` | {n} 个附件 · 你问过 {m} 句 |
| `live.decision.ask.title` | 问它一句 |
| `live.decision.ask.placeholder` | 问一句… |
| `live.decision.ask.more` | 接着问… |
| `live.decision.ask.sent` | 已送达 |
| `live.decision.ask.busy` | 它忙完这一步就答 |
| `live.decision.ask.you` | 你 |
| `live.decision.suggest` | 建议：{text} |
| `live.decision.ownWords` | 用自己的话说 |
| `live.decision.ownWords.note` | 用你的原话交给它 |
| `live.decision.rewrite` | 改几个字 |
| `live.decision.rewritten` | 你加了一句 |
| `live.decision.restore` | 恢复原文 |
| `live.decision.rewrittenShort` | （你改过） |
| `live.decision.left` | 还差 {n} 题 |
| `live.decision.start` | 开始回答 |
| `live.decision.submit` | 提交 |
| `live.decision.approve` | 用 Passkey 批准 |
| `live.decision.approving` | 等你的 Passkey… |
| `live.decision.settled` | 已定：{text} |

Written by the asking Agent, not by the interface: titles, the three background
lines, option labels and their consequences, the suggestion, the preset
questions, and the reason in the hold line (「安装包签名 停着等」, 「今天 · 队友在等」,
「不急」).

等你 and 找你 are two words for two things: 等你 is a Session that has stopped
until the reader acts, 找你 is what a Bot itself has for them. They were hard to
tell apart as two counts side by side. The summary now counts only 找你
(「N 件找你」, 「没有事找你」; the owner, 2026-12-20), and 等你 is a column name on
the open board. Open with Product: 「找你」 as the list's title.

## 6. The handle

The control that opens and closes 现场 is one element, and the tap target is the
drag surface.

- Closed: the summary's foot, the full width of the sheet, 46 px high on a
  desktop and 48 px on a phone, with an arrow and 「展开」. A tap opens. On a
  phone the whole strip can be dragged down.
- Open: a pill of glass, 136 × 44, at the bottom centre of the screen
  (`bottom: 14px` plus the safe-area inset), with 「收起」. A tap closes; on a
  phone a drag up pushes the board closed.
- The arrow shows where a release would go: it points down, flattens to a bar
  half-way, and bends up past half.
- There is no other open or close control.

## 7. Opening and closing: the summary grows into the board

The reader must be able to follow each thing from one form to the other. Each
Bot's row, its dots and its lines are recognisably the same objects before and
after.

**Mechanism.** Both layouts are mounted. One progress value `p` from 0 (summary)
to 1 (board) drives everything: the finger sets it directly while dragging, and
a spring carries it to 0 or 1 on release. Positions of both layouts are measured
once when the move starts. From then on each frame writes only `transform` and
`opacity`. At rest no inline style is left on any element, so the phone's
horizontal scroll is never touched. Those writes stay off elements an animation
library already owns. An ancestor that clips (a scroll container) has its clip
lifted only for the length of the move.

**Who becomes whom.**

| In the summary | On the board |
| --- | --- |
| (nothing: the summary has no counts) | The counts, marks and names of the column heads (desktop) or the strip's cells (phone) fade in where they stand |
| A Bot's avatar and name | Its lane head |
| The Bot's sentence | The same sentence in the lane head: it follows its name, is gone by `p` 0.28 and returns in place from 0.5 to 0.9, so it never slides across the name |
| A dot in the Bot's row | Its card (desktop). On a phone the dots travel first to the strip, so they do not cross text |
| A line (stopped or stuck Session) | Its card, title onto title |
| A Bot's strip of glass | Its lane; the head strip becomes the heads capsule |
| The foot | The floating pill |

Rules that keep the flight readable:

- Pair only what is in front of the viewer. On a phone only the column in front
  pairs with the summary; the next column's edge fades in where it stands.
- One line per Bot pairs with its card. A Bot's other lines fade within the
  first 12% and their cards grow from their dots.
- A piece with nowhere to go leaves early and in place. Pieces of one sheet stay
  edge to edge all the way: a Bot with nothing in the phone's front column
  closes up between its neighbours.
- Each piece of glass is a plate with two layers, the summary's look fading out
  and the board's fading in. No shadow or tint is animated.
- A flight can be caught mid-way and reversed.

**Numbers.** `ss(a, b)` is a smoothstep of `p` between `a` and `b`.

| Thing | Value |
| --- | --- |
| Spring | stiffness 190, damping 27.5, mass 1; rest at 0.0015 distance and 0.02 speed |
| Drag starts | After 6 px of movement; less is a tap |
| Release | Faster than 0.3 px/ms: go the way of the flick. Slower: open if `p` > 0.5, else close |
| Full travel | The distance between the two handles, so it grows as the summary gets shorter. In the prototype on the heavy day: about 520 px on a desktop (1440 × 900), about 330 px on a phone (390 × 844) |
| Paired line | Fades `1 - ss(0, 0.2)`; its card appears on `ss(0.03, 0.26)` |
| Unpaired line | Fades `1 - ss(0, 0.12)` |
| Dots | Lead on `ss(0, 0.62)` |
| A card growing from its dot | Scale 0.3 → 1 on `ss(0, 0.9)`, opacity on `ss(0.06, 0.5)` |
| What only the board has | Fades in on `ss(0.5, 1)`; the last pieces on `ss(0.82, 1)` |
| What only the summary has | Fades out on `1 - ss(0, 0.35)` |
| Plate layers | Cross on `ss(0.05, 0.7)` |
| The phone strip's raised cell | `ss(0.55, 1)` |
| Handle arrow | `ss(0.2, 0.8)` |
| Handle words | 展开 `1 - ss(0.22, 0.5)`, 收起 `ss(0.5, 0.78)` |

The spring is close to the product's `sheet` preset (190 / 25,
`docs/plans/web-ui-motion.md`) with a little less bounce. The owner approved it
by hand; do not swap the preset in without showing him.

**Reduced motion.** No travel: the two layouts cross-fade on
`--motion-duration-fast`, and a drag on the handle counts as a tap.

**Measured** (the prototype, in the capture browser, at 4× CPU throttle; average
frame rate / longest frame):

| | Plain | Glass |
| --- | --- | --- |
| Phone, tap the handle open and closed, twice | 60 / 16.8 ms | 60 / 16.8 ms |
| Phone, drag the handle to 80% and release | 60 / 16.8 ms | 60 / 16.8 ms |
| Desktop, tap open and closed, twice | 57.4 / 50 ms | 59.1 / 50 ms |
| Desktop, drag to 80% and release | 57.8 / 33.4 ms | 59.6 / 33.3 ms |

The 50 ms frame is the one that measures positions at the start. These runs
were taken with the first form of the summary, which also flew its five counts;
the form without counts moves fewer pieces and was not measured again.

## 8. The phone's horizontal swipe (the baseline)

The owner fixed the feel of this swipe on the prototype (snap, the next column's
edge, momentum). Build it exactly so:

- The browser's own scroll snapping; no script moves the columns.
- Container: `display: flex; gap: 10px; overflow-x: auto;
  scroll-snap-type: x mandatory; scroll-padding-left: 16px;
  padding: 6px 16px 150px; scrollbar-width: none;
  -webkit-overflow-scrolling: touch`.
- Column: `flex: 0 0 85%; scroll-snap-align: start`. The last column has
  `margin-right: 15%`. No `scroll-snap-stop`; momentum is the system's.
- The strip is `position: sticky; top: 0`. A tap on a cell calls
  `scrollTo({ left: column.offsetLeft - 16, behavior: 'smooth' })`; while
  scrolling, the nearest column is the raised cell.
- A card changing column: spring 190 / 26, mass 0.95.

`--spacing-live-column` (85%) and `--spacing-live-peek` (15%) carry the two
widths.

## 9. Glass

Glass here is a translucent face, a highlight along the top edge, a rim, and a
little mint refraction along the bottom edge. All of it is static gradient and
shadow. There is no displacement filter and nothing glows.

Real backdrop blur is allowed only on a layer that stays still while content
passes under it:

- the phone's strip;
- the desktop's column-heads capsule;
- the side panel's shell (its content slides in; the shell does not move);
- the scrim behind a bottom sheet;
- the floating handle.

Lanes, the summary and every card carry no blur. A sheet that moves does not
blur; the still layer behind it does. The session panel's sheet is translucent,
so its scrim blurs more than the shipped dialog scrim that the decision card and
the list use.

**Measured** (prototype, capture browser with software rendering, 4× CPU
throttle; average frame rate / longest frame in ms; one run each):

| | Plain | Glass | Plain, every blur off | Glass, every blur off |
| --- | --- | --- | --- | --- |
| Phone, swipe the board through four columns and back | 57.5 / 66.7 | 57.3 / 83.4 | 57.5 / 66.7 | 57.3 / 66.7 |
| Phone, open and close a sheet, twice | 55.8 / 116.6 | 55.5 / 116.7 | 55.8 / 116.8 | 55.8 / 116.6 |
| Desktop, scroll the board down and back | 51.1 / 33.4 | 60 / 16.8 | 60 / 16.8 | 60 / 16.8 |
| Desktop, open and close the side panel, twice | 37.7 / 100 | 57.5 / 100 | 57.5 / 83.4 | 57.8 / 83.3 |

- The glass version equals the same page with every blur switched off: with blur
  kept to those five places its cost does not show.
- "Plain" is the earlier version that blurred every lane and its sliding panel;
  that is what the rules above forbid, and it is the slow one on a desktop.
- The 117 ms frame on the phone sheet is in all four versions: it is the frame
  that mounts the panel.

**Limit of these numbers.** They compare versions on main-thread frame pacing in
a headless browser. They are not a phone GPU's frame rate. The owner judged the
feel on his own phone; a build should be checked the same way.

## 10. Tokens

One group in `ui/src/index.css`, light values only:

| Token | Use |
| --- | --- |
| `--color-warm` | The dot of a Session stopped for the reader |
| `--spacing-live-column`, `--spacing-live-peek` | A phone column's width and the edge of the next |
| `--shadow-live-sheet`, `-strip`, `-foot` | The summary: the whole sheet, a strip's hairline, the handle's edge |
| `--shadow-live-lane`, `-float`, `-cell` | A lane, a floating blurred piece, the strip's raised cell |
| `--shadow-live-card`, `-card-quiet`, `-card-open` | A full card, a two-line card, the selected card |
| `--shadow-live-panel` | The side panel |

Everything else uses the existing scales.

## 11. Frames

| File | `approved` (the owner) | `proposed` (not seen by him yet) |
| --- | --- | --- |
| `board/glance` | `phone`, `phone-quiet` (2026-12-20) | `desktop`, `desktop-normal`, `desktop-quiet`, `phone-normal`, `desktop-en`, `phone-en` |
| `board/board` | `desktop`, `desktop-open`, `phone`, `phone-wait`, `phone-open` | `desktop-en`, `phone-en` |
| `board/decision` | `desktop-1-brief`, `desktop-2-ask`, `desktop-3a-answer`, `desktop-3b-review`, `phone-1-brief`, `phone-2a-sent`, `phone-2b-answered`, `phone-3a-answer`, `phone-3b-voice` | `list-desktop`, `list-phone`, `desktop-4-settled`, `phone-4-settled` |
| `board/forms` | | `desktop-many`, `desktop-text`, `phone-many`, `phone-text`, `desktop-approve`, `desktop-passkey`, `desktop-approved`, `phone-approve-brief`, `phone-approve` |
| `board/entry` | | `phone`, `phone-open`, `desktop`, `desktop-open` |
| `board/matter` | | `page`, `page-phone`, `window`, `phone` |

On 2026-12-19 he approved the summary, the handle, the expansion, the warm dot
and the glass on a prototype on his phone, and the board and the full decision
card on earlier stills. On 2026-12-20 he asked for fewer numbers on the summary
and picked the form without column counts, on phone stills of a heavy day and
of a day with nothing for him: `board/glance/phone` and `phone-quiet` draw
that. The same form on a desktop and on a normal day waits for his look, so
its desktop frame is `proposed` again. The list as a popover or sheet under
「N 件找你」, the other question types, the entry above the composer and the
English frames are drawn to the same rules and wait for his look too. So does
the page of one matter, whose column heads lost their counts the same day
(section 4.8).

Frames that show the summary behind something else (the decision card, the
list) draw it in its current form.

In `board/matter`, `window` and `phone` are the shipped Show Page window and
route; the iframe each holds opens `page` or `page-phone` from the same canvas,
so the page inside is the drawing itself.

The data in them is an invented team on the shell's demo Bots, in the
proportions of a real busy day (36 Sessions: 2 · 1 · 5 · 15 · 13).

The frames are stills. The moving parts (the expansion, the swipe) were approved
on a prototype outside the repository; sections 7 and 8 are their specification.

## 12. Not designed yet

- Dark theme: the `live` tokens and the frames are light only.
- English: names and wording are a working translation; 现场 has no English name.
- A day with no Sessions at all, and loading and error states of the summary.
- On the page of one matter: English, and a matter with nothing waiting on the
  reader.
- What the board shows a Member of someone else's workspace.
