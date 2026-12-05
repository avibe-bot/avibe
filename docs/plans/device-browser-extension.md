# Agents use the browser on the user's devices through an Avibe extension

Status: proposal, nothing built.

Issue: https://github.com/avibe-bot/avibe/issues/4862

A proposal for discussion. It replaces the direction text of #2613 (closed 2026-12-03) with what has been decided and validated since. It is scheduled after the device switch of #4510.

## What a user gets

An Agent can work in the browser the user already uses, on any of their devices, with the sites that browser is signed in to. The instance and the browser are often on different machines.

Set up once:

1. Install the Avibe extension in that browser.
2. Open your own Avibe in the same browser (already signed in). The page sees the extension and asks once: connect this browser?
3. The browser is now a row in Settings › Devices and in `vibe device list`.

Each time:

1. In a chat the Agent asks for a tab ("please hand me the tab you want me to use, in Chrome on your MacBook").
2. The user clicks the extension's icon on that tab, then "Hand to Avibe".
3. The tab moves into a coloured tab group named Avibe. The Agent works inside the group; the chat shows each step and the site it happened on.
4. It ends when the user takes the tab back (from the extension, from the chat, or with Chrome's own Cancel), closes it, or the Session ends.

## Decided by the owner

- **One Avibe extension** is the route. A separate browser profile does not meet the need: the value is in the sessions the user already has.
- **The scope is the tab group, not the site** (2026-11-30): every tab in the Avibe group can be operated, on any site; a tab dragged in joins, a tab dragged out leaves, a page opened from inside the group joins. No per-site prompt. The consequence is accepted: inside the group the Agent can reach any site that browser is signed in to.
- **Authorisation is the Avibe account**: being signed in to your own Avibe in that browser is what links it.
- **The hand-over is only the user's own click in the browser's own interface.** A sentence in the chat, the Agent, page content, a scheduled Task or another device cannot hand a tab over.
- Outside the group nothing is reachable: other tabs, history, bookmarks, saved passwords. No cookie is exported; sign-in state does not leave the device. Page content is data, never instructions. Every step is recorded in the Session.
- Chrome family first. No Safari, Firefox or phone browsers in the first version. No use without the user present. Cross-device Computer Use is not part of this.
- The flow above (design frames, 2026-12-01); see "Design frames" below.

## What the technical validation showed

A throwaway extension on branded Chrome, 2026-11-30.

Works: the tab-group hand-over as described (click, group, control; drag in and out; a child tab joins; Chrome's Cancel ends everything). On loopback a page snapshot was about 100 KB in about 7 ms and a screenshot about 55 KB in about 57 ms (not WAN figures).

What it changes:

1. **Chrome shows its own bar on every tab while attached** ("Avibe started debugging this browser", with Cancel). A store extension cannot restyle or hide it. The extension's first screen explains it.
2. **"Only the group" is the extension's own rule, not something Chrome enforces.** The debugger permission can reach other tabs, and the install dialog says "read and change data on all websites". So the extension's release and signing are a security boundary, and the extension offers fixed, typed actions only: no raw protocol, no scripts from the Agent.
3. **Being signed in to the Avibe page does not sign the extension in.** The signed-in page hands the extension a one-use grant. This worked against a stand-in server; the real instance route is still to be proven.
4. Only Chrome is tested. Edge and Brave are candidates, untested.

## How it joins the device design (#4510)

- The browser is a device: a row of `vibe device list` with what it can do, chosen with `--device` when there is more than one, removed in Settings › Devices.
- Its capability is one first-level word of `vibe device` (the first level holds capabilities, never platform or hardware names).
- "Please hand me a tab" has the shape the channel already has: a request, a decision made by the user on the device, a receipt.
- What the channel lacks today: the browser as a device kind (an extension keeps a credential under weaker conditions than a phone's keychain, so this needs its own security review), and a stream beside the small request envelope, since operating a page is hundreds of round trips with snapshots and screenshots. That stream runs to the instance, not through the account service.

## Other routes

| Route | Standing |
| --- | --- |
| Apple Events (`do JavaScript`) | Not pursued: macOS only, an obscure browser setting plus an Automation permission, and only a browser on the instance's own machine. |
| The third-party extension behind the `playwriter` Skill | Stays for people who set it up themselves. Its hand-over, marks and identity are not ours, so it is not the entry for ordinary users. |
| Chrome DevTools Protocol from a local client, including the pure-Rust client in `cua-driver` (#4849) | **To be assessed when the build is designed** (owner, 2026-12-04; the driver's browser tools stay closed in Computer Use meanwhile). Two questions decide it: can it take over the user's own signed-in default profile (recent Chrome is reported to refuse remote debugging on the default profile: not re-verified by us), and can it reach a browser on a device other than the instance's. It could still serve inside the design, for example on the instance's own machine. |

## First version

In: the Chrome extension from the store; connect, hand over, mark, take back, the record; the Agent can read a page, click, type, scroll, take a screenshot and navigate inside the group; the row in Settings › Devices; the command, the Skill line.

Out: Safari and Firefox; phone browsers; use without the user present; moving files between the page and the instance; raw protocol access.

## To discuss

1. The local CDP route above: where it fits, and what the two questions answer.
2. Where the extension lives and how it is released: it is a new product with its own store review, and each release is a supply-chain boundary.
3. The channel extension (a browser device kind, the stream) and who reviews it.
4. Anything in "Decided" that the earlier closing of #2613 as not planned was meant to question.

## Design frames

The frames are drafts with made-up data (example.test addresses, sample device and site names). Each frame mixes Avibe's own interface with a mock-up of the browser's own chrome (window, tabs, address bar, install dialog, debugging bar); the "Avibe" tab-group label is shown inside that mock-up. The frames are in `docs/images/device-browser-extension/`. The wording in the frames is draft copy and may differ from the flow text above.

**00. Install dialog.** ![00](../images/device-browser-extension/00-chrome-install-dialog.png)
The user sees the browser's install dialog for the Avibe extension listing what it can do. All of it is a mock-up of the browser's own chrome (store page and dialog).

**01. Connect this browser.** ![01](../images/device-browser-extension/01-install-link.png)
The user opens their own Avibe in the same browser and gets a one-time card asking to connect this browser. The Avibe page and the card are Avibe's own interface; the window, tabs, address bar and toolbar icon are a mock-up.

**02. Settings › Devices.** ![02](../images/device-browser-extension/02-settings-devices.png)
The browser is now a row in the device list, next to the instance's machine and a phone. All Avibe's own interface.

**03. Device details and disconnect.** ![03](../images/device-browser-extension/03-settings-devices-disconnect.png)
The row opens to its connection, account, the browser tab group function and a Disconnect button that ends the link and takes back any shared group. All Avibe's own interface.

**04. The Agent asks for a tab.** ![04](../images/device-browser-extension/04-chat-ask-handover.png)
In a chat the Agent asks the user to share a tab from the browser and a status line shows it is waiting. All Avibe's own interface.

**05. The extension's first-time popup.** ![05](../images/device-browser-extension/05-popup-first-time.png)
On the page to share, the user clicks the extension icon and sees what it will do, the note about Chrome's debugging bar, and the share button. The popup is the extension's own interface; the window, tabs, address bar and the page shown (a made-up billing site) are a mock-up.

**06. The Avibe tab group.** ![06](../images/device-browser-extension/06-tab-group-active.png)
The tab moves into a coloured group labelled Avibe, and Chrome shows its own debugging bar with Cancel. The group, the bar and the window are a mock-up of the browser's own chrome; the page is a made-up site.

**06b. A tab outside the group.** ![06b](../images/device-browser-extension/06b-outside-tab-bar.png)
Another tab outside the group still shows Chrome's debugging bar, while the group sits apart in the tab strip. All of it is a mock-up of the browser's own chrome with a made-up mail page.

**07. Active popup with Take back.** ![07](../images/device-browser-extension/07-popup-active-take-back.png)
The popup now shows the session, the tabs in the group and a Take back button, and says Chrome's Cancel also takes everything back. The popup is the extension's own interface; the rest is a mock-up.

**08. The steps in the chat.** ![08](../images/device-browser-extension/08-chat-steps.png)
The chat shows each step with the device and site it happened on, the Agent's summary, and a status line for the group with a Take back action. All Avibe's own interface.

**09. The browser taken back.** ![09](../images/device-browser-extension/09-browser-taken-back.png)
After taking back, the group is gone from the tab strip and the popup says no tabs are shared. The popup is the extension's own interface; the window and page are a mock-up.

**10. The Session ended.** ![10](../images/device-browser-extension/10-chat-session-ended.png)
The chat records that the group was released and that the Session no longer has browser access. All Avibe's own interface.
