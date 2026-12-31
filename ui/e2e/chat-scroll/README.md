# Chat Scroll Stability

From `ui/`, install the Playwright browsers with
`npx playwright install chromium webkit`, then run `npm run test:chat-scroll`.

The fixture renders the shipped `ChatPage` inside the shipped phone `AppShell`
(the design shell's providers and network stub) on a 400-row conversation of
mixed rows: one-line asks, markdown lists, code, tables, chart images that size
themselves when they load, Harness callbacks, and execution-process chips. The
bootstrap holds the newest 50 rows; older pages are served from memory after a
configurable delay; a live row can be pushed over the event stream. No request
leaves the page, and no Avibe backend, credentials, or persisted state is used.

Fixture options beyond the defaults (the list is at the top of `fixture.tsx`):
`harnessTail` makes the newest rows Harness inputs, as a busy Session's tail is;
`entry=inbox` starts on the Inbox page, with `cardLag` rows between the card's
message and the newest, so a chat opens the way a tapped card opens it; `running=1`
starts with a turn running; `liveBootstrap=1` makes a later open read what the
page was told since; `showPage=1` remembers the Show Page as the chat's view; a
page can be given real-shaped rows through `window.__realRows` (an init script).

`recorder.ts` logs every frame (scrollTop, scrollHeight, where a reference row
sits in the viewport and in the content) and every programmatic scroll of the
transcript, with the function that made it. It changes nothing the product does.

## Change contract

Each case fails on the code before the fix and holds one way the transcript used
to move under the reader:

- An upward fling gets the older page while there is still history above the
  reader. It never waits at the top for the page, and starting the load moves
  nothing.
- The reading position holds within a pixel through every older page, the
  300-row retained-window cap, and the images that arrive with each page.
- An image that loads in the row across the top edge does not move what the
  reader sees.
- An image that lands above the reader while they scroll is compensated. It is
  not taken for the reader's own position.
- Following the latest message ends on the reader's own scroll (a finger, the
  wheel, a key, a held pointer, or the momentum after them), or on an input-less
  scroll of a settled page (2 s after the open) whose geometry has not moved for
  600 ms: that is assistive scrolling (VoiceOver, Switch Control, Voice Control,
  Full Keyboard Access), which sends none of those events and must still be able
  to read history. An input-less scroll while the open settles, or with the
  geometry moving, is a layout shift or a late delivery and never leaves the
  bottom, however far up it looks (`open.spec.ts`).
- The reader's own scroll is not written back when a row commits before that
  scroll's event (asynchronous scrolling on iOS and WebKit).
- A reader starting to scroll up is not pulled back to a tail that is still
  streaming.
- Following the tail, opening something (a disclosure control, `aria-expanded`)
  holds it where it was tapped and stops following, so the next row does not
  pull it away. A plain tap keeps following.
- The way back to the latest message (the down-arrow) is a glide the reader
  sees, 250–350 ms and slowing as it lands; from far up it first cuts to a
  screen above the bottom. At the bottom it follows the tail again. Any input
  from the reader stops it where it is, and under reduced motion it is a cut.
- Rows mounted after a chat opened on its skeleton appear at once instead of
  fading in from blank.
- A chat opened from the Inbox draws the one message its card carries, then the
  history above it. A reader who pulls up at once stays on the paragraph they
  read, and the history waits while the transcript moves or a finger is on it.

Chromium runs with iPhone 13 emulation and real touch input through CDP (drags
and flings). Playwright's mobile WebKit takes no wheel or touch scrolling, so
WebKit runs at the phone's size with the wheel. Neither is iOS: the top
rubber-band, a scroll write under a finger, and iOS momentum need a device. The
query parameters the fixture reads are listed at the top of `fixture.tsx`, so the
same page can be driven on a phone.
