# 现场 (the live board) · Design plan

> **Status**: design. The form was approved by the owner on 2026-12-19, on a
> prototype he used on his phone (「不错，就这版了」). On 2026-12-20 he changed
> three things, each time with stills or the prototype in front of him: the
> summary lost its column counts; everything that waits on him became one
> concept, 找你; and the summary took the form in which each Bot is followed by
> its two most pressing asks (section 4.1). The summary, the list, the board
> with its two motions and the reply sign are built from this plan in
> `ui/src/components/board/`; the page of one matter is not built yet.
> On 2026-12-21 the board met an instance in daily use (329 Sessions by the
> morning, 279 of them under one Bot) and took the one-level form of section
> 4.11. The owner approved that form the same day (「按这个改」), on stills of
> his own Sessions drawn in it beside the board as built; it is being built
> behind the switch.
> **Design**: `ui/design/frames/board/` (`ui/design: board/*`), kit in
> `ui/design/kit/board/`. Frame ids are listed in section 11.

## 1. What it is

现场 answers two questions for the person who runs several Bots, and keeps them
apart:

- **What wants me.** An ask (找你): a message whose author marked it for the
  reader. Every line of words on the summary is an ask, and the list holds all
  of them.
- **What is going on.** Work: the Sessions of each Bot and the state each says
  it is in. Dots, cards and columns say this and nothing else.

It is a situation board, not a task system. Nothing is dragged and nothing is
created on it; a card moves by itself when the Session it stands for says
something new about its own state.

It has two forms, and they are one thing at two sizes:

- **The summary** sits at the top of the Inbox, where the list of to-do rows used
  to be. It is the board shrunk: the same Bots and the same dots, in the same
  order, and under each Bot the asks it has for the reader.
- **The board** is what the summary opens into. The summary grows into it; it is
  not a second page (section 7).

The page, the summary and the board are all called 「现场」.

A Bot can also put the same pieces on a Show Page it writes about one matter
(section 4.8).

Three tests decide every element on it, in this order: it carries information
(taking it away would make the reader misread the state), it still works in
English, and it looks right standing still. Motion is extra.

## 2. The model

| Thing | What it is |
| --- | --- |
| Column | A state of work: 卡住 · 推进中 · 等待中 · 今天完成 (`stuck`, `go`, `wait`, `done`) |
| Lane | A Bot. One more lane, last and without a face, holds the Sessions with nothing above them that belong to no Bot: 其他会话 (section 4.9) |
| Card | A Session its Bot started itself, and the Bot's own Session while that is not finished. What a card's Session started is inside the card, as dots (section 4.11) |
| Dot | The same Session, where there is no room for a card |
| Ask | A message with an envelope written by its author: a subject that stands alone, whether a reply is wanted or it is only worth a look (`expects`: `reply`, `read`), and how pressing it is (`when`: `blocked`, the author's work has stopped for it; `today`; `whenever`) |

- A Session's column comes from its own self-description. The board never asks
  the reader to file anything.
- **One concept, 找你** (the owner, 2026-12-20). There is no column for "waiting
  on the reader" and no second word for it. A Session that has stopped for the
  reader is one that wrote an ask whose `when` is `blocked`, has no answer to it
  yet and is not running; it is drawn among the waiting ones (section 4.2). The
  warm dot marks that ask and that Session (section 3).
- **An ask belongs to a Bot**: the Bot's own asks and those of the Sessions it
  dispatched are listed under it.
- **Only two people close an ask**: its author, with a later message, and the
  reader, by clearing its row (or, for one that is only worth a look, by opening
  it). The interface infers no closure. A reply or a tapped button is a fact on
  the row; the row stays listed, last, until its author closes it.
- **One count, N.** N is the number of a Bot's asks that still want a reply
  (`expects` is `reply`, not replied to). It is the N of 「N 件找你」 and of
  「还有 N 件」. Asks that are only worth a look and asks already replied to are
  never in it.
- **Order.** Asks are grouped by how pressing they are, then the ones only worth
  a look, then the replied ones (section 4.5). Inside a group the newest is
  first.
- **A request to the Vault is an ask too** (proposed; section 4.9). It is not a
  message, but a pending request waits for the reader as surely as anything
  does, so it is a row and a line like the others and counts in N.
- **Only Bots have faces.** A Session has no avatar anywhere: its identity is
  its title.
- The two quiet columns (等待中, 今天完成) use two-line cards and show at most
  five per lane on a desktop, then 「还有 N」. A phone column scrolls instead.
  In the one-level form every column folds at five, on both sizes (section
  4.11).

## 3. Marks

Shape says what kind of thing it is. Colour says only how pressing it is.
Nothing carries a lasting glow, halo or ring around it to mark a state, and
there is no accent bar on any edge; weight comes from position (first) and font
weight. Two things move, and neither is a lasting light: the working dot pulses
slowly, and a card gives one short cue when it moves to a new column (section
3.1).

| Mark | Meaning | Token |
| --- | --- | --- |
| Flat warm dot | An ask whose author has stopped for it, and the Session that wrote it | `--color-warm` (`#ffb224`, the owner's pick) |
| Small ink dot | An ask for today | `foreground` |
| No mark | An ask with no hurry | |
| Red dot | A Session that is stuck | `destructive` |
| Mint dot, pulsing slowly | Working | `mint` |
| Mint ring | Waiting on someone or something else | `mint` at 80% |
| Grey dot | Done today | `muted` at 35% |
| Mint outline on a card | This card's panel is open (selection, not state) | `shadow-live-card-open` |

- The warm dot means one thing everywhere. On a Session it takes the place of
  the Session's own mark (the waiting ring), on its card and in a dot field.
- A Session's dot is 8 px on a card and 6 px in a dot field; it is the same mark
  at both sizes. An ask's mark is 8 px when warm and 6 px when ink.
- On the board, a count of 0 in 卡住 turns grey and the two quiet counts are
  always the softer ink.

`TypeGlyph` and `Signature` (the shape of a question's control: a circle is pick
one, a square is pick several, a line is write something, a fingerprint is
approve with Passkey) belong to the full decision card, which has no way in at
present (section 4.7).

### 3.1 What moves

Both motions were in the prototype the owner approved. The numbers are that
prototype's.

| | The working dot's slow pulse | The cue on arrival |
| --- | --- | --- |
| What | The mint dot of a Session in 推进中, on its card and in a dot field | A band of colour that spreads outward from the edge of a card and fades |
| When | All the time the Session is working. It is the only thing on 现场 that moves while nothing changes | Once, when a card moves to a new column because its Session's state changed while 现场 is open (the prototype shows it by replaying a day) |
| Motion | Opacity 0.45 → 1 → 0.45 in 3.2 s, ease-in-out, endless | The band widens from 0 to 14 px outside the card while it fades to nothing, in 1.8 s, ease-out. It follows the card's corner radius and takes no pointer events |
| Colour | `mint`, unchanged | Starts at `mint` 55% for a card landing in 推进中, 等待中 or 今天完成, and at ink (`foreground`) 30% for one landing in 卡住, or for one whose Session has just stopped for the reader |
| Detail | Each Session's dot starts at its own fixed point in the cycle (from its id), so a column of dots does not blink in step | Full and two-line cards alike. The card itself travels to its new place on a spring (190 / 26, mass 0.95), and so does its dot in a dot field. The cue starts with the move and outlasts it, so most of it plays at the new place |
| Reduced motion | Still, at full opacity | None |

- The dot has no glow and no ring, and the card around a working dot does not
  light up.
- The cue is over in under two seconds and leaves nothing behind. A state is
  never marked by a light that stays around a card.
- The warm dot, the red dot, the waiting ring and the grey dot do not move.
- Frames are stills: they draw the working dot at full opacity and no cue.

While a card travels, nothing is drawn through it or over it (added with the
first build, 2026-12-20; the prototype flew a quiet card translucent):

- The card that changed column flies on an opaque face, a backing in
  `live-raised` under its content from the first frame, and above everything
  else that moves. Once it lands the backing fades out on the base duration, so
  a quiet card settles into its translucent look. No shadow is added. Neighbours
  that only shift inside their column keep their look.
- A card with no place to come from (the one a fold lets in when another
  leaves) fades in where it stands over the second half of the travel, so it
  never appears in a slot its neighbour is still leaving. Under reduced motion
  it is there at once.
- A change that arrives while the summary is opening or closing waits for the
  flight to end (section 7).
- At most eight pieces move at once (`docs/plans/web-ui-motion.md`), and they
  are spent on what the viewer is looking at: first the card that changed
  column and its own dot; then the cards and lane heads that shift because of
  it, a whole column at a time, the column with the most of itself on screen
  first (on a phone the one in front; on a desktop the one the card lands in,
  then the one it left); other dots last. A column whose shifting pieces do not
  all fit snaps whole: inside one column the pieces all glide or all snap.

## 4. Components and their states

All kit components take props only; every state a frame shows is a prop.

### 4.1 Summary: `Glance`, `AskLine` (`kit/board/glance.tsx`)

One sheet of glass: strips joined by hairlines. The shadow belongs to the whole
sheet and the mint refraction only to its bottom edge (stacked translucent
pieces would grey each other).

| Part | Content |
| --- | --- |
| Head strip | 「现场」. When no ask wants a reply it also says 「没有事找你」, at its right end |
| One strip per Bot | Avatar, name, the Bot's one sentence, its Sessions as one row of wordless dots |
| Lines under the Bot's row | Its asks that still want a reply: the two most pressing, one line each (`AskLine`: the mark of how pressing it is, the subject, a chevron). A line opens the message |
| The tail | One more line under them, in muted semibold: 「还有 N 件」. It opens that Bot's list (section 4.5) |
| Foot | The handle (section 6) |

**How it came to this.** The first form (approved 2026-12-19) had five counts
with their column names in the head and the dots in five columns. The owner
found that too many numbers, and the counts went: each repeated something
already on the sheet. The next form listed one line per Session that had
stopped for him or was stuck, and beside each Bot a count, 「N 件找你」. He could
not read it: the count stood beside lines it did not explain. So a line of
words here is now an ask and nothing else, and the count is the end of the very
list it counts.

- **Which Bots.** A Bot is listed only when it has a Session today or a row in
  its 找你 list (one that wants a reply, one worth a look, one replied to). A
  face and a name alone say nothing. The board keeps every lane, in the same
  order, so the order still never crosses (section 7). The dots in a Bot's row
  are the cards of its lane.
- **Which two.** In the order of the list: 停着等, then 今天, then 不急; inside a
  group the newest first.
- **The tail** counts what the lines above it leave out. When more asks want a
  reply it reads 「还有 N 件」. When none does, it names what is still listed:
  「N 条看一眼」, or failing that 「你回过 N 件」. With nothing listed there is no
  tail. In every case it opens the Bot's list.
- **No other numeral** is on the sheet.
- **A stuck Session that asks nothing has no line.** It is the red dot in the
  Bot's row and a card on the board.
- **The dot row** is in the board's column order: 卡住, 推进中, 等待中, 今天完成.
  A Session that has stopped for the reader is first among the waiting ones, and
  its dot is warm. Dots of one state sit 3 px apart; the next state starts after
  10 px (8 px on a phone). A state with no Sessions leaves no gap. A long row
  wraps.
- **A line's weight**: the subject is semibold when its author has stopped for
  it and medium otherwise.
- **Desktop**: one row per Bot. The name keeps its width and the sentence, to
  its right, ends in an ellipsis when it does not fit. The dot row is a fixed
  column (284 px) at the end, so it lines up from one Bot to the next. Under the
  row, each line's mark sits in a 30 px column below the face, so subjects start
  where the name does; a subject takes one line.
- **Phone**: the face and the name on one row, the sentence under them (at most
  two lines), the dot row, then the lines; a subject takes at most two lines.

States, each drawn on a desktop and a phone:

| State | What shows |
| --- | --- |
| A heavy day | Nine and six asks want a reply: each Bot shows two lines, then 「还有 7 件」 and 「还有 4 件」 |
| A normal day | One Bot has three (one of them stopped): two lines and 「还有 1 件」. The other has one with no hurry, a line without a mark, and 「1 条看一眼」 |
| Nothing wants a reply | The head says 「没有事找你」. No line and no numeral is on the sheet; each Bot keeps its sentence and its dots |

The summary is there when any Session is active today or any ask is listed. With
neither, it is absent and the Inbox is as it ships (proposed; not drawn).

Placement: the first thing under the Inbox page head; on a phone, which shows no
page head, the first thing on the page, above the search field. It replaces the
to-do rows.

### 4.2 Board on a desktop: `LivePage`, `Board`, `SessionCard`, `LaneHead` (`kit/board/board.tsx`)

The board shows work, not asks.

- Opened, the board takes over the page: the Inbox's head and rows are gone and
  the sidebar stays.
- Column heads are one floating capsule of glass (count, mark, name), four of
  them. It stays put while the lanes scroll under it, which is why it may blur
  (section 9). With `counts={false}` a head is the mark and the name alone
  (section 4.8). Nothing of a lane shows above the capsule or round its ends:
  the lanes fade out behind its upper half (a mask on what scrolls, no solid
  band, so the page's light stays).
- A lane is one sheet of glass per Bot: its head (avatar, name, the sentence to
  the right of the name, and 「N 件找你」 at the right end, which opens that
  Bot's list), then four columns of cards.
- `SessionCard` full (卡住, 推进中): mark and title (at most two lines; the age
  yields), what it is doing (at most two lines), then in ink what it is stuck
  on, then 「X 派出」 when another Session dispatched it.
- `SessionCard` dense (等待中, 今天完成): title, then 「等 X」 or what came of it,
  one line each.
- A Session that has written no self-description is its title alone, on either
  card: the state is known to the system, the sentence is the Session's to
  write.
- **A Bot's own Session** (the conversation with the Bot itself) is a card
  like any other, so the columns and their counts stay complete: a Bot whose
  own Turn failed is in 卡住. Its title is the Bot's name, which the feed
  gives it, never an id. It has no second line: the lane head already carries
  the Bot's sentence. Its mark, 「找你」 and its age are as on any card. It is a
  card only while it is not finished (Product, 2026-12-21): a quiet Bot's lane
  is its head alone, not a head over one grey card of the same name.
- **A Session with an open ask** carries a small 「找你」 at the right of its
  title, on either card. The ask's subject is not repeated on the card; the card
  opens its panel, which holds the ask (section 4.4).
- **A Session that has stopped for the reader** is first in 等待中. Its card is
  solid (the face of a full card, not the quiet one), its title semibold, its
  mark the warm dot, and it says 「找你」. Nothing else sets it apart.
- **What places a card** (Product, 2026-12-21). An unanswered ask that stops
  its Session (`when` is `blocked`) decides: the card is first in 等待中 as
  above, whatever the Session's state says, also when its last Turn failed. So
  卡住 means one thing: stuck, and the reader has not been asked. Once he has
  answered (the row reads 「你回过」) the ask no longer places the card and the
  state decides again: answered, and the Turn that followed failed, is 卡住. A
  Session whose Turn is running is in 推进中 whatever asks are open, with the
  working dot and 「找你」; the warm dot is only on a card its ask has placed.
  The place is computed once, in the board feed (`state`, and `blocked` for
  stopped), so the summary's dots, the strip's counts and the board cannot
  disagree; the interface draws a card in the column its `state` names.
- In a column: Sessions stopped for the reader; then those with an ask; then
  the cards others hang under (the Bot's own Session, then cards with a dot
  row, section 4.11); then the rest. Inside each group the latest change
  first. So a fold hides leaves first, never the card that carries a tree. A
  card that gets its first dot moves up by the ordinary shift inside its
  column.
- Selected card: mint outline. Nothing else changes.
- **「还有 N」 is a control.** It unfolds that column of that lane in place; at
  the end of the unfolded column the same line reads 「收起」 and folds it back.
  Same type and place as the plain line (muted; ink on hover), so the still
  does not change. Nothing on the board is out of reach.
- **A Bot with no Sessions today** is its lane head alone (face, name,
  sentence, 「N 件找你」): no empty grid. A board with no Sessions at all is
  four grey zeros over such heads, with no sentence added.
- **A narrow board.** Below 880 px of the board's own width (four columns of at
  least 200 px, their gaps and the lane's padding) the board takes the phone's
  form (section 4.3), whatever the window's width: the sidebar and a side panel
  count. It is never laid out two by two: that would cut every lane in half.

### 4.3 Board on a phone: `BoardPhone`, `Strip` (`kit/board/board.tsx`)

- The board is the whole screen. It covers the brand header and the tab bar.
- `Strip`, at the top, is the whole board: four counts, each with its column
  name and one row of dots per Bot. The picked column is the raised cell. It is
  sticky. With `counts={false}` a cell is the name over its dots (section 4.8).
- Below it, one column at a time at 85% width, so the next column shows its
  edge; inside a column, cards are grouped by Bot under a compact lane head,
  which carries 「N 件找你」.
- **It opens on the first column that has cards** (卡住 when a Session is stuck,
  otherwise 推进中, and so on), so the first screen is never an empty column.
- An empty column says 「这一列现在没有会话」 when it is the one in front; as the
  edge of the next column it stays blank.
- A column is never wider than 448 px. On a phone that changes nothing; on a
  narrow desktop board it shows one column and most of the next, not one very
  wide card.
- A compact head stands in a column only where its Bot has a card, and carries
  「N 件找你」 there, so a column holds what its count says. A Bot with asks and
  no card today gets its head once, alone, at its own place in 等待中. (Until
  2026-12-21 the head stood in every column, for reach; the list is reachable
  from the summary and from a conversation anyway.) The order in a column is
  always the order in the summary, so no two Bots cross when the board opens
  (section 7).
- **Many Bots.** Up to four Bots the strip has one row of dots per Bot in each
  cell, as drawn. With five or more a cell is one field of dots in Bot order,
  wrapping to at most three rows; the count above it stays the truth. The rows
  were never labelled, so nothing readable is lost, and the strip stays near
  110 px.
- Swiping between columns is the baseline in section 8 and must not change.

### 4.4 Session panel: `SessionPanel` (`kit/board/panel.tsx`)

Opens from a card. A desktop shows it as a panel of glass at the board's right
edge (`form="side"`); a phone as a bottom sheet (`form="sheet"`).

Top to bottom: Bot › dispatching Session and the close control; the Session's
title; its state (its mark, warm when it has stopped for the reader, and the
column's name) and when; its self-description as labelled short
paragraphs in its own words (在做, 停在哪); 「找你」 with its ask as one line
(`AskLine`), which opens the message, when it has one; then 「问它一句…」 and
「去它的对话」.

「问它一句」 goes into that Session's own conversation and the answer comes back
to the panel. The interface never promises a duration and never says read-only
or do-not-interrupt.

**The state line** says only what is true of that Session. One that has
written a self-description: 「{age}写的」, with the age of that description.
One that has written nothing: the age as its card shows it and no 「写的」
(「推进中 · 2 分钟前」). The Chinese string carries no 「它」: with it the spacing
broke both before a numeral and before 刚刚.

**The path** names the Bot once: a Session the Bot's own Session started has
the Bot alone in its first line, not the Bot and then the Bot's Session.
When the reader opened such a row from the panel of the Bot's own Session, the
Bot's name is the link back (the same thin underline); reached any other way
it stays plain.

**What it started** (section 4.11). Between the Session's words and the foot,
under the label 「它派出的」: one row per Session it dispatched today. A row is
the mark, the title on one line (medium; a finished one at 70% ink), that
Session's own dots when something is under it (at most 64 px, fading) and its
age. Order: stuck, working, waiting (one stopped for the reader first), then
the five latest finished and 「还有 N」, the board's fold line, which unfolds in
place and ends in 「收起」. Hairlines between rows. N is the true number of
finished ones not shown. The panel reads up to 30 finished rows; when the
Session started more, the unfolded list ends with the cut list's own line,
「更早的没有列出」, above 「收起」, and the rest is in that Session's chat. A
「还有 N」 that does nothing is never drawn.

- A row opens that Session in the same panel: the content changes, no second
  panel or sheet comes up, and a sheet follows the new content's height on its
  own spring.
- The way back is the header's first line. The dispatching Session's name
  there is a link (ink, a thin underline) and opens that Session in the panel,
  whether the reader came from it or opened a risen card directly. The system's
  Back goes one panel back, then closes. There is no other back control.
- On a phone the sheet is as tall as its content, up to five sixths of the
  screen; the rows scroll and the foot stays.
- On a desktop the panel is as tall as its content too, up to the viewport
  less its margins, with the list scrolling and the foot fixed. A panel of the
  board's full height was drawn first; with a Session that has little to show
  it was a tall empty slab.
- The first build is read-only: the Session's words, 找你, 「它派出的」 and
  「去它的对话」. 「问它一句」 comes later.

### 4.5 The list, 找你: `AsksList`, `AsksPopover`, `AsksSheet`, `AsksEntry` (`kit/board/stack.tsx`)

Everything that waits on the reader, one Bot's or one matter's. It opens from
the tail under a Bot in the summary, from 「N 件找你」 on its lane head on the
board, and from `AsksEntry` above the composer in that Bot's conversation. On
the page of one matter it sits in the page (section 4.8).

**Head.** For one Bot: its face and 「{name} 找你」. Otherwise 「找你」. Away from
现场 (a conversation, the page of one matter) the head ends in a link, 「现场 ↗」.

**Groups**, in this order, each named once:

| Group | Holds | Name |
| --- | --- | --- |
| 停着等 | Asks that want a reply and whose author has stopped for them | Warm dot, semibold ink |
| 今天 | Asks that want a reply today | Ink dot, semibold ink |
| 不急 | Asks that want a reply, no hurry | Muted, no mark |
| 看一眼 | Asks that are only worth a look | Muted, no mark |
| 你回过 | Asks the reader replied to and their author has not closed | Muted, no mark |

- A desktop names a group in a gutter to the left of its rows: 92 px wide in
  Chinese, 120 px in English ("Worth a look" is the longest name). A phone names
  it on a line above its rows.
- A group with no rows is absent. A hairline separates groups and a lighter one
  separates rows.
- Inside a group the newest row is first.

**A row** is the ask:

- Its subject, at most two lines. Semibold; medium for one only worth a look;
  medium and muted once replied to.
- Under it, who raised it and when: the title of the dispatched Session (left
  out when the Bot itself asked; led by the Bot's name where the list is not one
  Bot's), then the age.
- The buttons the message itself carries, as the shipped small secondary button
  (36 px high, 13 px, medium), so the subject stays the only semibold thing in a
  row. A phone puts them under the words, and they wrap. A desktop puts them to
  the right of the words, unless there are more than two or their labels are
  long (one over 14 characters, or over 22 together): then they go under the
  words there too, and × stays at the row's top right.
- × at the right end: 清掉.
- The row opens the message in its conversation.

**A replied row.** After a tapped button or a reply bound to the message, the
row moves to 你回过 and its line under the subject starts with the fact, in
ink: 「你 {at} 回过」, or 「你 {at} 回过：{text}」 with the button's label. Its
buttons are gone; × stays. The build holds the row where it was for about a
second before it moves.

**Clearing.** × takes the row out. A line at the list's foot, below the rows and
not scrolling with them, says 「清掉了「{subject}」」 with 撤销 at its right end. It
names the last cleared row only.

**When the list was cut.** The read keeps a limited number of open rows. When
it had to leave some out, one muted line stands at the end of the rows, above
the foot: 「更早的没有列出」. And every count made from the list carries a plus
after its numeral while that holds: 「12+ 件找你」, 「还有 7+ 件」. A count that
undercounts in silence is a defect at any size. The server never leaves out a
row that still wants a reply: it cuts replied rows first, then rows worth a
look, the oldest first (Product, 2026-12-21).

**When it did not go through.** A tap on a button, a clear or an undo that
fails is one line at the foot, above the undo line, in `destructive-ink`:
「没发出去，再点一次」, 「没清掉，再点一次」 or 「没撤销，再点一次」. The row is back as
it was. The line goes with the next action that succeeds. The foot is where the
list says what just happened.

**No field for a typed reply.** A row without buttons opens its message, and the
reader answers there with the context in front of them; the composer says which
ask their words answer (section 4.10).

**Times** come from the product's relative-time helper (「3 小时前」, 「1 天前」).

**Empty**: 「没有事找你」 under the head.

**Shells.** Desktop: the shipped popover surface, 576 px wide, under whatever
opened it (above the entry in a conversation). Phone: the shipped bottom sheet
over the shipped dialog scrim, at most five sixths of the screen; the rows
scroll and the foot stays.

`AsksEntry` is a small pill above the composer: 「N 件找你」, led by the warm dot
only when one of those asks has its author stopped. It is absent when N is 0.

### 4.6 The compact decision row: removed

`DecisionRow` is gone. A row of the list is the ask itself (section 4.5), and a
question with two short answers is the message's own buttons.

### 4.7 Decision card, full: `DecisionSheet`, `DecisionSheetPhone` (`kit/board/decision.tsx`)

**It has no way in at present.** An ask opens its message, and what can be
answered in one tap is answered on its row. The card (approved 2026-12-19) is
kept in the kit, and its frames are `proposed` again with a note, as material
for an ask that needs more than buttons: several questions, or an approval with
Passkey. Do not build from it.

What it is: a small form that carries its own background, for a reader who has
not seen the thread. The asking Agent writes each background line in at most
two phone lines; depth lives behind 「问它一句」 and 「看原文」.

| Part | Content |
| --- | --- |
| Head | Who asks (Bot, then the dispatch chain or where the material came from), the title, the hold line (`Hold`: warm dot when a Session has stopped for it, an ink dot when it is for today, plain grey when there is no hurry) |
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

### 4.8 The page of one matter: `MatterHead`, `Steps` (`kit/board/matter-head.tsx`)

A Bot can write a Show Page about one thing it runs (a release, an incident).
The page is built from the board's own pieces, so the two read as one family.
It has three bands:

| Band | Content |
| --- | --- |
| The Bot's words | Who wrote them and how long ago, the matter's name, one sentence of where it stands, and the dates ahead (`Steps`) |
| 找你 | `AsksList` for this matter only, in a sheet of the page's glass: the same groups and rows as everywhere, each row naming its Bot and Session, the head ending in 「现场 ↗」. What waits on the reader appears here and nowhere else on the page |
| The board | `Board` on a desktop, `BoardPhone embedded` on a phone, holding only the Sessions that work on this matter, whichever Bot runs them |

- The first band is all the Bot writes. The list and the board are live, as
  they are on 现场.
- When nothing about the matter is listed, the 找你 band is absent and the board
  follows the Bot's words.
- `Steps` uses the board's marks: grey is behind us, mint is what is being
  worked towards, a ring is still ahead. A hairline runs from each date to the
  next.
- Lane heads carry no 「N 件找你」 here (`asks={false}`): the list is on the page.
  A card keeps its warm dot and its 「找你」.
- Column heads carry no counts here (`counts={false}`). A matter has few
  Sessions, so every card is in view and a count would only repeat the cards
  under it. A desktop head is the mark and the column's name, in semibold ink
  where the column holds cards. An empty column's head steps back as a whole:
  medium weight, `muted` at 60%, its mark at 35% opacity, so a red mark over
  nothing does not call. A phone cell is the name over its dots. On 现场 itself
  the board keeps its counts.
- Desktop: the bands sit on the board's four columns. The words take the first
  two and the dates start where the third begins.
- Phone: one column. The board is one part of the page: the strip, then one
  column with the next showing its edge. It opens on the first column that has
  cards.
- The page uses the console glow as its background, so the glass reads as it
  does on the board.
- The Show Page window and route that hold the page are the shipped ones,
  unchanged.

Open: how a Session and an ask come to belong to a matter (the Bot names them,
or they are tagged when dispatched) is not decided. The page only needs the two
lists.

### 4.9 A request to the Vault as an ask (proposed): `Subject` (`kit/board/subject.tsx`)

An Agent asked to use a secret, to sign with one, to delete one or to be given
one, and the request waits for the reader's approval until it expires. The
shipped Inbox lists these in a block of their own; with 现场 they are part of
找你, so there is one place for what waits on the reader.

- **Where.** In the list, a row in 停着等: the request itself is what cannot go
  on. It is usually the newest there, so it leads. On the summary it is a line
  with the warm dot like any other in that group, and it counts in 「还有 N 件」
  and 「N 件找你」.
- **Subject.** Written by the interface from the request: the shipped word for
  its type (使用密钥, 签名, 删除请求, 填写密钥), a dot, and the secret's name in
  the monospaced type a name has everywhere. A signing request whose summary
  withholds the name keeps the shipped line 「签名请求 · 点审阅查看详情」.
- **Under it**: the Session that asked, then when the request expires
  (「28 分钟后过期」, 「6 天后过期」) in place of its age. An approval usually has
  minutes and a secret to be given has days, so the row reads the request's own
  expiry and assumes neither. A request with no expiry shows its age.
- **One button**: 审阅, or 填写 when a secret is to be given, with a fingerprint
  when approving takes the Passkey. It opens the shipped approval dialog;
  nothing of that dialog is redrawn.
- **No ×.** Only approving, denying or expiry end a request, so there is nothing
  to clear and no 你回过 stage: the row leaves when the request is decided. The
  place of × stays empty, so the buttons of a list line up.
- **Its Session is not drawn as stopped.** An Agent may go on with other work
  while its request waits. The Session's card says 「找你」 and keeps its own
  mark; the warm dot is for a Session that says itself that it has stopped.
- **A request in no Bot's lane** (from a Session of no Bot, or from the command
  line) has no Bot to sit under, and neither has a message with an envelope
  from such a Session. So 现场 gets one more lane, the last: 「其他会话」, the
  Sessions the reader started themselves. It is named instead of faced and has
  no sentence. On the summary it is a strip with its dots, its lines and its
  tail; on the board a lane with its cards and 「N 件找你」; its list is titled
  「找你」. These Sessions have a state like any other (the system knows it), so
  no work and no ask is out of reach. They have usually written no
  self-description, so a card there is its title alone (section 4.2). The lane
  is absent when no such Session is active today and none has an ask. The count
  beside the page title counts Bots only.

The data comes from two reads that the interface joins: the list of open
envelopes, and the pending Vault requests it reads today (which name the
requesting Session; the lane is found the same way as for an envelope).

Decided by Product (2026-12-20): the subject uses the shipped type words; the
strip and the lane head for asks in no Bot's lane, under the name 「其他会话」
until the owner has seen it; and pending device requests (an alarm or a
reminder waiting to be confirmed on a device) stay in the shipped block under
the summary, which shows only them once Vault requests are part of 找你:
waiting on a device is not proof of waiting on the reader.

### 4.10 A typed reply to an ask (proposed): `ReplySign` (`kit/board/reply.tsx`)

A typed message closes nothing by itself: the interface does not guess which
ask it answers. So a reply in words is bound to an ask only when the reader can
see that it is.

- **When.** The reader opens a row that still wants a reply. The conversation
  opens at that message, and the composer carries the sign. Nothing else arms
  it: the web conversation has no gesture for replying to one message today, and
  if one is added it arms the same sign.
- **What.** One small piece above the composer's box, in the row where staged
  files sit and drawn as they are (the shipped chip): 「回复」 in muted ink, the
  ask's subject, and ×. One line; a long subject ends in an ellipsis.
- **Sending** (typed or spoken) binds the message to that ask. The sign goes,
  and the row moves to 你回过 with 「你 {at} 回过」 and none of the words: they
  are in the conversation.
- **A fact, not a closure.** A tapped button and a sent reply both record one
  thing: the reader answered. Neither closes the ask. The row stays listed, in
  你回过, until its author closes it or the reader clears it; a build must not
  make it vanish on send.
- **×** makes the message an ordinary one. Nothing is recorded on the row.
- One sign at a time: opening another row of the same conversation replaces it.
- It stays with the unsent draft of that conversation, as a staged file does,
  and goes when the ask is closed meanwhile (its author wrote again, the row was
  cleared, one of its buttons was tapped).
- **Closed under the reader's hands**, it says so before it goes: the sign's
  words give way, in the sign's own place, to 「这件事已结束，将按普通消息发送」
  (muted, no ×), for 5 seconds or until he sends, and then it leaves as the
  sign leaves. The line is worth showing because it changes what he does: the
  question is over, and he may not want to send an answer at all.
- A row that is only worth a look, a replied row and a request to the Vault arm
  no sign: there is nothing to answer in words.
- A reply may be words, files, or both: a screenshot alone is an answer. With
  files the sign is the first piece of the row of staged files, as tall as they
  are, and whatever is sent is bound to the ask. Send is available whenever an
  ordinary message could be sent.

### 4.11 One level: the board at the size of a working instance

Approved by the owner on 2026-12-21 (「按这个改」), on stills of his own Sessions
of that morning in this form beside the board as built: the desktop board with
the line each Session had written about itself, and phones of the summary, the
first column and 今天完成. Product had agreed the same morning. Built behind
the switch. Still to show him when it runs on his own data: his own Sessions
standing in 其他会话, and what a line under every card would cost.

**Why.** The board was drawn for forty Sessions. On an instance in daily use,
one morning, 329 Sessions had run since midnight: 318 of them started by
another Session, 279 under one Bot, 262 with a single Turn. Over fourteen days
a day had 97 to 318 Sessions, a third of them single runs. With a card for
each, a lane shows leaves the reader does not know and hides the leads he does
know behind the fold line, because a lead between two Turns counts as
finished. What stays
small every day is the first level: 16 to 45 Sessions a Bot's own Session
started itself, and 16 to 46 with nothing above them.

**The form.**

- One level. A lane holds its Bot's own Session (while that is not finished)
  and the Sessions that Bot started itself. What those started is not on the
  board: it is on their card.
- **The dot row.** A card with Sessions under it today carries them as one row
  of dots, the summary's dots: red stuck, mint working, a ring waiting, grey
  finished, in column order. 6 px dots, 3 px apart inside a state, 10 px
  between states, on one line that never wraps, its left edge on the title's
  text, 4 px above. It is the card's last line on both card sizes. Working
  dots pulse as in the summary. Where not everything is drawn (by width, or
  because the feed cut its list) the row fades out over its last third. No
  numeral: three counts on each of twelve cards would be thirty-six numbers,
  and the exact list is one tap away. A screen reader hears the counts.
- **A card opens its Session's panel**, where what it started is a list
  (section 4.4). Depth is in the panel; the board never changes level.
- **Where a card stands.** In 推进中 while its own Turn or anything under it is
  running: by its own Turn a lead would hop between two columns every few
  minutes. Otherwise its own state places it, and its own ask comes first, as
  in section 4.2.
- A first-level Session that had no Turn of its own today is a card all the
  same when something under it ran today: in 推进中 while anything below runs,
  otherwise in 今天完成. Without it a tree whose top was quiet would vanish.
  Its dots say why it is there. (To be looked at on real data in the first
  build: the age such a card shows, and where one stands that waits on a Watch
  or a Task of its own.)
- **What rises.** A deeper Session becomes a card of its own, in its Bot's
  lane, on a fact that concerns the reader: it holds an ask that still wants
  his reply; he wrote in it; someone surfaced it (visible or pinned); or its
  last Turn failed and the Session that started it is gone. It says 「X 派出」,
  on a dense card as its second line. 「X 派出」 is one line wherever it stands,
  and when it does not fit, X takes the cut and the ellipsis and 「派出」 stays
  (「[产品经理 -> 看板负责人] 你负责… 派出」): the meaning is in the last word,
  and a line cut before it reads as a second title. It keeps its dot on the
  card it came from, warm when it has stopped for the reader, and the row's
  label says so.
  A failed run whose dispatcher is alive is a red dot there and no card.
- These are system facts. "More than one Turn" is not used: a dispatcher that
  prompts its reader twice makes two.
- **Folding.** Every column of a lane shows at most five cards, then
  「还有 N」, on both sizes; on a phone, five of a Bot in a column. A card that
  has stopped for the reader or carries an ask stays in front of the fold,
  also when there are more than five of them: what wants him is never behind
  a fold line.
- **Counts.** Every numeral on the board counts cards: the four heads, and the
  title, which is their sum (「9 位伙伴 · 17 个会话」). What is under a card is
  its dots and is counted nowhere on the board. (The stills the form was
  approved on showed the day's total in the title, 331 over 33 cards. On the
  first build that read as two numbers for one noun, and the total also
  counted Sessions drawn nowhere.) When the feed left cards out, the numerals
  it touches carry the plus the cut list uses: the title's number and the
  head of each column that lost cards (「13+」).
- 其他会话 the same way: the Sessions with nothing above them that belong to
  no Bot, each with its dots.

**A Session without a name** (Product, 2026-12-21). A card or a row never
shows a token of the prompt. It shows the Session's goal line, the string
`vibe who` shows as its goal: the first line of what it was asked. One source
for the command line and the board, no model, no new field.

- It is drawn exactly as a title is: the title's type and the title's own
  cuts, no badge and no word for "unnamed". A full card and the panel's
  heading give it at most two lines; a dense card, a panel row, the panel's
  path and the X of 「X 派出」 give it one. The layout cuts it, at the end, with an
  ellipsis; never a fixed number of characters. On a phone that is about 30
  汉字 or 60 Latin characters on a full card and about 20 or 40 on one line.
- With no goal line: 「X 派出」 is the title, on one line also where a title
  may take two, and a risen card does not repeat it as its second line. Under
  「它派出的」 in X's own panel such a row reads 「未命名会话」: 「X 派出」 there
  only echoes the label. With neither a goal nor a dispatcher: the product's
  shipped word for a Session without a title, 「未命名会话」. Never the id.

**The feed** gives the first level and what rises; on each card the states of
what is under it today (a capped list and the true total, for the fade);
推进中 by the tree; and, for the panel, one Session's direct dispatches as a
second read.

**What the form does not solve.**

- Titles. A dispatched Session's title was the first words of the message
  that started it, cut off mid-word, until someone named it. The dispatcher
  names what it starts (`vibe agent run --title`); and where it did not, the
  board shows the goal line, below.
- A Session the reader started himself belongs to no Bot and stands in 其他会话,
  last and without a face, even when it is the one he works with most. Left as
  it is until the owner has seen it.

## 5. Copy

Chinese is the copy. English is a working translation whose only job so far is
to prove the layout holds; the English name of 现场 is open ("Board" stands in).
A phone column name has about 70 px now that there are four: "Done today" fits
with the cell's side padding cut, as the English frames do.

Keys used by the kit (`kit/board/copy.ts`):

| Key | zh | Working en |
| --- | --- | --- |
| `live.title` | 现场 | Board |
| `live.count` | {bots} 位伙伴 · {sessions} 个会话 | {bots} Bots · {sessions} Sessions |
| `live.phase.stuck` | 卡住 | Stuck |
| `live.phase.go` | 推进中 | Working |
| `live.phase.wait` | 等待中 | Waiting |
| `live.phase.done` | 今天完成 | Done today |
| `live.asks` | {n} 件找你 | {n} for you |
| `live.clear` | 没有事找你 | Nothing for you |
| `live.asks.title` | 找你 | For you |
| `live.asks.of` | {name} 找你 | From {name} |
| `live.asks.more` | 还有 {n} 件 | {n} more |
| `live.asks.looks` | {n} 条看一眼 | {n} worth a look |
| `live.asks.replied` | 你回过 {n} 件 | {n} you replied to |
| `live.when.blocked` | 停着等 | Stopped |
| `live.when.today` | 今天 | Today |
| `live.when.whenever` | 不急 | No rush |
| `live.tier.read` | 看一眼 | Worth a look |
| `live.tier.answered` | 你回过 | You replied |
| `live.asks.youReplied` | 你 {at} 回过 | You replied {at} |
| `live.asks.youRepliedWith` | 你 {at} 回过：{text} | You replied {at}: {text} |
| `live.asks.clear` | 清掉 | Clear |
| `live.asks.cleared` | 清掉了「{subject}」 | Cleared “{subject}” |
| `live.asks.undo` | 撤销 | Undo |
| `live.asks.failed.answer` | 没发出去，再点一次 | Not sent. Try again. |
| `live.asks.failed.dismiss` | 没清掉，再点一次 | Not cleared. Try again. |
| `live.asks.failed.undo` | 没撤销，再点一次 | Not undone. Try again. |
| `live.asks.toBoard` | 现场 | Board |
| `live.reply.to` | 回复 | Reply to |
| `live.reply.remove` | 不作为回复 | Send as an ordinary message |
| `live.reply.closed` | 这件事已结束，将按普通消息发送 | This is closed. Your message will send normally. |
| `live.asks.truncated` | 更早的没有列出 | Earlier ones are not listed |
| (with the panel's build) | 它派出的 | Started by it |
| `live.asks.others` | 其他会话 | Other Sessions |
| `live.asks.expires` | {left}后过期 | expires in {left} |
| `live.expand` | 展开 | Open |
| `live.collapse` | 收起 | Close |
| `live.more` | 还有 {n} | {n} more |
| `live.empty` | 这一列现在没有会话 | Nothing here right now |
| `live.card.from` | {who} 派出 | from {who} |
| `live.card.stuckOn` | 卡在 {what} | Stuck on {what} |
| `live.card.waitFor` | 等 {what} | Waiting for {what} |
| `live.card.finds` | 找你 | for you |
| `live.panel.wrote` | {age}写的 | it wrote this {age} |
| `live.panel.finds` | 找你 | For you |
| `live.panel.ask` | 问它一句… | Ask it… |
| `live.panel.toChat` | 去它的对话 | Open its chat |
| `live.panel.close` | 关闭 | Close |
| `live.matter.wrote` | {age}写的 | wrote this {age} |

A request to the Vault (section 4.9) uses the shipped words:
`vaults.requests.access`, `.sign`, `.delete` and `.provision` for its type,
`.detailsOnReview` for a summary without a name, `.review` and `.provideAction`
for its button. The kit carries them as `live.vault.*` only because a kit
cannot read the product's catalogue.

Gone with the one concept: `live.phase.you` (等你), `live.card.asksYou` (问你),
`live.panel.asksYou` (它问你).

**One word.** Everything that waits on the reader is 找你: the list's title, the
count on a lane head, the word on a card and in the panel, 「没有事找你」. 等你 is
not used anywhere. 停着等 is not a second concept: it names the group of asks
whose author has stopped, as 今天 and 不急 name the other two.

Written by the Agent, not by the interface: an ask's subject and the labels of
its buttons; a Session's title, its sentence and its self-description; a Bot's
one sentence. A subject may be up to 120 characters; the interface gives it two
lines and cuts the rest with an ellipsis, so the guidance Agents get should aim
for about 30 Chinese characters or 60 letters, the decision first.

The decision card (section 4.7; not built) draws these in Chinese only:

| Proposed key | zh |
| --- | --- |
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
- In flight the handle is above both layouts, plate and words together. It has
  no blur while it moves, so it flies on an opaque face: a backing in
  `live-raised` comes in as the foot leaves the sheet (`ss(0.05, 0.35)`; on the
  fast duration when a flight starts from the open pill) and fades into the
  pill's glass on the base duration once the board is open. A short summary
  sends the handle across the column in front, and no card may show through it
  or lie over its plate.
- There is no other open or close control on the screen. Back (the browser's,
  Android's, the iOS edge swipe) closes the open board, as a tap on the pill
  does: opening is the summary growing in place, not a page the reader went to,
  so Back must not leave the Inbox while the board is open.
- Closing puts the reader back where he opened it: the Inbox at the scroll it
  had when 展开 was pressed, so the handle lands where he picked it up and the
  Inbox's own list starts right under it. A summary taller than the screen is
  opened from its foot, and that is where closing returns; from the top it
  returns to the top. The board's own scroll never carries over. If the summary
  changed height meanwhile, the handle's place on screen is kept, not the
  scroll number. No scroll before opening and no jump after the flight.

## 7. Opening and closing: the summary grows into the board

The reader must be able to follow each thing from one form to the other. Each
Bot's row and its dots are recognisably the same objects before and after.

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
| An ask line, and the tail | Nothing: the board shows work. They fade where they stand, and 「N 件找你」 fades in on the lane head, riding with it |
| A Bot's strip of glass | Its lane; the head strip becomes the heads capsule |
| The foot | The floating pill |

Rules that keep the flight readable:

- Pair only what is in front of the viewer. On a phone only the column in front
  pairs with the summary; the next column's edge fades in where it stands.
- Nothing crosses. The Bots keep their order from the summary in every column
  of the board, so a face and a name only ever travel towards their own place.
  The one edge that is crossed is the heads capsule's top: the title 「现场」
  is inside the summary's plate and above the board's capsule.
- No card prints through another. Cards grow from dots that sit close
  together, so mid-way they overlap. For the whole flight, opening and
  closing, every card of the board carries the opaque face of a card that
  changes column (the `live-raised` backing of section 3.1), the quiet ones
  too, and the cards stack by column, a later one above an earlier one (卡住,
  推进中, 等待中, 今天完成). So a card hides the end of its neighbour instead
  of showing through it. Once the board is open the backing fades out on the
  base duration and a quiet card is translucent again; closed, nothing of it
  is left.
- 「N 件找你」 belongs to its lane head. It takes the head's travel, the same
  offset as the name, and keeps to the right end of the plate while the plate
  widens, so it is never outside its lane; it fades in with the last pieces,
  when the plate has nearly reached its width, and closing it leaves with the
  first.
- A travelling piece is never clipped by its own parent: a name that truncates
  at rest has that clip lifted for the length of the move, like any ancestor
  that clips.
- An ask is not a card, so no line travels. The lines and the tail fade where
  they stand, with everything else that only the summary has, and every card
  grows from its dot.
- A piece with nowhere to go leaves early and in place. Pieces of one sheet stay
  edge to edge all the way: a Bot with nothing in the phone's front column
  closes up between its neighbours.
- Each piece of glass is a plate with two layers, the summary's look fading out
  and the board's fading in. No shadow or tint is animated.
- A flight can be caught mid-way and reversed.
- On a phone a card waits for a head that travels across its place. In the
  front column, a card that a travelling head crosses starts to fade in only
  when that head's name no longer lies on the card's text (the card's box less
  its padding), never before `p` 0.5, and is whole at 1; closing runs the same
  curve backwards. A card no head crosses keeps `ss(0.5, 1)`. A face may touch
  a card's edge; a name on text may not.
- The feed stands still for the flight. The summary and the board keep the
  Sessions they had when it began, also while the handle is held; a change is
  applied at rest, where the card travels with its cue (section 3.1).
- What comes in where it stands waits for what travels across its place. The
  rule for a card and a head on a phone holds for every standing piece: the
  title, the heads capsule, a compact head. It starts to come in only when no
  travelling name or card lies on its box, never before `p` 0.5, and is whole
  at 1; closing runs it backwards.
- A lane with no row in the summary (a Bot with nothing today, section 4.1)
  opens up between its neighbours, the reverse of a strip closing up, and its
  head comes in with what only the board has. The sheet stays edge to edge.
  That head is a standing piece and waits like the others: it is not drawn
  until no travelling face or name lies on its box and its own plate has
  opened to the head's height.
- The Inbox's own content under the summary (its head, filter and rows; on a
  phone the search field and the tab bar too) counts as what only the summary
  has: out on `1 - ss(0, 0.35)`, so nothing is behind the handle once its face
  is whole.
- From a scrolled summary, on a desktop: both layouts are measured where they
  are on screen (the summary as scrolled, the board at its top) and every lane
  moves on the same progress. The sheet moves as one, edge to edge, and the
  lanes whose rows were above the top edge come in over that edge with it. The
  title and the capsule wait, by the rule above.
- From a scrolled summary, on a phone, nothing pairs. A phone's board has no
  lane plates, so nothing holds the pieces together once the summary's head
  strip is out of view. The summary goes out where it stands on
  `1 - ss(0, 0.35)`, the board comes in where it stands on `ss(0.5, 1)`, and
  only the handle travels, opaque, under the finger. The brand bar outlasts the
  summary (`1 - ss(0.35, 0.5)`), so a row scrolled under it never shows through
  it. From the top of the summary the flight is the approved one.

**Numbers.** `ss(a, b)` is a smoothstep of `p` between `a` and `b`.

| Thing | Value |
| --- | --- |
| Spring | stiffness 190, damping 27.5, mass 1; rest at 0.0015 distance and 0.02 speed |
| Drag starts | After 6 px of movement; less is a tap |
| Release | Faster than 0.3 px/ms: go the way of the flick. Slower: open if `p` > 0.5, else close |
| Full travel | The distance between the two handles, so it grows as the summary gets shorter. In the prototype on the heavy day: about 520 px on a desktop (1440 × 900), about 330 px on a phone (390 × 844), both measured before the summary listed asks. On a phone that day the present summary is 54 px taller, so its travel is that much shorter |
| Dots | Lead on `ss(0, 0.62)` |
| A card growing from its dot | Scale 0.3 → 1 on `ss(0, 0.9)`, opacity on `ss(0.06, 0.5)` |
| What only the board has | Fades in on `ss(0.5, 1)`; the last pieces, 「N 件找你」 among them, on `ss(0.82, 1)` |
| What only the summary has (ask lines and the tail among it) | Fades out on `1 - ss(0, 0.35)` |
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
the form without counts moves fewer pieces and was not measured again, and
neither was the present one, in which no line travels.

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
- Opened, the scroller already stands at the first column that has cards
  (section 4.3): it is placed there before the first frame, not scrolled.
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

One group in `ui/src/index.css`, with a value for each theme:

| Token | Use |
| --- | --- |
| `--color-warm` | The dot of an ask whose author has stopped for it, and of the Session that wrote it. The same in both themes |
| `--color-live-raised` | The face of what is raised on the board: a full card (at 90%) and the picked cell of the phone's strip. White in light; in dark `#1a1b28`, one step lighter than the lane under it |
| `--spacing-live-column`, `--spacing-live-peek` | A phone column's width and the edge of the next |
| `--shadow-live-sheet`, `-strip`, `-foot` | The summary: the whole sheet, a strip's hairline, the handle's edge |
| `--shadow-live-lane`, `-float`, `-cell` | A lane, a floating blurred piece, the strip's raised cell |
| `--shadow-live-card`, `-card-quiet`, `-card-open` | A full card, a two-line card, the selected card |
| `--shadow-live-panel` | The side panel |

Everything else uses the existing scales. Each shadow has a light and a dark
value (`--live-*`, set beside the product's elevations).

**Dark** is the same pieces drawn by the product's dark rule, not light
inverted:

- A piece of glass has a faint white hairline around it and along its top,
  where light has a white highlight and a blue-grey shadow.
- Black shadows sit only under what floats: the column heads, the strip, the
  handle, the panel, a full card.
- A full card is lighter than its lane (`live-raised`); a quiet card is
  see-through with a fainter ring. So a Session that has stopped for the reader
  is still the solid card among the quiet ones.
- The mint refraction along a bottom edge is at about half its light strength:
  dark mint is the brighter colour.
- Marks, text and the shipped shells (popover, sheet, dialog) are the product's
  own in each theme.

Nothing in the components branches on the theme: the difference is in the
tokens.

## 11. Frames

75 frames in nine files. `approved` is what the owner himself was shown in its
present form.

| File | `approved` (the owner) | `proposed` (not seen by him yet) |
| --- | --- | --- |
| `board/glance` | `phone`, `phone-quiet`, `desktop`, `desktop-normal`, `desktop-quiet` (2026-12-20) | `phone-normal`, `desktop-en`, `phone-en` |
| `board/list` | `phone` (2026-12-20) | `desktop`, `desktop-cleared`, `phone-cleared`, `desktop-board`, `desktop-en`, `phone-en`, `desktop-many`, `desktop-many-en`, `phone-failed` |
| `board/board` | `desktop` (2026-12-20) | `desktop-open`, `desktop-en`, `phone`, `phone-wait`, `phone-open`, `phone-en` |
| `board/entry` | | `phone`, `phone-open`, `desktop`, `desktop-open` |
| `board/matter` | | `page`, `page-phone`, `page-quiet`, `page-phone-quiet`, `page-en`, `page-phone-en`, `window`, `phone` |
| `board/vault` | | `glance-phone`, `glance-desktop`, `list-phone`, `list-desktop`, `list-desktop-kinds`, `list-phone-kinds`, `list-desktop-others`, `open-desktop`, `open-phone`, `board-desktop`, `board-phone`, `list-desktop-en`, `list-phone-en` |
| `board/reply` | | `desktop`, `desktop-typed`, `desktop-files`, `desktop-long`, `phone`, `phone-long`, `desktop-en`, `list-after` |
| `board/decision` | | `desktop-1-brief`, `desktop-2-ask`, `desktop-3a-answer`, `desktop-3b-review`, `phone-1-brief`, `phone-2a-sent`, `phone-2b-answered`, `phone-3a-answer`, `phone-3b-voice` |
| `board/forms` | | `desktop-many`, `desktop-text`, `phone-many`, `phone-text`, `desktop-approve`, `desktop-passkey`, `phone-approve-brief`, `phone-approve` |

- On 2026-12-19 the owner approved the summary, the handle, the expansion, the
  warm dot and the glass on a prototype on his phone, and the board and the full
  decision card on earlier stills. None of that is withdrawn; what changed since
  is the model (section 2), and with it what several frames draw.
- On 2026-12-20 he chose the summary's present form and the list on phone
  stills of a heavy day: `board/glance/phone` and `board/list/phone`. The phone
  on a day with nothing for him, `board/glance/phone-quiet`, he approved the
  same day in the form before; it draws the same in this one and stays
  `approved`.
- The same evening he approved the summary on a desktop on all three days and
  the board in four columns on a desktop, on these frames: `board/glance/desktop`,
  `desktop-normal`, `desktop-quiet` and `board/board/desktop`.
- Everything else is drawn to the same rules and waits for his look: the
  summary on a phone on a normal day, the list on a desktop and after a tap and
  a clear, the board's open card and its phones, the entry above the composer,
  the page of one matter (which also waits for what a matter is), and all
  English frames.
- `board/decision` and `board/forms` are `proposed` because the card has no way
  in (section 4.7). They are not part of the flow and are not to be built.
- `board/vault` is a proposal he has not seen (section 4.9). Its `open-*` frames
  show the shipped approval dialog over the list.
- `board/reply` is a proposal he has not seen (section 4.10): the shipped
  conversation with the sign above its composer.

Some frames are drawn taller than a screen, because a frame cannot scroll:
`board/list/desktop*` (so the whole list shows under the summary),
`board/list/phone-cleared` (all five groups and the foot in one view), and the
`page*` frames of `board/matter` (the page at its full length; `window` and
`phone` show its top as the product would).

In `board/matter`, `window` and `phone` are the shipped Show Page window and
route; the iframe each holds opens `page` or `page-phone` from the same canvas,
so the page inside is the drawing itself.

The data in them is an invented team on the shell's demo Bots, in the
proportions of a real busy day: 36 Sessions (1 · 5 · 17 · 13) and 19 asks (15
want a reply, nine and six; three are only worth a look; one is replied to).

Every frame is drawn in both themes. The marks are the owner's word on the
light drawing; he has not seen any of them in dark.

The frames are stills. The moving parts (the expansion, the swipe) were approved
on a prototype outside the repository; sections 7 and 8 are their specification.

**The built board has frames of its own**, drawn from the shipped components
with fictional data and marked `shipped`: `board/glance-shipped`,
`board/board-shipped`, `board/asks-list`, `board/reply-shipped` and
`board/board-shipped-scale`. They are the drawings of what was ruled after the
table above, and no kit copy is drawn beside them:

| What | Frames |
| --- | --- |
| The one-level form (section 4.11): the dot row on both cards, a cut row fading, a risen card on both card sizes, 其他会话 with its dots | `board/board-shipped-scale`: `desktop-dots`, `desktop-dots-en`, `phone-dots-go`, `phone-dots-done`, `phone-dots-en` |
| The fold at five in every column, folded and unfolded | `board/board-shipped`: `desktop-c15-fold`, `phone-c15-fold`, `phone-c15-unfolded` |
| The Session panel with what it started, a row opened in it, its ask (section 4.4) | `board/board-shipped`: `panel-desktop*`, `panel-phone*` (they come with the panel's build) |
| The summary without an idle Bot, phone heads only where a Bot has a card, the cut list | `board/board-shipped`: `glance-c12*`, `desktop-c12*`, `phone-c12*`, `asks-truncated*` |
| A summary taller than the screen (the scrolled pull) | `board/board-shipped`: `desktop-tall`, `phone-tall` |

The owner approved the one-level form on stills of his own Sessions, which
stay outside the repository; the frames above draw the same form on an
invented team.

## 12. Not designed yet

- English: names and wording are a working translation; 现场 has no English name.
- A day with no Sessions at all, and loading and error states of the summary
  and of the list.
- The list's motion: a tapped row holding its place before it moves to 你回过,
  a cleared row leaving. And a list long enough to scroll inside its popover.
- An ask that needs more than buttons (several questions, an approval with
  Passkey): the full decision card is the material, and no way into it is
  designed.
- States ruled in words and not drawn: the unfolded quiet column and its
  「收起」; a lane that is its head alone; the board in the phone's form on a
  narrow desktop; the strip with five or more Bots (sections 4.2, 4.3).
- The flight from a scrolled summary on a phone pairs nothing (section 7). A
  pairing for it is to be tried on the prototype, and the late arrival of the
  capsule on a desktop looked at under a finger.
- What the board shows a Member of someone else's workspace.
