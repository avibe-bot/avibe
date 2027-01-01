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

For when none of his devices is with him and he is not at the computer. Approved by the owner on 2027-01-01, with the passkey
he already has: nobody sets up a second one.

- **Whose**: a passkey of the owner's avibe.bot account (relying party `avibe.bot`). This Avibe asks avibe.bot for the public
  halves (`GET /api/v1/instances/{id}/owner-passkeys`) and compares whose they are with the owner named here. That one is listed
  lets nobody in. Nothing of the Vault's is involved.
- **One counts from the first touch this Avibe has checked**, asked for in the settings by the owner, on a confirmed device or at the
  computer, and only while the switch is on: with it off, anybody signed in as him could prepare one of his own. The press that turns
  the switch on asks for that touch once in the life of a pairing, where the account has a passkey, none counts, the page can ask and
  no device of his was signed out from elsewhere; he may skip it, and the row under the switch keeps the way, in that case with what
  to do about a lost device. Off and on asks nothing again and counts nothing new.
- **The touch** is made on `confirm.avibe.bot` (`avibe-bot/confirm-page`): public, served as it lies in the repository, no server
  function, no connection, never framed. It makes no keys. avibe.bot's own sign-in accepts only its own origin and this Avibe only that
  page's, so neither answer can be used at the other door. No key is named to that page, in the settings neither: one that is not found
  there would not be found on the road.
- **What is signed**: SHA-256 of `avibe-confirm:v1:<word>`, the address of the Avibe that asks, and 32 bytes made here for one question
  of one browser. The page shows the address it signs. So an answer cannot serve another Avibe, another browser or another question, and
  the words keep the settings (`count`) and the waiting page (`prove`) apart.
- **Home judges** (`storage/device_passkeys.py`): its own bytes, unused, within two minutes; its own address; the page's origin, not
  framed; the person verified; the signature by the public half written down at the first touch, which is never replaced; the counter as
  seen here. And at every touch avibe.bot is asked again: without its answer there is no third way, the other two stay.
- **What ends it**: taken away at avibe.bot; another owner or pairing; and the end from elsewhere of one of his own devices that was
  let in: signed out, by the mail's link, or by a late no (`device_passkeys.stop`, wherever a device leaves). Passkeys are synced:
  the same one may lie on the phone he lost, and whoever has that phone and its code would be back at once. Then none of his counts
  until he touches one again, and a touch asked for before is too late. The row names the device and says to replace the passkey at
  avibe.bot first if it is lost, also where none counted yet when he signed it out. An entry that is gone already, his own sign-out on the device itself, and other people's devices
  take nothing.
- **The way there and back**: the waiting page goes to `confirm.avibe.bot/#…`, which comes back to `/new-device/passkey#…`; the settings
  come back to `/settings/devices/passkey#…`, at the computer to `127.0.0.1`. Everything stands behind the `#`, out of every log, and
  leaves the address bar first. A yes is the same as any other: the device signs in once more through the ordinary door.
- **An answer in a browser that did not ask** is the sign that somebody else is at the door. That request ends before anything is said;
  then, once, he reads which device it was, for which account, when and from which country. An answer that no passkey of his has signed
  warns of nothing: anybody can make up a link to that page.
- **For whom**: the owner's own account only, and only once one counts. The waiting page tells nobody how many there are, nor which.
  Five wrong answers end this way for that request; the others stay.
- **What it does not hold against**: whoever has his passkey passes the sign-in at avibe.bot and this way with it; nor against avibe.bot
  itself, which serves that page.
- **Not there**: for an Avibe under a domain of its own, for an organisation, in a page saved to the home screen, and in the iPhone app
  until it names the capability `newDevicePasskey`. The Desktop app signs in by itself and has no waiting page; at the computer itself it
  gives the touch in the browser beside it, and in its window to another computer's Avibe it offers none. There the row in the settings
  says that it can be turned on in a browser.

## Going back to an older version

All tables are additive and an older version leaves them alone; it drops the activity kinds it does not know. Nobody is
signed out in either direction. The switch means nothing to an older version: there new devices come in unasked. Back
on this version, whoever came in meanwhile has to be confirmed. A device that was signed out while an older version ran took no passkey
along: if it was lost, the passkey has to be replaced at avibe.bot.
