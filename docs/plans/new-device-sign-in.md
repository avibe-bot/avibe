# A new device signs in for the first time

Decided by the owner on 2026-12-31. Whoever signs in correctly through avibe.bot is let in, so whoever controls
avibe.bot's accounts, or a person's mailbox, could open any Avibe with remote access. The Avibe at home therefore
recognises a device it has not seen before by itself, writes it down and tells its owner.

## What it holds against

- **Holds** against anybody who can sign in as somebody: avibe.bot's accounts and signing key, a stolen mailbox.
- **Does not hold** against whoever controls the address itself (DNS and the Cloudflare account of avibe.bot). They
  can stand between a known device and its Avibe and take that device's session.

## What a device is

One browser, or one app, of one account, on one address of one pairing. This Avibe gives it a private cookie
(`__Host-vibe_oauth_device`) before the sign-in and keeps a hash (`remote_known_devices.browser`). A private window is
a new device each time. Nothing avibe.bot says, no name, address or user agent, makes a device known.

An address can have belonged to another Avibe before. This Avibe enters only a number of its own, which it knows by a mark made with
the key its devices are filed under (the one that signs changes when it is sealed); a browser that brings another gets a fresh one before the sign-in begins (`_own_device_id`). A sign-in that
comes back with another number than it began with begins once more, by itself. Two kinds have no mark and stay: the one the
Desktop app makes for each Avibe, and those that stood here before there were marks, a list written down once
(`known_devices.before_marks`). While the store does not answer, none is entered.

| What happens | Afterwards |
| --- | --- |
| its sign-in runs out | known for 400 days after it was last here |
| it signs itself out | known: it was here |
| it is signed out from elsewhere, or by the mail's link | new when it comes again |
| the pairing changes | all devices of the old pairing are forgotten |

## Part 1: the record and the mail (for everybody, no setting)

- `/auth/callback` is the one place that issues a session. `known_devices.arrive` runs in the transaction that records
  the session: no session without its device, and the mail that is owed is written in the same step.
- Devices signed in before this version are taken over at their next request, silently (`recorded = 0`).
- One whose sign-in had already run out is new at its next sign-in: nothing at home proves it was here.
- The Desktop app up to 3.3.0 keeps nothing of its sign-in to another computer's Avibe between two runs, so each run comes
  without its cookie. It says right after the sign-in, by its installation, which computer it is: what was written down
  about that one goes on (`known_devices.continues`). Where the account had a Desktop app here before, mail and notice
  about another one wait 25 seconds for this word. Limit: whoever signs in as him and calls himself a Desktop app has
  these seconds before anybody is told, and none where no Desktop app was here.
- A browser profile, or a Desktop installation, that was copied to a second computer is one device: a sign-in on one of
  them ends the other's.
- One browser holds one session here. A sign-in of a known browser takes over the session it had, also when it no longer
  shows that cookie, so nothing stays signed in beside the device that the list and the link name.
- No session is without its device: a session of this version carries `device_known` and never makes another browser known;
  the sessions of a Desktop app's earlier runs end when it names itself.
- The origin is what this Avibe itself was told: the address and country Cloudflare reports, or `direct`, which names
  no address. An unknown country is left out. No outside service is asked.
- `vibe/new_device_notices.py` sends one notice to the owner's devices and one mail through avibe.bot
  (`POST /api/v1/instances/{id}/new-device`). A sign-in never waits for either. avibe.bot looks up the recipient and
  writes the words; this Avibe names neither. A mail is tried for two days.

### The link in the mail

`https://<address>/new-device#<secret>`. No sign-in is asked: the phone the mail is read on may itself be new, and the
stranger may hold the account. Opening it does nothing. Its one button signs out that one device and can do nothing
else. It works once, for 7 days; a device that comes again gets a new link and the old one ends. The page takes the
secret out of the address bar before it asks anything; the secret travels in a request body; home keeps only its hash
once the mail is sent. A link nobody was given is answered like one whose device is gone.

## Part 2: "New devices need my confirmation" (a switch, off by default)

Against whom: somebody who can sign in as him, by his account or his mailbox. Against avibe.bot itself only the press at
the computer holds: a yes from a confirmed device travels through a page avibe.bot delivers.

- **The rule** (`storage/device_guard.py`). With the switch on, a session counts only while its device is `known`.
  `holds` stands in the one check that requests, streams and sockets share, so it does not matter who wrote the session.
  A device's entry may carry a transport key of its own (`road`). With one, the session counts only where the request, the
  stream or the socket came by that key on the direct ingress; the same entry must say both, confirmed and that key. The
  road stays with the identity that was read on that connection, so whatever asks again later asks for the same one. A
  refusal writes nothing. Nothing records a road yet; without one every way counts, as before.
  The sign-in keeps the same rule. The number a device is known by (its private cookie) is its number only on a request
  that came by its road: by any other way it is as if none was brought, so the comer gets a fresh number and waits as a
  new device. Under the write lock the sign-in asks again (`device_guard.counts_on`), and nothing is looked up, taken
  over, dropped or written under such a number, and the session a sign-in says it replaces is asked once more. A pass
  to a new address moves such a device only on its road, and no other device onto its number. A sign-out that arrives
  by another way ends nothing: the write asks under its own lock, the browser's copy is cleared, the device keeps its
  session and its standing. With the switch off none of this is asked, as for `holds`. What still ends such a device
  from elsewhere: the owner at the list of devices or at the computer, and for its first seven days whoever holds the
  link in the mail about a new device.
- **Notices** need no session, so they ask the same (`device_guard.reaches`): message text goes to confirmed devices only. An
  old subscription that names no device is silent until that device has been here again. Limit: the channel of an
  iPhone app that was linked before goes on; it carries alarms and reminders with their titles, and health requests, no
  conversations.
- **Turning it on** makes every device that is signed in at that moment known, and nobody else. He is shown how many, and
  the list to look through. It pins the owner's account: an owner avibe.bot names later is not believed here.
  Turned on at the computer before anybody could say who the owner is, only the computer itself may turn it or answer for
  other accounts. The pin goes with the pairing. The next owner is pinned at the computer: when it is turned on, or by
  a yes there to a device of the account avibe.bot last named. Only the account that got the yes, never by a no. Retiring any pairing takes
  the pin, also an old one that is cleared away late; the next yes at the computer brings it back. An organisation's Avibe does not offer the switch for now.
- **A new device** that signs in correctly gets no session. It is written down as `waiting` for 24 hours, the notice and
  the mail go out, and it shows `/new-device/wait`, which knows its own request by the private cookie and nothing else.
  At most ten of one account wait at once; the next one reads why it cannot come in. Notice and mail about one account's
  devices go out once in ten minutes at most, later and never left out; the card and the list have each at once.
- **Who answers**: the owner (`vibe_instance_access_source = owner`, the account pinned above) or the person at the
  computer for any device; everybody else for the devices of his own account. Only a confirmed device has a session to
  answer with. An Agent never answers, at this computer neither; nothing that comes through the tunnel is the computer.
- **Ways in**: the card on a confirmed device, the same card at the computer, `vibe remote allow` in its terminal, and his
  passkey (Part 3).
  On macOS a program whose responsible process is Avibe's App, or the recorded Avibe process itself, is not taken for the person;
  sharing a terminal, an editor or an SSH login with Avibe is not evidence. A command whose terminal session leader is gone
  (on Windows: whose direct parent is gone) is asked to run in a new terminal window. A persistent tmux or screen pane has its
  own leader. Login and rebind keep their own rules.
  This is a fence, not proof of presence. What supplies a mark beyond a program's own ancestry:
  - macOS: the responsible process, as above. What it is under Avibe's login autostart is unverified.
  - Linux: a recorded process that systemd itself started in a service unit. Avibe's own launchers do not start it this way today.
  - Windows: nothing beyond the direct parent.
- **A yes** holds for that browser and that account, for an hour until it is used: the device signs in once more through
  the ordinary door. A no wins, also when it comes later; then the device is signed out.
- **What ends a yes**: signed out by itself, from elsewhere or by the mail's link; 400 days without a visit. A sign-in
  that runs out does not.
- **Turning it off** lets nobody in silently: who waits has to sign in again. So has whoever an older version let in while the
  switch was on: that session never held here, and ends with its notices. A device whose sign-in had run out before gets its
  notices again, as before the switch.
- **The address changes**: a browser keeps its cookies per address. The page that is open at the change takes a pass
  along, good once and for ten minutes; the other devices ask again. An hour after the change no cookie of the old address
  counts any more, also where the name is taken back. Where the Avibe also has a domain of its own, devices there ask again
  too, an hour after the change.
- **The Desktop app** opening another computer's Avibe names itself by a cookie made from its installation. Up to 3.3.0
  it has none: with the switch on it cannot come in.
- **The Chrome extension** has no session here: avibe.bot vouches for its account and it holds a link of its own. The link is
  the device, known by a hash of its epoch under a prefix of its own, so nobody's cookie can stand for it. It is asked where it
  becomes ready (`authenticate_browser_link`) and again with every operation. Its first coming is told like any other;
  waiting, it reads `new_device_waits`, keeps its link and tries again by itself. For that reason its link never outlives
  the answer: a no, the mail's link, the switch going off or a full waiting room retire it in the same write, a day without an
  answer when it comes next. Linked again by a person, it may ask again. Turning the switch on confirms the extensions that
  have been in and still can come. Where it came from is not known here, so nothing is said of it.

| `standing` | Meaning |
| --- | --- |
| `seen` | signed in here; not enough while the switch is on |
| `waiting` | asked, until `waits_until` |
| `known` | confirmed: by whom stands in `yes_*`; `waits_until` until the yes is first used |
| `refused` | a no; the next sign-in asks again |
| `gone` | signed out from elsewhere |

## Part 3: the passkey

For when none of his devices is with him and he is not at the computer. Decided by the owner on 2027-01-02: a passkey of its own,
apart from the one he signs in to avibe.bot with and from the Vault's. This Avibe keeps its public half and judges every touch;
avibe.bot has no part in it.

- **Its name is this Avibe's own address** (relying party: the host of the public address). A browser offers it on a page there and
  on no other, so the sign-in at avibe.bot never lists it, and no other Avibe's page can ask for it. `/.well-known/webauthn`, by which an
  address may lend its passkeys to others, is always "not found". A changed address ends the key for good, and the row says so.
- **One at a time.** A new one takes the place of the one before in the same write. The page makes each under a holder of its own, for a store
  overwrites a key whose holder comes again, also where this Avibe did not take the new one. A store lists it as "Confirm new devices" with the
  address, and the row shows where it is kept, as far as the key says so, and the day it was made.
- **He makes it where he is in**, on a confirmed device of the owner's own, and only while the switch is on: with it off, anybody signed
  in as him could prepare one. The row under the switch
  is there as long as the switch is on. His other confirmed devices are told of a new one. No Agent makes, touches or removes it.
- **At the computer itself** the pages stand at 127.0.0.1, where no browser makes a passkey for a name. The browser beside it opens
  `/new-device/passkey#…` at this Avibe's own address, one button, without a sign-in. It can answer only what was asked at the
  computer a moment ago; the question stands behind the `#`, which no server and no log sees. The page takes it out of the address bar before
  anything is drawn; a browser that syncs its open tabs may show it on his other devices until then.
- **The question** is 32 bytes made here, for one purpose (making, touching again, or this one waiting device), one browser, five minutes, good
  once. The page has it before the press, for Safari asks only straight from one.
- **Home judges** (`storage/device_passkeys.py`): its own question; its own public address as the page, not framed, and as the key's name; the
  person there and verified; the signature by the public half written down when it was made; the counter as seen here. A yes is the same as any
  other: the device signs in once more through the ordinary door. But none of his devices said it, so a mail and a notice that have not
  gone out by then still do, at once and as those of a sign-in.
- **What stops it**: the end from elsewhere of one of his own devices that was let in, by a sign-out, the mail's link, or a late no
  (`device_passkeys.stop`, wherever a device leaves). Passkeys are synced: this one may lie on the phone he lost. It counts again once he touches
  it where he is in, and a question asked before is too late. The row names the device. An entry that is gone already, his own sign-out on the
  device itself, and other people's devices take nothing. Nor does a sign-out at avibe.bot itself: it ends
  the sign-in, and the device stays confirmed here too. A lost phone is signed out in this Avibe's own list.
- **What ends it**: he deletes it; another owner or pairing; a changed address. Turning the switch off keeps it, and the row shows it again with
  the switch.
- **For whom**: the owner's own account only. The waiting page tells the browser which key to ask for, by its identifier, and nothing else of it. Five wrong answers end this way for that request; the
  others stay.
- **What it does not hold against**: whoever has this passkey, and whoever controls the address itself, as above. A key made after
  a phone was lost reaches that phone too while it is still in the same account of its store. A page at this address, a shared
  Show Page too, can ask for the touch like the waiting page; it gets a question only in a browser that itself waits or is in as the owner.
- **Not there**: for an organisation, in a page saved to the home screen, in the Desktop app's window to another computer's Avibe, and in the iPhone
  app until it names the capability `homePasskey`, and there only for an address under avibe.bot. There the row says that it can be done in a browser.
- **Where no answer comes**, the page tells this Avibe the browser's name for it and how long it took, for the log alone. A browser mostly says
  the same for a sheet that was closed and for one that never came. In the iPhone app an answer within 0.7 seconds is taken for the second, and the page
  sends him to a browser instead of letting him press again. That number is a guess until a real iPhone has shown it.
  On the waiting page that browser is a device of its own: the passkey lets it in, and there he says yes to the App.

## Going back to an older version

All tables are additive and an older version leaves them alone; it drops the activity kinds it does not know. Nobody is
signed out in either direction. The switch means nothing to an older version: there new devices come in unasked. Back
on this version, whoever came in meanwhile has to be confirmed. And a browser that came for the first time meanwhile is new once more: its
number has no mark and is not in the list. A device that was signed out while an older version ran did not stop the
passkey: if it was lost, he deletes the passkey and makes a new one.
