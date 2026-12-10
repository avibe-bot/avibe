# Agents use the browser on the user's devices through an Avibe extension

Status: proposal, third design round (2026-12-10, after the second review). Nothing built. Owner: Max (since 2026-12-09); design first, build after the design review.

Issue: https://github.com/avibe-bot/avibe/issues/4862

It replaces the direction text of #2613 (closed 2026-12-03). The device model it plugs into (linking, trust tiers, leases, streams, and a lease's binding inside the instance to a Session and its current run chain) is the #4510 architecture; this document owns what the user sees and the product rules, and points to the architecture for mechanisms.

## What a user gets

An Agent can work in the browser the user already uses, on any of their computers, with the sites that browser is signed in to. The instance and the browser are often on different machines.

Set up once:

1. Install the Avibe extension in Chrome.
2. Click its icon and sign in to the Avibe account (at avibe.bot).
3. The extension lists the instances the account belongs to, each with its full origin and the account, and asks once: connect this browser to these instances. One click connects all of them, each separately, and the popup shows each instance's result; "Not now" connects none and leaves a Connect button in the popup.
4. The browser is now a row in Settings › Devices of each connected instance and in `vibe device list` there.

Each time:

1. In a chat, the Agent asks for a tab. The chat shows a request card: which browser, what to do, the time it is valid until (5 minutes after the ask), Cancel.
2. On the tab to hand over, the user clicks the extension's icon. The popup answers one specific request: the instance and its origin, the chat's title, the Agent, the same valid-until time, and what the Agent may do with the tab. "Hand over this tab" or "Decline".
3. The tab moves into the Avibe tab group and the Agent works there. The chat keeps one record of the hand-over with each step and the site, marks sign-in pages, payment pages and first visits, and a bar above the composer shows the time left and Take back.
4. Before paying, sending, deleting, or changing a password or two-step verification settings, the Agent asks in the chat. At a sign-in, a two-step check or a CAPTCHA it stops and hands the tab to the user.
5. It ends when the user takes it back (in the popup, in the chat, or with Chrome's own Cancel), when the group is emptied, after 10 idle minutes or 60 minutes in all, when the chat's current run of work ends (its run chain: the turn and the continuations it registered), or when the browser, the computer or the instance goes away. The popup, the card and one end record in the chat say which.

## Decided by the owner

- **One Avibe extension** is the route. A separate browser profile does not meet the need: the value is in the sessions the user already has.
- **The scope is the tab group, not the site** (2026-11-30): every tab in the Avibe group can be operated, on any site; a tab dragged in joins, a tab dragged out leaves, a page opened from inside the group joins. No per-site prompt. The consequence is accepted: inside the group the Agent can reach any site that browser is signed in to.
- **Sign in once, every instance of the account** (2026-12-10). The extension signs in to the Avibe account in its own interface, lists the account's instances, and links each one after one confirmation. The account service only signs in and lists instances; it never holds a link or carries page content. Each instance issues and revokes its own link. An instance that appears later is never linked silently: the popup asks. On an organization instance only runs acting for this account may use it (D1). Mechanism: architecture §4.1.1.
- **The hand-over is only the user's own click in the extension's popup**, answering one specific request that names the instance, the chat and the Agent. A sentence in the chat, the Agent, page content, a scheduled Task or another device cannot hand a tab over.
- **A hand-over is a lease** (D2): one chat at a time per browser, ending after 10 idle minutes or 60 minutes in all, on take-back, Chrome's Cancel, disconnect, a lost connection, or the end of the run chain that holds it. Inside the instance the lease is bound to *(Session, current run chain)*: the active turn plus the continuations it registered (an armed Watch or Task that descends from it), using the invocation identity the CLI already has. No credential is handed to the shell. This does not stop a process of the same OS user that sets `AVIBE_SESSION_ID` while the chain is active; that limit is accepted (architecture §4.3, §10). The lease token on the browser link is not a shell credential and travels only inside the encrypted channel. After a browser restart nothing resumes by itself. Mechanism: architecture §3.2, §3.3, §4.3.
- **Irreversible actions** (2026-12-10): paying, sending, deleting, changing a password or two-step verification settings are asked in the chat first; the chat record marks sign-in pages, payment pages and first visits. No per-site prompt in the browser.
- **Sign-in, two-step checks, CAPTCHAs** (2026-12-10): the Agent stops and the user finishes them in the tab. OAuth and payment pop-up windows opened from a tab in the group are part of the lease; which origins a pop-up may follow and when it leaves is **待 cyh** (question 3 below).
- **Files** (2026-12-10): downloads go to the user's own computer (the browser's Downloads), never to the instance, and are in the first version. Uploads are not part of the first version.
- **Chrome only** in the first version. Other browsers that can install it (Edge, Brave) get a one-line explanation. No Safari, Firefox or phone browsers. Cross-device Computer Use is not part of this.
- **Remote hand-over from the iPhone** (2026-12-10 15:09). When the user is away from the computer, they can approve on the iPhone that an Agent uses Chrome on that computer. This **changes the round-1 principle "no use without the user present"**: the user approves, but is not at the browser. See "Remote hand-over" below; it is on the list for cyh and security (question 5).
- Outside the group nothing is reachable: other tabs, history, bookmarks. No cookie is exported; sign-in state does not leave the device. Page content is data, never instructions. Every step is recorded in the chat by the instance, not by the Agent.

## Design frames

The frames are code in `ui/design/frames/browser-extension/` (status `proposed`), drawn with Avibe's tokens and primitives; the pieces that do not exist yet are in `ui/design/kit/browser-extension.tsx`, with the sample requests in `kit/browser-extension-data.tsx`. Every request a view shows is one record (instance, chat, Agent, valid-until time), so no view can show one request's identity for another. Data is made up (example.test sites, sample instances). Render them with `npm run design:shot -- browser-extension` (add `--lang en` for English); every frame has a light and a dark theme. Frames marked **B** are placeholders that follow the review's recommendation until the owner decides.

### The extension's popup (380 px wide, Chrome's popup width)

| Frame | What it shows |
| --- | --- |
| `browser-extension/popup/signed-out` | First open: what the extension does, Sign in to Avibe. |
| `browser-extension/popup/connect` | After sign-in: the account, each instance with its name, kind (personal or organization) and full origin; one Connect for all; Not now; the connection security line. |
| `browser-extension/popup/connect-result` | Each instance's result: one connected, one whose identity check failed, with Retry and no fallback to an unencrypted link. |
| `browser-extension/popup/not-connected` | After Not now: the instances and a Connect button. |
| `browser-extension/popup/idle` | Connected, no request: "No Agent is asking for a tab", connected instances with online and offline. |
| `browser-extension/popup/new-instance` | The account joined another instance: Connect or Don't connect, never silent. |
| `browser-extension/popup/manage` | Disconnect each instance, connect a new one, use another account, sign out and disconnect all. |
| `browser-extension/popup/manage-in-use` | The same, marking the instance that is using the browser (chat and Agent); its Disconnect takes the tab back first; other instances are not affected. |
| `browser-extension/popup/switch-account` | Using another account signs the current one out first and deletes all its links in this browser. |
| `browser-extension/popup/request` | One request: instance and origin, chat title, Agent, valid-until time, the Agent's words (labelled as the Agent's), this tab, what the Agent may and may not do, Hand over or Decline. |
| `browser-extension/popup/cannot-hand-over` | The tab is a Chrome page, a store page, or has Developer Tools open. |
| `browser-extension/popup/request-gone` | The click arrived after the chat cancelled the request or it expired: nothing was handed over. |
| `browser-extension/popup/two-requests` | Two chats asking at once: answered one at a time; one chat at a time. |
| `browser-extension/popup/active-waiting` | Handed to CoinSummer: the popup names the instance, chat and Agent actually holding the tab; the other request is listed, can be declined, and cannot be handed over until this one ends. |
| `browser-extension/popup/active` | Handed over: the chat, the tabs in the group (with a pop-up window), a download, time left and what ends it sooner, Take back. |
| `browser-extension/popup/active-ending` | **B** (#4): one minute before the 60-minute end, a warning in place; 60 minutes is never extended. |
| `browser-extension/popup/your-turn` | The Agent stopped at two-step verification: finish it, then tell the Agent. **B** (#10): the popup offers only "Back to the chat", not a second confirm. |
| `browser-extension/popup/ended` | The reason, said once; Done returns to the requests still waiting, or to idle. |
| `browser-extension/popup/restored` | After a Chrome restart: the restored group is not handed over. |
| `browser-extension/popup/blocked` | Chrome managed by an organization that blocks the debugger permission. |
| `browser-extension/popup/update` | Version mismatch: the extension needs an update for one instance; another instance needs an Avibe update. |
| `browser-extension/popup/unsupported` | Opened in Edge: the extension runs in Chrome. |

### Remote hand-over (2026-12-10 15:09)

| Frame | What it shows |
| --- | --- |
| `browser-extension/chat/remote-card` | The chat card for a remote request: waiting for the iPhone (the site, valid-until time, Cancel) → in use remotely (no time limit, Take back) → taken back; declined on the iPhone; unavailable at once when Chrome is closed, the extension is not connected, or the computer is asleep. |
| `browser-extension/chat/remote-iphone` | The approval card in the iPhone App, drawn like the shipped Health request card: site, browser, instance, chat, Agent, what it covers; Approve with Face ID or Decline; in use with Take back; taken back with the reason. |
| `browser-extension/popup/remote-active` | Chrome during a remote hand-over: "Remote hand-over · from iPhone", the chat and Agent, the new group the Agent opened, no time limit, Take back. Chrome's debugging bar shows as usual. |
| `browser-extension/chat/end-reasons` | Adds "taken back on the iPhone" and "the Agent finished", and marks the reasons that apply only at the computer (10 idle minutes, 60 minutes) or only remotely. |

### The chat

| Frame | What it shows |
| --- | --- |
| `browser-extension/chat/ask` | The Agent asks for a tab, in its own words (shipped chat page). |
| `browser-extension/chat/request-card` | The request card the instance writes: waiting (valid-until time, Cancel) → in use (time left, Take back) → taken back with the reason; and the one system end record written from the same end event. |
| `browser-extension/chat/request-card-states` | Expiring (countdown in the last 2 minutes), cancelled, declined, expired, no browser connected (get the extension), browser offline while the instance is online, browser in use by another chat, extension too old, blocked by the organization. |
| `browser-extension/chat/request-card-phone` | The card and the lease bar at phone width; the time left is never truncated. |
| `browser-extension/chat/lease-bar` | The bar above the composer while this chat holds the browser; **B** (#4) the one-minute warning. |
| `browser-extension/chat/steps` | One record per hand-over, in time order: each step and site, marks for pop-up, sign-in page and first visit, your reply as a segment of the same record; the "your turn" record; the download record. |
| `browser-extension/chat/steps-payment` | Payment: opened and not submitted; your confirmation; submitted as confirmed; what the page showed (success, failure, or unknown with no retry). Submitted is not charged. |
| `browser-extension/chat/irreversible-ask` | The Agent asks before paying (shipped chat page). |
| `browser-extension/chat/end-reasons` | Every way a hand-over ends: the popup's line, the chat record's line and the card's summary. |

### Settings › Devices

| Frame | What it shows |
| --- | --- |
| `browser-extension/settings/list` | The browser as a row: name, "Browser · Avibe extension 1.0.0", online over the tunnel. |
| `browser-extension/settings/list-offline` | The same row when the extension is not connected: last seen. |
| `browser-extension/settings/detail` | The shipped detail with proposed data. |
| `browser-extension/settings/detail-additions` | Kit draft of what the shipped detail lacks: the "Browser tabs" capability with the hand-over in progress and Take back; Remove, which disconnects this browser from this instance only (and takes back a hand-over in progress) while its links to other instances stay. |

### Round 1 sketches

`docs/images/device-browser-extension/` keeps the round-1 sketches. `00` (install dialog), `06` and `06b` (the tab group and Chrome's debugging bar) still illustrate the browser's own chrome. `01`, `02`, `03`, `04`, `05`, `07`, `08`, `09` and `10` are replaced by the frames above: the connect consent moved from the Avibe page into the extension, the popup answers a request, and the end of a hand-over is an instance record, not the Agent's sentence.

## Rules the frames express

- **Requests.** A request is valid for 5 minutes, until a fixed time that the card and the popup both show; nothing resets it. A countdown appears only in its last 2 minutes. The popup lists every pending request for this browser and the user answers one at a time. While one chat holds the browser, every other request reads "browser in use" in its chat; the popup lists it, where it can be declined but not handed over. When the hand-over ends, an unexpired request is answerable again and still needs the user's click. "Browser in use" is derived from the live lease, never stored on the request. Clicking the icon with nothing pending shows "No Agent is asking for a tab"; there is no hand-over without a request.
- **Clicks that arrive late.** The instance settles every click against the request's current state. If the chat cancelled the request or it expired while the popup showed it, the click hands nothing over and the popup says "This request has ended"; the card reads "Cancelled" or "Expired". Making the settlement atomic is the instance's job (**待 cyh**, question 2).
- **Several browsers.** With more than one connected browser the Agent asks in the chat which one, naming each by its name and when it was last active (architecture §5); the card then names the browser it went to. Nothing is chosen by guessing.
- **What the popup trusts and shows.** The instance name, origin, chat title and Agent come from the instance over the link. The Agent's own words are shown as the Agent's, with a length cap, and never replace those fields. The chat's title, the Agent and the request's words are shown only when the linked account can read that chat; acting for the account (D1) is not by itself enough. What a request from a chat the account cannot read shows instead is **待 cyh** (question 2).
- **What the Agent may do.** Read the page and take screenshots, click, type and scroll, open pages in the group, and download to this computer, on any site in the group including signed-in ones. It cannot upload files or run scripts. The popup says this before every hand-over. The exact typed action list and its limits are **待 cyh** and security (question 3).
- **The lease.** The popup, the card and the bar show the time left to the 60-minute end ("up to 41 minutes"), and say that 10 idle minutes or the end of the chat's run of work end it sooner. Idle means no Agent action for 10 minutes. The 60-minute cap is absolute; the Agent asks again if it needs more.
- **Your turn.** At a sign-in page, two-step check, CAPTCHA, HTTP sign-in, or a site permission prompt (camera, location, notifications) the Agent stops; the instance writes "your turn" into the chat and the popup shows it. The user finishes it in the tab and replies in the chat. The Agent never types passwords or codes. Whether the reply continues the same run chain, and what happens when it does not, is **待 cyh** (question 2).
- **Marks.** The instance marks a step's page as a sign-in page, a payment page, or a first visit (no visit by this browser through Avibe before), and a pop-up window. The Agent cannot write or remove them.
- **One record per hand-over.** The instance keeps one step record per lease, filed by the lease's id, in the order things happened. A reply of the user's in the chat starts a new segment of the same record; it never opens a second record or counts a step twice.
- **Payment after confirmation.** The record says the submit happened with the amount and payee as confirmed, then what the page showed: success, failure, or an unknown result (for example the connection dropped). Submitted is not charged. An unknown result is never retried automatically. Re-asking when the amount or payee changed before the submit, and preventing a double submit after a drop, are **待 cyh** (question 2).
- **Downloads.** Saved to the browser's Downloads on that computer; the chat records the file name and size and says it stayed there. The extension blocks file uploads (`DOM.setFileInputFiles`) and file choosers.
- **Ends.** Each end is one event. From it the card turns "Taken back" with a short reason, and the chat gets one system end record; the two are never written separately (`chat/end-reasons`): taken back in Chrome, taken back in the chat, Chrome's Cancel, the group emptied (tabs closed, dragged out, or ungrouped), 10 idle minutes, 60 minutes, the run chain ended, disconnected or removed, the extension updated or reloaded, Chrome closed or the computer asleep, the instance restarted, and contact lost for over 30 seconds for no known reason. The group is tracked by the id the extension stored, never by its title or colour, so renaming it changes nothing.
- **Closing and sleeping.** When the extension knows Chrome is closing or the computer is going to sleep, it ends the hand-over at once. Only an unexplained loss of contact waits 30 seconds before the instance ends it. A restart of the extension's service worker alone is not an end: on waking, the extension asks the instance whether the lease is still live before it acts, and if Chrome detached the tab meanwhile, the hand-over ends as "the extension reloaded". Verifying these on the minimum Chrome version is **待 cyh** (question 4).
- **Restart.** After Chrome restarts, the restored "Avibe" group is ordinary tabs. Presence to the instances reconnects by itself; a hand-over never does.
- **Edges.** A managed Chrome that blocks the debugger permission shows "Blocked by your organization" in the popup and on the chat card. If policy blocks the extension itself, nothing runs to report it: the instance sees the browser offline (or never connected), and the card says so. A version mismatch names which side updates. With the browser offline and its instance online, the card says the browser is offline and promises no delivery; whether the request waits until its valid-until time or fails at once is **待 cyh** (12C). With the instance offline, its chats get no new card; the popup lists that instance as offline. Other browsers get one line.
- **Accounts.** Signing out of the Avibe Web page signs out that page only; the extension's sign-in and links are separate. Signing out in the extension, or using another account, deletes every link of the current account in this browser (each instance revokes its own), ending any hand-over; nothing carries over to the new account, whose instances are listed for confirmation again. "Sign out all devices" on an instance removes this browser's link there (§4.1.1). Removing the browser in Settings › Devices disconnects it from that instance only.
- **Failed key check.** An instance whose signed key cannot be verified is listed as not connected, with Retry and no way to continue unencrypted.
- **Words.** "Hand over this tab" / 交出这个标签页 and "Take back" / 收回 everywhere; "instance" / 实例 as in Avibe Desktop; "chat" in English copy, 会话 in Chinese. No copy describes the product as unfinished.

## Remote hand-over

Decided by the owner on 2026-12-10 at 15:09.

1. An Agent asks for a remote hand-over in a chat. The chat card reads "Waiting for your iPhone" and names the browser and the site.
2. The Avibe iPhone App shows an approval card like the Health request card: the instance, the chat, the Agent, the site it will open, and the browser. The user approves with Face ID (the system prompt); Decline ends it.
3. The extension opens a new Avibe tab group for the Agent. It can use the browser's sign-ins. Tabs the user already has open are never handed over remotely.
4. Chrome shows its debugging bar as usual, and the popup reads "Remote hand-over · from iPhone".
5. It ends when the user takes it back on the iPhone or in Chrome (Take back, Chrome's Cancel, or closing the group), when the Agent finishes and hands it back, or when the browser disconnects.

Rules:

- **No time limit** for now (no idle or 60-minute end); one may be added later. No screenshot mirroring to the iPhone.
- **Preconditions**: Chrome is open, the extension is connected, the computer is awake. If any is missing, the chat says so at once; the request is not queued.
- Everything else is as for a hand-over at the computer: one chat at a time, irreversible actions asked in the chat, "your turn" at sign-ins, steps recorded by the instance, downloads to that computer.
- The local limits (10 idle minutes, 60 minutes) are unchanged while the owner considers removing them too.

For cyh and security (question 5): this changes the first version's "no use without the user present". Nobody watches the browser while the Agent works, and nothing ends it by time. Open points: whether the Agent may leave the approved site within its new group; how Face ID approval binds to that one request (and its instance, chat, Agent, and site) so it cannot be replayed; whether the iPhone may approve when the browser's computer is unlocked and someone else is at it; how "your turn" works when the user is not at the browser; and how a request is shown on the iPhone when the App is not open (notification or not).

Not decided, for PM: whether one request can be answered either way (at the computer with a tab, or on the iPhone with a new group, first answer wins) or the Agent asks for one mode.

## Connection security

Decided by the owner on 2026-12-10, after the tunnel review (`tunnel.md`): the extension dials each instance's own HTTPS origin and keeps one WSS per linked instance (architecture §3.3), and what travels over it is **encrypted end to end at the application layer**, because the tunnel's edge terminates TLS.

- Each instance's public key reaches the extension in a list the account service signs (account, instance ID, instance public key). The extension checks it against a root built into the extension and pins the key per instance. It never trusts a key taken from the same public connection it is protecting.
- The inner channel is **mutually authenticated**: the extension proves the instance holds the pinned key, and the instance proves the extension holds its link. The link credential, every lease token and all business data (requests, actions, snapshots, screenshots, records) travel only inside it. The outer connection carries no business credential, including no Web session cookie: the instance's Web SID is `Path=/`, so a different URL path does not isolate it, and the extension's outer upgrade must be shown to send none (**待 cyh**, question 1).
- A failed check never falls back to an unencrypted or unpinned connection: that instance shows as not connected. A key rotation or an instance transfer goes through the signed list, never through a downgrade.
- The edge still sees metadata (that a connection exists, when, and how much).

The user-facing sentence, in `popup/connect`: "Page content is encrypted so that only this browser and the instance you hand a tab to can see it." / 「页面内容加密传输，只有这个浏览器和你交出标签页的那个实例能看到。」 It promises page content only, toward the one instance a tab was handed to at that time. It does not suggest that other connected instances share it, and it makes no promise about what that instance's later chats or models do with it.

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

In: the Chrome extension from the store; account sign-in and per-instance links; requests, hand-over, the lease and its ends; reading a page, clicking, typing, scrolling, screenshots and navigating inside the group; downloads to the user's computer; the chat card, records and marks; the row in Settings › Devices; the command, the Skill rules (ask before irreversible actions, stop at sign-ins).

In as well (2026-12-10 15:09): remote hand-over approved on the iPhone, limited to a new group the Agent opens.

Out: browsers other than Chrome; phone browsers; handing over tabs the user already has open while away; screenshot mirroring to the iPhone; uploads and moving files between the page and the instance; raw protocol access; a local Chrome DevTools Protocol route.

## Placeholders awaiting the owner (B)

Drawn as the second review recommends; none changes a decided rule. They stay placeholders until Max answers.

| # | Placeholder |
| --- | --- |
| 2 | The toolbar icon shows one dot while a request can be answered: no count, instance or chat, and no system notification. (Prototype only; nothing in the frames.) |
| 4 | Limits are named in the existing bar and popup; with one minute left they warn in place (`popup/active-ending`, `chat/lease-bar`). No notification; no pause while it is the user's turn; 60 minutes is never extended. |
| 10 | After the user's turn, the only way on is a reply in the chat; the popup offers "Back to the chat", not a second confirm (`popup/your-turn`). |
| new | Instances the account does not list (loopback, LAN-only, unbound) are not added by hand in the first version; a listed instance on a custom domain with trusted HTTPS is not excluded. |
| new | Releases go out from a store account the team holds, with strong authentication and two-person approval. |
| new | Telemetry starts local and aggregated by reason (attach failures, lease ends); no site, chat or page content leaves the device. |

## 待 cyh (C)

Not decided here. The review's four question groups, the C parts of gaps 11 and 12, and the remote hand-over:

| # | Question | Who |
| --- | --- | --- |
| 1 | How the extension signs in to each instance while keeping one confirmation; how to prove the outer upgrade from a Chrome signed in to the Web page carries no SID or credential; how the signed list's target is checked against the origin the user sees; key rotation and instance transfer without a downgrade. | cyh, #4510 |
| 2 | How the original run chain survives while waiting for a hand-over, a two-step check, or a payment confirmation; rejecting stale clicks, cross-chain or cross-account use, and a payment confirmation whose target changed; not disclosing the title of a chat the account cannot read. | cyh |
| 3 | Restricting targets and actions on the device; recognizing and redacting sensitive fields; no reading or operating during "your turn"; which origin an OAuth pop-up follows; handing back to the user when an action is unknown or a field cannot be redacted. JS `alert`/`confirm`/`beforeunload` handling. | cyh, security |
| 4 | Known close or sleep ends at once and only unexplained drops wait 30 seconds; on the minimum Chrome, recovery checks the lease first, a worker restart or a synced group never re-attaches, an instance restart records one end, nothing is submitted twice. Verify PDF viewer, Developer Tools, managed blocking. Who owns store signing, rollback and the kill switch. | cyh, owner, security |
| 11C | Confirmation covers the current action and target only; a changed amount or payee asks again; an unknown result after a drop is never retried. | cyh |
| 12C | With the browser offline, whether a request waits until its valid-until time or fails at once. | cyh |
| 5 | Remote hand-over (owner, 2026-12-10 15:09) changes "no use without the user present": no one at the browser, no time limit. Whether the Agent may leave the approved site; binding Face ID approval to exactly one request; someone else at the unlocked computer; "your turn" while away; reaching the iPhone when the App is closed. | cyh, security |

## Feature completeness checklist

From the round-1 review (`review.md` of PM's matter), rescored by the second review (`review-r2.md`: 22 C, 22 P, 2 M), then this round's self-score. **C** covered by a frame or a rule here, **P** partial, **M** missing.

| # | Stage | Scenario | Review r2 | Now | Where / who |
|---|---|---|---|---|---|
| 1 | Setup | Install from store, permissions dialog | C | C | sketch 00 |
| 2 | Setup | Connect consent | C | C | popup/signed-out, popup/connect; sign-in mechanism: 待 cyh (1) |
| 3 | Setup | "Not now", connecting later | C | C | popup/not-connected, popup/manage |
| 4 | Setup | Foreign page / Show page / other instance | C | C | no page in the middle (§4.1.1) |
| 5 | Setup | Local, LAN or custom-domain origin | P | P | B placeholder: unlisted not hand-added, custom HTTPS domains kept |
| 6 | Setup | Managed Chrome blocks it | P | C | popup/blocked, card `blocked`; extension itself blocked → browser offline (rule) |
| 7 | Setup | Several profiles; Edge/Brave | C | C | each profile is its own row; popup/unsupported |
| 8 | Setup | One browser, several instances | P | C | popup/connect, connect-result, new-instance, manage |
| 9 | Setup | Shared instance: whose browser | C | C | the signed account's; D1 line in popup/connect |
| 10 | Ask | Agent asks; waiting | C | C | chat/ask, chat/request-card |
| 11 | Ask | No browser; offline; several browsers | P | C | card `no-browser`, `offline`; several browsers: the Agent asks (rule, §5) |
| 12 | Ask | Expires, cancelled, declined | P | C | card `expiring`, `cancelled`, `expired`, `declined`; popup/request-gone |
| 13 | Ask | Two chats waiting; nothing waiting | P | C | popup/two-requests, popup/active-waiting, popup/ended, card `busy`; prototype ⑤ |
| 14 | Ask | Popup names the chat and Agent | P | C | popup/request; disclosure rule; fallback 待 cyh (2) |
| 15 | Hand-over | Click → group → attach → bar | C | C | popup/request, sketches 06, 06b |
| 16 | Hand-over | Attach fails | P | P | popup/cannot-hand-over; PDF viewer 待 cyh (4) |
| 17 | Operate | Typed actions | P | P | scope stated in popup/request; action list 待 cyh (3) |
| 18 | Operate | Tab dragged in or out; child tab | C | C | rule |
| 19 | Operate | Pop-up windows (OAuth, payment) | P | P | in the lease; which origin it follows 待 cyh (3) |
| 20 | Operate | Sign-in, 2FA, CAPTCHA | P | P | popup/your-turn, chat/steps; continuing the run chain 待 cyh (2) |
| 21 | Operate | Irreversible actions | P | C | chat/irreversible-ask, chat/steps-payment (after confirmation); 11C 待 cyh |
| 22 | Operate | Autofilled passwords in snapshots | M | M | 待 cyh (3), security |
| 23 | Operate | Downloads; uploads | C | C | download records; uploads out |
| 24 | Operate | JS dialogs, HTTP auth, permission prompts | P | P | HTTP auth and permission prompts are "your turn"; JS dialogs 待 cyh (3) |
| 25 | Operate | Prompt injection | P | P | Agent words labelled in the popup; 待 cyh (3), security |
| 26 | Operate | Another Agent or Task uses the group | P | C | lease bound to (Session, run chain) inside the instance (§4.3) |
| 27 | Operate | Steps recorded with device and site | C | C | chat/steps |
| 28 | Operate | Sensitive pages marked | C | C | chat/steps, chat/steps-payment |
| 29 | Take back | From the popup | C | C | popup/active |
| 30 | Take back | From the chat | C | C | chat/request-card, chat/lease-bar |
| 31 | Take back | Chrome's Cancel | C | C | chat/end-reasons |
| 32 | Take back | Close, ungroup, rename the group | C | C | rule (group id) |
| 33 | Take back | Disconnect during a hand-over | C | C | popup/manage-in-use, settings/detail-additions, chat/end-reasons |
| 34 | End | Run ends, idle, maximum | P | C | "up to" time plus what ends it sooner; popup/active, chat/end-reasons |
| 35 | End | End reaches the chat after the request settled | C | C | one end event → card and end record (§3.2) |
| 36 | Resilience | Lid closed or asleep | P | C | known close/sleep ends at once (rule, end-reasons); verify 待 cyh (4) |
| 37 | Resilience | Browser restart: no automatic resume | C | C | popup/restored |
| 38 | Resilience | Extension update or reload | P | C | worker restart rule, chat/end-reasons; verify 待 cyh (4) |
| 39 | Resilience | Instance restart or network loss | P | C | chat/end-reasons tells a known close from an unexplained loss |
| 40 | Resilience | Synced Saved Tab Groups | P | P | group id rule; 待 cyh (4) |
| 41 | Account | Sign out of the extension; switch account | P | C | popup/manage, popup/switch-account; Web vs extension sign-out (rule) |
| 42 | Account | "Sign out all devices" includes it | C | C | rule (§4.1.1) |
| 43 | Account | Lost device | C | C | settings/detail-additions Remove, sign out all |
| 44 | Release | Store, signing, rollback, kill switch | P | P | B placeholder (team account, two-person approval); 待 cyh (4) |
| 45 | Release | Version skew | C | C | popup/update, card `update` |
| 46 | Release | Telemetry | M | M | B placeholder (local, aggregated by reason) |

Review r2: 22 C, 22 P, 2 M. Now (self-score): 35 C, 9 P, 2 M. Every remaining P or M waits on a 待 cyh question or a B decision.
