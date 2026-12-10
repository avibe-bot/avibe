# Agents use the browser on the user's devices through an Avibe extension

Status: proposal, second design round (2026-12-10). Nothing built. Owner: Max (since 2026-12-09); design first, build after the design review.

Issue: https://github.com/avibe-bot/avibe/issues/4862

It replaces the direction text of #2613 (closed 2026-12-03). The device model it plugs into (linking, trust tiers, leases, streams, run capability) is the #4510 architecture; this document owns what the user sees and the product rules, and points to the architecture for mechanisms.

## What a user gets

An Agent can work in the browser the user already uses, on any of their computers, with the sites that browser is signed in to. The instance and the browser are often on different machines.

Set up once:

1. Install the Avibe extension in Chrome.
2. Click its icon and sign in to the Avibe account (at avibe.bot).
3. The extension lists the instances the account belongs to, each with its full origin and the account, and asks once: connect this browser to these instances. One click connects all of them; "Not now" connects none and leaves a Connect button in the popup.
4. The browser is now a row in Settings › Devices of each connected instance and in `vibe device list` there.

Each time:

1. In a chat, the Agent asks for a tab. The chat shows a request card: which browser, what to do, valid for 5 minutes, Cancel.
2. On the tab to hand over, the user clicks the extension's icon. The popup answers one specific request: the instance and its origin, the chat's title and the Agent. "Hand over this tab" or "Decline".
3. The tab moves into the Avibe tab group and the Agent works there. The chat shows each step and the site, marks sign-in pages, payment pages and first visits, and a bar above the composer shows the time left and Take back.
4. Before paying, sending, deleting, or changing a password or two-step settings, the Agent asks in the chat. At a sign-in, a two-step check or a CAPTCHA it stops and hands the tab to the user.
5. It ends when the user takes it back (in the popup, in the chat, or with Chrome's own Cancel), when the group is emptied, after 10 idle minutes or 60 minutes in all, when the Agent's run ends, or when the browser, the computer or the instance goes away. Both the popup and the chat say which.

## Decided by the owner

- **One Avibe extension** is the route. A separate browser profile does not meet the need: the value is in the sessions the user already has.
- **The scope is the tab group, not the site** (2026-11-30): every tab in the Avibe group can be operated, on any site; a tab dragged in joins, a tab dragged out leaves, a page opened from inside the group joins. No per-site prompt. The consequence is accepted: inside the group the Agent can reach any site that browser is signed in to.
- **Sign in once, every instance of the account** (2026-12-10). The extension signs in to the Avibe account in its own interface, lists the account's instances, and links each one after one confirmation. The account service only signs in and lists instances; it never holds a link or carries page content. Each instance issues and revokes its own link. An instance that appears later is never linked silently: the popup asks. On an organization instance only runs acting for this account may use it (D1). Mechanism: architecture §4.1.1.
- **The hand-over is only the user's own click in the extension's popup**, answering one specific request that names the instance, the chat and the Agent. A sentence in the chat, the Agent, page content, a scheduled Task or another device cannot hand a tab over.
- **A hand-over is a lease** (D2): one chat at a time per browser, ending after 10 idle minutes or 60 minutes in all, on take-back, Chrome's Cancel, disconnect, a lost connection, or the end of the run that holds it. It is held by the run, not by a Session ID. After a browser restart nothing resumes by itself. Mechanism: architecture §3.2, §3.3, §4.3.
- **Irreversible actions** (2026-12-10): paying, sending, deleting, changing a password or two-step settings are asked in the chat first; the chat record marks sign-in pages, payment pages and first visits. No per-site prompt in the browser.
- **Sign-in, two-step checks, CAPTCHAs** (2026-12-10): the Agent stops and the user finishes them in the tab. OAuth and payment pop-up windows opened from the group are part of the lease.
- **Files** (2026-12-10): downloads go to the user's own computer (the browser's Downloads), never to the instance. Uploads are not part of the first version.
- **Chrome only** in the first version. Other browsers that can install it (Edge, Brave) get a one-line explanation. No Safari, Firefox or phone browsers. No use without the user present. Cross-device Computer Use is not part of this.
- Outside the group nothing is reachable: other tabs, history, bookmarks. No cookie is exported; sign-in state does not leave the device. Page content is data, never instructions. Every step is recorded in the chat by the instance, not by the Agent.

## Design frames

The frames are code in `ui/design/frames/browser-extension/` (status `proposed`), drawn with Avibe's tokens and primitives; the pieces that do not exist yet are in `ui/design/kit/browser-extension.tsx`. Data is made up (example.test sites, sample instances). Render them with `npm run design:shot -- browser-extension` (add `--lang en` for English); every frame has a light and a dark theme.

### The extension's popup (380 px wide, Chrome's popup width)

| Frame | What it shows |
| --- | --- |
| `browser-extension/popup/signed-out` | First open: what the extension does, Sign in to Avibe. |
| `browser-extension/popup/connect` | After sign-in: the account, each instance with its name, kind (personal or organization) and full origin; one Connect for all; Not now; the connection security line. |
| `browser-extension/popup/not-connected` | After Not now: the instances and a Connect button. |
| `browser-extension/popup/idle` | Connected, no request: "No Agent is asking for a tab", connected instances with online and offline. |
| `browser-extension/popup/new-instance` | The account joined another instance: Connect or Don't connect, never silent. |
| `browser-extension/popup/manage` | Disconnect each instance, connect a new one, sign out and disconnect all. |
| `browser-extension/popup/request` | One request: instance and origin, chat title, Agent, the Agent's words (labelled as the Agent's), this tab, what handing over means, Hand over or Decline. |
| `browser-extension/popup/cannot-hand-over` | The tab is a Chrome page, a store page, or has Developer Tools open. |
| `browser-extension/popup/two-requests` | Two chats asking at once: answered one at a time; one chat at a time. |
| `browser-extension/popup/active` | Handed over: the chat, the tabs in the group (with a pop-up window), a download, time left, Take back. |
| `browser-extension/popup/your-turn` | The Agent stopped at two-step verification: finish it, then tell the Agent. |
| `browser-extension/popup/ended` | Taken back (the idle case); the other reasons are in `chat/end-reasons`. |
| `browser-extension/popup/restored` | After a Chrome restart: the restored group is not handed over. |
| `browser-extension/popup/blocked` | Chrome managed by an organization that blocks the debugger permission. |
| `browser-extension/popup/update` | Version mismatch: the extension needs an update for one instance; another instance needs an Avibe update. |
| `browser-extension/popup/unsupported` | Opened in Edge: the extension runs in Chrome. |

### The chat

| Frame | What it shows |
| --- | --- |
| `browser-extension/chat/ask` | The Agent asks for a tab, in its own words (shipped chat page). |
| `browser-extension/chat/request-card` | The request card the instance writes: waiting (Cancel) → in use (time left, Take back) → taken back. |
| `browser-extension/chat/request-card-states` | Declined, expired, no browser connected (get the extension), browser offline, browser in use by another chat, extension too old, blocked by the organization. |
| `browser-extension/chat/request-card-phone` | The card and the lease bar at phone width. |
| `browser-extension/chat/lease-bar` | The bar above the composer while this chat holds the browser. |
| `browser-extension/chat/steps` | The step record: each step and site, with marks for pop-up, sign-in page and first visit; the "your turn" record; the download record. |
| `browser-extension/chat/steps-payment` | A payment page opened and not submitted, marked. |
| `browser-extension/chat/irreversible-ask` | The Agent asks before paying (shipped chat page). |
| `browser-extension/chat/end-reasons` | Every way a hand-over ends: the popup's line and the chat record's line. |

### Settings › Devices

| Frame | What it shows |
| --- | --- |
| `browser-extension/settings/list` | The browser as a row: name, "Browser · Avibe extension 1.0.0", online over the tunnel. |
| `browser-extension/settings/list-offline` | The same row when the extension is not connected: last seen. |
| `browser-extension/settings/detail` | The row's detail with its way out. |

The settings frames draw the shipped Devices page with proposed data. Three things it cannot say yet, to add when built: the row's capability ("Browser tabs", `tab`); an active hand-over in the detail (which chat, time left, Take back); and the way out worded as "Remove" for an extension link (the shipped "Sign out this device" is for sign-ins). Removing ends this instance's link and any hand-over in progress.

### Round 1 sketches

`docs/images/device-browser-extension/` keeps the round-1 sketches. `00` (install dialog), `06` and `06b` (the tab group and Chrome's debugging bar) still illustrate the browser's own chrome. `01`, `02`, `03`, `04`, `05`, `07`, `08`, `09` and `10` are replaced by the frames above: the connect consent moved from the Avibe page into the extension, the popup answers a request, and the end of a hand-over is an instance record, not the Agent's sentence.

## Rules the frames express

- **Requests.** A request lives 5 minutes. The popup lists every pending request for this browser, grouped by instance and chat, and the user answers one at a time. While one chat holds the browser, other requests read "browser in use" in their chat and stay pending until they expire. Clicking the icon with nothing pending shows "No Agent is asking for a tab"; there is no hand-over without a request.
- **What the popup trusts.** The instance name, origin, chat title and Agent come from the instance over the link. The Agent's own words are shown as the Agent's, with a length cap, and never replace those fields.
- **The lease.** Time left is shown in the popup, on the chat card and in the bar. Idle means no Agent action for 10 minutes. The 60-minute cap is absolute; the Agent asks again if it needs more.
- **Your turn.** At a sign-in page, two-step check, CAPTCHA, HTTP sign-in, or a site permission prompt (camera, location, notifications) the Agent stops; the instance writes "your turn" into the chat and the popup shows it. The user finishes it in the tab and replies in the chat. The Agent never types passwords or codes. Whether the idle clock pauses while it waits for the user is open (cyh).
- **Marks.** The instance marks a step's page as a sign-in page, a payment page, or a first visit (no visit by this browser through Avibe before), and a pop-up window. The Agent cannot write or remove them.
- **Downloads.** Saved to the browser's Downloads on that computer; the chat records the file name and size and says it stayed there. The extension blocks file uploads (`DOM.setFileInputFiles`) and file choosers.
- **Ends.** Each end writes one record into the chat with its reason (`chat/end-reasons`): taken back in Chrome, taken back in the chat, Chrome's Cancel, the group emptied (tabs closed, dragged out, or ungrouped), 10 idle minutes, 60 minutes, the run ended, disconnected or removed, the extension updated or reloaded, the connection lost for over 30 seconds (Chrome closed, the computer asleep or the lid shut), the instance restarted. The group is tracked by the id the extension stored, never by its title or colour, so renaming it changes nothing.
- **Restart.** After Chrome restarts, the restored "Avibe" group is ordinary tabs. Presence to the instances reconnects by itself; a hand-over never does.
- **Edges.** A managed Chrome that blocks the extension or its debugger permission shows "Blocked by your organization" in the popup and on the chat card. A version mismatch names which side updates. An offline instance shows in the popup's list and its Agents get "browser offline". Other browsers get one line.
- **Failed key check.** An instance whose signed key cannot be verified is listed as not connected, with no way to continue unencrypted.
- **Words.** "Hand over this tab" / 交出这个标签页 and "Take back" / 收回 everywhere; "instance" / 实例 as in Avibe Desktop; "chat" in English copy, 会话 in Chinese. No copy describes the product as unfinished.

## Connection security

Decided by the owner on 2026-12-10, after the tunnel review (`tunnel.md`): the extension dials each instance's own HTTPS origin and keeps one WSS per linked instance (architecture §3.3), and what travels over it is **encrypted end to end at the application layer**, because the tunnel's edge terminates TLS.

- Each instance's public key reaches the extension in a list the account service signs (account, instance ID, instance public key). The extension checks it against a root built into the extension and pins the key per instance. It never trusts a key taken from the same public connection it is protecting.
- A failed check never falls back to an unencrypted or unpinned connection: that instance shows as not connected.
- The edge still sees metadata (that a connection exists, when, and how much).

The user-facing sentence, in `popup/connect`: "Page content is encrypted so that only this browser and the instances you connect can see it." / 「页面内容加密传输，只有这个浏览器和你连接的实例能看到。」 It promises page content only, and no copy claims more.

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
- the lease with a typed end event delivered after the request settled, held by the run capability (§3.2, §4.3), which closes B2;
- the stream terminated by the instance, never relayed by the account service (§3.3), which closes B3;
- the weak trust tier for an extension: leases only (§4.2);
- per-capability versions and `update_required` (§4.5).

The capability is named `tab` (lane recommendation, architecture §10).

## Other routes

| Route | Standing |
| --- | --- |
| Apple Events (`do JavaScript`) | Not pursued: macOS only, an obscure browser setting plus an Automation permission, and only a browser on the instance's own machine. |
| The third-party extension behind the `playwriter` Skill | Stays for people who set it up themselves. Its hand-over, marks and identity are not ours, so it is not the entry for ordinary users. |
| Chrome DevTools Protocol from a local client, including the pure-Rust client in `cua-driver` (#4849) | **To be assessed when the build is designed** (owner, 2026-12-04; the driver's browser tools stay closed in Computer Use meanwhile). Two questions decide it: can it take over the user's own signed-in default profile (recent Chrome is reported to refuse remote debugging on the default profile: not re-verified by us), and can it reach a browser on a device other than the instance's. It could still serve inside the design, for example on the instance's own machine. |

## First version

In: the Chrome extension from the store; account sign-in and per-instance links; requests, hand-over, the lease and its ends; reading a page, clicking, typing, scrolling, screenshots and navigating inside the group; downloads to the user's computer; the chat card, records and marks; the row in Settings › Devices; the command, the Skill rules (ask before irreversible actions, stop at sign-ins).

Out: browsers other than Chrome; phone browsers; use without the user present; uploads and moving files between the page and the instance; raw protocol access.

## Open

| Item | Decides |
| --- | --- |
| How the extension signs in to each instance (instance redirect, or an account-service assertion bound to the challenge) | cyh, #4510 |
| The typed action list and its limits; redacting password and payment fields in snapshots and screenshots | security, cyh |
| Instances the account service does not list (loopback, LAN-only, unbound): out of the first version, or a manual add | owner, cyh |
| Whether the idle clock pauses while waiting for the user | cyh |
| JS `alert`/`confirm`/`beforeunload` handling | cyh |
| Web Store publisher account, signing, review, rollback and kill switch | owner, security |
| Telemetry: attach failures and lease ends by reason | owner |
| Verify on Chrome: PDF viewer snapshots, pop-up window attach, Developer Tools open, MV3 lifetime on the minimum version, synced Saved Tab Groups | cyh |

## Feature completeness checklist

From the round-1 review (`review.md` of PM's matter); status after this round. **C** covered by a frame or a rule here, **P** partial, **M** missing.

| # | Stage | Scenario | Round 1 | Now | Where / who |
|---|---|---|---|---|---|
| 1 | Setup | Install from store, permissions dialog | C | C | sketch 00 |
| 2 | Setup | Connect consent | P | C | popup/signed-out, popup/connect; sign-in mechanism: cyh |
| 3 | Setup | "Not now", connecting later | M | C | popup/not-connected, popup/manage |
| 4 | Setup | Foreign page / Show page / other instance | M | C | no page in the middle (§4.1.1) |
| 5 | Setup | Local, LAN or custom-domain origin | M | P | listed origins incl. custom domains; unlisted instances open (owner, cyh) |
| 6 | Setup | Managed Chrome blocks it | M | C | popup/blocked, card `blocked` |
| 7 | Setup | Several profiles; Edge/Brave | P | C | each profile is its own row; popup/unsupported |
| 8 | Setup | One browser, several instances | Decided | C | popup/connect, new-instance, manage |
| 9 | Setup | Shared instance: whose browser | M | C | the signed account's; D1 line in popup/connect |
| 10 | Ask | Agent asks; waiting | C | C | chat/ask, chat/request-card |
| 11 | Ask | No browser; offline; several browsers | P | C | card `no-browser`, `offline`; card names the browser |
| 12 | Ask | Expires, cancelled, declined | M | C | card states, Cancel request |
| 13 | Ask | Two chats waiting; nothing waiting | M | C | popup/two-requests, popup/idle, card `busy` |
| 14 | Ask | Popup names the chat and Agent | P | C | popup/request |
| 15 | Hand-over | Click → group → attach → bar | C | C | popup/request, sketches 06, 06b |
| 16 | Hand-over | Attach fails | M | P | popup/cannot-hand-over; PDF viewer unverified (cyh) |
| 17 | Operate | Typed actions | P | P | action list: security, cyh |
| 18 | Operate | Tab dragged in or out; child tab | C | C | rule |
| 19 | Operate | Pop-up windows (OAuth, payment) | M | C | in the lease; popup/active, chat/steps |
| 20 | Operate | Sign-in, 2FA, CAPTCHA | M | C | popup/your-turn, chat/steps |
| 21 | Operate | Irreversible actions | M | C | chat/irreversible-ask, chat/steps-payment |
| 22 | Operate | Autofilled passwords in snapshots | M | M | security |
| 23 | Operate | Downloads; uploads | M | C | download records; uploads out |
| 24 | Operate | JS dialogs, HTTP auth, permission prompts | M | P | HTTP auth and permission prompts are "your turn"; JS dialogs: cyh |
| 25 | Operate | Prompt injection | P | P | Agent words labelled in the popup; security |
| 26 | Operate | Another Agent or Task uses the group | M | C | run capability (§4.3) |
| 27 | Operate | Steps recorded with device and site | C | C | chat/steps |
| 28 | Operate | Sensitive pages marked | M | C | chat/steps, chat/steps-payment |
| 29 | Take back | From the popup | C | C | popup/active |
| 30 | Take back | From the chat | P | C | chat/request-card, chat/lease-bar |
| 31 | Take back | Chrome's Cancel | P | C | chat/end-reasons |
| 32 | Take back | Close, ungroup, rename the group | P | C | rule (group id) |
| 33 | Take back | Disconnect during a hand-over | P | C | chat/end-reasons, settings/detail |
| 34 | End | Run ends, idle, maximum | M | C | popup/active, chat/end-reasons |
| 35 | End | End reaches the chat after the request settled | M | C | end records (§3.2) |
| 36 | Resilience | Lid closed or asleep | M | C | chat/end-reasons |
| 37 | Resilience | Browser restart: no automatic resume | M | C | popup/restored |
| 38 | Resilience | Extension update or reload | M | C | chat/end-reasons |
| 39 | Resilience | Instance restart or network loss | M | C | chat/end-reasons |
| 40 | Resilience | Synced Saved Tab Groups | M | P | group id rule; verify (cyh) |
| 41 | Account | Sign out of the extension; switch account | M | C | popup/manage |
| 42 | Account | "Sign out all devices" includes it | M | C | rule (§4.1.1) |
| 43 | Account | Lost device | P | C | settings/detail Remove, sign out all |
| 44 | Release | Store, signing, rollback, kill switch | P | P | owner, security |
| 45 | Release | Version skew | M | C | popup/update, card `update` |
| 46 | Release | Telemetry | M | M | owner |

Round 1: 6 C, 12 P, 28 M (row 8 decided). Now: 37 C, 7 P, 2 M.
