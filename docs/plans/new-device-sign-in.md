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

Follows in its own changes; `standing`, `waits_until` and the `yes_*` columns are for it.

## Going back to an older version

Both tables are additive and an older version leaves them alone; it drops the activity kinds it does not know. Nobody is
signed out in either direction.
