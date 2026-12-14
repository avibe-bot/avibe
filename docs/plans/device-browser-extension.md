# Agents use the browser on the user's devices through an Avibe extension

Status: proposal, third design round (2026-12-10, after the second review and the owner's decisions of 15:12, 15:18, 15:20 and 15:28; revised 2026-12-11 after the owner's feedback of 10:42, the name confirmed at 10:53, and the scope set at 13:22). Nothing built. Owner: Max (since 2026-12-09); design first, build after the design review.

Issue: https://github.com/avibe-bot/avibe/issues/4862

It replaces the direction text of #2613 (closed 2026-12-03). The device model it plugs into (linking, trust tiers, leases, streams, and a lease's binding inside the instance to a Session and its current run chain) is the #4510 architecture; this document owns what the user sees and the product rules, and points to the architecture for mechanisms.

## What a user gets

An Agent can work in the browser the user already uses, on any of their computers, with the sites that browser is signed in to. The instance and the browser are often on different machines.

The first time (2026-12-11), a task brings it up:

1. In a chat, the Agent needs a browser and none is connected. The chat shows a card, "This needs your Chrome", with "Install the Avibe extension", which opens the Chrome Web Store (`chat/install-card`). The second way in is Settings › Devices › Add a device › Browser (`settings/add-browser`).
2. Once installed, the user clicks its icon and signs in to the Avibe account (at avibe.bot).
3. The extension lists the instances the account belongs to, each with its full origin and the account, each ticked by default. "Connect selected (N)" connects the ticked ones, each separately, and the popup shows each one's result; "Not now" connects none and leaves a Connect button in the popup.
4. "Done" closes the popup. Opening it again shows where things stand, for example Max connected and CoinSummer not connected, with Retry.
5. The card in the chat turns "Connected" by itself and the Agent carries on. The browser is now a row in Settings › Devices of each connected instance and in `vibe device list` there.

Each time:

1. In a chat, the Agent asks for a tab. The chat shows a request card: which browser, what to do, the time it is valid until (5 minutes after the ask), Cancel.
2. On the tab to hand over, the user clicks the extension's icon. The popup answers one specific request: the instance and its origin, the chat's title, the Agent, the same valid-until time, and what the Agent may do with the tab. "Hand over this tab" or "Decline".
3. The tab moves into the Avibe tab group and the Agent works there. The chat keeps one record of the hand-over with each step and the site, marks sign-in pages, payment pages and first visits, and a bar above the composer shows Take back.
4. Before sending or deleting, the Agent asks in the chat. At a payment, a password change or two-step verification it stops, leaves the page open and says "Yours to finish". At a sign-in or a CAPTCHA it stops and hands the tab to the user.
5. There is no time limit. It ends when the user takes it back (in the popup, in the chat, with Chrome's own Cancel, or by emptying the group), when the Agent finishes and hands it back (the chat's current run of work ends: its run chain, the turn and the continuations it registered), or when the browser, the computer or the instance goes away. The popup, the card and one end record in the chat say which.

Or, with "Use this browser without asking" turned on for that browser (off by default), the Agent opens its own new tabs without a card or a click; see "Use without asking" below.

## Decided by the owner

- **One Avibe extension** is the route. A separate browser profile does not meet the need: the value is in the sessions the user already has.
- **The scope is the tab group, not the site** (2026-11-30): every tab in the Avibe group can be operated, on any site; a tab dragged in joins, a tab dragged out leaves, a page opened from inside the group joins. No per-site prompt. The consequence is accepted: inside the group the Agent can reach any site that browser is signed in to.
- **Sign in once, every instance of the account** (2026-12-10). The extension signs in to the Avibe account in its own interface, lists the account's instances, and links each one after one confirmation. The account service only signs in and lists instances; it never holds a link or carries page content. Each instance issues and revokes its own link. An instance that appears later is never linked silently: the popup asks. On an organization instance only runs acting for this account may use it (D1). Mechanism: architecture §4.1.1.
- **A tab the user already has open is handed over only by the user's own click in the extension's popup**, answering one specific request that names the instance, the chat and the Agent, whatever the "use without asking" switch says. A sentence in the chat, the Agent, page content, a scheduled Task or another device cannot hand such a tab over.
- **Use without asking** (2026-12-10 15:12, 15:18, 15:20, 15:28; named 免确认 on 2026-12-11 10:53; switch label shortened at 14:40): a standing per-browser switch, "Use this browser without asking" / 「免确认使用这个浏览器」, off by default. With it on, a run the user started (their own message, their voice device, their scheduled Task) opens its own new Avibe tab group with no card and no click. This **changes the round-1 principle "no use without the user present"** for that new group: the switch set in advance replaces the click. See "Use without asking" below; it is question 5 for cyh and security.
- **Only the user's own turns** (2026-12-11 13:22): this version uses the browser only for runs the user started: their own message, their voice device, their scheduled Task. A run started by someone else (in an IM group or through another person's message) does not use this browser, with or without asking, and no card asks the user to allow it. Letting other people's requests reach the user's browser is deferred until Bots on several instances can talk to each other.
- **No separate manage page** (2026-12-11 15:18, 15:22, 15:34): the popup's "Manage instances" page and its footer entry are gone; the footer shows only the extension version ("v1.0.0"). Disconnect moved onto each connected instance row of the main view (hover, touch, keyboard focus); the instance using the browser says first that disconnecting takes the browser back too, and other instances are not affected. Switching accounts ("Switch account" / 「切换账号」) and "Sign out and disconnect all" moved into the menu under the account at the top right.
- **A hand-over is a lease** (D2): one chat at a time per browser, **with no time limit** (2026-12-10 15:12: no idle limit, no 60-minute cap, no warning, no countdown), ending on take-back, Chrome's Cancel, the group emptied, the Agent handing it back (the end of the run chain that holds it), disconnect, a lost connection, or the "use without asking" switch turned off. Inside the instance the lease is bound to *(Session, current run chain)*: the active turn plus the continuations it registered (an armed Watch or Task that descends from it), using the invocation identity the CLI already has. No credential is handed to the shell. This does not stop a process of the same OS user that sets `AVIBE_SESSION_ID` while the chain is active; that limit is accepted (architecture §4.3, §10). The lease token on the browser link is not a shell credential and travels only inside the encrypted channel. After a browser restart nothing resumes by itself. Mechanism: architecture §3.2, §3.3, §4.3.
- **Risk tiers** (2026-12-10 15:12, 15:20). **Payment, a password change and two-step verification need the user present**: the Agent stops at that step, leaves the page open in the group and says "Yours to finish"; it never submits them, whether or not the switch is on. **Sending and deleting** are asked in the chat first. On an organization instance only runs acting for this account may use the browser (D1). The chat record marks sign-in pages, payment pages and first visits. No per-site prompt in the browser.
- **Sensitive fields** (2026-12-11 17:15). When the Agent takes a screenshot or reads a page, password, card-number and CVV fields, and fields like them, are always masked. A field that cannot be masked is neither captured nor read: the Agent stops and leaves it to the user ("Your turn"). The popup's scope says so in one sentence: "Passwords and card numbers are never captured or read." The rule is decided; how the extension recognizes and masks such fields is **待 cyh** and security (question 3).
- **Waiting for you is not an end** (2026-12-11 17:15). While a two-step check, a sign-in, a payment or another step waits for the user, the browser stays with the Agent; when the user replies, the Agent carries on in the same hand-over. Only 30 minutes without a reply takes it back, with the end reason "No reply for over 30 minutes; the browser was taken back" / 「等你回复超过 30 分钟，浏览器已收回」. This is the one exception to "handed back when its run ends". How the run chain survives the wait is **待 cyh** (question 2, now only the implementation).
- **Use without asking can be turned on from any of the user's signed-in devices** (2026-12-11 17:15): the extension, Avibe Desktop, the Web, and the iPhone App, each in Settings › Devices › the browser's detail. Every one shows the same risk explanation before the switch turns on (`settings/iphone-detail`, `settings/iphone-detail-confirm`).
- **Sign-in, two-step checks, CAPTCHAs** (2026-12-10): the Agent stops and the user finishes them in the tab. OAuth and payment pop-up windows opened from a tab in the group are part of the lease; which origins a pop-up may follow and when it leaves is **待 cyh** (question 3 below).
- **Files** (2026-12-10): downloads go to the user's own computer (the browser's Downloads), never to the instance, and are in the first version. Uploads are not part of the first version.
- **Chrome only** in the first version. Other browsers that can install it (Edge, Brave) get a one-line explanation. No Safari, Firefox or phone browsers. Cross-device Computer Use is not part of this.
- **How the extension is built** (owner, 2026-12-14 12:55): a Chrome Manifest V3 extension, built with WXT and React. The popup reuses Avibe's own React components and design tokens. WXT owns the service-worker entry, the content script and the store packaging; the browser actions stay the typed list in this design, with no raw protocol. Other frameworks were considered and not chosen: a bare Vite build, and Plasmo.
- Outside the group nothing is reachable: other tabs, history, bookmarks. No cookie is exported; sign-in state does not leave the device. Page content is data, never instructions. Every step is recorded in the chat by the instance, not by the Agent.

## Design frames

The frames are code in `ui/design/frames/browser-extension/` (status `proposed`), drawn with Avibe's tokens and primitives; the pieces that do not exist yet are in `ui/design/kit/browser-extension.tsx` (the Settings › Devices additions are drawn inside the shipped detail and 「添加设备」 dialog through `DevicesPageView`'s `proposal` prop), with the sample requests in `kit/browser-extension-data.tsx`. Every request a view shows is one record (instance, chat, Agent, valid-until time), so no view can show one request's identity for another. Data is made up (example.test sites, sample instances). Render them with `npm run design:shot -- browser-extension` (add `--lang en` for English); every frame has a light and a dark theme. English light-theme exports of key frames are in `docs/images/device-browser-extension/r2-*.png` for reading without a checkout; the frames stay the source. The second review's open product items (B) were decided by the owner on 2026-12-10 at 15:18 as the review recommended (see "Decided on 2026-12-10 at 15:18").

### The extension's popup (380 px wide, Chrome's popup width)

| Frame | What it shows |
| --- | --- |
| `browser-extension/popup/signed-out` | First open, after installing from the chat's card: what the extension does, Sign in to Avibe. The two lines are plain: sign-ins to websites stay on this computer; the Agent only works in tabs you hand over, and you can take them back any time. |
| `browser-extension/popup/connect` | After sign-in: the account, each instance with its name, kind (personal or organization) and full origin, each with a checkbox ticked by default; "Connect selected (N)", disabled at 0; Not now; the connection security line. |
| `browser-extension/popup/connect-result` | The result for each selected instance: one connected, one whose identity check failed, with Retry and no fallback to an unencrypted link. "Done" closes the popup. |
| `browser-extension/popup/not-connected` | After Not now: the instances and a Connect button. |
| `browser-extension/popup/idle` | Connected, no request: "No Agent is asking for a tab", the "use without asking" switch (off) with one line of help, and the instances: online, offline, or not connected with Connect. |
| `browser-extension/popup/idle-partial` | Opening the popup again after a partial connect shows the current state: Max connected, CoinSummer not connected, with Retry. It never falls back to "no instance connected". |
| `browser-extension/popup/direct-confirm` | Turning on use without asking, readable on one screen: the intro ("When on, an Agent opens its own new tabs when it needs them, without waiting for your click each time") and three bullets: it uses your sign-ins on websites, and a web page can mislead it; payment, a password change and two-step verification stop and wait for you, and sending and deleting are asked first; turn it off any time here or in Settings › Devices. |
| `browser-extension/popup/idle-direct-on` | The same with the switch on and no Agent using it. |
| `browser-extension/popup/direct-active` | "An Agent is using it · without asking", from which instance and chat, the tabs the Agent opened, Stop and take back, and the switch below. |
| `browser-extension/popup/new-instance` | The account joined another instance: Connect or Don't connect, never silent. |
| `browser-extension/popup/instance-disconnect` | There is no separate manage page (owner, 2026-12-11 15:22). Each connected instance on the main view shows Disconnect on hover (always on touch screens, reachable by keyboard focus); other instances are not affected. An instance that is not connected keeps its Connect button, and the new-instance prompt stays. |
| `browser-extension/popup/disconnect-in-use` | While a hand-over is live the popup lists the instances too and marks the one using the browser (chat and Agent); its Disconnect first says in one line "Disconnecting also takes the browser back" (「断开会同时收回浏览器。」), then "Disconnect and take back" or Cancel. |
| `browser-extension/popup/account-menu` | The account at the top right opens a menu: "Switch account" (「切换账号」) and "Sign out and disconnect all" (「退出并断开全部」). |
| `browser-extension/popup/switch-account` | Entered from the account menu: switching accounts signs the current one out first and deletes all its links in this browser. |
| `browser-extension/popup/request` | One request: instance and origin, chat title, Agent, valid-until time, the Agent's words (labelled as the Agent's), this tab, what the Agent may and may not do, Hand over or Decline. |
| `browser-extension/popup/cannot-hand-over` | The tab is a Chrome page, a store page, or has Developer Tools open. |
| `browser-extension/popup/request-gone` | The click arrived after the chat cancelled the request or it expired: nothing was handed over. |
| `browser-extension/popup/two-requests` | Two chats asking at once: answered one at a time; one chat at a time. |
| `browser-extension/popup/active-waiting` | Handed to CoinSummer: the popup names the instance, chat and Agent actually holding the tab; the other request is listed, can be declined, and cannot be handed over until this one ends. |
| `browser-extension/popup/active` | Handed over: the chat, the tabs in the group (with a pop-up window), a download, no time limit, Take back. |
| `browser-extension/popup/your-turn` | The Agent stopped at two-step verification: finish it, then reply in the chat; the popup offers only "Back to the chat", not a second confirm (#10). |
| `browser-extension/popup/ended` | The reason, said once. "Done" closes the popup; requests still waiting are answered by opening the extension again, and the popup says how many. |
| `browser-extension/popup/restored` | After a Chrome restart: the restored group is not handed over. |
| `browser-extension/popup/blocked` | Chrome managed by an organization that blocks the debugger permission. |
| `browser-extension/popup/update` | Version mismatch: the extension needs an update for one instance; another instance needs an Avibe update. |
| `browser-extension/popup/unsupported` | Opened in Edge: the extension runs in Chrome. |
| `browser-extension/popup/toolbar-dot` | The toolbar icon lights one dot while a request can be answered: no count, instance or chat, no system notification (#2). |

### The chat

| Frame | What it shows |
| --- | --- |
| `browser-extension/chat/ask` | The Agent asks for a tab, in its own words (shipped chat page). |
| `browser-extension/chat/request-card` | The request card the instance writes: waiting (valid-until time, Cancel) → in use (no time limit, Take back) → taken back with the reason; and the one system end record written from the same end event. While waiting, the card links to the browser's detail in Settings › Devices to turn on use without asking (a Web page cannot open the extension's popup). |
| `browser-extension/chat/request-card-states` | Expiring (countdown in the last 2 minutes), cancelled, declined, expired, browser offline while the instance is online, browser in use by another chat, extension too old, blocked by the organization. |
| `browser-extension/chat/install-card` | The first-time entry: when the Agent needs a browser and none is connected, "This needs your Chrome" with "Install the Avibe extension" (Chrome Web Store); once installed, signed in and connected, the same card turns "Connected" and the Agent carries on. |
| `browser-extension/chat/request-card-phone` | The card and the lease bar at phone width. |
| `browser-extension/chat/lease-bar` | The centred pill above the composer (as in round-1 frame `08`) while this chat holds the browser: device, tab count and Take back; and its "without asking" form. |
| `browser-extension/chat/direct-use` | Use without asking: no card; the step record marked "Without asking", the bar, and the end record "The Agent is done and handed the browser back · 11:02–11:04 · 2 steps". |
| `browser-extension/chat/steps` | One record per hand-over, drawn in the shipped Activity panel (as in round-1 frame `08`: step count, time, Tools, one row per step with device, site and target), in time order: each step and site, marks for pop-up, sign-in page and first visit, your reply as a segment of the same record; the "your turn" record; the download record. |
| `browser-extension/chat/steps-payment` | Payment needs you present: the Agent opens checkout and stops, the page stays open, "Yours to finish"; you pay and reply; the Agent only reads the result. |
| `browser-extension/chat/irreversible-ask` | The Agent asks before deleting (shipped chat page). |
| `browser-extension/chat/end-reasons` | Every way a hand-over ends: the popup's line, the chat record's line and the card's summary, including "No reply for over 30 minutes" after the Agent waited for the user; "you turned off use without asking" applies only when used without asking. |

### Settings › Devices

| Frame | What it shows |
| --- | --- |
| `browser-extension/settings/list` | The browser as a row: name, "Browser · Avibe extension v1.0.0", online over the tunnel. |
| `browser-extension/settings/list-offline` | The same row when the extension is not connected: last seen. |
| `browser-extension/settings/add-browser` | The second way in, drawn inside the shipped 「添加设备」 dialog: a "Browser" option next to iPhone, Android and another computer, with "Install the Avibe extension" (Chrome Web Store) and three steps: install it in Chrome, sign in, tick the instance and press "Connect selected". Phone browsers cannot install extensions. |
| `browser-extension/settings/detail` | The shipped detail with proposed data. |
| `browser-extension/settings/detail-additions` | What the shipped detail lacks, drawn inside the shipped detail: the "Browser tabs" capability with the hand-over in progress and Take back; the "use without asking" switch (the same one as in the popup), on; Remove, which disconnects this browser from this instance only (and takes back a hand-over in progress) while its links to other instances stay. |
| `browser-extension/settings/detail-additions-off` | The same when idle, with the switch off. |
| `browser-extension/settings/iphone-detail` | The same detail in the iPhone App (the shipped bottom sheet): the same "Use this browser without asking" switch, off. |
| `browser-extension/settings/iphone-detail-confirm` | Turning it on there: the same risk explanation as the popup's, with "Turn on" and "Cancel", before the switch takes effect. |
| `browser-extension/settings/computer-use-link` | When Chrome is on the instance's own Mac, the bottom of the Computer Use page gets one row, "Chrome on this computer: use without asking is on →" (or "is off"; 「这台电脑上的 Chrome：已开启免确认使用 →」 / 「未开启」), which jumps to the browser's detail. It has no switch of its own. |

### Round 1 sketches

`docs/images/device-browser-extension/` keeps the round-1 sketches. `00` (install dialog), `06` and `06b` (the tab group and Chrome's debugging bar) still illustrate the browser's own chrome. `04` and `08` remain the visual baseline for the chat (header, bubbles, composer, Activity panel) and `06` for the simulated Chrome, which the frames match one to one (owner, 2026-12-11). Their flows, and those of `01`, `02`, `03`, `05`, `07`, `09` and `10`, are replaced by the frames above: the connect consent moved from the Avibe page into the extension, the popup answers a request, and the end of a hand-over is an instance record, not the Agent's sentence.

## Rules the frames express

### Can this instance use the browser now

One check answers whether an instance can use this browser at this moment, and every path asks it: a new request, a manual hand-over, use without asking, Retry, and a change while the browser is in use. The prototype implements it as one function that all of these call.

- When an instance stops being able to use the browser, its waiting requests are cancelled at once: each card turns "Cancelled" and says why, the popup stops listing them, and none can be handed over. Its use in progress is taken back at once, and the card and the end record give the reason. Disconnecting was decided by the owner on 2026-12-11; the other states follow the same rule.
- Nothing is queued and nothing resumes. Once the instance can use the browser again, the Agent asks again.
- Every request is its own record and its own card. Asking again writes a new card and never rewrites an earlier one, so the popup's count and the chat's waiting cards are always the same requests. An expired request leaves the popup's list.
- A managed Chrome that blocks the debugger answers every path like "Browser offline", except that the card and the popup say "Blocked by your organization".

| Instance state | New request (the Agent asks) | Manual hand-over | Use without asking (switch on) | Retry | Changes while the browser is in use |
| --- | --- | --- | --- | --- | --- |
| Connected | **Yes.** Card: "Waiting for you" with its valid-until time. Popup: lists the request. | **Yes**, one chat at a time. While another chat holds the browser, the card reads "Browser in use", and the popup lists the request with Decline only. | **Yes.** No card. The Agent opens its own tab, the chat shows the "Without asking" bar, and the popup shows "An Agent is using it · without asking". This chat's own waiting request is cancelled ("This chat now uses the browser without asking"); other chats' requests read "Browser in use" and stay in the popup with Decline only. | — | — |
| Not connected (never connected, or skipped) | **No.** No request is made. The Agent says in the chat that this Chrome is not connected to this instance and how to connect it. Popup: the instance's row with Connect. | **No**; there is no request. | **No**, even with the switch on; the same answer as a new request. | No; Connect instead. | — |
| Disconnected (from its row, or removed in Settings › Devices) | **No**, as Not connected. | **No.** Its waiting requests are cancelled at that moment. Card: "Cancelled", "The browser was disconnected". | **No**, as Not connected. | No; Connect again. | Taken back at once: "The browser was disconnected". |
| Connection failed (identity check) | **No.** The Agent says the connection failed and to press Retry. Popup row: "Not connected: the instance's identity check failed", with Retry. | **No**; waiting requests are cancelled as for Disconnected. | **No**; the same answer. | **Yes.** Retry connects it; nothing resumes, and the Agent asks again. | A reconnect that fails during use counts as lost contact: "Out of touch for over 30 seconds". |
| Instance offline | **No.** Its Agents are not running, so nothing asks and no card is written. Popup row: "Offline". | **No.** Waiting requests are cancelled. Card: "Cancelled", "The browser or the instance went offline". | **No.** | No; it comes back by itself. | Taken back: "Out of touch for over 30 seconds" (the instance ends it). |
| Extension update needed (the instance is newer) | **No.** Card: "Update needed", the extension on that computer is too old. Popup: "The extension needs an update", naming the instance, with "Update the extension". | **No.** Waiting requests are cancelled. Card: "Cancelled", "A version needs updating". | **No**; the same card. | No; update the extension, then the Agent asks again. | Arises when the instance updates, which restarts it: "The instance restarted". |
| Avibe update needed (the instance is older) | **No.** Card: "Update needed", this instance runs an older Avibe. Popup row: "This instance needs an Avibe update", with a line saying that updating the extension does not change it. | **No**; cancelled as above. | **No**; the same card. | No; update Avibe on that computer. | Arises when the extension updates: "The extension updated or reloaded". |
| Signed out of the extension (or account switched) | **No**, for every instance, as Not connected. Popup: the sign-in page. | **No.** Signing out cancels every waiting request. Card: "Cancelled", "The browser was disconnected". | **No.** | No; sign in and confirm the instances again. | Taken back: "The browser was disconnected". |
| Connected, waiting for your reply ("your turn": two-step, sign-in, payment, a field it cannot mask) | Other chats: **No**, "Browser in use" (Decline only). | **No** for other chats; the browser stays with this chat. | The same use continues; nothing new opens. | — | Not an end: replying continues the same hand-over. Only 30 minutes without a reply takes it back: "No reply for over 30 minutes". |
| Browser offline (Chrome not open, the computer asleep): applies to every instance | **No.** Card: "Browser offline"; the request is not sent and not queued (12C). | **No.** Waiting requests are cancelled. Card: "Cancelled", "The browser or the instance went offline". | **No**; the same card. | No; open Chrome, then the Agent asks again. | Taken back: "Chrome closed or the computer slept". |

### The other rules

- **Requests.** A request is valid for 5 minutes, until a fixed time that the card and the popup both show; nothing resets it. A countdown appears only in its last 2 minutes. The popup lists every pending request for this browser and the user answers one at a time. While one chat holds the browser, every other request reads "browser in use" in its chat; the popup lists it, where it can be declined but not handed over. When the hand-over ends, an unexpired request is answerable again and still needs the user's click. "Browser in use" is derived from the live lease, never stored on the request. Clicking the icon with nothing pending shows "No Agent is asking for a tab"; there is no hand-over without a request.
- **Clicks that arrive late.** The instance settles every click against the request's current state. If the chat cancelled the request or it expired while the popup showed it, the click hands nothing over and the popup says "This request has ended"; the card reads "Cancelled" or "Expired". Making the settlement atomic is the instance's job (**待 cyh**, question 2).
- **Several browsers.** With more than one connected browser the Agent asks in the chat which one, naming each by its name and when it was last active (architecture §5); the card then names the browser it went to. Nothing is chosen by guessing.
- **What the popup trusts and shows.** The instance name, origin, chat title and Agent come from the instance over the link. The Agent's own words are shown as the Agent's, with a length cap, and never replace those fields. The chat's title, the Agent and the request's words are shown only when the linked account can read that chat; acting for the account (D1) is not by itself enough. What a request from a chat the account cannot read shows instead is **待 cyh** (question 2).
- **What the Agent may do.** Read the page and take screenshots, click, type and scroll, open pages in the group, and download to this computer, on any site in the group including signed-in ones. It cannot upload files or run scripts. The popup says this before every hand-over. The exact typed action list and its limits are **待 cyh** and security (question 3).
- **The lease.** No time limit: no idle end, no cap, no warning, no countdown. The popup, the card and the bar say it has no limit, that the Agent hands it back when done, and that the user can take it back any time. The one timer is on waiting for the user: 30 minutes without a reply takes it back (owner, 2026-12-11).
- **Your turn.** At a sign-in page, two-step check, CAPTCHA, HTTP sign-in, or a site permission prompt (camera, location, notifications) the Agent stops; the instance writes "your turn" into the chat and the popup shows it. The user finishes it in the tab and replies in the chat. The Agent never types passwords or codes. A field the Agent cannot mask is also "your turn". Waiting is not an end (owner, 2026-12-11): the browser stays with the Agent until the user replies, and the reply continues the same hand-over; 30 minutes without a reply takes it back ("No reply for over 30 minutes"). How the run chain survives the wait is **待 cyh** (question 2).
- **Marks.** The instance marks a step's page as a sign-in page, a payment page, or a first visit (no visit by this browser through Avibe before), and a pop-up window. The Agent cannot write or remove them.
- **One record per hand-over.** The instance keeps one step record per lease, filed by the lease's id, in the order things happened. A reply of the user's in the chat starts a new segment of the same record; it never opens a second record or counts a step twice.
- **Present for payment, password and two-step.** At a payment, a password change or two-step verification the Agent stops at that step and leaves the page open in the group; the instance writes "Yours to finish" into the chat. The user completes it and replies; the Agent may then read the result. Today this is a rule the Agent follows (the Skill); whether the extension can enforce it by recognising payment pages is **待 cyh** (question 5).
- **Send and delete.** The Agent asks in the chat, naming what it will send or delete, and does nothing until the user answers. A confirmation covers that action and target only; a changed target asks again (**待 cyh**, 11C).
- **Downloads.** Saved to the browser's Downloads on that computer; the chat records the file name and size and says it stayed there. The extension blocks file uploads (`DOM.setFileInputFiles`) and file choosers.
- **Ends.** Each end is one event. From it the card turns "Taken back" with a short reason, and the chat gets one system end record; the two are never written separately (`chat/end-reasons`): taken back in Chrome, taken back in the chat, Chrome's Cancel, the group emptied (tabs closed, dragged out, or ungrouped), this run finished and was handed back automatically (its run chain, with the continuations it registered, ended), disconnected or removed, the extension updated or reloaded, Chrome closed or the computer asleep, the instance restarted, contact lost for over 30 seconds for no known reason, no reply for over 30 minutes while the Agent waited for the user, and (only when used without asking) the switch turned off. The group is tracked by the id the extension stored, never by its title or colour, so renaming it changes nothing.
- **Closing and sleeping.** When the extension knows Chrome is closing or the computer is going to sleep, it ends the hand-over at once. Only an unexplained loss of contact waits 30 seconds before the instance ends it. A restart of the extension's service worker alone is not an end: on waking, the extension asks the instance whether the lease is still live before it acts, and if Chrome detached the tab meanwhile, the hand-over ends as "the extension reloaded". Verifying these on the minimum Chrome version is **待 cyh** (question 4).
- **Restart.** After Chrome restarts, the restored "Avibe" group is ordinary tabs. Presence to the instances reconnects by itself; a hand-over never does.
- **Edges.** A managed Chrome that blocks the debugger permission shows "Blocked by your organization" in the popup and on the chat card. If policy blocks the extension itself, nothing runs to report it: the instance sees the browser offline (or never connected), and the card says so. A version mismatch names which side updates. With the browser offline (Chrome not open, the extension not connected, the computer asleep) and its instance online, the card says so at once and the request is not queued (decided, 12C). With the instance offline, its chats get no new card; the popup lists that instance as offline. Other browsers get one line.
- **Accounts.** Signing out of the Avibe Web page signs out that page only; the extension's sign-in and links are separate. Signing out in the extension, or switching accounts, deletes every link of the current account in this browser (each instance revokes its own), ending any hand-over; nothing carries over to the new account, whose instances are listed for confirmation again. "Sign out all devices" on an instance removes this browser's link there (§4.1.1). Removing the browser in Settings › Devices disconnects it from that instance only.
- **Failed key check.** An instance whose signed key cannot be verified is listed as not connected, with Retry and no way to continue unencrypted.
- **Done closes.** "Done" or "Close" on any result in the popup closes it; it never jumps to another view. The next open derives what to show from the current state.
- **Words.** "Hand over this tab" / 交出这个标签页 and "Take back" / 收回 everywhere; "Without asking" / 免确认 for the switch and its badge; "instance" / 实例 as in Avibe Desktop; "chat" in English copy, 会话 in Chinese. User-facing copy says what happens in plain words: no "run", "continuation", "tab group" or "cookie"; the Agent "is done and hands back". No copy describes the product as unfinished.

## Use without asking

Decided by the owner on 2026-12-10 at 15:12, with the switch's places confirmed at 15:18 and its copy at 15:20; named "免确认" / "without asking" on 2026-12-11 at 10:53, and the switch label shortened to "Use this browser without asking" / 「免确认使用这个浏览器」 at 14:40 (the switch itself is the permission). It replaces the remote hand-over through an iPhone approval card (15:09), which is withdrawn: there is no remote request, and the only request left is "hand over a tab you have open".

**The switch.** "Use this browser without asking" / 「免确认使用这个浏览器」 is one standing switch per browser, off by default, with one line beside it: "When on, an Agent opens its own new tabs when it needs them, without waiting for your click each time" / 「打开后，Agent 需要时自己新开标签页去做，不用每次等你点」. It lives in one place, the browser's detail in Settings › Devices, which the Web, Avibe Desktop and the iPhone App all show, and the same switch shows in the extension's popup. It can be turned on from any of them on a device the user is signed in to (owner, 2026-12-11 17:15), and each shows the same risk explanation first. When Chrome is on the instance's own Mac, the bottom of the Computer Use page has a row, "Chrome on this computer: use without asking is on →" (or "is off"; 「这台电脑上的 Chrome：已开启免确认使用 →」 / 「未开启」), that only jumps to that detail. It holds for every instance this browser is connected to; on an organization instance only runs acting for this account may use it (D1).

**Turning it on** explains the risk first, on one screen (`popup/direct-confirm`, and the same text in Settings › Devices on every device, `settings/iphone-detail-confirm`): it uses your sign-ins on websites, and a web page can mislead it; payment, a password change and two-step verification stop and wait for you, and sending and deleting are asked first; passwords and card numbers are never captured or read; turn it off any time here or in Settings › Devices. As rules (not copy): only the tabs the Agent opens are used, tabs the user already has open still need their click, and turning the switch off takes back any use in progress.

**Switch on.**

1. An Agent that needs the browser opens new tabs in Chrome itself (in an Avibe tab group, as for a hand-over). No card, no click.
2. The chat records the steps as for any hand-over, marked "Without asking" / 免确认, and the bar above the composer has Take back. Chrome's debugging bar shows as usual.
3. The popup reads "An Agent is using it · without asking", from <instance / chat>, with Stop and take back.
4. It ends as any hand-over ends, or when the switch is turned off. No time limit. When the Agent is done, the chat records "The Agent is done and handed the browser back · 11:02–11:04 · 2 steps".

**Who may use it** (15:28, narrowed 2026-12-11 13:22).

- A run started by the user's own message uses the browser without asking.
- A run started by someone else, in an IM group or through another person's message, does not use this browser in this version, and nothing asks the user to allow it.
- A run started by the user's voice device follows the user's rules: payment, a password change and two-step verification need the user present; sending and deleting are asked in the chat.
- An unattended scheduled Task may use it while the switch is on, provided Chrome is open and the computer is awake; otherwise the chat says so at once.
- Every use is handed back automatically when its run (with the continuations it registered) ends, except while it waits for the user's reply (a two-step check, a sign-in, a payment): then the browser stays until the user replies, or is taken back after 30 minutes without a reply (owner, 2026-12-11 17:15).

**Switch off.** The Agent can only ask the user to hand over a tab they have open. While that request waits, the chat card adds "Not at the computer? Turn on use without asking in Settings › Devices", which opens the browser's detail there; turning the switch on explains the same risks first. A Web page cannot open the extension's popup.

**Unchanged:** one chat at a time per browser; the risk tiers; "your turn" at sign-ins and CAPTCHAs; steps recorded by the instance; downloads to that computer; the lease bound to (Session, run chain) inside the instance. If the browser is offline, the chat says so at once; nothing is queued.

For cyh and security (question 5): with a standing switch in place of each click, what stands between a page and the user's signed-in sites is the switch set in advance plus the Agent following its rules.

## Connection security

Decided by the owner on 2026-12-10, after the tunnel review: the extension dials each instance's own HTTPS origin and keeps one WSS per linked instance (architecture §3.3), and what travels over it is **encrypted end to end at the application layer**, because the tunnel's edge terminates TLS.

- Each instance's public key reaches the extension in a list the account service signs (account, instance ID, instance public key). The extension checks it against a root built into the extension and pins the key per instance. It never trusts a key taken from the same public connection it is protecting.
- The inner channel is **mutually authenticated**: the extension proves the instance holds the pinned key, and the instance proves the extension holds its link. The link credential, every lease token and all business data (requests, actions, snapshots, screenshots, records) travel only inside it. The outer connection carries no business credential, including no Web session cookie: the instance's Web SID is `Path=/`, so a different URL path does not isolate it, and the extension's outer upgrade must be shown to send none (**待 cyh**, question 1).
- A failed check never falls back to an unencrypted or unpinned connection: that instance shows as not connected. A key rotation or an instance transfer goes through the signed list, never through a downgrade.
- The edge still sees metadata (that a connection exists, when, and how much).

The user-facing sentence, in `popup/connect`: "Page content is encrypted so that only this browser and the instance you hand a tab to can see it." / 「页面内容加密传输，只有这个浏览器和你交出标签页的那个实例能看到。」 It promises page content only, toward the one instance a tab was handed to at that time. It does not suggest that other connected instances share it, and it makes no promise about what that instance's later chats or models do with it.


The extension is built with WXT and React (owner, 2026-12-14), which does not change any of the Chrome behaviour measured here: the debugging bar, the group rule and the install dialog are Chrome's, not the build tool's.

## What the technical validation showed

A throwaway extension on branded Chrome, 2026-11-30.

Works: the tab-group hand-over as described (click, group, control; drag in and out; a child tab joins; Chrome's Cancel ends everything). On loopback a page snapshot was about 100 KB in about 7 ms and a screenshot about 55 KB in about 57 ms (not WAN figures).

What it changes:

1. **Chrome shows its own bar on every tab while attached** ("Avibe started debugging this browser", with Cancel). A store extension cannot restyle or hide it. The extension's first screen explains it.
2. **"Only the group" is the extension's own rule, not something Chrome enforces.** The debugger permission can reach other tabs, and the install dialog says "read and change data on all websites". So the extension's release and signing are a security boundary, and the extension offers fixed, typed actions only: no raw protocol, no scripts from the Agent.
3. **Being signed in to the Avibe page does not sign the extension in.** The throwaway extension took a one-use grant from the signed-in page. That route is replaced by the extension's own account sign-in and per-instance links ("Decided" above), so no page can draw the consent.
4. Only Chrome is tested. Edge and Brave are candidates, untested.

## How it joins the device design (#4510)

The #4510 architecture (`many devices, one instance`) carries the mechanisms; this design relies on:

- the browser as a device kind with its manifest and `reach` (§1, §3.4);
- the extension linking flow and per-instance links (§4.1, §4.1.1), which closes review B1;
- the lease with a typed end event delivered after the request settled, bound inside the instance to *(Session, current run chain)*, registered continuations included (§3.2, §4.3), which closes B2;
- the stream terminated by the instance, never relayed by the account service (§3.3), which closes B3;
- the weak trust tier for an extension: leases only (§4.2);
- per-capability versions and `update_required` (§4.5).

The capability is named `tab` (lane recommendation, architecture §10).

For #4510: its §2 table still lists downloads to the device after the first slice. Downloads to the user's computer are in this design's first version; please update §2 to match.

## Other routes

| Route | Standing |
| --- | --- |
| Apple Events (`do JavaScript`) | Not pursued: macOS only, an obscure browser setting plus an Automation permission, and only a browser on the instance's own machine. |
| The third-party extension behind the `playwriter` Skill | Stays for people who set it up themselves. Its hand-over, marks and identity are not ours, so it is not the entry for ordinary users. |
| Chrome DevTools Protocol from a local client, including the pure-Rust client in `cua-driver` (#4849) | **Not part of the extension's first version, and not a fallback for it.** It is assessed separately for Computer Use (owner, 2026-12-04; the driver's browser tools stay closed meanwhile), where two questions decide it: can it take over the user's own signed-in default profile (recent Chrome is reported to refuse remote debugging on the default profile: not re-verified by us), and can it reach a browser on a device other than the instance's. |

## First version

In: the Chrome extension from the store; account sign-in and per-instance links; requests, hand-over, the lease and its ends; reading a page, clicking, typing, scrolling, screenshots and navigating inside the group; downloads to the user's computer; the chat card, records and marks; the row in Settings › Devices; the command, the Skill rules (ask before sending or deleting; stop for the user at payments, password changes, two-step verification, sign-ins and CAPTCHAs).

In as well (2026-12-10 15:12): use without asking, a standing per-browser switch, off by default, limited to the new tabs the Agent opens.

Out: runs started by someone else (in an IM group or through another person's message), deferred until Bots on several instances can talk to each other; browsers other than Chrome; phone browsers; using tabs the user already has open without their click; approval cards on the iPhone; time limits on a hand-over; adding instances the account does not list by hand; uploads and moving files between the page and the instance; raw protocol access; a local Chrome DevTools Protocol route.

## Decided on 2026-12-10 at 15:18

The second review's open product items, decided by the owner as the review recommended:

| # | Decision |
| --- | --- |
| 2 | The toolbar icon lights one dot while a request can be answered: no count, instance or chat, and no system notification (`popup/toolbar-dot`). |
| 4 | No longer needed: hand-overs have no time limit (15:12), so there is no warning and no extension. |
| 10 | After the user's turn, the only way on is a reply in the chat; the popup offers "Back to the chat", not a second confirm (`popup/your-turn`). |
| new | Instances the account does not list (loopback, LAN-only, unbound) are not added by hand in the first version; a listed instance on a custom domain with trusted HTTPS is supported. |
| new | Releases go out from a store account the team holds, with strong authentication and two-person approval. |
| new | Telemetry is aggregated locally by reason (attach failures, lease ends); no site, chat or page content is uploaded. |
| 12C | With the browser offline (Chrome not open, the extension not connected, the computer asleep), the chat says so at once and the request is not queued (owner, 2026-12-10 15:09; recorded 2026-12-11). |

## 待 cyh (C)

Not decided here. The review's four question groups, the C part of gap 11, and use without asking:

| # | Question | Who |
| --- | --- | --- |
| 1 | How the extension signs in to each instance while keeping one confirmation; how to prove the outer upgrade from a Chrome signed in to the Web page carries no SID or credential; how the signed list's target is checked against the origin the user sees; key rotation and instance transfer without a downgrade. | cyh, #4510 |
| 2 | Implementation only; the behaviour is decided (owner, 2026-12-11 17:15: waiting for the user is not an end, the reply continues the same hand-over, 30 minutes without a reply takes it back). How the original run chain survives while waiting for a hand-over, a two-step check, a payment the user finishes, or a send or delete confirmation, and how the 30-minute wait is timed; rejecting stale clicks, cross-chain or cross-account use, and a confirmation whose target changed; not disclosing the title of a chat the account cannot read. | cyh |
| 3 | Restricting targets and actions on the device; how to recognize and mask sensitive fields (the rule is decided, 2026-12-11 17:15: passwords, card numbers, CVV and the like are always masked; a field that cannot be masked is not captured or read and goes to the user as "your turn"); no reading or operating during "your turn"; which origin an OAuth pop-up follows; handing back to the user when an action is unknown. JS `alert`/`confirm`/`beforeunload` handling. | cyh, security |
| 4 | Known close or sleep ends at once and only unexplained drops wait 30 seconds; on the minimum Chrome, recovery checks the lease first, a worker restart or a synced group never re-attaches, an instance restart records one end, nothing is sent twice. Verify PDF viewer, Developer Tools, managed blocking. Who owns store signing, rollback and the kill switch. | cyh, owner, security |
| 11C | A send or delete confirmation covers the current action and target only; a changed target asks again; an unknown result after a drop is never retried. (The Agent no longer submits payments.) | cyh |
| 5 | Use without asking (owner, 2026-12-10 15:12) replaces each click with a standing switch, so the defence is the switch set in advance plus the Agent following its rules. (a) The risk that a page steers the Agent, inside its group, into the user's other signed-in sites: what limits it beyond the Skill rules. (b) Whether "payment needs you present" (and password change, two-step verification) can be enforced in the extension by recognising payment pages, so the extension refuses the submit, rather than resting on the Skill rules alone. (c) How the instance establishes that a run was started by the user (their message, their voice device, their scheduled Task) so another person's message, in a group or elsewhere, cannot pass as the user's and reach the browser. | cyh, security |

## Feature completeness checklist

From the round-1 review, rescored by the second independent review (22 C, 22 P, 2 M), then this round's self-score. **C** covered by a frame or a rule here, **P** partial, **M** missing.

| # | Stage | Scenario | Review r2 | Now | Where / who |
|---|---|---|---|---|---|
| 1 | Setup | Install from store, permissions dialog | C | C | chat/install-card (from the task), settings/add-browser, sketch 00 |
| 2 | Setup | Connect consent | C | C | popup/signed-out, popup/connect; sign-in mechanism: 待 cyh (1) |
| 3 | Setup | "Not now", connecting later | C | C | popup/not-connected, popup/idle-partial, popup/instance-disconnect |
| 4 | Setup | Foreign page / Show page / other instance | C | C | no page in the middle (§4.1.1) |
| 5 | Setup | Local, LAN or custom-domain origin | P | C | decided 15:18: unlisted not hand-added, custom HTTPS domains supported |
| 6 | Setup | Managed Chrome blocks it | P | C | popup/blocked, card `blocked`; extension itself blocked → browser offline (rule) |
| 7 | Setup | Several profiles; Edge/Brave | C | C | each profile is its own row; popup/unsupported |
| 8 | Setup | One browser, several instances | P | C | popup/connect (checkboxes), connect-result, idle-partial, new-instance, instance-disconnect |
| 9 | Setup | Shared instance: whose browser | C | C | the signed account's; D1 line in popup/connect |
| 10 | Ask | Agent asks; waiting | C | C | chat/ask, chat/request-card |
| 11 | Ask | No browser; offline; several browsers | P | C | chat/install-card, card `offline`; several browsers: the Agent asks (rule, §5) |
| 12 | Ask | Expires, cancelled, declined | P | C | card `expiring`, `cancelled`, `expired`, `declined`; popup/request-gone |
| 13 | Ask | Two chats waiting; nothing waiting | P | C | popup/two-requests, popup/active-waiting, popup/ended, card `busy`; click-through prototype |
| 14 | Ask | Popup names the chat and Agent | P | C | popup/request; disclosure rule; fallback 待 cyh (2) |
| 15 | Hand-over | Click → group → attach → bar | C | C | popup/request, sketches 06, 06b |
| 16 | Hand-over | Attach fails | P | P | popup/cannot-hand-over; PDF viewer 待 cyh (4) |
| 17 | Operate | Typed actions | P | P | scope stated in popup/request; action list 待 cyh (3) |
| 18 | Operate | Tab dragged in or out; child tab | C | C | rule |
| 19 | Operate | Pop-up windows (OAuth, payment) | P | P | in the lease; which origin it follows 待 cyh (3) |
| 20 | Operate | Sign-in, 2FA, CAPTCHA | P | P | popup/your-turn, chat/steps, chat/steps-payment; waiting is not an end, 30 minutes without a reply takes it back (owner 2026-12-11); how the run chain survives 待 cyh (2) |
| 21 | Operate | Irreversible actions | P | C | payment, password, 2FA stop for you (chat/steps-payment); send, delete asked (chat/irreversible-ask); enforcement 待 cyh (5), 11C |
| 22 | Operate | Autofilled passwords in snapshots | M | Rule decided | owner 2026-12-11: always masked, or not captured and left to the user; how: 待 cyh (3), security |
| 23 | Operate | Downloads; uploads | C | C | download records; uploads out |
| 24 | Operate | JS dialogs, HTTP auth, permission prompts | P | P | HTTP auth and permission prompts are "your turn"; JS dialogs 待 cyh (3) |
| 25 | Operate | Prompt injection | P | P | Agent words labelled in the popup; stated when turning on use without asking; 待 cyh (3, 5), security |
| 26 | Operate | Another Agent or Task uses the group | P | C | lease bound to (Session, run chain) inside the instance (§4.3) |
| 27 | Operate | Steps recorded with device and site | C | C | chat/steps |
| 28 | Operate | Sensitive pages marked | C | C | chat/steps, chat/steps-payment |
| 29 | Take back | From the popup | C | C | popup/active |
| 30 | Take back | From the chat | C | C | chat/request-card, chat/lease-bar |
| 31 | Take back | Chrome's Cancel | C | C | chat/end-reasons |
| 32 | Take back | Close, ungroup, rename the group | C | C | rule (group id) |
| 33 | Take back | Disconnect during a hand-over | C | C | popup/disconnect-in-use, settings/detail-additions, chat/end-reasons |
| 34 | End | Run ends; no time limit | P | C | Agent hands back when its run ends; no limit (owner 15:12); popup/active, chat/end-reasons |
| 35 | End | End reaches the chat after the request settled | C | C | one end event → card and end record (§3.2) |
| 36 | Resilience | Lid closed or asleep | P | C | known close/sleep ends at once (rule, end-reasons); verify 待 cyh (4) |
| 37 | Resilience | Browser restart: no automatic resume | C | C | popup/restored |
| 38 | Resilience | Extension update or reload | P | C | worker restart rule, chat/end-reasons; verify 待 cyh (4) |
| 39 | Resilience | Instance restart or network loss | P | C | chat/end-reasons tells a known close from an unexplained loss |
| 40 | Resilience | Synced Saved Tab Groups | P | P | group id rule; 待 cyh (4) |
| 41 | Account | Sign out of the extension; switch account | P | C | popup/account-menu, popup/switch-account; Web vs extension sign-out (rule) |
| 42 | Account | "Sign out all devices" includes it | C | C | rule (§4.1.1) |
| 43 | Account | Lost device | C | C | settings/detail-additions Remove, sign out all |
| 44 | Release | Store, signing, rollback, kill switch | P | P | decided 15:18 (team account, two-person approval); signing, rollback, kill switch 待 cyh (4) |
| 45 | Release | Version skew | C | C | popup/update, card `update` |
| 46 | Release | Telemetry | M | C | decided 15:18 (local, aggregated by reason, nothing uploaded) |

Review r2: 22 C, 22 P, 2 M. Now (self-score): 37 C, 8 P, 0 M, and row 22's rule decided with its implementation open. Every remaining P, and row 22's implementation, waits on a 待 cyh question. Use without asking is covered by its own section and frames, outside the review's 46 rows.
